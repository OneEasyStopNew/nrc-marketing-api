# Image provider balance as an administrator records it (NRC-62): the generation balance source.

from datetime import datetime
from enum import StrEnum
from uuid import UUID, uuid4

from sqlalchemy import BigInteger, CheckConstraint, DateTime, ForeignKey, Index, String, func
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base
from app.models.enums import enum_column

NOTE_MAX_CHARS = 500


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
