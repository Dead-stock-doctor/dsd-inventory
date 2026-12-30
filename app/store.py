"""Engine, start-up and the transactional outbox."""
import asyncio
import logging

from pydantic import BaseModel
from redis.exceptions import RedisError
from sqlalchemy import func, select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from dsd_common import bus
from dsd_common.db import advisory_lock, create_tables, get_engine, session_factory
from dsd_contracts import Event, EventType, make_event

from .catalogue import CATALOGUE, deliveries
from .models import Base, Batch, Outbox, Sku
from .settings import settings

SCHEMA = "inventory"
_SEED_LOCK, _OUTBOX_LOCK = 7_302_001, 7_302_002
log = logging.getLogger("inventory.store")

# Columns added after a table first shipped: create_all never alters an existing table.
UPGRADES = (
    "ALTER TABLE proposal ADD COLUMN IF NOT EXISTS proposed_price double precision",  # D66
    "ALTER TABLE outcome ADD COLUMN IF NOT EXISTS total_revenue double precision",  # D68
    "ALTER TABLE outcome ADD COLUMN IF NOT EXISTS total_units_sold integer",  # D68
)

engine = get_engine(settings.database_url, schema=SCHEMA)
Session = session_factory(engine)


async def _create() -> None:
    await create_tables(engine, Base.metadata, schema=SCHEMA)
    if engine.dialect.name == "postgresql":
        async with engine.begin() as conn:
            for statement in UPGRADES:
                await conn.execute(text(statement))


async def init() -> None:
    """Create the tables, and stock an empty store so a fresh `docker compose up` is ready to run."""
    await _create()
    async with Session.begin() as s:
        await advisory_lock(s, _SEED_LOCK)
        if not await s.scalar(select(func.count()).select_from(Batch)):
            await _add_stock(s, settings.seed_days, settings.sim_seed)
            log.info("stocked an empty store", extra={"days": settings.seed_days, "seed": settings.sim_seed})


async def _add_stock(s: AsyncSession, days: int, seed: int) -> int:
    s.add_all(Sku(sku=c.sku, name=c.name, category=c.category, unit_cost=c.unit_cost, list_price=c.list_price)
              for c in CATALOGUE)
    await s.flush()
    rows = deliveries(days, seed)
    s.add_all(Batch(**row) for row in rows)
    return len(rows)


async def reseed(days: int, seed: int) -> int:
    """Empty every inventory table and stock the store again; returns the number of batches."""
    await _create()
    async with Session.begin() as s:
        await advisory_lock(s, _SEED_LOCK)
        if engine.dialect.name == "postgresql":
            names = ", ".join(f'"{t.name}"' for t in Base.metadata.sorted_tables)
            await s.execute(text(f"TRUNCATE {names} RESTART IDENTITY"))
        else:
            for t in reversed(Base.metadata.sorted_tables):
                await s.execute(t.delete())
        return await _add_stock(s, days, seed)


def emit(s: AsyncSession, t: EventType, payload: BaseModel, key: str) -> None:
    """Queue an event in the caller's transaction: it is published if, and only if, that commits."""
    s.add(Outbox(event=make_event(t, payload, key).model_dump_json()))


async def flush_outbox() -> int:
    """Publish queued events in order, one flusher at a time.

    A crash between XADD and the commit publishes an event again with the same event_id, which consumers skip.
    """
    async with Session.begin() as s:
        await advisory_lock(s, _OUTBOX_LOCK)
        rows = (await s.scalars(select(Outbox).where(Outbox.published.is_(False)).order_by(Outbox.id))).all()
        for row in rows:
            await bus.publish(Event.model_validate_json(row.event))
            row.published = True
        return len(rows)


async def try_flush() -> None:
    """Publish now if possible; `relay` retries what is left."""
    try:
        await flush_outbox()
    except (RedisError, OSError, SQLAlchemyError) as e:
        log.warning("outbox not flushed, will retry: %r", e)


async def relay(interval: float = 1.0) -> None:
    while True:
        await try_flush()
        await asyncio.sleep(interval)
