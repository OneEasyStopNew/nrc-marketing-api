# Analytics exports (NRC-45): one requested file of a tenant's aggregate analytics, built by the
# connector worker from an outbox event and kept in private storage until it expires.

from datetime import date, datetime
from enum import StrEnum
from typing import Final
from uuid import UUID, uuid4

from sqlalchemy import (
    ARRAY,
    BigInteger,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Index,
    String,
    UniqueConstraint,
    Uuid,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base
from app.models.enums import enum_column

EXPORT_FAILURE_CODE_MAX_CHARS: Final = 64
# Filled in when the file is stored; a READY export always has them (CHECK ready_has_object).
READY_HAS_OBJECT: Final = (
    "state <> 'ready' OR (s3_key IS NOT NULL AND size_bytes IS NOT NULL AND expires_at IS NOT NULL)"
)


class ExportState(StrEnum):
    # Shown to the UI as is, so the values are part of the API.
    QUEUED = "queued"
    RUNNING = "running"
    READY = "ready"
    FAILED = "failed"
    EXPIRED = "expired"


class ExportFormat(StrEnum):
    CSV = "csv"
    JSON = "json"


class AnalyticsExport(Base):
    # A requested analytics file: aggregates and filters only, never personal data. The scope
    # (studies, spend or not) is the requester's access when asked; reads check it again.

    __tablename__ = "analytics_exports"
    __table_args__ = (
        UniqueConstraint("tenant_id", "id"),
        CheckConstraint("to_date >= from_date", name="dates_in_order"),
        CheckConstraint(READY_HAS_OBJECT, name="ready_has_object"),
        Index("ix_analytics_exports_tenant_id_created_at", "tenant_id", "created_at"),
        # Admission counts a tenant's unfinished exports under its lock: never a scan.
        Index(
            "ix_analytics_exports_tenant_id_active",
            "tenant_id",
            postgresql_where=text("state IN ('queued', 'running')"),
        ),
        # The expiry sweep: stored files whose bytes are still there.
        Index(
            "ix_analytics_exports_expiry",
            "expires_at",
            postgresql_where=text("s3_key IS NOT NULL AND bytes_deleted_at IS NULL"),
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    tenant_id: Mapped[UUID] = mapped_column(ForeignKey("tenants.id"))
    state: Mapped[ExportState] = mapped_column(enum_column(ExportState))
    format: Mapped[ExportFormat] = mapped_column(enum_column(ExportFormat))
    from_date: Mapped[date] = mapped_column(Date)
    to_date: Mapped[date] = mapped_column(Date)
    time_zone: Mapped[str] = mapped_column(String(64))
    # The study filter as requested; NULL is every study in study_ids.
    study_id: Mapped[UUID | None]
    study_ids: Mapped[list[UUID]] = mapped_column(ARRAY(Uuid()))
    include_spend: Mapped[bool]
    created_by: Mapped[str] = mapped_column(String(128))
    # Worker runs so far; storage failures are retried up to WORKER_EVENT_MAX_ATTEMPTS.
    attempts: Mapped[int] = mapped_column(server_default=text("0"))
    failure_code: Mapped[str | None] = mapped_column(String(EXPORT_FAILURE_CODE_MAX_CHARS))
    bucket: Mapped[str | None] = mapped_column(String(63))
    s3_key: Mapped[str | None] = mapped_column(String(1024))
    s3_version_id: Mapped[str | None] = mapped_column(String(1024))
    size_bytes: Mapped[int | None] = mapped_column(BigInteger)
    checksum_sha256: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Set with READY: ANALYTICS_EXPORT_RETENTION_SECONDS after completion.
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # When the sweep confirmed every stored version of the file is gone.
    bytes_deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
