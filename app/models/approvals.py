# Human approval decisions bound to one creative version's manifest, and why they went stale.

from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import (
    ARRAY,
    CheckConstraint,
    DateTime,
    ForeignKeyConstraint,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base
from app.models.enums import ApprovalDecision, InvalidationSource, StaleReason, enum_column
from app.models.jobs import one_creative_check


class Approval(Base):
    """One reviewer decision. Insert-only: the app role may insert and read, never update.

    It belongs to a generated creative version or to a validation-only one (NRC-40), never both.
    sequence numbers the decisions on one creative (1, 2, ...); the unique key makes two
    concurrent decisions on the same view of the history fail instead of both landing. The
    manifest is what the reviewer saw, and manifest_sha256 its canonical hash.
    """

    __tablename__ = "approvals"
    __table_args__ = (
        UniqueConstraint("tenant_id", "id"),
        UniqueConstraint("tenant_id", "creative_id", "sequence"),
        UniqueConstraint("tenant_id", "client_creative_id", "sequence"),
        ForeignKeyConstraint(["tenant_id", "creative_id"], ["creatives.tenant_id", "creatives.id"]),
        ForeignKeyConstraint(
            ["creative_id", "creative_version"],
            ["creative_versions.creative_id", "creative_versions.version"],
        ),
        # A validation-only creative version (NRC-40) instead of a generated one: one of the two.
        ForeignKeyConstraint(
            ["tenant_id", "client_creative_id"],
            ["client_creatives.tenant_id", "client_creatives.id"],
        ),
        ForeignKeyConstraint(
            ["client_creative_id", "client_creative_version"],
            ["client_creative_versions.creative_id", "client_creative_versions.version"],
        ),
        CheckConstraint(one_creative_check(), name="one_creative"),
        CheckConstraint("sequence >= 1", name="sequence_positive"),
        # Only an approval expires or carries adjudications.
        CheckConstraint(
            "(decision = 'APPROVE') = (expires_at IS NOT NULL)"
            " AND (decision = 'APPROVE' OR adjudications = '[]'::jsonb)",
            name="approval_fields_match_decision",
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    tenant_id: Mapped[UUID]
    creative_id: Mapped[UUID | None]
    creative_version: Mapped[int | None]
    client_creative_id: Mapped[UUID | None]
    client_creative_version: Mapped[int | None]
    sequence: Mapped[int]
    decision: Mapped[ApprovalDecision] = mapped_column(enum_column(ApprovalDecision))
    # app.schemas.approvals.ApprovalManifest, validated on write and read.
    manifest: Mapped[dict[str, object]] = mapped_column(JSONB)
    manifest_schema: Mapped[str] = mapped_column(String(32))
    manifest_sha256: Mapped[str] = mapped_column(String(64))
    approver_sub: Mapped[str] = mapped_column(String(128))
    approver_roles: Mapped[list[str]] = mapped_column(ARRAY(String(32)))
    reason: Mapped[str | None] = mapped_column(Text)
    # Reviewer decisions on NEEDS_REVIEW items (app.schemas.approvals.Adjudication).
    adjudications: Mapped[list[dict[str, object]]] = mapped_column(JSONB)
    # The permission rules applied (capability, roles, separation, validity period).
    permission_policy: Mapped[dict[str, object]] = mapped_column(JSONB)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class ApprovalInvalidation(Base):
    """Evidence that an approval went stale. Insert-only, at most one row per reason, so the
    edit, the reconcile and the dispatch guard can all record the same finding safely."""

    __tablename__ = "approval_invalidations"
    __table_args__ = (
        UniqueConstraint("tenant_id", "approval_id", "reason"),
        ForeignKeyConstraint(["tenant_id", "approval_id"], ["approvals.tenant_id", "approvals.id"]),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    tenant_id: Mapped[UUID]
    approval_id: Mapped[UUID]
    reason: Mapped[StaleReason] = mapped_column(enum_column(StaleReason))
    # What differed, e.g. the approved and the current version numbers.
    details: Mapped[dict[str, object]] = mapped_column(JSONB)
    source: Mapped[InvalidationSource] = mapped_column(enum_column(InvalidationSource))
    detected_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
