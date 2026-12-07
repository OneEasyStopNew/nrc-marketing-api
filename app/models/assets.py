# Stored image bytes (metadata only; the bytes live in object storage).

from datetime import datetime
from decimal import Decimal
from uuid import UUID, uuid4

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKeyConstraint,
    Index,
    Numeric,
    String,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base
from app.models.enums import ArchiveAction, enum_column

# asset_archive_events.reason column size; the request schema checks it after normalising.
ARCHIVE_REASON_MAX_CHARS = 500


class Asset(Base):
    """Immutable: the app role may insert and read but never update, so any change is a new row.

    The database stores the bucket, key and version id, never a URL. A generated asset belongs to
    exactly one generation job and its creative version. An uploaded asset is added only when its
    upload passed inspection (READY), with the upload's id as its own; it has a study and may
    have no creative. A converted asset (NRC-15) is an upload re-encoded for one Instagram
    creative version: a new object, a JPEG, with upload_id naming the upload it came from (whose
    usage authorization it carries) and its creative version set, so it is that version's image.
    The upload itself is never changed.
    """

    __tablename__ = "assets"
    __table_args__ = (
        UniqueConstraint("tenant_id", "id"),
        UniqueConstraint("job_id"),
        # One uploaded asset per upload; converted copies of it share its upload_id.
        Index(
            "uq_assets_upload_id",
            "upload_id",
            unique=True,
            postgresql_where=text("origin = 'uploaded'"),
        ),
        ForeignKeyConstraint(["tenant_id", "creative_id"], ["creatives.tenant_id", "creatives.id"]),
        ForeignKeyConstraint(["tenant_id", "job_id"], ["jobs.tenant_id", "jobs.id"]),
        ForeignKeyConstraint(
            ["job_id", "tenant_id", "creative_id", "creative_version"],
            ["jobs.id", "jobs.tenant_id", "jobs.creative_id", "jobs.creative_version"],
        ),
        ForeignKeyConstraint(["tenant_id", "study_id"], ["studies.tenant_id", "studies.id"]),
        ForeignKeyConstraint(
            ["tenant_id", "upload_id"], ["media_uploads.tenant_id", "media_uploads.id"]
        ),
        CheckConstraint(
            "(origin = 'generated' AND creative_id IS NOT NULL AND creative_version IS NOT NULL"
            " AND job_id IS NOT NULL AND upload_id IS NULL AND study_id IS NULL)"
            " OR (origin = 'uploaded' AND upload_id IS NOT NULL AND upload_id = id"
            " AND study_id IS NOT NULL"
            " AND job_id IS NULL)"
            " OR (origin = 'converted' AND upload_id IS NOT NULL AND upload_id <> id"
            " AND creative_id IS NOT NULL AND creative_version IS NOT NULL"
            " AND study_id IS NOT NULL AND job_id IS NULL AND mime_type = 'image/jpeg')",
            name="lineage_matches_origin",
        ),
        CheckConstraint(
            "(mime_type LIKE 'video/%' AND duration_ms IS NOT NULL AND frame_rate IS NOT NULL"
            " AND container IS NOT NULL AND video_codec IS NOT NULL AND has_audio IS NOT NULL"
            " AND inspector IS NOT NULL AND inspector_version IS NOT NULL)"
            " OR (mime_type NOT LIKE 'video/%' AND duration_ms IS NULL AND frame_rate IS NULL"
            " AND container IS NULL AND video_codec IS NULL AND audio_codec IS NULL"
            " AND has_audio IS NULL AND inspector IS NULL AND inspector_version IS NULL)",
            name="video_fields_match_type",
        ),
        # The newest image of a creative version: the creative detail, its version history, the
        # drafts list and the approval gate all look it up this way.
        Index(
            "ix_assets_tenant_id_creative_id_creative_version",
            "tenant_id",
            "creative_id",
            "creative_version",
            "created_at",
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    tenant_id: Mapped[UUID]
    # Required for generated assets (CHECK lineage_matches_origin); optional for uploads.
    creative_id: Mapped[UUID | None]
    creative_version: Mapped[int | None]
    job_id: Mapped[UUID | None]
    # Uploads only. Generated assets take their study from their creative (readers COALESCE the
    # two in app.services.assets); setting it would need the worker to read creatives.
    study_id: Mapped[UUID | None]
    upload_id: Mapped[UUID | None]
    # Display name (an upload's file name); never in object keys, tags or logs.
    name: Mapped[str | None] = mapped_column(String(255))
    # An AssetOrigin value (app.schemas.assets).
    origin: Mapped[str] = mapped_column(String(16))
    bucket: Mapped[str] = mapped_column(String(63))
    s3_key: Mapped[str] = mapped_column(String(1024))
    s3_version_id: Mapped[str | None] = mapped_column(String(1024))
    mime_type: Mapped[str] = mapped_column(String(64))
    width_px: Mapped[int]
    height_px: Mapped[int]
    # Video only, copied from the upload when it becomes READY; all NULL for images (CHECK
    # video_fields_match_type). No audio: has_audio false and audio_codec NULL.
    duration_ms: Mapped[int | None]
    frame_rate: Mapped[Decimal | None] = mapped_column(Numeric(8, 3))
    container: Mapped[str | None] = mapped_column(String(32))
    video_codec: Mapped[str | None] = mapped_column(String(32))
    audio_codec: Mapped[str | None] = mapped_column(String(32))
    has_audio: Mapped[bool | None]
    inspector: Mapped[str | None] = mapped_column(String(32))
    inspector_version: Mapped[str | None] = mapped_column(String(64))
    size_bytes: Mapped[int] = mapped_column(BigInteger)
    checksum_sha256: Mapped[str] = mapped_column(String(64))
    provider: Mapped[str | None] = mapped_column(String(32))
    model: Mapped[str | None] = mapped_column(String(100))
    provider_request_id: Mapped[str | None] = mapped_column(String(200))
    created_by: Mapped[str] = mapped_column(String(128))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class AssetArchiveEvent(Base):
    """History of removing a file from the media library and restoring it. Insert-only.

    Archiving is a soft delete: the asset row and its bytes stay, so records that point at the
    file (validations, finished jobs, published posts) keep working. The asset's current state is
    its latest event. Kept apart from assets, which never change.
    """

    __tablename__ = "asset_archive_events"
    __table_args__ = (
        ForeignKeyConstraint(["tenant_id", "asset_id"], ["assets.tenant_id", "assets.id"]),
        CheckConstraint("action IN ('archived', 'restored')", name="known_action"),
        # Latest event per asset, and the library's "not archived" filter.
        Index(
            "ix_asset_archive_events_tenant_id_asset_id_created_at",
            "tenant_id",
            "asset_id",
            text("created_at DESC"),
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    tenant_id: Mapped[UUID]
    asset_id: Mapped[UUID]
    action: Mapped[ArchiveAction] = mapped_column(enum_column(ArchiveAction))
    # The token subject of who archived or restored it.
    actor: Mapped[str] = mapped_column(String(128))
    # Optional, typed by the user: shown with the asset to anyone who can read it; never logged.
    reason: Mapped[str | None] = mapped_column(String(ARCHIVE_REASON_MAX_CHARS))
    # clock_timestamp(), not now(): a request that waited for the per-asset lock began its
    # transaction before the event it follows, and the latest event must sort last.
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.clock_timestamp()
    )
