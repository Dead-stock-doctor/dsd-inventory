"""Tables of the `inventory` schema. Simulated times are whole hours since the sim epoch (`*_hour`)."""
from sqlalchemy import JSON, ForeignKey, Index, Text
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


class Base(DeclarativeBase):
    pass


class Sku(Base):
    __tablename__ = "sku"
    sku: Mapped[str] = mapped_column(primary_key=True)
    name: Mapped[str]
    category: Mapped[str]
    unit_cost: Mapped[float]
    list_price: Mapped[float]


class Batch(Base):
    __tablename__ = "batch"
    batch_id: Mapped[str] = mapped_column(primary_key=True)
    sku: Mapped[str] = mapped_column(ForeignKey("sku.sku"))
    units_received: Mapped[int]
    units: Mapped[int]
    unit_cost: Mapped[float]
    list_price: Mapped[float]
    price: Mapped[float]
    floor_price: Mapped[float]
    arrives_at_hour: Mapped[int]
    expires_at_hour: Mapped[int]
    item: Mapped[Sku] = relationship(lazy="joined", innerjoin=True)


class Sale(Base):
    __tablename__ = "sale"
    id: Mapped[int] = mapped_column(primary_key=True)
    batch_id: Mapped[str] = mapped_column(ForeignKey("batch.batch_id"))
    units: Mapped[int]
    price: Mapped[float]
    channel: Mapped[str]
    sim_day: Mapped[int] = mapped_column(index=True)
    at_hour: Mapped[int]
    key: Mapped[str | None] = mapped_column(unique=True)
    __table_args__ = (Index("ix_sale_batch_hour", "batch_id", "at_hour"),)


class Proposal(Base):
    __tablename__ = "proposal"
    proposal_id: Mapped[str] = mapped_column(primary_key=True)
    run_id: Mapped[str]
    batch_id: Mapped[str] = mapped_column(ForeignKey("batch.batch_id"), index=True)
    agent: Mapped[str]
    action: Mapped[str]
    price: Mapped[float | None]  # the final price once approved
    proposed_price: Mapped[float | None] = mapped_column(default=None)  # what the agent proposed; kept on override
    discount: Mapped[float | None]
    bundle_price: Mapped[float | None]
    items: Mapped[list] = mapped_column(JSON)
    expected_recovery: Mapped[float]
    confidence: Mapped[float]
    rationale: Mapped[str] = mapped_column(Text)
    lesson_ids: Mapped[list] = mapped_column(JSON)
    tier: Mapped[str]
    status: Mapped[str] = mapped_column(index=True)  # the contract's four, or proposals.WITHDRAWN
    idempotency_key: Mapped[str]
    sim_day: Mapped[int]
    sim_hour: Mapped[int]
    previous_price: Mapped[float]  # batch price when it was decided
    approved_by: Mapped[str | None]
    batch: Mapped[Batch] = relationship(lazy="joined", innerjoin=True)


class SimHour(Base):
    """Opening hours the Watchdog has seen finish; the velocity window is the last three."""
    __tablename__ = "sim_hour"
    at_hour: Mapped[int] = mapped_column(primary_key=True, autoincrement=False)


class Checkpoint(Base):
    __tablename__ = "checkpoint"
    batch_id: Mapped[str] = mapped_column(ForeignKey("batch.batch_id"), primary_key=True)
    at_hour: Mapped[int] = mapped_column(primary_key=True, autoincrement=False)
    at_risk_units: Mapped[float]


class Outcome(Base):
    """One per batch, on the day it sold out or expired."""
    __tablename__ = "outcome"
    batch_id: Mapped[str] = mapped_column(ForeignKey("batch.batch_id"), primary_key=True)
    sim_day: Mapped[int] = mapped_column(index=True)
    revenue: Mapped[float]
    units_sold: Mapped[int]
    units_wasted: Mapped[int]
    actions: Mapped[list] = mapped_column(JSON)
    total_revenue: Mapped[float | None] = mapped_column(default=None)  # every day's sales (D68)
    total_units_sold: Mapped[int | None] = mapped_column(default=None)


class DayClose(Base):
    __tablename__ = "day_close"
    sim_day: Mapped[int] = mapped_column(primary_key=True, autoincrement=False)


class Outbox(Base):
    """Events written in the same transaction as the change they announce."""
    __tablename__ = "outbox"
    id: Mapped[int] = mapped_column(primary_key=True)
    event: Mapped[str] = mapped_column(Text)
    published: Mapped[bool] = mapped_column(default=False, index=True)
