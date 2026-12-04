# Client uploads while they are checked. A READY upload is copied into an immutable assets row.

from datetime import datetime
from decimal import Decimal
from uuid import UUID, uuid4

from sqlalchemy import (
    ARRAY,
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
from app.models.enums import (
    CleanupOutcome,
    CleanupReason,
    IdentifiablePerson,
    ScanResultStatus,
    UploadPurpose,
    UploadState,
    enum_column,
)

# media_uploads.reason_message column size; writers truncate to it.
UPLOAD_REASON_MAX_CHARS = 500


class MediaUpload(Base):
    """One client upload, from the issued URL to READY or REJECTED.

    Mutable on purpose (state, lease, reasons), unlike assets. The media worker leases rows due
    for inspection only through the lease_media_uploads() database function, which returns ids;
    everything else it reads runs under the upload's tenant (RLS). The bytes never change after
    completion: the S3 version id is pinned when the upload completes.
    """

    __tablename__ = "media_uploads"
    __table_args__ = (
        UniqueConstraint("tenant_id", "id"),
        UniqueConstraint("s3_key"),
        ForeignKeyConstraint(["tenant_id", "study_id"], ["studies.tenant_id", "studies.id"]),
        ForeignKeyConstraint(["tenant_id", "creative_id"], ["creatives.tenant_id", "creatives.id"]),
        # The lease scans only uploads waiting for inspection.
        Index(
            "ix_media_uploads_due",
            "available_at",
            postgresql_where=text("state IN ('QUARANTINED', 'SCANNING')"),
        ),
        Index("ix_media_uploads_tenant_id_created_at", "tenant_id", "created_at"),
        # upload_cleanup_candidates() scans only uploads whose bytes may still need deleting.
        Index(
            "ix_media_uploads_cleanup",
            "upload_url_expires_at",
            postgresql_where=text(
                "state IN ('PENDING_UPLOAD', 'EXPIRED', 'REJECTED') AND bytes_deleted_at IS NULL"
            ),
        ),
        # Policy-source uploads (NRC-4) belong to a tenant, not a study.
        CheckConstraint(
            "purpose <> 'creative_media' OR study_id IS NOT NULL", name="creative_media_has_study"
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    tenant_id: Mapped[UUID]
    # The study scopes who may see the upload; the creative is optional (library uploads). Only
    # policy-source uploads have no study (CHECK creative_media_has_study).
    study_id: Mapped[UUID | None]
    creative_id: Mapped[UUID | None]
    purpose: Mapped[UploadPurpose] = mapped_column(enum_column(UploadPurpose))
    state: Mapped[UploadState] = mapped_column(enum_column(UploadState))
    # The client's file name, for display only: never in object keys, tags or logs.
    name: Mapped[str] = mapped_column(String(255))
    # What the client declared when asking for the URL; the upload URL is signed to match.
    declared_mime_type: Mapped[str] = mapped_column(String(64))
    declared_size_bytes: Mapped[int] = mapped_column(BigInteger)
    declared_checksum_sha256: Mapped[str] = mapped_column(String(64))
    bucket: Mapped[str] = mapped_column(String(63))
    s3_key: Mapped[str] = mapped_column(String(1024))
    # Set when the upload completes; inspection and the asset read exactly this version.
    s3_version_id: Mapped[str | None] = mapped_column(String(1024))
    upload_url_expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    # Found by inspection (the decoded file, not the declaration).
    mime_type: Mapped[str | None] = mapped_column(String(64))
    width_px: Mapped[int | None]
    height_px: Mapped[int | None]
    # Video only (NULL for images), found by the probe in app.services.video_probe. A NULL
    # audio_codec with has_audio false is a silent clip.
    duration_ms: Mapped[int | None]
    frame_rate: Mapped[Decimal | None] = mapped_column(Numeric(8, 3))
    container: Mapped[str | None] = mapped_column(String(32))
    video_codec: Mapped[str | None] = mapped_column(String(32))
    audio_codec: Mapped[str | None] = mapped_column(String(32))
    has_audio: Mapped[bool | None]
    # The tool and its version that produced the fields above, so a result can be traced.
    inspector: Mapped[str | None] = mapped_column(String(32))
    inspector_version: Mapped[str | None] = mapped_column(String(64))
    scan_engine: Mapped[str | None] = mapped_column(String(64))
    scan_simulated: Mapped[bool | None]
    scanned_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Why it was rejected, or the last retryable problem while it waits. Safe to show.
    reason_code: Mapped[str | None] = mapped_column(String(64))
    reason_message: Mapped[str | None] = mapped_column(String(UPLOAD_REASON_MAX_CHARS))
    # Media authorization, read by the approval and publication gates (NRC-12, NRC-14).
    identifiable_person: Mapped[IdentifiablePerson] = mapped_column(enum_column(IdentifiablePerson))
    usage_authorization_ref: Mapped[str | None] = mapped_column(String(200))
    # Channel values (app.models.enums.Channel).
    permitted_channels: Mapped[list[str]] = mapped_column(
        ARRAY(String(32)), server_default=text("'{}'")
    )
    authorization_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Inspection lease, the same scheme as outbox_events: set by lease_media_uploads().
    available_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    leased_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    lease_owner: Mapped[str | None] = mapped_column(String(128))
    attempts: Mapped[int] = mapped_column(server_default=text("0"))
    failed_attempts: Mapped[int] = mapped_column(server_default=text("0"))
    created_by: Mapped[str] = mapped_column(String(128))
    completed_by: Mapped[str | None] = mapped_column(String(128))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Upload cleanup job (app.workers.cleanup). Rows rejected before rejected_at existed keep it
    # NULL; their retention counts from updated_at.
    rejected_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Set once the job confirmed no version of the object is left; the row itself is kept.
    bytes_deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    cleanup_attempts: Mapped[int] = mapped_column(server_default=text("0"))
    # Set by an operator only (no API): the cleanup job never touches a held upload.
    retention_hold: Mapped[bool] = mapped_column(server_default=text("false"))


class StorageCleanupAudit(Base):
    """One object version the upload cleanup job deleted. Not tenant data: no RLS.

    Strays have no tenant or upload. marketing_worker may only insert; operators read it as the
    owner. Keys and version ids only, never contents or URLs.
    """

    __tablename__ = "storage_cleanup_audit"
    __table_args__ = (Index("ix_storage_cleanup_audit_created_at", "created_at"),)

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    # One id per run of the job, to group what it deleted.
    run_id: Mapped[UUID]
    tenant_id: Mapped[UUID | None]
    upload_id: Mapped[UUID | None]
    bucket: Mapped[str] = mapped_column(String(63))
    s3_key: Mapped[str] = mapped_column(String(1024))
    s3_version_id: Mapped[str] = mapped_column(String(1024))
    is_delete_marker: Mapped[bool]
    size_bytes: Mapped[int | None] = mapped_column(BigInteger)
    reason: Mapped[CleanupReason] = mapped_column(enum_column(CleanupReason))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class StorageCleanupIntent(Base):
    """An object version the cleanup job is about to delete, written and committed first.

    Storage and the database can't commit together, so the job records what it will delete
    before calling storage and settles the intent afterwards (writing the audit row in the same
    transaction). A run that died in between leaves the intent open; the next run checks storage
    and settles it. Not tenant data: no RLS, like the audit. marketing_worker may select, insert
    and set the outcome only.
    """

    __tablename__ = "storage_cleanup_intents"
    __table_args__ = (
        Index(
            "ix_storage_cleanup_intents_open",
            "bucket",
            "created_at",
            postgresql_where=text("settled_at IS NULL"),
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    run_id: Mapped[UUID]
    tenant_id: Mapped[UUID | None]
    upload_id: Mapped[UUID | None]
    bucket: Mapped[str] = mapped_column(String(63))
    s3_key: Mapped[str] = mapped_column(String(1024))
    s3_version_id: Mapped[str] = mapped_column(String(1024))
    is_delete_marker: Mapped[bool]
    size_bytes: Mapped[int | None] = mapped_column(BigInteger)
    reason: Mapped[CleanupReason] = mapped_column(enum_column(CleanupReason))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    settled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    outcome: Mapped[CleanupOutcome | None] = mapped_column(enum_column(CleanupOutcome))


class StorageCleanupCursor(Base):
    """Where the stray scan of one folder stopped, so the next run continues from there.

    Both markers NULL means the next run starts the folder from the beginning (a full pass
    finished, or none started). Dry runs keep their own position so a dry run never moves the
    delete run's. Not tenant data: no RLS. marketing_worker may select, insert and update.
    """

    __tablename__ = "storage_cleanup_cursors"

    bucket: Mapped[str] = mapped_column(String(63), primary_key=True)
    prefix: Mapped[str] = mapped_column(String(64), primary_key=True)
    dry_run: Mapped[bool] = mapped_column(primary_key=True)
    key_marker: Mapped[str | None] = mapped_column(String(1024))
    version_marker: Mapped[str | None] = mapped_column(String(1024))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class MediaScanResult(Base):
    """The malware scan result GuardDuty reported for one object version.

    Written by the media worker from the scan-result events on the media queue, and read by the
    GuardDuty scanner. Keyed by bucket, key and version id, so a result only ever applies to the
    version it was reported for (a later upload to the same key has another version id). Not
    tenant data: an event carries no tenant, so there is no RLS. marketing_worker may select,
    insert and change the status; marketing_app gets nothing.
    """

    __tablename__ = "media_scan_results"

    bucket: Mapped[str] = mapped_column(String(63), primary_key=True)
    s3_key: Mapped[str] = mapped_column(String(1024), primary_key=True)
    s3_version_id: Mapped[str] = mapped_column(String(1024), primary_key=True)
    status: Mapped[ScanResultStatus] = mapped_column(enum_column(ScanResultStatus))
    # When the scan finished, as GuardDuty reports it; a newer report replaces an older one.
    reported_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    received_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
