# Generated-image assets: the worker's storage sink and the read path behind GET /assets/{id}
# and GET /media, including whether a file was removed from the library (app.services.archive).

import asyncio
import logging
from collections.abc import Awaitable, Callable, Iterable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Final, Protocol
from uuid import UUID

from sqlalchemy import ColumnElement, Select, and_, func, or_, select
from sqlalchemy.dialects.postgresql import distinct_on
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.access import Capability, TenantContext
from app.core.config import Settings
from app.core.errors import DependencyUnavailableError, NotFoundError, PermissionDeniedError
from app.core.media_types import IMAGE_EXTENSIONS, VIDEO_EXTENSIONS
from app.models import Asset, AssetArchiveEvent, Creative, Job, MediaUpload, OutboxEvent
from app.models.enums import ArchiveAction, ExecutionState, MediaKind, media_kind
from app.schemas.assets import AssetArchive, AssetOrigin, AssetRead, MediaItem, MediaPage
from app.schemas.uploads import MediaAuthorization
from app.services import media, tenancy, uploads
from app.services.jobs import JobContentMissingError, job_content
from app.services.media import MediaRejectedError
from app.services.paging import newest_first_page
from app.services.providers.base import (
    FetchedImage,
    FetchedVideo,
    ProviderError,
    ProviderOutputError,
    ProviderOutputUnavailableError,
)
from app.services.storage import ObjectStorage, StorageError, StoredObject
from app.services.video_probe import (
    VideoInfo,
    VideoProbeTimeoutError,
    VideoProbeUnavailableError,
    inspect_video,
    probe_version,
)

logger = logging.getLogger(__name__)

# The stored MIME types of each kind of file the media library lists.
_EXTENSIONS_BY_KIND: Final = {MediaKind.IMAGE: IMAGE_EXTENSIONS, MediaKind.VIDEO: VIDEO_EXTENSIONS}
ASSET_GENERATED_EVENT: Final = "asset.generated"
# Payload contract version, agreed with the NRC-7 handler; bump it on any incompatible change.
ASSET_GENERATED_EVENT_VERSION: Final = 1
# A clip may differ from the length asked for by this much before it is logged.
_CLIP_LENGTH_SLACK_MS: Final = 1500


class ImageStorageUnavailableError(ProviderError):
    # Object storage failed: the worker keeps the event and tries again later.
    code = "STORAGE_UNAVAILABLE"
    retryable = True


class StoredImageSink:
    """Verifies a generated image, stores it and adds its asset row (GeneratedImageSink).

    It never commits: the worker commits the asset together with the job's SUCCEEDED transition.
    """

    def __init__(self, storage: ObjectStorage, settings: Settings) -> None:
        self._storage = storage
        self._settings = settings

    async def store(
        self, db: AsyncSession, job: Job, image: FetchedImage, provider_name: str, model: str
    ) -> UUID:
        try:
            spec = (await job_content(db, job)).spec
        except JobContentMissingError as error:
            # Ends the job like any unusable output: billed, nothing stored, no retry.
            raise ProviderOutputError(str(error)) from error
        # The stored bytes are what image validation reads and what is published: exactly the
        # format's size, in its stored type (PNG, or JPEG for Instagram, which takes no PNG).
        try:
            fitted = await asyncio.to_thread(
                media.fit_to_format,
                image.content,
                width_px=spec.width_px,
                height_px=spec.height_px,
                max_pixels=self._settings.max_image_pixels,
                mime_type=spec.mime_type,
            )
        except MediaRejectedError as error:
            raise ProviderOutputError(str(error)) from error
        if fitted.source.mime_type != image.content_type:
            raise ProviderOutputError("The provider output type does not match its content.")
        info = fitted.stored
        try:
            stored = await self._storage.save_generated_image(
                fitted.content, ext=info.ext, content_type=info.mime_type
            )
        except StorageError as error:
            raise ImageStorageUnavailableError("Image storage is temporarily unavailable.") from (
                error
            )
        # If the worker crashes after the put but before its commit, the object is an orphan with
        # no asset row; the upload cleanup job (app.workers.cleanup) deletes such strays.
        asset = Asset(
            tenant_id=job.tenant_id,
            creative_id=job.creative_id,
            creative_version=job.creative_version,
            job_id=job.id,
            origin=AssetOrigin.GENERATED.value,
            bucket=stored.bucket,
            s3_key=stored.key,
            s3_version_id=stored.version_id,
            mime_type=info.mime_type,
            width_px=info.width_px,
            height_px=info.height_px,
            size_bytes=stored.size_bytes,
            checksum_sha256=stored.checksum_sha256,
            provider=provider_name,
            model=model,
            provider_request_id=job.provider_request_id,
            created_by=job.created_by,
        )
        db.add(asset)
        # Flush so a duplicate for the job fails here, not at the worker's commit.
        await db.flush()
        logger.info(
            "asset stored asset=%s job=%s tenant=%s provider_size=%sx%s stored_size=%sx%s",
            asset.id,
            job.id,
            job.tenant_id,
            fitted.source.width_px,
            fitted.source.height_px,
            info.width_px,
            info.height_px,
        )
        source = fitted.source
        if source.width_px < info.width_px or source.height_px < info.height_px:
            # Upscaling loses sharpness; validation and review should know. Ids and sizes only.
            logger.warning(
                "provider image smaller than its format, upscaled asset=%s job=%s tenant=%s "
                "provider_size=%sx%s stored_size=%sx%s",
                asset.id,
                job.id,
                job.tenant_id,
                source.width_px,
                source.height_px,
                info.width_px,
                info.height_px,
            )
        return asset.id


class VideoStorage(Protocol):
    # The one storage call the clip sink makes (ObjectStorage implements it).
    async def save_generated_video(
        self, path: Path, *, size_bytes: int, sha256_hex: str
    ) -> StoredObject: ...


class StoredVideoSink:
    """Checks a generated clip, stores it and adds its asset row (GeneratedVideoSink).

    The clip goes through the same inspection as an upload (inspect_video: MP4 signature, ffprobe
    in a child process under a timeout, codecs, length and size limits), because the provider's
    file is untrusted bytes too. It never commits: the worker commits the asset together with the
    job's SUCCEEDED transition, like the image sink.
    """

    def __init__(self, storage: VideoStorage, settings: Settings) -> None:
        self._storage = storage
        self._settings = settings
        self._inspector_version: str | None = None

    async def store(
        self,
        db: AsyncSession,
        job: Job,
        video: FetchedVideo,
        provider_name: str,
        model: str,
        *,
        heartbeat: Callable[[], Awaitable[None]],
    ) -> UUID:
        # Renewed before each slow step (the probe, then the upload), so one step's worst case is
        # all the lease has to cover.
        await heartbeat()
        info = await self._inspect(video)
        if info.mime_type != video.content_type:
            raise ProviderOutputError("The provider output type does not match its content.")
        asked_ms = None if job.duration_seconds is None else job.duration_seconds * 1000
        if asked_ms is not None and abs(info.duration_ms - asked_ms) > _CLIP_LENGTH_SLACK_MS:
            # Billed for the length asked; a different file length is worth seeing, not a failure.
            logger.warning(
                "clip length differs from the request job=%s tenant=%s asked_ms=%s got_ms=%s",
                job.id,
                job.tenant_id,
                asked_ms,
                info.duration_ms,
            )
        if job.audio is False and info.has_audio:
            # A silent clip came back with an audio track. Some models have no request field that
            # turns sound off (Wan 2.7), and the track may be silent itself (Wan 2.6): the log
            # makes a model that ignores both the field and the template visible. The clip is
            # kept; its video check (speech) still runs.
            logger.warning(
                "silent clip has an audio track job=%s tenant=%s model=%s codec=%s",
                job.id,
                job.tenant_id,
                model,
                info.audio_codec,
            )
        await heartbeat()
        try:
            stored = await self._storage.save_generated_video(
                video.path, size_bytes=video.size_bytes, sha256_hex=video.sha256_hex
            )
        except StorageError as error:
            raise ImageStorageUnavailableError("Video storage is temporarily unavailable.") from (
                error
            )
        # A crash after the put but before the commit leaves an orphan with no asset row; the
        # upload cleanup job scans generated-videos/ for such strays too.
        asset = Asset(
            tenant_id=job.tenant_id,
            creative_id=job.creative_id,
            creative_version=job.creative_version,
            job_id=job.id,
            origin=AssetOrigin.GENERATED.value,
            bucket=stored.bucket,
            s3_key=stored.key,
            s3_version_id=stored.version_id,
            mime_type=info.mime_type,
            width_px=info.width_px,
            height_px=info.height_px,
            duration_ms=info.duration_ms,
            frame_rate=info.frame_rate,
            container=info.container,
            video_codec=info.video_codec,
            audio_codec=info.audio_codec,
            has_audio=info.has_audio,
            inspector=info.inspector,
            inspector_version=info.inspector_version,
            size_bytes=stored.size_bytes,
            checksum_sha256=stored.checksum_sha256,
            provider=provider_name,
            model=model,
            provider_request_id=job.provider_request_id,
            created_by=job.created_by,
        )
        db.add(asset)
        # Flush so a duplicate for the job fails here, not at the worker's commit.
        await db.flush()
        logger.info(
            "video stored asset=%s job=%s tenant=%s size=%sx%s duration_ms=%s audio=%s",
            asset.id,
            job.id,
            job.tenant_id,
            info.width_px,
            info.height_px,
            info.duration_ms,
            info.has_audio,
        )
        return asset.id

    async def _inspect(self, video: FetchedVideo) -> VideoInfo:
        try:
            if self._inspector_version is None:
                self._inspector_version = await probe_version(
                    self._settings.video_probe_binary,
                    timeout_seconds=self._settings.video_inspect_timeout_seconds,
                    memory_bytes=self._settings.video_tool_memory_bytes,
                )
            # The clip is already a file (the fetcher streamed it there): probed in place.
            return await inspect_video(
                video.path, self._settings, inspector_version=self._inspector_version
            )
        except MediaRejectedError as error:
            # Ends the job like any unusable output: billed, nothing stored, no retry.
            raise ProviderOutputError(str(error)) from error
        except VideoProbeUnavailableError, VideoProbeTimeoutError:
            # The probe could not run or ran too long: asking again can work, and the output
            # stays downloadable until it expires, which bounds the retries.
            raise ProviderOutputUnavailableError(
                "The video check is temporarily unavailable."
            ) from None


async def emit_asset_generated(db: AsyncSession, asset_id: UUID) -> None:
    """Queue the hand-off to image validation (NRC-7) for a stored asset.

    Called in the transaction that marks its job SUCCEEDED. The payload is ids and the storage
    location only, never a URL: validation reads our stored copy, never the provider's.
    """
    asset = await db.get(Asset, asset_id)
    if asset is None:
        raise LookupError("The stored asset is not visible in this transaction")
    db.add(
        OutboxEvent(
            tenant_id=asset.tenant_id,
            job_id=asset.job_id,
            event_type=ASSET_GENERATED_EVENT,
            payload={
                "event_version": ASSET_GENERATED_EVENT_VERSION,
                "job_id": str(asset.job_id),
                "asset_id": str(asset.id),
                "tenant_id": str(asset.tenant_id),
                "creative_id": str(asset.creative_id),
                "creative_version": asset.creative_version,
                "bucket": asset.bucket,
                "s3_key": asset.s3_key,
                "s3_version_id": asset.s3_version_id,
                "checksum_sha256": asset.checksum_sha256,
                "mime_type": asset.mime_type,
                "width_px": asset.width_px,
                "height_px": asset.height_px,
            },
            attempts=0,
        )
    )
    logger.info(
        "asset.generated queued asset=%s job=%s tenant=%s", asset.id, asset.job_id, asset.tenant_id
    )


def visible_assets(ctx: TenantContext) -> Select[Asset, MediaUpload]:
    """Assets the caller can see, with the upload behind each uploaded one (None otherwise:
    an outer join, whatever the static type says).

    Tenant isolation comes from RLS plus the explicit tenant filter. The study check hides
    assets of studies the caller cannot see: an upload carries its study, a generated asset
    reaches it through its creative. Both look like "not found".
    """
    return (
        select(Asset, MediaUpload)
        .outerjoin(
            Creative,
            (Creative.tenant_id == Asset.tenant_id) & (Creative.id == Asset.creative_id),
        )
        .outerjoin(
            MediaUpload,
            (MediaUpload.tenant_id == Asset.tenant_id) & (MediaUpload.id == Asset.upload_id),
        )
        .where(
            Asset.tenant_id == ctx.tenant_id,
            func.coalesce(Asset.study_id, Creative.study_id).in_(ctx.study_ids),
        )
    )


def _latest_archive_action() -> ColumnElement[str | None]:
    # The action of the asset's latest archive event, correlated to Asset; NULL when it has none.
    return (
        select(AssetArchiveEvent.action)
        .where(
            AssetArchiveEvent.tenant_id == Asset.tenant_id,
            AssetArchiveEvent.asset_id == Asset.id,
        )
        .order_by(AssetArchiveEvent.created_at.desc(), AssetArchiveEvent.id.desc())
        .limit(1)
        .correlate(Asset)
        .scalar_subquery()
    )


def not_archived() -> ColumnElement[bool]:
    # For queries over Asset: the file is in the library (never archived, or restored since).
    return func.coalesce(_latest_archive_action(), ArchiveAction.RESTORED.value) != (
        ArchiveAction.ARCHIVED.value
    )


async def lock_archive_state(db: AsyncSession, asset_ids: Iterable[UUID]) -> None:
    # Until commit, archive, restore and a new use of these files wait for each other, so each
    # reads the other's committed outcome. Sorted, so two callers never wait on each other.
    for asset_id in sorted(set(asset_ids)):
        await db.execute(
            select(
                func.pg_advisory_xact_lock(func.hashtextextended(f"asset-archive:{asset_id}", 0))
            )
        )


async def archived_states(
    db: AsyncSession, tenant_id: UUID, asset_ids: list[UUID]
) -> dict[UUID, AssetArchive]:
    """The archive in effect for each of these assets; assets in the library are absent.

    One query for any number of assets: the latest event per asset (DISTINCT ON).
    """
    if not asset_ids:
        return {}
    latest = (
        await db.scalars(
            select(AssetArchiveEvent)
            .where(
                AssetArchiveEvent.tenant_id == tenant_id,
                AssetArchiveEvent.asset_id.in_(asset_ids),
            )
            .ext(distinct_on(AssetArchiveEvent.asset_id))
            .order_by(
                AssetArchiveEvent.asset_id,
                AssetArchiveEvent.created_at.desc(),
                AssetArchiveEvent.id.desc(),
            )
        )
    ).all()
    return {
        event.asset_id: AssetArchive(
            archived_at=event.created_at, archived_by=event.actor, reason=event.reason
        )
        for event in latest
        if event.action is ArchiveAction.ARCHIVED
    }


async def _signed(storage: ObjectStorage, asset: Asset, ttl: int) -> tuple[str, datetime]:
    expires_at = datetime.now(UTC) + timedelta(seconds=ttl)
    # The URL is returned to the caller only: never stored or logged.
    try:
        url = await storage.presigned_get(
            asset.s3_key, version_id=asset.s3_version_id, expires_in=ttl
        )
    except StorageError:
        raise DependencyUnavailableError("Image storage is temporarily unavailable.") from None
    return url, expires_at


def _authorization(upload: MediaUpload | None, now: datetime) -> MediaAuthorization | None:
    return uploads.media_authorization(upload, now) if upload is not None else None


async def get_asset(
    db: AsyncSession,
    ctx: TenantContext,
    asset_id: UUID,
    storage: ObjectStorage,
    settings: Settings,
) -> AssetRead:
    row = (await db.execute(visible_assets(ctx).where(Asset.id == asset_id))).one_or_none()
    if row is None:
        raise NotFoundError("Asset not found.")
    asset, upload = row
    # Archived files are still served: records that point at them keep working.
    archived = (await archived_states(db, ctx.tenant_id, [asset.id])).get(asset.id)
    url, expires_at = await _signed(storage, asset, settings.asset_url_ttl_seconds)
    return AssetRead(
        asset_id=asset.id,
        creative_id=asset.creative_id,
        origin=AssetOrigin(asset.origin),
        study_id=asset.study_id,
        name=asset.name,
        authorization=_authorization(upload, datetime.now(UTC)),
        mime_type=asset.mime_type,
        kind=media_kind(asset.mime_type),
        width_px=asset.width_px,
        height_px=asset.height_px,
        video=uploads.video_info(asset),
        size_bytes=asset.size_bytes,
        checksum_sha256=asset.checksum_sha256,
        provider=asset.provider,
        model=asset.model,
        created_at=asset.created_at,
        download_url=url,
        download_url_expires_at=expires_at,
        archived=archived,
    )


def check_include_archived(ctx: TenantContext, include_archived: bool) -> None:
    # Archived files are listed only for people who may archive (to find and restore them).
    if include_archived and Capability.MEDIA_ARCHIVE not in ctx.capabilities:
        raise PermissionDeniedError(f"Your role does not allow {Capability.MEDIA_ARCHIVE.value}.")


async def list_media(
    db: AsyncSession,
    ctx: TenantContext,
    storage: ObjectStorage,
    settings: Settings,
    *,
    before: datetime | None,
    limit: int,
    include_archived: bool = False,
    kind: MediaKind = MediaKind.IMAGE,
    creative_id: UUID | None = None,
    creative_version: int | None = None,
) -> MediaPage:
    """List finished generated images and uploads that passed inspection, newest first.

    Same tenant/study boundary as get_asset, and the existing timestamp cursor contract
    (app.services.paging). Files removed from the library are left out unless include_archived,
    which only people who may archive can ask for (to find and restore them). Only files of the
    given kind are listed: images by default, so clients that draw every item as an image never
    receive a video; ask for kind=video to list videos.

    creative_id keeps only the files generated or uploaded for that creative; creative_version
    then keeps the images generated for that version (uploads carry no version). A creative of
    another tenant or study matches nothing, so the page is empty, like other list filters.

    Raises:
        PermissionDeniedError: include_archived without media:archive.
    """
    check_include_archived(ctx, include_archived)
    query = (
        visible_assets(ctx)
        .outerjoin(Job, (Job.tenant_id == Asset.tenant_id) & (Job.id == Asset.job_id))
        .where(
            Asset.mime_type.in_(tuple(_EXTENSIONS_BY_KIND[kind])),
            or_(
                and_(
                    Asset.origin == AssetOrigin.GENERATED.value,
                    Job.state == ExecutionState.SUCCEEDED,
                    Job.result_asset_id == Asset.id,
                ),
                # An uploaded asset exists only once its upload is READY.
                Asset.origin == AssetOrigin.UPLOADED.value,
            ),
        )
    )
    if not include_archived:
        query = query.where(not_archived())
    if creative_id is not None:
        query = query.where(Asset.creative_id == creative_id)
    if creative_version is not None:
        query = query.where(Asset.creative_version == creative_version)
    page, next_cursor = await newest_first_page(
        db,
        query,
        created_at=Asset.created_at,
        row_id=Asset.id,
        sort_key=lambda row: (row[0].created_at, row[0].id),
        before=before,
        limit=limit,
    )
    names = await tenancy.display_names(db, ctx, {asset.created_by for asset, _ in page})
    archived = (
        await archived_states(db, ctx.tenant_id, [asset.id for asset, _ in page])
        if include_archived
        else {}
    )
    ttl = settings.asset_url_ttl_seconds
    now = datetime.now(UTC)
    items: list[MediaItem] = []
    for asset, upload in page:
        url, expires_at = await _signed(storage, asset, ttl)
        items.append(
            MediaItem(
                asset_id=asset.id,
                creative_id=asset.creative_id,
                creative_version=asset.creative_version,
                origin=AssetOrigin(asset.origin),
                study_id=asset.study_id,
                name=asset.name,
                authorization=_authorization(upload, now),
                mime_type=asset.mime_type,
                kind=media_kind(asset.mime_type),
                width_px=asset.width_px,
                height_px=asset.height_px,
                video=uploads.video_info(asset),
                size_bytes=asset.size_bytes,
                created_at=asset.created_at,
                created_by=asset.created_by,
                created_by_name=names.get(asset.created_by),
                download_url=url,
                download_url_expires_at=expires_at,
                archived=archived.get(asset.id),
            )
        )
    return MediaPage(items=items, next_cursor=next_cursor)
