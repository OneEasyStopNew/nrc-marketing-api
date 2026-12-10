# Image provider balance as an administrator records it (NRC-62): the generation balance source.

from datetime import datetime
from enum import StrEnum
from uuid import UUID, uuid4

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base
from app.models.enums import (
    AllocationPeriod,
    BalanceRecordBasis,
    BillingAlertKind,
    ReconciliationStatus,
    enum_column,
)

NOTE_MAX_CHARS = 500
# A short fingerprint of the provider API key id (never the id itself): first 16 hex characters
# of its SHA-256 (app.services.providers.higgsfield.key_ref).
KEY_REF_CHARS = 16
ERROR_CODE_MAX_CHARS = 64


class BalanceEntryKind(StrEnum):
    # The balance the provider's console showed at as_of (replaces every earlier figure).
    SNAPSHOT = "SNAPSHOT"
    # Funds added at as_of, after the latest snapshot (adds to it).
    TOP_UP = "TOP_UP"


class ProviderBalanceEntry(Base):
    """One recorded balance figure or top-up for the tenant's image provider account.

    The provider's API has no balance endpoint and no top-up endpoint (Higgsfield documents
    neither), and funds are only added in the provider's console. So the module keeps a balance
    from the figures an administrator copies from that console plus the generations it recorded
    since. Insert-only: a correction is a new SNAPSHOT, never an edit, so every figure shown can
    be traced to who recorded it and when.
    """

    __tablename__ = "provider_balance_entries"
    __table_args__ = (
        CheckConstraint("amount_usd_micros >= 0", name="amount_not_negative"),
        Index("ix_provider_balance_entries_latest", "tenant_id", "provider", "as_of"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    tenant_id: Mapped[UUID] = mapped_column(ForeignKey("tenants.id"))
    provider: Mapped[str] = mapped_column(String(32))
    kind: Mapped[BalanceEntryKind] = mapped_column(enum_column(BalanceEntryKind))
    amount_usd_micros: Mapped[int] = mapped_column(BigInteger)
    # When the console showed the figure or the funds were added (not when it was typed in).
    as_of: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    note: Mapped[str | None] = mapped_column(String(NOTE_MAX_CHARS))
    recorded_by: Mapped[str] = mapped_column(String(128))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class UsageReconciliationRun(Base):
    """One hourly reconciliation of the provider's usage report against billed jobs (NRC-42).

    Global (no tenant): it covers every tenant billed to the environment's provider key, like
    provider_spend (the same approved exception). Counts only, never tenant ids. Written by the
    worker alone; the API has no grant.
    """

    __tablename__ = "usage_reconciliation_runs"
    __table_args__ = (
        CheckConstraint("window_end > window_start", name="window_ordered"),
        Index("ix_usage_reconciliation_runs_latest", "provider", "started_at"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    provider: Mapped[str] = mapped_column(String(32))
    key_ref: Mapped[str] = mapped_column(String(KEY_REF_CHARS))
    status: Mapped[ReconciliationStatus] = mapped_column(enum_column(ReconciliationStatus))
    # Hours read from the report: [window_start, window_end), whole UTC hours.
    window_start: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    window_end: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # A FAILED run's code (a ProviderError code or INTERNAL_ERROR); nothing was confirmed.
    error_code: Mapped[str | None] = mapped_column(String(ERROR_CODE_MAX_CHARS))
    buckets_read: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    # Report rows that couldn't be used (not USD, not a whole count, more than six decimals).
    rows_skipped: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    hours_matched: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    hours_mismatched: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    jobs_confirmed: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    confirmed_usd_micros: Mapped[int] = mapped_column(BigInteger, server_default=text("0"))


class ProviderUsageBucket(Base):
    """One hour of one model's usage on our provider key, as the usage report gave it (NRC-42).

    Global, like usage_reconciliation_runs. The figures are never rewritten: a later read of the
    same hour with the same figures only moves last_seen_at; changed figures add a new row, so
    every figure a confirmation used stays on record. The row seen last per hour is current
    (figures that change and change back are current again).
    """

    __tablename__ = "provider_usage_buckets"
    __table_args__ = (
        CheckConstraint("quantity > 0", name="quantity_positive"),
        CheckConstraint("unit_price_usd_micros >= 0", name="unit_price_not_negative"),
        CheckConstraint("cost_usd_micros >= 0", name="cost_not_negative"),
        UniqueConstraint(
            "provider",
            "key_ref",
            "model",
            "hour",
            "quantity",
            "unit_price_usd_micros",
            "cost_usd_micros",
            name="uq_provider_usage_buckets_figures",
        ),
        Index("ix_provider_usage_buckets_hour", "provider", "key_ref", "hour"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    run_id: Mapped[UUID] = mapped_column(ForeignKey("usage_reconciliation_runs.id"))
    provider: Mapped[str] = mapped_column(String(32))
    key_ref: Mapped[str] = mapped_column(String(KEY_REF_CHARS))
    model: Mapped[str] = mapped_column(String(100))
    # Start of the UTC hour the report counts the generations in.
    hour: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    quantity: Mapped[int] = mapped_column(BigInteger)
    unit_price_usd_micros: Mapped[int] = mapped_column(BigInteger)
    cost_usd_micros: Mapped[int] = mapped_column(BigInteger)
    first_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class UsageBalanceRecord(Base):
    """The balance a reconciliation run computed for a tenant (NRC-42, NRC-43): basis COMPUTED.

    The same figures GET /usage/balance returns at that moment, kept so the balance can be
    followed over time and alerts have a record. Never a provider_balance_entries SNAPSHOT: that
    stays the figure an administrator copied from the console, so its age still shows.
    """

    __tablename__ = "usage_balance_records"
    __table_args__ = (
        Index("ix_usage_balance_records_latest", "tenant_id", "provider", "computed_at"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    tenant_id: Mapped[UUID] = mapped_column(ForeignKey("tenants.id"))
    run_id: Mapped[UUID] = mapped_column(ForeignKey("usage_reconciliation_runs.id"))
    provider: Mapped[str] = mapped_column(String(32))
    basis: Mapped[BalanceRecordBasis] = mapped_column(enum_column(BalanceRecordBasis))
    computed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    # Signed: the computed amount is floored at zero in the API, kept as is here.
    amount_usd_micros: Mapped[int] = mapped_column(BigInteger)
    billed_confirmed_usd_micros: Mapped[int] = mapped_column(BigInteger)
    billed_estimated_usd_micros: Mapped[int] = mapped_column(BigInteger)
    billed_at_reserve_usd_micros: Mapped[int] = mapped_column(BigInteger)
    reserved_usd_micros: Mapped[int] = mapped_column(BigInteger)
    snapshot_as_of: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    stale: Mapped[bool] = mapped_column(Boolean)


class BillingAlert(Base):
    """An in-app billing alert for a tenant (NRC-43). At most one open alert per kind.

    Opened and cleared by the reconciliation run; the API only reads them.
    """

    __tablename__ = "billing_alerts"
    __table_args__ = (
        Index(
            "uq_billing_alerts_open",
            "tenant_id",
            "provider",
            "kind",
            unique=True,
            postgresql_where=text("cleared_at IS NULL"),
        ),
        Index("ix_billing_alerts_recent", "tenant_id", "opened_at"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    tenant_id: Mapped[UUID] = mapped_column(ForeignKey("tenants.id"))
    provider: Mapped[str] = mapped_column(String(32))
    kind: Mapped[BillingAlertKind] = mapped_column(enum_column(BillingAlertKind))
    opened_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    cleared_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # The figure that opened it, when it has one (balance for LOW_BALANCE, jobs for UNCONFIRMED).
    amount_usd_micros: Mapped[int | None] = mapped_column(BigInteger)
    count: Mapped[int | None] = mapped_column(Integer)


class TenantAllocation(Base):
    """A tenant's monthly cap on provider spend (NRC-43), set by its administrator.

    Insert-only like the balance entries: the latest row is in force, and amount NULL removes
    the cap. Checked at admission and again when the worker reserves (app.services.allocations).
    """

    __tablename__ = "tenant_allocations"
    __table_args__ = (
        CheckConstraint(
            "amount_usd_micros IS NULL OR amount_usd_micros >= 0", name="amount_not_negative"
        ),
        Index("ix_tenant_allocations_latest", "tenant_id", "provider", "created_at"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    tenant_id: Mapped[UUID] = mapped_column(ForeignKey("tenants.id"))
    provider: Mapped[str] = mapped_column(String(32))
    period: Mapped[AllocationPeriod] = mapped_column(enum_column(AllocationPeriod))
    amount_usd_micros: Mapped[int | None] = mapped_column(BigInteger)
    set_by: Mapped[str] = mapped_column(String(128))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
