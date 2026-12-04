# Client uploads (NRC-3, and policy sources for NRC-4): issue an upload URL, accept the completed
# file into quarantine, and read upload status. Inspection (type, size, malware) runs in the media
# worker. What differs per purpose lives in app.services.upload_purposes.

import logging
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from types import MappingProxyType
from typing import Final
from uuid import UUID, uuid4

from sqlalchemy import ColumnElement, and_, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.access import TenantContext
from app.core.config import Settings
from app.core.errors import (
    DependencyUnavailableError,
    NotFoundError,
    PermissionDeniedError,
    UploadLimitError,
    UploadNotAcceptedError,
    UploadNotPendingError,
    UploadNotReceivedError,
)
from app.models import Asset, Creative, MediaUpload, Study
from app.models.enums import (
    Channel,
    IdentifiablePerson,
    UploadPurpose,
    UploadReasonCode,
    UploadState,
    media_kind,
)
from app.models.uploads import UPLOAD_REASON_MAX_CHARS
from app.schemas.uploads import (
    AuthorizationStatus,
    MediaAuthorization,
    PolicyUploadCreate,
    PolicyUploadRead,
    UploadCreate,
    UploadLimits,
    UploadPage,
    UploadRead,
    UploadReason,
    UploadScan,
    UploadTarget,
    VideoInfo,
)
from app.services import idempotency
from app.services.paging import newest_first_page
from app.services.storage import ObjectStorage, PresignedUpload, StorageError, new_upload_key
from app.services.upload_purposes import UPLOAD_PURPOSES

logger = logging.getLogger(__name__)

CREATE_ROUTE: Final = "POST /assets/uploads"
POLICY_CREATE_ROUTE: Final = "POST /policy-sources/uploads"


@dataclass(frozen=True, slots=True)
class ReasonText:
    message: str
    retryable: bool


# Every reason an upload can carry, with the text shown to the uploader. Retryable reasons keep
# the upload QUARANTINED while the worker tries again; the others end it as REJECTED.
REASONS: Final[Mapping[UploadReasonCode, ReasonText]] = MappingProxyType(
    {
        UploadReasonCode.MEDIA_EMPTY: ReasonText("The file is empty.", False),
        UploadReasonCode.MEDIA_UNSUPPORTED_TYPE: ReasonText(
            "This file type is not accepted. See the accepted types in the upload limits.", False
        ),
        UploadReasonCode.MEDIA_TOO_LARGE: ReasonText(
            "The file is above the size or picture-size limit. See the upload limits.", False
        ),
        UploadReasonCode.MEDIA_CORRUPT: ReasonText(
            "The file is not a valid, complete image.", False
        ),
        UploadReasonCode.TYPE_MISMATCH: ReasonText(
            "The file's real type does not match the type declared for it.", False
        ),
        UploadReasonCode.SIZE_MISMATCH: ReasonText(
            "The file size does not match the size declared.", False
        ),
        UploadReasonCode.CHECKSUM_MISMATCH: ReasonText(
            "The file does not match the checksum declared for it.", False
        ),
        UploadReasonCode.MALWARE_DETECTED: ReasonText("The malware scan flagged this file.", False),
        UploadReasonCode.INSPECTION_FAILED: ReasonText(
            "The file could not be checked. Upload it again.", False
        ),
        UploadReasonCode.SCAN_UNAVAILABLE: ReasonText(
            "The malware scan is temporarily unavailable. The check will be retried.", True
        ),
        UploadReasonCode.STORAGE_UNAVAILABLE: ReasonText(
            "Storage is temporarily unavailable. The check will be retried.", True
        ),
        UploadReasonCode.UPLOAD_EXPIRED: ReasonText(
            "The file was not uploaded in time. Start a new upload.", False
        ),
        UploadReasonCode.VIDEO_TOO_LONG: ReasonText(
            "The video is longer than the limit. See the upload limits.", False
        ),
        UploadReasonCode.VIDEO_UNSUPPORTED_CODEC: ReasonText(
            "The video or audio codec is not supported. Export it as an MP4 with H.264 video "
            "(AAC or MP3 audio) and upload that file.",
            False,
        ),
        UploadReasonCode.VIDEO_UNSUPPORTED_CONTAINER: ReasonText(
            "This video format is not supported (for example an iPhone MOV). Export it as an MP4 "
            "with H.264 video and one video track, and upload that file.",
            False,
        ),
        UploadReasonCode.VIDEO_TOO_MANY_FRAMES: ReasonText(
            "The video has too many frames or a frame rate above the limit.", False
        ),
        UploadReasonCode.VIDEO_CORRUPT: ReasonText(
            "The file is not a valid, complete video.", False
        ),
        UploadReasonCode.VIDEO_INSPECTOR_UNAVAILABLE: ReasonText(
            "The video check is temporarily unavailable. It will be retried.", True
        ),
    }
)


def upload_limits(settings: Settings) -> UploadLimits:
    return UploadLimits(
        image_types=list(settings.upload_image_types),
        image_max_bytes=settings.upload_image_max_bytes,
        video_types=list(settings.upload_video_types),
        video_max_bytes=settings.upload_video_max_bytes,
        video_max_seconds=settings.upload_video_max_seconds,
        video_max_long_edge_px=settings.upload_video_max_long_edge,
        video_max_short_edge_px=settings.upload_video_max_short_edge,
        video_max_fps=settings.upload_video_max_fps,
        upload_url_ttl_seconds=settings.upload_url_ttl_seconds,
    )


def authorization_status(
    identifiable_person: IdentifiablePerson,
    usage_authorization_ref: str | None,
    expires_at: datetime | None,
    now: datetime,
) -> AuthorizationStatus:
    # Derived on every read: expiry depends on the time of the read, not of the upload.
    if expires_at is not None and expires_at <= now:
        return AuthorizationStatus.EXPIRED
    if identifiable_person is IdentifiablePerson.NO:
        return AuthorizationStatus.NO_PERSON_DECLARED
    if usage_authorization_ref is None:
        return AuthorizationStatus.MISSING
    return AuthorizationStatus.RECORDED


def _known_channels(upload: MediaUpload) -> list[Channel]:
    # A stored value that is no longer a Channel is dropped, never trusted: fewer permitted
    # channels only narrows what the gates allow. Logged so the stale value gets noticed.
    known = [Channel(value) for value in upload.permitted_channels if value in Channel]
    dropped = len(upload.permitted_channels) - len(known)
    if dropped:
        logger.warning(
            "upload has unknown permitted channels upload=%s tenant=%s dropped=%s",
            upload.id,
            upload.tenant_id,
            dropped,
        )
    return known


def media_authorization(upload: MediaUpload, now: datetime) -> MediaAuthorization:
    return MediaAuthorization(
        identifiable_person=upload.identifiable_person,
        usage_authorization_ref=upload.usage_authorization_ref,
        permitted_channels=_known_channels(upload),
        expires_at=upload.authorization_expires_at,
        status=authorization_status(
            upload.identifiable_person,
            upload.usage_authorization_ref,
            upload.authorization_expires_at,
            now,
        ),
    )


def video_info(row: MediaUpload | Asset) -> VideoInfo | None:
    # The inspection result of a video (an upload once READY, or its asset); None for images and
    # for a video still being inspected.
    if (
        row.duration_ms is None
        or row.frame_rate is None
        or row.container is None
        or row.video_codec is None
        or row.has_audio is None
        or row.inspector is None
        or row.inspector_version is None
    ):
        return None
    return VideoInfo(
        duration_ms=row.duration_ms,
        frame_rate=float(row.frame_rate),
        container=row.container,
        video_codec=row.video_codec,
        audio_codec=row.audio_codec,
        has_audio=row.has_audio,
        inspector=row.inspector,
        inspector_version=row.inspector_version,
    )


def reason_columns(code: UploadReasonCode) -> dict[str, object]:
    # Column values for a reason from REASONS.
    return {
        "reason_code": code.value,
        "reason_message": REASONS[code].message[:UPLOAD_REASON_MAX_CHARS],
    }


def rejection(code: UploadReasonCode) -> dict[str, object]:
    # Column values that end an upload as REJECTED. rejected_at starts the cleanup job's
    # retention for the file's bytes.
    return {"state": UploadState.REJECTED, "rejected_at": func.now(), **reason_columns(code)}


def _visible(
    ctx: TenantContext, purpose: UploadPurpose = UploadPurpose.CREATIVE_MEDIA
) -> tuple[ColumnElement[bool], ...]:
    # RLS already hides other tenants. Each purpose sees only its own uploads, so a creative
    # route never lists a policy file. Creative media also needs a study the caller can use.
    scope = (MediaUpload.tenant_id == ctx.tenant_id, MediaUpload.purpose == purpose)
    if purpose is UploadPurpose.CREATIVE_MEDIA:
        return (*scope, MediaUpload.study_id.in_(ctx.study_ids))
    return scope


def _reason(upload: MediaUpload) -> UploadReason | None:
    if upload.reason_code is None:
        return None
    code = upload.reason_code
    known = REASONS.get(UploadReasonCode(code)) if code in UploadReasonCode else None
    return UploadReason(
        code=upload.reason_code,
        message=upload.reason_message or "",
        retryable=known.retryable if known else False,
    )


def _scan(upload: MediaUpload) -> UploadScan | None:
    if upload.scan_engine is None or upload.scanned_at is None:
        return None
    return UploadScan(
        engine=upload.scan_engine,
        simulated=bool(upload.scan_simulated),
        scanned_at=upload.scanned_at,
    )


def _upload_target(target: PresignedUpload | None) -> UploadTarget | None:
    if target is None:
        return None
    return UploadTarget(
        url=target.url, method="PUT", headers=dict(target.headers), expires_at=target.expires_at
    )


def _to_policy_read(upload: MediaUpload, target: PresignedUpload | None = None) -> PolicyUploadRead:
    return PolicyUploadRead(
        upload_id=upload.id,
        purpose=upload.purpose,
        status=upload.state,
        reason=_reason(upload),
        name=upload.name,
        mime_type=upload.declared_mime_type,
        size_bytes=upload.declared_size_bytes,
        checksum_sha256=upload.declared_checksum_sha256,
        scan=_scan(upload),
        created_by=upload.created_by,
        created_at=upload.created_at,
        completed_at=upload.completed_at,
        upload=_upload_target(target),
    )


def _to_read(
    upload: MediaUpload, now: datetime, target: PresignedUpload | None = None
) -> UploadRead:
    # Creative media always has a study (CHECK creative_media_has_study), and only the creative
    # routes build this read.
    if upload.study_id is None:
        raise NotFoundError("Upload not found.")
    return UploadRead(
        asset_id=upload.id,
        study_id=upload.study_id,
        creative_id=upload.creative_id,
        purpose=upload.purpose,
        status=upload.state,
        reason=_reason(upload),
        name=upload.name,
        mime_type=upload.declared_mime_type,
        size_bytes=upload.declared_size_bytes,
        checksum_sha256=upload.declared_checksum_sha256,
        kind=media_kind(upload.declared_mime_type),
        width_px=upload.width_px,
        height_px=upload.height_px,
        video=video_info(upload),
        scan=_scan(upload),
        authorization=media_authorization(upload, now),
        created_by=upload.created_by,
        created_at=upload.created_at,
        completed_at=upload.completed_at,
        upload=_upload_target(target),
    )


async def _load(
    db: AsyncSession,
    ctx: TenantContext,
    asset_id: UUID,
    purpose: UploadPurpose = UploadPurpose.CREATIVE_MEDIA,
) -> MediaUpload:
    upload = await db.scalar(
        select(MediaUpload).where(*_visible(ctx, purpose), MediaUpload.id == asset_id)
    )
    if upload is None:
        raise NotFoundError("Upload not found.")
    return upload


def _check_uploader(ctx: TenantContext, upload: MediaUpload) -> None:
    # The URL and the completion belong to whoever asked for them, like the object they write.
    if upload.created_by != ctx.principal.sub:
        raise PermissionDeniedError("Only the person who started this upload can do this.")


def _check_limits(
    purpose: UploadPurpose, body: UploadCreate | PolicyUploadCreate, settings: Settings
) -> None:
    spec = UPLOAD_PURPOSES[purpose]
    accepted = spec.allowed_types(settings)
    if body.mime_type not in accepted:
        # A video in another format (an iPhone MOV, WebM) gets the way out, not just a refusal.
        message = (
            "This video format is not accepted. Export it as an MP4 with H.264 video and upload "
            "that file."
            if purpose is UploadPurpose.CREATIVE_MEDIA and body.mime_type.startswith("video/")
            else "This file type is not accepted."
        )
        raise UploadNotAcceptedError(
            message,
            details={"field": "mime_type", "accepted": list(accepted)},
        )
    max_bytes = spec.max_bytes(settings, body.mime_type)
    if body.size_bytes > max_bytes:
        raise UploadNotAcceptedError(
            "This file is larger than the upload limit.",
            details={"field": "size_bytes", "max_bytes": max_bytes},
        )


async def _check_scope(db: AsyncSession, ctx: TenantContext, body: UploadCreate) -> None:
    if body.study_id not in ctx.study_ids:
        raise NotFoundError("Study not found.")
    study = await db.scalar(
        select(Study.id).where(Study.tenant_id == ctx.tenant_id, Study.id == body.study_id)
    )
    if study is None:
        raise NotFoundError("Study not found.")
    if body.creative_id is not None:
        creative = await db.scalar(
            select(Creative.id).where(
                Creative.tenant_id == ctx.tenant_id,
                Creative.id == body.creative_id,
                Creative.study_id == body.study_id,
            )
        )
        if creative is None:
            raise NotFoundError("Creative not found in this study.")


def _in_progress() -> ColumnElement[bool]:
    # Uploads that take one of the tenant's UPLOAD_MAX_PENDING_PER_TENANT slots. A pending upload
    # counts only while its URL is valid, so abandoned ones can't lock the tenant out before the
    # cleanup job exists; reviving one (a new URL, or completing it) is admitted like a new
    # upload. statement_timestamp(), not now(): now() is when the transaction began, which can be
    # before a storage call and the wait for the admission lock.
    return or_(
        MediaUpload.state.in_((UploadState.QUARANTINED, UploadState.SCANNING)),
        and_(
            MediaUpload.state == UploadState.PENDING_UPLOAD,
            MediaUpload.upload_url_expires_at > func.statement_timestamp(),
        ),
    )


async def _admit(
    db: AsyncSession, tenant_id: UUID, settings: Settings, *, reviving: UUID | None = None
) -> bool:
    """Admit a new upload, or one going back into progress, into the tenant's pending slots.

    Every way into the counted set (create, a new URL, complete) comes through here. The lock
    serialises them per tenant until commit, so parallel requests can't both take the last slot.
    With `reviving`, that upload is re-read under the lock: False means it is no longer pending
    (a concurrent call moved it on) and the caller reports its current status; while its URL is
    still valid it already holds a slot and is admitted without counting.

    Raises:
        UploadLimitError: the tenant's uploads in progress fill the cap.
    """
    await db.execute(
        select(func.pg_advisory_xact_lock(func.hashtextextended(f"uploads:{tenant_id}", 0)))
    )
    if reviving is not None:
        current = (
            await db.execute(
                select(MediaUpload.state, _in_progress().label("holds_slot")).where(
                    MediaUpload.tenant_id == tenant_id, MediaUpload.id == reviving
                )
            )
        ).one()
        if current.state is not UploadState.PENDING_UPLOAD:
            return False
        if current.holds_slot:
            return True
    query = (
        select(func.count())
        .select_from(MediaUpload)
        .where(MediaUpload.tenant_id == tenant_id, _in_progress())
    )
    if (await db.scalar(query) or 0) >= settings.upload_max_pending_per_tenant:
        raise UploadLimitError()
    return True


async def _presign(
    storage: ObjectStorage, upload: MediaUpload, settings: Settings
) -> PresignedUpload:
    try:
        return await storage.presigned_put(
            upload.s3_key,
            content_type=upload.declared_mime_type,
            size_bytes=upload.declared_size_bytes,
            checksum_sha256=upload.declared_checksum_sha256,
            expires_in=settings.upload_url_ttl_seconds,
        )
    except StorageError:
        message = UPLOAD_PURPOSES[upload.purpose].storage_unavailable
        raise DependencyUnavailableError(message) from None


async def _fresh_target(
    db: AsyncSession, upload: MediaUpload, storage: ObjectStorage, settings: Settings
) -> PresignedUpload | None:
    """A new URL for the same key, checksum and owner; the old one simply expires.

    Commits. Returns None, and refreshes `upload`, when a concurrent complete moved the upload on
    after it was read: a URL is only handed out while the file is still awaited. Raises
    UploadLimitError when the old URL had expired (the upload held no slot) and the tenant's
    uploads in progress fill the cap.
    """
    if not await _admit(db, upload.tenant_id, settings, reviving=upload.id):
        await db.commit()
        await db.refresh(upload)
        return None
    target = await _presign(storage, upload, settings)
    stored = await db.scalar(
        update(MediaUpload)
        .where(MediaUpload.id == upload.id, MediaUpload.state == UploadState.PENDING_UPLOAD)
        .values(upload_url_expires_at=target.expires_at, updated_at=func.now())
        .returning(MediaUpload.id)
        .execution_options(synchronize_session=False)
    )
    await db.commit()
    await db.refresh(upload)
    return target if stored is not None else None


async def create_upload(
    db: AsyncSession,
    ctx: TenantContext,
    body: UploadCreate,
    idempotency_key: str,
    storage: ObjectStorage,
    settings: Settings,
) -> tuple[UploadRead, bool]:
    """Record a pending upload and sign a URL for exactly the declared file.

    Returns the upload and whether this was a replay. A replay of a still-pending upload gets a
    fresh URL for the same object.

    Raises:
        UploadNotAcceptedError: the declared type or size breaks a configured limit.
        NotFoundError: the study (or creative) does not exist or is not visible to the caller.
        IdempotencyKeyReusedError: the key was used before with a different payload.
        UploadLimitError: the tenant already has UPLOAD_MAX_PENDING_PER_TENANT uploads in
            progress (retryable).
        DependencyUnavailableError: storage could not sign the URL.
    """
    fingerprint = idempotency.request_hash(ctx.principal.sub, body)
    existing_id = await idempotency.claim(
        db, ctx.tenant_id, CREATE_ROUTE, idempotency_key, fingerprint
    )
    if existing_id is not None:
        upload = await _load(db, ctx, existing_id)
        target = None
        if upload.state is UploadState.PENDING_UPLOAD and upload.created_by == ctx.principal.sub:
            target = await _fresh_target(db, upload, storage, settings)
        return _to_read(upload, datetime.now(UTC), target), True

    _check_limits(UploadPurpose.CREATIVE_MEDIA, body, settings)
    await _check_scope(db, ctx, body)
    await _admit(db, ctx.tenant_id, settings)
    authorization = body.authorization
    upload = MediaUpload(
        id=uuid4(),
        tenant_id=ctx.tenant_id,
        study_id=body.study_id,
        creative_id=body.creative_id,
        purpose=UploadPurpose.CREATIVE_MEDIA,
        state=UploadState.PENDING_UPLOAD,
        name=body.name,
        declared_mime_type=body.mime_type,
        declared_size_bytes=body.size_bytes,
        declared_checksum_sha256=body.checksum_sha256,
        bucket=storage.bucket,
        s3_key=new_upload_key(body.mime_type),
        identifiable_person=authorization.identifiable_person,
        usage_authorization_ref=authorization.usage_authorization_ref,
        # Order kept, duplicates dropped.
        permitted_channels=list(dict.fromkeys(c.value for c in authorization.permitted_channels)),
        authorization_expires_at=authorization.expires_at,
        created_by=ctx.principal.sub,
    )
    target = await _presign(storage, upload, settings)
    upload.upload_url_expires_at = target.expires_at
    db.add(upload)
    await db.flush()
    await idempotency.complete(db, ctx.tenant_id, CREATE_ROUTE, idempotency_key, upload.id)
    await db.commit()
    await db.refresh(upload)
    logger.info("upload created upload=%s tenant=%s", upload.id, upload.tenant_id)
    return _to_read(upload, datetime.now(UTC), target), False


async def _reissue(
    db: AsyncSession,
    ctx: TenantContext,
    asset_id: UUID,
    purpose: UploadPurpose,
    storage: ObjectStorage,
    settings: Settings,
) -> tuple[MediaUpload, PresignedUpload]:
    upload = await _load(db, ctx, asset_id, purpose)
    _check_uploader(ctx, upload)
    if upload.state is not UploadState.PENDING_UPLOAD:
        raise UploadNotPendingError(details={"status": upload.state.value})
    target = await _fresh_target(db, upload, storage, settings)
    if target is None:
        raise UploadNotPendingError(details={"status": upload.state.value})
    return upload, target


async def reissue_upload_url(
    db: AsyncSession,
    ctx: TenantContext,
    asset_id: UUID,
    storage: ObjectStorage,
    settings: Settings,
) -> UploadRead:
    """A fresh URL for a pending upload whose URL expired or was lost. Same object and owner."""
    upload, target = await _reissue(
        db, ctx, asset_id, UploadPurpose.CREATIVE_MEDIA, storage, settings
    )
    return _to_read(upload, datetime.now(UTC), target)


async def _complete(
    db: AsyncSession,
    ctx: TenantContext,
    asset_id: UUID,
    purpose: UploadPurpose,
    storage: ObjectStorage,
    settings: Settings,
) -> MediaUpload:
    upload = await _load(db, ctx, asset_id, purpose)
    _check_uploader(ctx, upload)
    if upload.state is not UploadState.PENDING_UPLOAD:
        return upload
    try:
        head = await storage.head(upload.s3_key)
    except StorageError:
        message = UPLOAD_PURPOSES[purpose].storage_unavailable
        raise DependencyUnavailableError(message) from None
    if head is None:
        raise UploadNotReceivedError()

    # Storage refuses a PUT that breaks the signed size or checksum; these are a second check.
    values: dict[str, object]
    if head.size_bytes != upload.declared_size_bytes:
        values = rejection(UploadReasonCode.SIZE_MISMATCH)
    elif head.checksum_sha256 not in (None, upload.declared_checksum_sha256):
        values = rejection(UploadReasonCode.CHECKSUM_MISMATCH)
    else:
        values = {"state": UploadState.QUARANTINED, "available_at": func.now()}
        if not await _admit(db, ctx.tenant_id, settings, reviving=upload.id):
            await db.commit()
            await db.refresh(upload)
            return upload
    moved = await db.scalar(
        update(MediaUpload)
        .where(
            MediaUpload.tenant_id == ctx.tenant_id,
            MediaUpload.id == upload.id,
            MediaUpload.state == UploadState.PENDING_UPLOAD,
        )
        .values(
            s3_version_id=head.version_id,
            completed_by=ctx.principal.sub,
            completed_at=func.now(),
            updated_at=func.now(),
            **values,
        )
        .returning(MediaUpload.id)
        .execution_options(synchronize_session=False)
    )
    await db.commit()
    if moved is not None and head.version_id is None:
        # The worker then reads whatever the key holds, not a pinned version.
        logger.warning(
            "upload stored with no version id; is the bucket versioned? upload=%s tenant=%s",
            upload.id,
            upload.tenant_id,
        )
    if moved is not None:
        logger.info(
            "upload completed upload=%s tenant=%s state=%s",
            upload.id,
            upload.tenant_id,
            values["state"],
        )
    await db.refresh(upload)
    return upload


async def complete_upload(
    db: AsyncSession,
    ctx: TenantContext,
    asset_id: UUID,
    storage: ObjectStorage,
    settings: Settings,
) -> UploadRead:
    """Check the stored file against the declaration and queue it for inspection.

    Idempotent: a repeated or concurrent call returns the current status, and only one call
    moves the upload to QUARANTINED, so it is inspected once. Going to QUARANTINED takes a
    pending slot when the upload's URL had expired, like a new upload; a rejection takes none.

    Raises:
        UploadNotReceivedError: the file is not in storage yet (retryable).
        UploadLimitError: the URL had expired and the tenant's uploads in progress fill the cap
            (retryable).
        DependencyUnavailableError: storage could not be reached.
    """
    upload = await _complete(db, ctx, asset_id, UploadPurpose.CREATIVE_MEDIA, storage, settings)
    return _to_read(upload, datetime.now(UTC))


async def get_upload(db: AsyncSession, ctx: TenantContext, asset_id: UUID) -> UploadRead:
    return _to_read(await _load(db, ctx, asset_id), datetime.now(UTC))


async def list_uploads(
    db: AsyncSession,
    ctx: TenantContext,
    *,
    statuses: Collection[UploadState],
    study_id: UUID | None,
    before: datetime | None,
    limit: int,
) -> UploadPage:
    """Uploads the caller can see, newest first, with the same tie-safe cursor as GET /media."""
    query = select(MediaUpload).where(*_visible(ctx))
    if statuses:
        query = query.where(MediaUpload.state.in_(statuses))
    if study_id is not None:
        query = query.where(MediaUpload.study_id == study_id)
    page, next_cursor = await newest_first_page(
        db,
        query,
        created_at=MediaUpload.created_at,
        row_id=MediaUpload.id,
        sort_key=lambda row: (row[0].created_at, row[0].id),
        before=before,
        limit=limit,
    )
    now = datetime.now(UTC)
    return UploadPage(items=[_to_read(row[0], now) for row in page], next_cursor=next_cursor)


# ---- Policy sources (NRC-4): the same table and checks, scoped to the tenant instead of a study.


async def create_policy_upload(
    db: AsyncSession,
    ctx: TenantContext,
    body: PolicyUploadCreate,
    idempotency_key: str,
    storage: ObjectStorage,
    settings: Settings,
) -> tuple[PolicyUploadRead, bool]:
    """Record a pending policy source upload and sign a URL for exactly the declared file.

    Returns the upload and whether this was a replay (which gets a fresh URL while pending).

    Raises:
        UploadNotAcceptedError: the declared type or size breaks a configured limit.
        IdempotencyKeyReusedError: the key was used before with a different payload.
        UploadLimitError: the tenant already has UPLOAD_MAX_PENDING_PER_TENANT uploads in
            progress, creative and policy together (retryable).
        DependencyUnavailableError: storage could not sign the URL.
    """
    purpose = UploadPurpose.POLICY_SOURCE
    fingerprint = idempotency.request_hash(ctx.principal.sub, body)
    existing_id = await idempotency.claim(
        db, ctx.tenant_id, POLICY_CREATE_ROUTE, idempotency_key, fingerprint
    )
    if existing_id is not None:
        upload = await _load(db, ctx, existing_id, purpose)
        target = None
        if upload.state is UploadState.PENDING_UPLOAD and upload.created_by == ctx.principal.sub:
            target = await _fresh_target(db, upload, storage, settings)
        return _to_policy_read(upload, target), True

    _check_limits(purpose, body, settings)
    # Same slots as creative uploads: both put an object in storage and a row in media_uploads.
    await _admit(db, ctx.tenant_id, settings)
    upload = MediaUpload(
        id=uuid4(),
        tenant_id=ctx.tenant_id,
        study_id=None,
        creative_id=None,
        purpose=purpose,
        state=UploadState.PENDING_UPLOAD,
        name=body.name,
        declared_mime_type=body.mime_type,
        declared_size_bytes=body.size_bytes,
        declared_checksum_sha256=body.checksum_sha256,
        bucket=storage.bucket,
        s3_key=new_upload_key(body.mime_type),
        # Media authorization does not apply to a policy document; the column has no default.
        identifiable_person=IdentifiablePerson.UNKNOWN,
        created_by=ctx.principal.sub,
    )
    target = await _presign(storage, upload, settings)
    upload.upload_url_expires_at = target.expires_at
    db.add(upload)
    await db.flush()
    await idempotency.complete(db, ctx.tenant_id, POLICY_CREATE_ROUTE, idempotency_key, upload.id)
    await db.commit()
    await db.refresh(upload)
    logger.info("policy upload created upload=%s tenant=%s", upload.id, upload.tenant_id)
    return _to_policy_read(upload, target), False


async def reissue_policy_upload_url(
    db: AsyncSession,
    ctx: TenantContext,
    upload_id: UUID,
    storage: ObjectStorage,
    settings: Settings,
) -> PolicyUploadRead:
    upload, target = await _reissue(
        db, ctx, upload_id, UploadPurpose.POLICY_SOURCE, storage, settings
    )
    return _to_policy_read(upload, target)


async def complete_policy_upload(
    db: AsyncSession,
    ctx: TenantContext,
    upload_id: UUID,
    storage: ObjectStorage,
    settings: Settings,
) -> PolicyUploadRead:
    upload = await _complete(db, ctx, upload_id, UploadPurpose.POLICY_SOURCE, storage, settings)
    return _to_policy_read(upload)


async def get_policy_upload(
    db: AsyncSession, ctx: TenantContext, upload_id: UUID
) -> PolicyUploadRead:
    return _to_policy_read(await _load(db, ctx, upload_id, UploadPurpose.POLICY_SOURCE))
