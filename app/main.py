"""inventory (A, :8002): stock, batches, sales and the approval queue. The Watchdog is app/watchdog.py."""
import asyncio
import hashlib
from contextlib import asynccontextmanager
from typing import Annotated, Literal

from fastapi import FastAPI, Header, HTTPException, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError

from dsd_common import bus
from dsd_common.clock import SimNow, get_now
from dsd_common.log import bind_run_id, get_logger
from dsd_common.metrics import instrument
from dsd_common.redis_client import close_redis, init_redis
from dsd_contracts import SaleCompleted, StockItem, day_key, hours_to_expiry, sim_time
from dsd_contracts import api as A

from . import proposals as queue
from . import store
from .catalogue import BY_SKU, restocked
from .models import Batch, Sale, Sku
from .risk import at_risk as surplus_by_batch
from .settings import settings
from .store import Session, emit, try_flush

SERVICE = "inventory"
log = get_logger(SERVICE, settings.log_level)


@asynccontextmanager
async def lifespan(_: FastAPI):
    init_redis(settings.redis_url)
    await store.init()
    tasks = [asyncio.create_task(bus.consume(SERVICE, ["price.proposed"], queue.on_price_proposed)),
             asyncio.create_task(store.relay())]
    yield
    for t in tasks:
        t.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    await close_redis()
    await store.engine.dispose()


app = FastAPI(title=SERVICE, description="Stock, batches, sales and the approval queue", lifespan=lifespan)
instrument(app)


@app.middleware("http")
async def run_id_in_logs(request: Request, call_next):
    with bind_run_id(request.headers.get("x-run-id")):
        return await call_next(request)


@app.get("/health")
async def health() -> dict:
    return {"service": SERVICE, "status": "ok"}


def record(b: Batch, now: SimNow) -> A.BatchRecord:
    expires_at = sim_time(1, b.expires_at_hour)
    status = "sold_out" if b.units <= 0 else "expired" if b.expires_at_hour <= now.index else "active"
    return A.BatchRecord(batch_id=b.batch_id, sku=b.sku, name=b.item.name, category=b.item.category, units=b.units,
                         unit_cost=b.unit_cost, list_price=b.list_price, price=b.price, floor_price=b.floor_price,
                         expires_at=expires_at, hours_to_expiry=hours_to_expiry(expires_at, now.day, now.hour),
                         status=status)


@app.get("/stock", response_model=list[StockItem])
async def stock():
    """Every SKU, with the units on sale now (0 when it is out of stock)."""
    now = await get_now()
    async with Session() as s:
        skus = (await s.scalars(select(Sku).order_by(Sku.sku))).all()
        on_sale: dict[str, list[Batch]] = {k.sku: [] for k in skus}
        for b in await s.scalars(select(Batch).where(
                Batch.units > 0, Batch.arrives_at_hour <= now.index, Batch.expires_at_hour > now.index)):
            on_sale[b.sku].append(b)
    return [StockItem(sku=k.sku, name=k.name, category=k.category, units=sum(b.units for b in on_sale[k.sku]),
                      price=min((b.price for b in on_sale[k.sku]), default=k.list_price)) for k in skus]


class RestockIn(BaseModel):
    units: int = Field(gt=0, le=1000)


class Popular(BaseModel):
    sku: str
    units: int


@app.get("/stock/popular", response_model=list[Popular])
async def popular(days: Annotated[int, Query(ge=1, le=60)] = 7):
    """What sold best over the last days, on every channel; the best seller first."""
    now = await get_now()
    sold = func.sum(Sale.units)
    async with Session() as s:
        rows = await s.execute(select(Batch.sku, sold).join(Sale, Sale.batch_id == Batch.batch_id)
                               .where(Sale.sim_day > now.day - days).group_by(Batch.sku)
                               .order_by(sold.desc(), Batch.sku))
        return [Popular(sku=sku, units=units) for sku, units in rows]


@app.post("/stock/{sku}/restock", response_model=A.BatchRecord, status_code=201)
async def restock(sku: str, body: RestockIn, key: Annotated[str, Header(alias="Idempotency-Key", min_length=8)]):
    """A manager's extra delivery, on sale at once at the original price. The key makes a repeat harmless."""
    item = BY_SKU.get(sku)
    if item is None:
        raise HTTPException(404, f"unknown product {sku}")
    now = await get_now()
    batch_id = f"B-{sku.rsplit('-', 1)[0]}-R{hashlib.sha256(f'{sku}:{key}'.encode()).hexdigest()[:10]}"
    try:
        async with Session.begin() as s:
            if await s.get(Batch, batch_id) is None:
                s.add(Batch(**restocked(item, batch_id, body.units, now.day, now.hour)))
    except IntegrityError:  # the same request arrived twice at once
        pass
    async with Session() as s:
        b = await s.get(Batch, batch_id)
    log.info("restocked", extra={"batch_id": batch_id, "units": body.units})
    return record(b, now)


@app.get("/batches", response_model=list[A.BatchRecord])
async def batches(at_risk: bool | None = None):
    """Every batch delivered so far, soonest expiry first; with `at_risk`, only those that are (or are not)."""
    now = await get_now()
    async with Session() as s:
        rows = (await s.scalars(select(Batch).where(Batch.arrives_at_hour <= now.index)
                                .order_by(Batch.expires_at_hour, Batch.batch_id))).all()
        surplus = await surplus_by_batch(s) if at_risk is not None else {}
    out = [record(b, now) for b in rows]
    if at_risk is None:
        return out
    return [b for b in out if (b.batch_id in surplus and b.status == "active") == at_risk]


@app.get("/batches/{batch_id}", response_model=A.BatchRecord)
async def batch(batch_id: str):
    now = await get_now()
    async with Session() as s:
        b = await s.get(Batch, batch_id)
    if b is None or b.arrives_at_hour > now.index:
        raise HTTPException(404, f"unknown batch {batch_id}")
    return record(b, now)


@app.post("/sales", response_model=A.Ack, status_code=201)
async def record_sale(body: A.SaleIn,
                      client_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None):
    """Take the units off the shelf. Never sells more than there are (409).

    A batch has one shelf sale per hour, so repeating one changes nothing. Other channels can sell several times in an
    hour: send an `Idempotency-Key` header to make those safe to repeat.
    """
    if body.units <= 0 or body.price < 0 or body.sim_day < 1 or not 0 <= body.sim_hour <= 23:
        raise HTTPException(422, "units must be positive, price not negative and the simulated time valid")
    hour = SimNow(body.sim_day, body.sim_hour).index
    event_key = day_key(body.sim_day, body.batch_id, body.channel, client_key or body.sim_hour)
    key = event_key if client_key or body.channel == "shelf" else None
    try:
        async with Session.begin() as s:
            if key and await s.scalar(select(Sale.id).where(Sale.key == key)):
                return A.Ack()
            # One conditional UPDATE: two buyers of the last units cannot both succeed.
            taken = await s.execute(update(Batch).where(
                Batch.batch_id == body.batch_id, Batch.units >= body.units, Batch.arrives_at_hour <= hour,
                Batch.expires_at_hour > hour).values(units=Batch.units - body.units)
                .execution_options(synchronize_session=False))
            if not taken.rowcount:
                b = await s.get(Batch, body.batch_id)
                if b is None:
                    raise HTTPException(404, f"unknown batch {body.batch_id}")
                raise HTTPException(409, f"{body.batch_id} is not on sale in that hour, or has only {b.units} units")
            s.add(Sale(batch_id=body.batch_id, units=body.units, price=body.price, channel=body.channel,
                       sim_day=body.sim_day, at_hour=hour, key=key))
            await s.flush()
            emit(s, "sale.completed", SaleCompleted(batch_id=body.batch_id, units=body.units, price=body.price,
                                                    channel=body.channel), event_key)
    except IntegrityError:  # the same sale arrived twice at once; the other one counted
        return A.Ack()
    await try_flush()
    return A.Ack()


@app.get("/proposals", response_model=list[A.ProposalView])
async def proposals(status: Literal["pending", "approved", "overridden", "auto"] | None = None):
    return await queue.listing(status)


@app.post("/proposals", response_model=A.ProposalView, status_code=201)
async def create_proposal(body: A.ProposalCreate):
    """The orchestrator records every decision; status "auto" updates batch.price at once.

    One row per proposal_id: a retry returns the stored one. A new proposal withdraws the batch's older pending one.
    """
    with bind_run_id(body.run_id):
        return await queue.create(body)


@app.get("/reports/approvals", response_model=list[A.ApprovalRow])
async def approvals_report(day: Annotated[int | None, Query(ge=1)] = None, agent: str | None = None,
                           tier: Literal["auto", "manager"] | None = None, approver: str | None = None):
    """Who decided each price: proposed and final price, override, approver, lessons cited (D66). Read-only."""
    return await queue.approvals(day, agent, tier, approver)


@app.post("/proposals/{proposal_id}/approve", response_model=A.ProposalView)
async def approve(proposal_id: str, body: A.ApproveIn, x_user_email: Annotated[str, Header(alias="X-User-Email")]):
    """Approve as proposed, or with another price (an override). Approving again returns the first decision."""
    return await queue.approve(proposal_id, body.price, x_user_email, body.confirm)
