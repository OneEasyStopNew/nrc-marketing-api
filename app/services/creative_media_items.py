"""The ordered images of a carousel or multi-photo post (NRC-32).

A feed_image version on a network that publishes multi_image (Instagram carousels, Facebook
multi-photo posts) may list 2 or more images in the order they are shown. The list is stored as
revisions (creative_media_items, insert only): setting it writes the whole list again, and the
highest revision is the list now. The approval manifest lists exactly these images, so
reordering, adding or removing one makes an approval of the version stale (ASSET_CHANGED), and
each image needs its own validated image run before the version can be approved.

Which images a version may list: its own (generated for it, or an upload's Instagram copy
attached to it with POST /creatives/{id}/media) or, on a network that takes uploads as they are
(Facebook), an uploaded image of the creative's study. Instagram takes only images this service
encoded, as at publishing (MEDIA_NOT_INSTAGRAM_READY). Archived files can't be listed.
"""

from collections.abc import Sequence
from datetime import datetime
from typing import Final
from uuid import UUID

from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.access import TenantContext
from app.core.errors import (
    AssetArchivedError,
    MediaItemsNotSupportedError,
    NotFoundError,
    VersionConflictError,
)
from app.core.media_types import IMAGE_EXTENSIONS
from app.models import Asset, Creative, CreativeMediaItem, CreativeVersion
from app.models.enums import Channel
from app.schemas.assets import AssetOrigin
from app.schemas.creatives import MediaItemsRead, MediaItemsSet
from app.services.approval_placement import item_count_refusal, multi_image_rule
from app.services.assets import archived_states, lock_archive_state
from app.services.creatives import visible_to

# Networks that take an upload as it was uploaded; Instagram needs this service's JPEG copy.
_UPLOADS_AS_IS: Final = frozenset({Channel.FACEBOOK})


async def get_media_items(
    db: AsyncSession, ctx: TenantContext, creative_id: UUID, version: int | None
) -> MediaItemsRead:
    """The image list of a version (default: the current one); empty when it has none.

    Raises:
        NotFoundError: no such creative or version visible to the caller.
    """
    current = await db.scalar(
        select(Creative.current_version).where(*visible_to(ctx), Creative.id == creative_id)
    )
    if current is None:
        raise NotFoundError("Creative not found.")
    wanted = current if version is None else version
    exists = await db.scalar(
        select(CreativeVersion.id).where(
            CreativeVersion.tenant_id == ctx.tenant_id,
            CreativeVersion.creative_id == creative_id,
            CreativeVersion.version == wanted,
        )
    )
    if exists is None:
        raise NotFoundError("Creative version not found.")
    return await _read(db, ctx.tenant_id, creative_id, wanted)


async def set_media_items(
    db: AsyncSession,
    ctx: TenantContext,
    creative_id: UUID,
    expected_version: int,
    body: MediaItemsSet,
) -> MediaItemsRead:
    """Make body.asset_ids, in that order, the image list of the creative's current version.
    The same list as now changes nothing (no new revision).

    Raises:
        NotFoundError: no such creative, or an image the version can't list (another tenant's,
            study's or version's, not an image, or an upload on Instagram).
        VersionConflictError: expected_version is not the current version (details has it).
        MediaItemsNotSupportedError: not a feed image on a network with multi-image posts, too
            many images for it, or an image type it does not take.
        AssetArchivedError: an image was removed from the library.
    """
    # Locked until commit: an approval or a dispatch of this creative waits for the new list,
    # and an edit can't make another version current in between.
    row = (
        await db.execute(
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
            .with_for_update(of=Creative)
        )
    ).one_or_none()
    if row is None:
        raise NotFoundError("Creative not found.")
    if row.current_version != expected_version:
        raise VersionConflictError(details={"current_version": row.current_version})
    rule = multi_image_rule(row.channel, row.post_format)
    if rule is None:
        raise MediaItemsNotSupportedError(
            details={
                "reason": "POST_FORMAT",
                "channel": row.channel.value,
                "post_format": row.post_format.value,
            }
        )
    count_refusal = item_count_refusal(rule, len(body.asset_ids))
    if count_refusal is not None:
        raise MediaItemsNotSupportedError(details={"reason": "MEDIA_ITEM_COUNT", **count_refusal})
    assets = await _listable(
        db, ctx, creative_id, expected_version, row.study_id, row.channel, body
    )
    for position, asset_id in enumerate(body.asset_ids):
        mime_type = assets[asset_id].mime_type
        if mime_type not in rule.mime_types:
            raise MediaItemsNotSupportedError(
                details={
                    "reason": "MEDIA_TYPE_MISMATCH",
                    "position": position,
                    "mime_type": mime_type,
                }
            )
    # After the creative lock, as archiving never takes it: an archive of one of these images
    # either committed first (refused here) or waits and then sees this list as a use.
    await lock_archive_state(db, body.asset_ids)
    if await archived_states(db, ctx.tenant_id, list(body.asset_ids)):
        raise AssetArchivedError()
    now = await _read(db, ctx.tenant_id, creative_id, expected_version)
    if now.asset_ids == body.asset_ids:
        await db.commit()
        return now
    revision = now.revision + 1
    db.add_all(
        CreativeMediaItem(
            tenant_id=ctx.tenant_id,
            creative_id=creative_id,
            creative_version=expected_version,
            revision=revision,
            position=position,
            asset_id=asset_id,
            created_by=ctx.principal.sub,
        )
        for position, asset_id in enumerate(body.asset_ids)
    )
    await db.flush()
    saved = await _read(db, ctx.tenant_id, creative_id, expected_version)
    await db.commit()
    return saved


async def _listable(
    db: AsyncSession,
    ctx: TenantContext,
    creative_id: UUID,
    version: int,
    study_id: UUID,
    channel: Channel,
    body: MediaItemsSet,
) -> dict[UUID, Asset]:
    # Each image the version may list, by id; anything else looks like "not found".
    own = and_(
        Asset.origin.in_((AssetOrigin.GENERATED.value, AssetOrigin.CONVERTED.value)),
        Asset.creative_id == creative_id,
        Asset.creative_version == version,
    )
    allowed = [own]
    if channel in _UPLOADS_AS_IS:
        allowed.append(
            and_(
                Asset.origin == AssetOrigin.UPLOADED.value,
                Asset.study_id == study_id,
                Asset.study_id.in_(ctx.study_ids),
            )
        )
    found = {
        asset.id: asset
        for asset in await db.scalars(
            select(Asset).where(
                Asset.tenant_id == ctx.tenant_id,
                Asset.id.in_(body.asset_ids),
                Asset.mime_type.in_(tuple(IMAGE_EXTENSIONS)),
                or_(*allowed),
            )
        )
    }
    missing = [str(asset_id) for asset_id in body.asset_ids if asset_id not in found]
    if missing:
        raise NotFoundError("Image not found for this version.", details={"asset_ids": missing})
    return found


async def _read(
    db: AsyncSession, tenant_id: UUID, creative_id: UUID, version: int
) -> MediaItemsRead:
    revision = await db.scalar(
        select(func.max(CreativeMediaItem.revision)).where(
            CreativeMediaItem.tenant_id == tenant_id,
            CreativeMediaItem.creative_id == creative_id,
            CreativeMediaItem.creative_version == version,
        )
    )
    items: Sequence[CreativeMediaItem] = []
    if revision is not None:
        items = list(
            await db.scalars(
                select(CreativeMediaItem)
                .where(
                    CreativeMediaItem.tenant_id == tenant_id,
                    CreativeMediaItem.creative_id == creative_id,
                    CreativeMediaItem.creative_version == version,
                    CreativeMediaItem.revision == revision,
                )
                .order_by(CreativeMediaItem.position)
            )
        )
    set_at: datetime | None = items[0].created_at if items else None
    return MediaItemsRead(
        creative_id=creative_id,
        creative_version=version,
        revision=revision or 0,
        asset_ids=[item.asset_id for item in items],
        set_by=items[0].created_by if items else None,
        set_at=set_at,
    )
