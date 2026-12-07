"""Attaching an uploaded image to an Instagram creative version (NRC-15).

Instagram takes baseline JPEG only (no PNG, no MPO from phones), sRGB, 4:5 to 1.91:1 and 320 to
1440 px wide (Meta's IG User Media reference and content publishing guide). An upload is made
into that once, here, and stored as a new asset (origin converted) that becomes the version's
image. Image validation (NRC-8) checks that copy, the reviewer approves it (NRC-12 pins its id,
checksum and stored object version) and the publish worker sends exactly those bytes: nothing
re-encodes an image after approval. The upload itself is never changed.

Why here and not in the media worker: one upload can be used for several posts and channels
(Facebook takes the PNG as it is), so inspection keeps the original, and the copy is made for
the version that will use it, like a generated image is fitted to its version's format.

No transaction is open while storage is read or written or the image is converted: the checks
read and commit first, and the asset is written in a second short transaction that checks the
version again under a lock.
"""

import asyncio
import hashlib
import logging
from typing import Final
from uuid import UUID, uuid4

from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.access import TenantContext
from app.core.config import Settings
from app.core.errors import (
    DependencyUnavailableError,
    MediaAttachNotSupportedError,
    MediaNotConvertibleError,
    NotFoundError,
    VersionConflictError,
)
from app.core.media_types import IMAGE_EXTENSIONS
from app.models import Asset, Creative, CreativeVersion
from app.models.enums import Channel, PostFormat
from app.schemas.assets import AssetOrigin
from app.schemas.channel_capabilities import ContentType, Network
from app.schemas.creatives import AttachedMedia, MediaAttach
from app.services import archive, idempotency, media
from app.services.channel_capabilities import RECORDS, format_rule, instagram
from app.services.creatives import visible_to
from app.services.media import ConvertedImage, JpegTarget, MediaRejectedError
from app.services.publication_checks import parse_aspect_ratio
from app.services.storage import ObjectStorage, StorageError

logger = logging.getLogger(__name__)

ATTACH_ROUTE: Final = "POST /creatives/{creative_id}/media"
_STORAGE_UNAVAILABLE: Final = "Image storage is temporarily unavailable."


def instagram_feed_target() -> JpegTarget:
    """What an Instagram feed image must be, from Instagram's capability record (NRC-31)."""
    rule = format_rule(RECORDS[Network.INSTAGRAM], ContentType.IMAGE)
    if (
        rule is None
        or rule.max_bytes is None
        or rule.min_aspect_ratio is None
        or rule.max_aspect_ratio is None
    ):
        raise ValueError("the Instagram capability record has no complete image rule")
    return JpegTarget(
        min_width_px=instagram.IMAGE_MIN_WIDTH_PX,
        max_width_px=instagram.IMAGE_MAX_WIDTH_PX,
        min_aspect_ratio=parse_aspect_ratio(rule.min_aspect_ratio),
        max_aspect_ratio=parse_aspect_ratio(rule.max_aspect_ratio),
        max_bytes=rule.max_bytes,
    )


class _AttachRequest(BaseModel):
    # What a replay must repeat exactly: the version (If-Match) is part of the request.
    creative_id: UUID
    creative_version: int
    asset_id: UUID


async def attach_media(
    db: AsyncSession,
    ctx: TenantContext,
    creative_id: UUID,
    expected_version: int,
    body: MediaAttach,
    idempotency_key: str,
    storage: ObjectStorage,
    settings: Settings,
) -> tuple[AttachedMedia, bool]:
    """Make the upload's Instagram copy the image of the creative's current version.

    Returns the copy and whether this was a replay. A replay converts the upload again in memory
    (the same input gives the same bytes) to report what was changed, and stores nothing.

    Raises:
        NotFoundError: no such creative, or no uploaded image of its study with that id.
        VersionConflictError: expected_version is not the current version (details has it).
        MediaAttachNotSupportedError: the version is not an Instagram feed image.
        AssetArchivedError: the upload was removed from the library.
        MediaNotConvertibleError: the image cannot be made into one Instagram takes.
        IdempotencyKeyReusedError: the key was used before with a different request.
        DependencyUnavailableError: storage could not be read or written.
    """
    request = _AttachRequest(
        creative_id=creative_id, creative_version=expected_version, asset_id=body.asset_id
    )
    fingerprint = idempotency.request_hash(ctx.principal.sub, request)
    replayed = await idempotency.find(db, ctx.tenant_id, ATTACH_ROUTE, idempotency_key, fingerprint)
    if replayed is not None:
        return await _replay(db, ctx, replayed, storage, settings), True

    study_id = await _current_version(db, ctx, creative_id, expected_version)
    source = await _source(db, ctx, study_id, body.asset_id)
    await archive.require_usable(db, ctx.tenant_id, source.id)
    # Reads only: end the transaction before storage and the conversion.
    await db.commit()
    converted = await _convert(source, storage, settings)
    try:
        stored = await storage.save_generated_image(
            converted.content, ext=converted.stored.ext, content_type=converted.stored.mime_type
        )
    except StorageError:
        raise DependencyUnavailableError(_STORAGE_UNAVAILABLE) from None

    # If anything below fails, the object is a stray with no asset row; the upload cleanup job
    # (app.workers.cleanup) deletes such objects.
    replayed = await idempotency.claim(
        db, ctx.tenant_id, ATTACH_ROUTE, idempotency_key, fingerprint
    )
    if replayed is not None:
        # An identical request finished while this one converted: its copy stands.
        await db.commit()
        return await _replay(db, ctx, replayed, storage, settings), True
    # Locked until commit, so an edit cannot make another version current in between.
    await _current_version(db, ctx, creative_id, expected_version, lock=True)
    asset = Asset(
        id=uuid4(),
        tenant_id=ctx.tenant_id,
        creative_id=creative_id,
        creative_version=expected_version,
        study_id=source.study_id,
        upload_id=source.upload_id,
        name=source.name,
        origin=AssetOrigin.CONVERTED.value,
        bucket=stored.bucket,
        s3_key=stored.key,
        s3_version_id=stored.version_id,
        mime_type=converted.stored.mime_type,
        width_px=converted.stored.width_px,
        height_px=converted.stored.height_px,
        size_bytes=stored.size_bytes,
        checksum_sha256=stored.checksum_sha256,
        created_by=ctx.principal.sub,
    )
    db.add(asset)
    await db.flush()
    await idempotency.complete(db, ctx.tenant_id, ATTACH_ROUTE, idempotency_key, asset.id)
    await db.commit()
    # Ids, sizes and what changed only; never the file name, bytes or a URL.
    logger.info(
        "upload attached for instagram asset=%s source=%s creative=%s version=%s tenant=%s "
        "source_size=%sx%s stored_size=%sx%s quality=%s adjustments=%s",
        asset.id,
        source.id,
        creative_id,
        expected_version,
        ctx.tenant_id,
        converted.source.width_px,
        converted.source.height_px,
        asset.width_px,
        asset.height_px,
        converted.quality,
        ",".join(converted.adjustments),
    )
    return _attached(asset, source, converted), False


async def _current_version(
    db: AsyncSession,
    ctx: TenantContext,
    creative_id: UUID,
    expected_version: int,
    *,
    lock: bool = False,
) -> UUID:
    # The creative's study, once expected_version is its current, Instagram feed version.
    query = (
        select(
            Creative.current_version,
            Creative.study_id,
            CreativeVersion.channel,
            CreativeVersion.post_format,
        )
        .join(
            CreativeVersion,
            (CreativeVersion.tenant_id == Creative.tenant_id)
            & (CreativeVersion.creative_id == Creative.id)
            & (CreativeVersion.version == Creative.current_version),
        )
        .where(*visible_to(ctx), Creative.id == creative_id)
    )
    if lock:
        query = query.with_for_update(of=Creative, read=True)
    row = (await db.execute(query)).one_or_none()
    if row is None:
        raise NotFoundError("Creative not found.")
    if row.current_version != expected_version:
        raise VersionConflictError(details={"current_version": row.current_version})
    if (row.channel, row.post_format) != (Channel.INSTAGRAM, PostFormat.FEED_IMAGE):
        raise MediaAttachNotSupportedError(
            details={"channel": row.channel.value, "post_format": row.post_format.value}
        )
    study_id: UUID = row.study_id
    return study_id


async def _source(db: AsyncSession, ctx: TenantContext, study_id: UUID, asset_id: UUID) -> Asset:
    # An uploaded image of the creative's study, visible to the caller; anything else (another
    # tenant's or study's, a generated image, a video) looks like "not found".
    asset = await db.scalar(
        select(Asset).where(
            Asset.tenant_id == ctx.tenant_id,
            Asset.id == asset_id,
            Asset.origin == AssetOrigin.UPLOADED.value,
            Asset.study_id == study_id,
            Asset.study_id.in_(ctx.study_ids),
            Asset.mime_type.in_(tuple(IMAGE_EXTENSIONS)),
        )
    )
    if asset is None:
        raise NotFoundError("Uploaded image not found in this creative's study.")
    return asset


async def _convert(source: Asset, storage: ObjectStorage, settings: Settings) -> ConvertedImage:
    if source.bucket != storage.bucket:
        raise DependencyUnavailableError(_STORAGE_UNAVAILABLE)
    try:
        content = await storage.read(source.s3_key, version_id=source.s3_version_id)
    except StorageError:
        raise DependencyUnavailableError(_STORAGE_UNAVAILABLE) from None
    try:
        return await asyncio.to_thread(
            _verified_conversion,
            content,
            source.checksum_sha256,
            settings.upload_image_max_bytes,
            settings.max_image_pixels,
        )
    except MediaRejectedError as error:
        raise MediaNotConvertibleError(str(error), details={"reason": error.code}) from error


def _verified_conversion(
    content: bytes, checksum: str, max_bytes: int, max_pixels: int
) -> ConvertedImage:
    # Runs in a worker thread: hashing and decoding walk the whole file.
    if len(content) > max_bytes or hashlib.sha256(content).hexdigest() != checksum:
        raise MediaRejectedError("MEDIA_CHANGED", "The stored file does not match its record")
    return media.to_baseline_jpeg(content, target=instagram_feed_target(), max_pixels=max_pixels)


async def _replay(
    db: AsyncSession,
    ctx: TenantContext,
    asset_id: UUID,
    storage: ObjectStorage,
    settings: Settings,
) -> AttachedMedia:
    asset = await db.scalar(
        select(Asset).where(
            Asset.tenant_id == ctx.tenant_id,
            Asset.id == asset_id,
            Asset.origin == AssetOrigin.CONVERTED.value,
        )
    )
    source = None
    if asset is not None and asset.upload_id is not None:
        source = await db.scalar(
            select(Asset).where(
                Asset.tenant_id == ctx.tenant_id,
                Asset.id == asset.upload_id,
                Asset.origin == AssetOrigin.UPLOADED.value,
            )
        )
    if asset is None or source is None:
        raise NotFoundError("Uploaded image not found in this creative's study.")
    await db.commit()
    return _attached(asset, source, await _convert(source, storage, settings))


def _attached(asset: Asset, source: Asset, converted: ConvertedImage) -> AttachedMedia:
    if asset.creative_id is None or asset.creative_version is None:
        raise ValueError(f"converted asset {asset.id} has no creative version")
    return AttachedMedia(
        creative_id=asset.creative_id,
        creative_version=asset.creative_version,
        asset_id=asset.id,
        source_asset_id=source.id,
        mime_type=asset.mime_type,
        width_px=asset.width_px,
        height_px=asset.height_px,
        size_bytes=asset.size_bytes,
        checksum_sha256=asset.checksum_sha256,
        source_mime_type=source.mime_type,
        source_width_px=source.width_px,
        source_height_px=source.height_px,
        jpeg_quality=converted.quality,
        adjustments=list(converted.adjustments),
    )
