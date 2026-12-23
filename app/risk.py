"""At-risk units: units - velocity_per_hour x hours_to_expiry (docs/spec/04-algorithms.md).

Velocity is the mean over the last three simulated opening hours, so a batch is judged once it has been on the
shelf for three. Only batches within RISK_HORIZON_HOURS of expiry count: three quiet hours for a slow seller such as
cocoa, with four weeks left, are noise and not surplus.
"""
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from .models import Batch, Sale, SimHour

VELOCITY_HOURS = 3
RISK_HORIZON_HOURS = 48


async def at_risk(s: AsyncSession) -> dict[str, float]:
    """Surplus units per at-risk batch, as of the last hour the Watchdog saw finish.

    The Watchdog and `GET /batches?at_risk=true` both use this, so a batch named in a checkpoint is in the list.
    """
    hours = list(await s.scalars(select(SimHour.at_hour).order_by(SimHour.at_hour.desc()).limit(VELOCITY_HOURS)))
    if len(hours) < VELOCITY_HOURS:
        return {}
    now = hours[0] + 1
    batches = (await s.scalars(select(Batch).where(
        Batch.units > 0, Batch.arrives_at_hour <= hours[-1],
        Batch.expires_at_hour > now, Batch.expires_at_hour <= now + RISK_HORIZON_HOURS))).all()
    sold = {batch_id: units for batch_id, units in await s.execute(
        select(Sale.batch_id, func.sum(Sale.units)).where(Sale.at_hour.in_(hours)).group_by(Sale.batch_id))}
    risk = {b.batch_id: b.units - sold.get(b.batch_id, 0) / VELOCITY_HOURS * (b.expires_at_hour - now)
            for b in batches}
    return {k: v for k, v in sorted(risk.items()) if v > 0}
