# Validation-only creatives (NRC-40): client content checked without any generation.
#
# Kept apart from creatives/creative_versions: those need a generation prompt and an approved
# study snapshot, and validation-only content has neither requirement. origin and workflow_mode
# are stored on every row (CHECK-constrained), so the two kinds can never be mixed up.

from datetime import datetime
from enum import StrEnum
from uuid import UUID, uuid4

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKeyConstraint,
    Index,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base
from app.models.enums import Channel, ExecutionState, Language, Outcome, PostFormat, enum_column


class CreativeOrigin(StrEnum):
    # Content the client brought: pasted text and NRC-3 uploads, never a generated image.
    CLIENT_UPLOAD = "CLIENT_UPLOAD"


class WorkflowMode(StrEnum):
    # Checked only: no prompt, no generation job, no social account, no publish permission.
    VALIDATION_ONLY = "VALIDATION_ONLY"


class VersionChange(StrEnum):
    """How a version came to be. Every change is a new immutable version; none is edited."""

    INITIAL = "INITIAL"
    CORRECTION_ACCEPTED = "CORRECTION_ACCEPTED"
    MANUAL_REPLACEMENT = "MANUAL_REPLACEMENT"


class MediaKind(StrEnum):
    IMAGE = "image"
    # NRC-3 accepts MP4 video (#54); its component answers NOT_AVAILABLE until NRC-9 is wired.
    VIDEO = "video"


class ComponentKind(StrEnum):
    """One part of the combined report. Each is filled by its own validator port."""

    CAPTION = "caption"
    IMAGE = "image"
    VIDEO = "video"
    DISCLOSURES = "disclosures"
    CROSS_MEDIA = "cross_media"


class ComponentStatus(StrEnum):
    """Whether a component produced a result. Only COMPLETED carries an outcome."""

    COMPLETED = "COMPLETED"
    # Still running elsewhere (e.g. an image validation job); the report waits for it.
    PENDING = "PENDING"
    # The media could not be read (OCR, transcript): never a pass.
    EXTRACTION_FAILED = "EXTRACTION_FAILED"
    # No active policy, or no rule covers this input: nothing to judge against.
    RULES_MISSING = "RULES_MISSING"
    # The validator for this component is not built or not wired yet.
    NOT_AVAILABLE = "NOT_AVAILABLE"
    # Nothing to check (e.g. no media): not mandatory for this content.
    NOT_APPLICABLE = "NOT_APPLICABLE"


class ProposalTarget(StrEnum):
    """What a correction proposal changes. Only text targets can be applied automatically."""

    CAPTION = "caption"
    IMAGE_OVERLAY = "image_overlay"
    VIDEO_SUBTITLE = "video_subtitle"
    # Repairs of the picture itself: never automated here (manual replacement or regeneration).
    IMAGE_REPAIR = "image_repair"
    VIDEO_REPAIR = "video_repair"


class ProposalStatus(StrEnum):
    PROPOSED = "PROPOSED"
    ACCEPTED = "ACCEPTED"
    REJECTED = "REJECTED"
    # A newer version was made another way, so the proposal no longer applies.
    SUPERSEDED = "SUPERSEDED"


class UsageCategory(StrEnum):
    VALIDATION = "validation"
    CORRECTION = "correction"
    # Only after an explicit, confirmed opt-in (never from the validation-only flow itself).
    GENERATION = "generation"


ORIGIN_CHECK = "origin = 'CLIENT_UPLOAD'"
MODE_CHECK = "workflow_mode = 'VALIDATION_ONLY'"
# validation_reports.invalidation_reason / correction_proposals.decision_note sizes.
NOTE_MAX_CHARS = 500
# Same size as assets.s3_version_id, which it is copied from.
STORAGE_VERSION_MAX_CHARS = 1024


class ClientCreative(Base):
    # The mutable header: which version is current. Content lives in ClientCreativeVersion.

    __tablename__ = "client_creatives"
    __table_args__ = (
        UniqueConstraint("tenant_id", "id"),
        ForeignKeyConstraint(["tenant_id", "study_id"], ["studies.tenant_id", "studies.id"]),
        CheckConstraint(ORIGIN_CHECK, name="origin_is_client_upload"),
        CheckConstraint(MODE_CHECK, name="mode_is_validation_only"),
        Index("ix_client_creatives_tenant_id_created_at", "tenant_id", "created_at"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    tenant_id: Mapped[UUID]
    study_id: Mapped[UUID]
    origin: Mapped[CreativeOrigin] = mapped_column(enum_column(CreativeOrigin))
    workflow_mode: Mapped[WorkflowMode] = mapped_column(enum_column(WorkflowMode))
    current_version: Mapped[int]
    created_by: Mapped[str] = mapped_column(String(128))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class ClientCreativeVersion(Base):
    """Immutable content of one version. The app role may insert but never update it.

    content_sha256 covers the caption, each media item's pin (asset id, storage version id and
    checksum, in order) and the target context, so a report bound to it proves exactly which
    stored objects and text were checked. Identical bytes in another upload or another object
    version hash differently.
    """

    __tablename__ = "client_creative_versions"
    __table_args__ = (
        UniqueConstraint("tenant_id", "id"),
        UniqueConstraint("creative_id", "version"),
        ForeignKeyConstraint(
            ["tenant_id", "creative_id"], ["client_creatives.tenant_id", "client_creatives.id"]
        ),
        # NULL when the study has no approved snapshot: study-fact checks then need review.
        ForeignKeyConstraint(
            ["tenant_id", "study_snapshot_id"],
            ["study_snapshots.tenant_id", "study_snapshots.id"],
        ),
        CheckConstraint(ORIGIN_CHECK, name="origin_is_client_upload"),
        CheckConstraint(MODE_CHECK, name="mode_is_validation_only"),
        CheckConstraint(
            "(change = 'INITIAL' AND parent_version IS NULL AND version = 1)"
            " OR (change <> 'INITIAL' AND parent_version IS NOT NULL"
            " AND parent_version < version)",
            name="lineage_matches_change",
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    tenant_id: Mapped[UUID]
    creative_id: Mapped[UUID]
    version: Mapped[int]
    origin: Mapped[CreativeOrigin] = mapped_column(enum_column(CreativeOrigin))
    workflow_mode: Mapped[WorkflowMode] = mapped_column(enum_column(WorkflowMode))
    change: Mapped[VersionChange] = mapped_column(enum_column(VersionChange))
    parent_version: Mapped[int | None]
    # The accepted proposal that produced this version (CORRECTION_ACCEPTED only).
    correction_proposal_id: Mapped[UUID | None]
    caption: Mapped[str | None] = mapped_column(Text)
    language: Mapped[Language] = mapped_column(enum_column(Language))
    channel: Mapped[Channel] = mapped_column(enum_column(Channel))
    post_format: Mapped[PostFormat] = mapped_column(enum_column(PostFormat))
    study_snapshot_id: Mapped[UUID | None]
    content_sha256: Mapped[str] = mapped_column(String(64))
    created_by: Mapped[str] = mapped_column(String(128))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class ClientCreativeMedia(Base):
    # One uploaded asset of a version, in carousel order. Insert-only, like the version.

    __tablename__ = "client_creative_media"
    __table_args__ = (
        UniqueConstraint("version_id", "position"),
        ForeignKeyConstraint(
            ["tenant_id", "version_id"],
            ["client_creative_versions.tenant_id", "client_creative_versions.id"],
        ),
        ForeignKeyConstraint(["tenant_id", "asset_id"], ["assets.tenant_id", "assets.id"]),
        CheckConstraint("position >= 0", name="position_not_negative"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    tenant_id: Mapped[UUID]
    version_id: Mapped[UUID]
    position: Mapped[int]
    asset_id: Mapped[UUID]
    kind: Mapped[MediaKind] = mapped_column(enum_column(MediaKind))
    # The pin, copied from the immutable asset: which upload, which stored object version and
    # which bytes. NULL version: the bucket kept none, so the report can't be ready (see
    # ReportBlockerCode.STORAGE_VERSION_MISSING); NULL never equals a present version.
    s3_version_id: Mapped[str | None] = mapped_column(String(STORAGE_VERSION_MAX_CHARS))
    checksum_sha256: Mapped[str] = mapped_column(String(64))


class ValidationReport(Base):
    """One combined check of one version. Pinned to the version's content hash.

    state is execution (is the check still running); outcome is the content result. Neither is
    an approval. A newer version invalidates it (invalidated_at), it is never rewritten.
    """

    __tablename__ = "validation_reports"
    __table_args__ = (
        UniqueConstraint("tenant_id", "id"),
        ForeignKeyConstraint(
            ["tenant_id", "creative_id"], ["client_creatives.tenant_id", "client_creatives.id"]
        ),
        ForeignKeyConstraint(
            ["creative_id", "creative_version"],
            ["client_creative_versions.creative_id", "client_creative_versions.version"],
        ),
        Index(
            "ix_validation_reports_latest",
            "tenant_id",
            "creative_id",
            "creative_version",
            "created_at",
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    tenant_id: Mapped[UUID]
    creative_id: Mapped[UUID]
    creative_version: Mapped[int]
    content_sha256: Mapped[str] = mapped_column(String(64))
    state: Mapped[ExecutionState] = mapped_column(enum_column(ExecutionState))
    outcome: Mapped[Outcome | None] = mapped_column(enum_column(Outcome))
    ready_for_approval: Mapped[bool] = mapped_column(Boolean)
    policy_bundle_id: Mapped[UUID | None]
    policy_bundle_version: Mapped[int | None]
    study_snapshot_version: Mapped[int | None]
    # The media pins this report checked ({position, asset_id, kind, storage_version_id,
    # checksum_sha256}), fixed at creation. A refresh runs only while the version still holds
    # exactly these.
    media: Mapped[list[dict[str, object]]] = mapped_column(JSONB)
    # Component results and blockers; validated by the API schemas on the way in and out.
    components: Mapped[list[dict[str, object]]] = mapped_column(JSONB)
    blockers: Mapped[list[dict[str, object]]] = mapped_column(JSONB)
    created_by: Mapped[str] = mapped_column(String(128))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    invalidated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    invalidation_reason: Mapped[str | None] = mapped_column(String(NOTE_MAX_CHARS))


class CorrectionProposal(Base):
    """A constrained correction offered by NRC-11, decided once by a person.

    original_text/proposed_text are the whole text before and after, so the diff shown is exact
    and an accepted caption correction can only apply to the version it was made for.
    """

    __tablename__ = "correction_proposals"
    __table_args__ = (
        UniqueConstraint("tenant_id", "id"),
        ForeignKeyConstraint(
            ["tenant_id", "creative_id"], ["client_creatives.tenant_id", "client_creatives.id"]
        ),
        ForeignKeyConstraint(
            ["creative_id", "base_version"],
            ["client_creative_versions.creative_id", "client_creative_versions.version"],
        ),
        ForeignKeyConstraint(
            ["tenant_id", "report_id"], ["validation_reports.tenant_id", "validation_reports.id"]
        ),
        Index("ix_correction_proposals_creative", "tenant_id", "creative_id", "base_version"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    tenant_id: Mapped[UUID]
    creative_id: Mapped[UUID]
    base_version: Mapped[int]
    report_id: Mapped[UUID]
    target: Mapped[ProposalTarget] = mapped_column(enum_column(ProposalTarget))
    # Carousel position of the media item a media target changes; NULL for the caption.
    media_position: Mapped[int | None]
    # The pin of that media item when the proposal was made. Accepting checks the base version
    # still holds exactly this upload, object version and checksum at that position.
    media_asset_id: Mapped[UUID | None]
    media_s3_version_id: Mapped[str | None] = mapped_column(String(STORAGE_VERSION_MAX_CHARS))
    media_checksum_sha256: Mapped[str | None] = mapped_column(String(64))
    rule_id: Mapped[str | None] = mapped_column(String(64))
    reason: Mapped[str] = mapped_column(Text)
    original_text: Mapped[str | None] = mapped_column(Text)
    proposed_text: Mapped[str | None] = mapped_column(Text)
    automated_edit_supported: Mapped[bool] = mapped_column(Boolean)
    # Which engine proposed it (e.g. "nrc-11"); a simulator says so in its name.
    source: Mapped[str] = mapped_column(String(64))
    status: Mapped[ProposalStatus] = mapped_column(enum_column(ProposalStatus))
    decided_by: Mapped[str | None] = mapped_column(String(128))
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    decision_note: Mapped[str | None] = mapped_column(String(NOTE_MAX_CHARS))
    result_version: Mapped[int | None]
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class ClientCreativeReplay(Base):
    """The response a validation-only command committed, for retries with the same key.

    Written in the command's own transaction and insert-only, so a retry answers exactly what
    the first request answered, never the creative's later state.
    """

    __tablename__ = "client_creative_replays"
    __table_args__ = (
        ForeignKeyConstraint(
            ["tenant_id", "route", "key"],
            [
                "idempotency_records.tenant_id",
                "idempotency_records.route",
                "idempotency_records.key",
            ],
        ),
    )

    tenant_id: Mapped[UUID] = mapped_column(primary_key=True)
    route: Mapped[str] = mapped_column(String(100), primary_key=True)
    key: Mapped[str] = mapped_column(String(128), primary_key=True)
    # The response body as sent (JSON mode); the route's schema validates it on replay.
    response: Mapped[dict[str, object]] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class UsageEvent(Base):
    # Insert-only usage log per category; Higgsfield appears only under GENERATION after opt-in.

    __tablename__ = "usage_events"
    __table_args__ = (
        ForeignKeyConstraint(
            ["tenant_id", "creative_id"], ["client_creatives.tenant_id", "client_creatives.id"]
        ),
        Index("ix_usage_events_tenant_id_category", "tenant_id", "category", "created_at"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    tenant_id: Mapped[UUID]
    category: Mapped[UsageCategory] = mapped_column(enum_column(UsageCategory))
    # What did the work: "nrc7-rules", "nrc5-context", "nrc-11", "higgsfield", ...
    provider: Mapped[str] = mapped_column(String(64))
    operation: Mapped[str] = mapped_column(String(64))
    units: Mapped[int]
    cost_usd_micros: Mapped[int] = mapped_column(BigInteger)
    creative_id: Mapped[UUID | None]
    reference_id: Mapped[UUID | None]
    created_by: Mapped[str] = mapped_column(String(128))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
