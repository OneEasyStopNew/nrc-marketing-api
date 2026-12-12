# Data deletion requests from Meta and Threads (NRC-13). Global: one request can cover accounts
# in several tenants, so there is no tenant_id and no RLS. The API never reads or writes the
# table directly, only through the SECURITY DEFINER functions of migration 11a8e974180e.

from datetime import datetime
from enum import StrEnum
from uuid import UUID, uuid4

from sqlalchemy import CheckConstraint, DateTime, Index, Integer, String, func, text
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class DeletionProvider(StrEnum):
    META = "meta"
    THREADS = "threads"


class DeletionStatus(StrEnum):
    RECEIVED = "received"
    COMPLETED = "completed"


class DataDeletionRequest(Base):
    """One data deletion callback and the confirmation code Meta shows the person.

    user_ref is an HMAC-SHA256 of the provider user id keyed with that provider's app secret,
    so the row ties repeated callbacks together without storing the id itself.
    """

    __tablename__ = "data_deletion_requests"
    __table_args__ = (
        CheckConstraint("provider IN ('meta', 'threads')", name="provider"),
        CheckConstraint("status IN ('received', 'completed')", name="status"),
        Index(
            "ux_data_deletion_requests_open",
            "provider",
            "user_ref",
            unique=True,
            postgresql_where=text("status = 'received'"),
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    provider: Mapped[str] = mapped_column(String(16))
    user_ref: Mapped[str] = mapped_column(String(64))
    confirmation_code: Mapped[str] = mapped_column(String(64), unique=True)
    status: Mapped[str] = mapped_column(String(16), server_default=DeletionStatus.RECEIVED.value)
    accounts_affected: Mapped[int | None] = mapped_column(Integer)
    received_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
