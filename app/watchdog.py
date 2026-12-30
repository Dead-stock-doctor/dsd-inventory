"""Watchdog worker (owner: A). Runs as the compose service `watchdog` from the inventory image.

Wakes on every simulated hour (dsd_common.clock): publishes `checkpoint.due` for batches that will not sell out in
time and, at closing time, the outcomes of the batches that finished followed by `day.closed`. Each tick is one
transaction including its events (outbox), so handling a tick twice changes nothing.
"""
import asyncio
import logging
import math
import os

from redis.exceptions import RedisError
from sqlalchemy import func, or_, select, update
from sqlalchemy.exc import InterfaceError, OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

from dsd_common import clock
from dsd_common.clock import CLOSE_HOUR, OPEN_HOUR, SimNow
from dsd_common.db import advisory_lock
from dsd_common.log import bind_run_id, get_logger
from dsd_common.redis_client import init_redis
from dsd_contracts import ActionRecord, CheckpointDue, DayClosed, OutcomeRecorded, day_key, idempotency_key

from . import store
from .models import Batch, Checkpoint, DayClose, Outcome, Proposal, Sale, SimHour
from .proposals import WITHDRAWN
from .risk import at_risk
from .settings import settings
from .store import Session, emit

NAME = "watchdog"  # the clock's name for this follower; scripts/run_day.py waits for it
REPEAT_HOURS = 2
_LOCK = 7_302_003
log = logging.getLogger(NAME)


async def on_tick(now: SimNow) -> None:
    """An hour has finished and it is now `now`."""
    with bind_run_id(f"day-{now.day}"):
        async with Session.begin() as s:
            await advisory_lock(s, _LOCK)
            if OPEN_HOUR < now.hour <= CLOSE_HOUR:
                await s.merge(SimHour(at_hour=now.index - 1))
                await s.flush()
            await _withdraw_dead_proposals(s, now)
            if OPEN_HOUR < now.hour < CLOSE_HOUR:
                await _raise_checkpoint(s, now)
            elif now.hour >= CLOSE_HOUR:
                await _close_day(s, now.day)
        await store.flush_outbox()


async def _withdraw_dead_proposals(s: AsyncSession, now: SimNow) -> None:
    """Nobody should be asked to price a batch that has expired or sold out."""
    gone = select(Batch.batch_id).where(or_(Batch.units <= 0, Batch.expires_at_hour <= now.index))
    await s.execute(update(Proposal).where(Proposal.status == "pending", Proposal.batch_id.in_(gone))
                    .values(status=WITHDRAWN).execution_options(synchronize_session=False))


async def _raise_checkpoint(s: AsyncSession, now: SimNow) -> None:
    recent = set(await s.scalars(select(Checkpoint.batch_id).where(Checkpoint.at_hour > now.index - REPEAT_HOURS)))
    due = {k: v for k, v in (await at_risk(s)).items() if k not in recent}
    if not due:
        return
    s.add_all(Checkpoint(batch_id=k, at_hour=now.index, at_risk_units=v) for k, v in due.items())
    units = math.ceil(sum(due.values()))
    emit(s, "checkpoint.due",
         CheckpointDue(store_id=settings.store_id, sim_day=now.day, sim_hour=now.hour, batch_ids=list(due),
                       at_risk_units=units),
         day_key(now.day, settings.store_id, "checkpoint", now.hour))
    log.info("checkpoint due", extra={"sim_hour": now.hour, "batch_ids": list(due), "at_risk_units": units})


async def _close_day(s: AsyncSession, day: int) -> None:
    if await s.get(DayClose, day) is not None:
        return
    s.add(DayClose(sim_day=day))
    run, midnight = f"day-{day}", (day - 1) * 24
    # Finished today: sold out, or expired before the store opens again. The rest is still for sale tomorrow, so
    # its result is not known yet.
    finished = (await s.scalars(select(Batch).where(
        Batch.arrives_at_hour < midnight + CLOSE_HOUR, Batch.expires_at_hour > midnight + OPEN_HOUR,
        or_(Batch.units <= 0, Batch.expires_at_hour <= midnight + 24 + OPEN_HOUR),
        Batch.batch_id.not_in(select(Outcome.batch_id)),
    ).order_by(Batch.batch_id))).all()
    for b in finished:
        sold, revenue = (await s.execute(select(
            func.coalesce(func.sum(Sale.units), 0), func.coalesce(func.sum(Sale.units * Sale.price), 0.0),
        ).where(Sale.batch_id == b.batch_id, Sale.sim_day == day))).one()
        # The whole life of the batch, for money reports (D68); the replay above compares only today.
        total_sold, total_revenue = (await s.execute(select(
            func.coalesce(func.sum(Sale.units), 0), func.coalesce(func.sum(Sale.units * Sale.price), 0.0),
        ).where(Sale.batch_id == b.batch_id))).one()
        # Not on the shelf when the store opened (restocked during the day, or sold out to a web order the evening
        # before): the simulator has no opening stock to replay, and one unknown batch would fail the whole night.
        if b.arrives_at_hour > midnight + OPEN_HOUR or b.units + sold <= 0:
            continue
        taken = await s.scalars(select(Proposal).where(
            Proposal.batch_id == b.batch_id, Proposal.sim_day == day,
            Proposal.status.in_(("auto", "approved", "overridden")),
        ).order_by(Proposal.sim_hour, Proposal.proposal_id))
        actions = [ActionRecord(
            proposal_id=p.proposal_id, run_id=p.run_id, agent=p.agent, action=p.action, tier=p.tier,
            discount=p.discount, price=p.price, lesson_ids=p.lesson_ids, approved_by=p.approved_by or "",
            category=b.item.category, sim_hour=p.sim_hour,
            hours_to_expiry=b.expires_at_hour - (midnight + p.sim_hour)) for p in taken]
        out = OutcomeRecorded(batch_id=b.batch_id, sim_day=day, revenue=round(float(revenue), 2),
                              units_sold=int(sold), units_wasted=b.units, actions=actions,
                              total_revenue=round(float(total_revenue), 2), total_units_sold=int(total_sold))
        s.add(Outcome(**out.model_dump()))
        emit(s, "outcome.recorded", out, idempotency_key(run, b.batch_id, "outcome", "close"))
    emit(s, "day.closed", DayClosed(store_id=settings.store_id, sim_day=day),
         idempotency_key(run, settings.store_id, "day", "close"))
    log.info("day closed", extra={"outcomes": len(finished)})


async def run() -> None:
    init_redis(settings.redis_url)
    ready = False
    while True:
        try:
            if not ready:
                await store.init()
                log.info("watchdog ready")
                ready = True
            await clock.follow_once(NAME, on_tick, block_ms=1000)
        except (RedisError, OSError, OperationalError, InterfaceError) as e:
            log.warning("dependency down, retrying: %r", e)
            await asyncio.sleep(1)
        except Exception:  # the cursor has not moved, so the same tick is tried again
            log.exception("tick failed, retrying")
            await asyncio.sleep(5)


def main() -> None:
    get_logger(NAME, settings.log_level)
    if port := int(os.getenv("METRICS_PORT", "0")):  # D61: the worker has no HTTP app; serve /metrics alone
        from prometheus_client import start_http_server
        start_http_server(port)
    asyncio.run(run())


if __name__ == "__main__":
    main()
