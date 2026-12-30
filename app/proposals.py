"""The approval queue. One row per proposal_id, and at most one pending proposal per batch."""
import logging

from fastapi import HTTPException
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from dsd_common.clock import get_now
from dsd_contracts import Event, PriceApproved, PriceProposed, idempotency_key, sim_time
from dsd_contracts import api as A

from .models import Batch, Proposal
from .store import Session, emit, try_flush

WITHDRAWN = "withdrawn"  # internal: replaced by a newer proposal, or its batch is gone. Never listed by the API.
SHELF_ACTIONS = ("markdown", "bundle")  # offers and B2B deals are private and leave the shelf price alone
CHANNELS = {"markdown": "shelf", "bundle": "bundle", "offer": "offer", "b2b_deal": "b2b"}
ACTIONS = {"shelf_price": "markdown", "bundle": "bundle", "loyalty": "offer", "b2b": "b2b_deal"}
log = logging.getLogger("inventory.proposals")


def view(p: Proposal) -> A.ProposalView:
    undecided = p.status in ("pending", WITHDRAWN)
    fields = {k: getattr(p, k) for k in A.ProposalCreate.model_fields if k != "status"}
    return A.ProposalView(**fields, status="pending" if undecided else p.status, sku=p.batch.sku,
                          current_price=p.batch.price if undecided else p.previous_price,
                          list_price=p.batch.list_price, floor_price=p.batch.floor_price, unit_cost=p.batch.unit_cost,
                          created_at=sim_time(p.sim_day, p.sim_hour))


async def _lock_batch(s: AsyncSession, batch_id: str) -> Batch | None:
    """The batch row lock puts everything that happens to one batch in order."""
    return await s.scalar(select(Batch).where(Batch.batch_id == batch_id).with_for_update(of=Batch)
                          .execution_options(populate_existing=True))


def _apply_auto_price(p: Proposal, batch: Batch) -> None:
    """An automatic decision may lower the shelf price, never raise it (D39).

    A run decides on the price it read when it started. If a manager approved a lower one meanwhile, that one stays,
    and the stored proposal says so: the orchestrator labels the shelf with the price it gets back.
    """
    if p.price < min(batch.price, batch.floor_price):
        raise HTTPException(422, f"an automatic price cannot go below the floor of {batch.floor_price}")
    if p.price > batch.price:
        if p.bundle_price is not None:
            p.bundle_price = round(p.bundle_price + batch.price - p.price, 2)
        p.price, p.discount = batch.price, round(1 - batch.price / batch.list_price, 4)
    batch.price = p.price


async def create(body: A.ProposalCreate) -> A.ProposalView:
    if (body.tier == "auto") != (body.status == "auto"):
        raise HTTPException(422, "tier auto goes with status auto, tier manager with status pending")
    if body.price is not None and body.price <= 0:
        raise HTTPException(422, "price must be positive")
    async with Session.begin() as s:
        batch = await _lock_batch(s, body.batch_id)
        if batch is None:
            raise HTTPException(404, f"unknown batch {body.batch_id}")
        existing = await s.get(Proposal, body.proposal_id)
        if existing is not None:  # a retry
            return view(existing)
        await s.execute(update(Proposal).where(Proposal.batch_id == body.batch_id, Proposal.status == "pending")
                        .values(status=WITHDRAWN))
        p = Proposal(**body.model_dump(), proposed_price=body.price, previous_price=batch.price, batch=batch)
        if body.status == "auto":
            p.approved_by = "guardrails"
            if body.action in SHELF_ACTIONS and body.price is not None:
                _apply_auto_price(p, batch)
        s.add(p)
        await s.flush()
        log.info("proposal stored",
                 extra={"proposal_id": p.proposal_id, "batch_id": body.batch_id, "status": p.status})
        return view(p)


async def on_price_proposed(event: Event) -> None:
    """The orchestrator records the proposal first (POST /proposals), so normally there is nothing left to do.

    If that row is missing, the event is enough to put the proposal in front of the manager.
    """
    e = PriceProposed.model_validate(event.payload)
    async with Session() as s:
        if await s.get(Proposal, e.proposal_id) is not None:
            return
    now, agent = await get_now(), e.agent if e.agent in ACTIONS else "shelf_price"
    try:
        await create(A.ProposalCreate(
            proposal_id=e.proposal_id, run_id=e.run_id, batch_id=e.batch_id, agent=agent, action=ACTIONS[agent],
            price=e.price, discount=e.discount, expected_recovery=0, confidence=0, rationale=e.rationale,
            lesson_ids=e.lesson_ids, tier="manager", status="pending", idempotency_key=event.idempotency_key,
            sim_day=now.day, sim_hour=now.hour))
    except HTTPException as err:
        raise LookupError(err.detail) from err


async def approve(proposal_id: str, price: float | None, email: str, confirm: bool = False) -> A.ProposalView:
    async with Session.begin() as s:
        batch_id = await s.scalar(select(Proposal.batch_id).where(Proposal.proposal_id == proposal_id))
        if batch_id is None:
            raise HTTPException(404, f"unknown proposal {proposal_id}")
        batch = await _lock_batch(s, batch_id)
        p = await s.get_one(Proposal, proposal_id)  # read after the lock, so a second click sees the first
        if p.status == WITHDRAWN:
            raise HTTPException(409, "this proposal was replaced by a newer one, or its batch is no longer on sale")
        if p.status != "pending":  # already decided: changes nothing, publishes nothing
            return view(p)
        if batch.units <= 0 or batch.expires_at_hour <= (await get_now()).index:
            raise HTTPException(409, "the batch is no longer on sale")
        final = p.price if price is None else round(price, 2)
        if final is None:
            raise HTTPException(422, "this proposal has no price; send one")
        # Above the list price is a typo.
        if not 0 < final <= batch.list_price:
            raise HTTPException(422, f"price must be above 0 and at most {batch.list_price}")
        override = final != p.price
        # D64: a manager's price may not go below the floor, and below unit cost only when confirmed.
        if override and final < batch.floor_price:
            raise HTTPException(400, f"Rs {final:.2f} is below this batch's floor price of Rs {batch.floor_price:.2f}; "
                                     f"choose Rs {batch.floor_price:.2f} or more")
        if override and final < batch.unit_cost and not confirm:
            raise HTTPException(428, f"Rs {final:.2f} is below this batch's unit cost of Rs {batch.unit_cost:.2f}, "
                                     "so it sells at a loss; send confirm=true to approve it anyway")
        p.previous_price = batch.price
        if override:
            p.price, p.discount = final, round(1 - final / batch.list_price, 4)
        p.status, p.approved_by = "overridden" if override else "approved", email
        if p.action in SHELF_ACTIONS:
            batch.price = final
        emit(s, "price.approved",
             PriceApproved(proposal_id=proposal_id, batch_id=batch_id, price=final, approved_by=email,
                           override=override),
             idempotency_key(p.run_id, batch_id, CHANNELS[p.action], "approved"))
        log.info("proposal decided", extra={"proposal_id": proposal_id, "status": p.status})
        out = view(p)
    await try_flush()
    return out


async def listing(status: str | None) -> list[A.ProposalView]:
    """Newest first."""
    q = select(Proposal).where(Proposal.status == status if status else Proposal.status != WITHDRAWN)
    async with Session() as s:
        return [view(p) for p in await s.scalars(
            q.order_by(Proposal.sim_day.desc(), Proposal.sim_hour.desc(), Proposal.proposal_id))]


DECIDED = ("auto", "approved", "overridden")


async def approvals(day: int | None, agent: str | None, tier: str | None, approver: str | None) -> list[A.ApprovalRow]:
    """Decided prices, newest first (D66). Pending and withdrawn proposals are not decisions."""
    q = select(Proposal).where(Proposal.status.in_(DECIDED))
    if day is not None:
        q = q.where(Proposal.sim_day == day)
    if agent:
        q = q.where(Proposal.agent == agent)
    if tier:
        q = q.where(Proposal.tier == tier)
    if approver:
        q = q.where(Proposal.approved_by == approver)
    async with Session() as s:
        rows = await s.scalars(q.order_by(Proposal.sim_day.desc(), Proposal.sim_hour.desc(), Proposal.proposal_id))
        return [A.ApprovalRow(
            proposal_id=p.proposal_id, batch_id=p.batch_id, sku=p.batch.sku, agent=p.agent, action=p.action,
            tier="auto" if p.status == "auto" else "manager", proposed_price=p.proposed_price, final_price=p.price,
            override=p.status == "overridden", approved_by=p.approved_by, sim_day=p.sim_day, sim_hour=p.sim_hour,
            lesson_ids=list(p.lesson_ids or [])) for p in rows]
