# What a video post format (NRC-9) takes on each channel. The limits are the channel's rule in
# the capability registry (NRC-31), so a Reel's type, duration and shape are stated once there.

from collections.abc import Mapping
from dataclasses import dataclass
from fractions import Fraction
from types import MappingProxyType
from typing import Final
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.access import TenantContext
from app.core.errors import AssetArchivedError, FieldValidationError, NotFoundError
from app.core.media_types import VIDEO_EXTENSIONS
from app.models import Asset, AssetArchiveEvent
from app.models.enums import FEED_VIDEO_ASPECT_RATIOS, ArchiveAction, Channel, PostFormat
from app.schemas.assets import AssetOrigin
from app.schemas.channel_capabilities import ContentType, FormatRule, Network
from app.services.channel_capabilities import RECORDS, format_rule, parse_aspect_ratio

VIDEO_FIELD: Final = "video_asset_id"
VIDEO_NOT_ACCEPTED: Final = "video_not_accepted"
_MS_PER_SECOND: Final = 1000
# How far a video's width:height may be from a named shape and still be that shape (1080x1350
# and 1080x1349 are both 4:5); the same 1% as a carousel's shared framing.
SHAPE_TOLERANCE: Final = Fraction(1, 100)
SHORT_VIDEO_ASPECT_RATIO: Final = "9:16"

# The registry content type each video format is published as.
CONTENT_TYPE_BY_FORMAT: Final[Mapping[PostFormat, ContentType]] = MappingProxyType(
    {
        PostFormat.SHORT_VIDEO: ContentType.SHORT_VIDEO,
        PostFormat.FEED_VIDEO: ContentType.VIDEO,
    }
)


def _is_shape(shape: Fraction, named: str) -> bool:
    target = parse_aspect_ratio(named)
    return abs(shape - target) <= target * SHAPE_TOLERANCE


def post_format_for_video(width_px: int, height_px: int) -> PostFormat | None:
    """The post format a video of this size is posted as: 9:16 is a short_video; 1:1, 4:5 and
    16:9 are a feed_video; any other shape (and a size that is not positive) is None, so the
    caller refuses it or keeps its own default. Shapes within 1% of a named one count."""
    if width_px <= 0 or height_px <= 0:
        return None
    shape = Fraction(width_px, height_px)
    if _is_shape(shape, SHORT_VIDEO_ASPECT_RATIO):
        return PostFormat.SHORT_VIDEO
    if any(_is_shape(shape, named) for named in FEED_VIDEO_ASPECT_RATIOS):
        return PostFormat.FEED_VIDEO
    return None


def video_rule(channel: Channel, post_format: PostFormat) -> FormatRule | None:
    # The registry rule a video of this format must meet on the channel; None for an image
    # format, or when the channel's record has no rule for it.
    content_type = CONTENT_TYPE_BY_FORMAT.get(post_format)
    record = RECORDS.get(Network(channel.value))
    if content_type is None or record is None:
        return None
    return format_rule(record, content_type)


@dataclass(frozen=True, slots=True)
class VideoChoice:
    # The uploaded video a save names for a version of this study, channel and format.
    asset_id: UUID
    study_id: UUID
    channel: Channel
    post_format: PostFormat


async def check_video_asset(db: AsyncSession, ctx: TenantContext, choice: VideoChoice) -> None:
    """Refuse a video a version of this format can't use.

    It must be an uploaded video of the creative's study that the caller can see, still in the
    library, and inside the channel's rule for the format (type, duration, width:height).

    Raises:
        NotFoundError: no such uploaded video in the study (another tenant's or study's, an
            image, a generated file).
        AssetArchivedError: the video was removed from the library.
        FieldValidationError: the channel does not take it (type video_not_accepted).
    """
    asset = await db.scalar(
        select(Asset).where(
            Asset.tenant_id == ctx.tenant_id,
            Asset.id == choice.asset_id,
            Asset.origin == AssetOrigin.UPLOADED.value,
            Asset.study_id == choice.study_id,
            Asset.study_id.in_(ctx.study_ids),
            Asset.mime_type.in_(tuple(VIDEO_EXTENSIONS)),
        )
    )
    if asset is None:
        raise NotFoundError("Uploaded video not found in this creative's study.")
    # The latest archive event decides, as app.services.assets.archived_states reads it.
    latest = await db.scalar(
        select(AssetArchiveEvent.action)
        .where(AssetArchiveEvent.tenant_id == ctx.tenant_id, AssetArchiveEvent.asset_id == asset.id)
        .order_by(AssetArchiveEvent.created_at.desc(), AssetArchiveEvent.id.desc())
        .limit(1)
    )
    if latest is ArchiveAction.ARCHIVED:
        raise AssetArchivedError()
    problem = video_problem(asset, video_rule(choice.channel, choice.post_format))
    if problem is not None:
        raise FieldValidationError(VIDEO_FIELD, problem, VIDEO_NOT_ACCEPTED)


def video_problem(asset: Asset, rule: FormatRule | None) -> str | None:
    # Why the channel's rule refuses this video, or None when it takes it.
    if rule is None:
        return "this channel takes no video for this post format"
    if asset.mime_type not in rule.mime_types:
        return f"the channel takes {', '.join(rule.mime_types)} for this post format"
    duration_ms = 0 if asset.duration_ms is None else asset.duration_ms
    shortest, longest = rule.min_duration_seconds, rule.max_duration_seconds
    if shortest is not None and duration_ms < shortest * _MS_PER_SECOND:
        return f"must be at least {shortest} seconds long"
    if longest is not None and duration_ms > longest * _MS_PER_SECOND:
        return f"must be at most {longest} seconds long"
    shape = Fraction(max(asset.width_px, 1), max(asset.height_px, 1))
    narrowest = None if rule.min_aspect_ratio is None else parse_aspect_ratio(rule.min_aspect_ratio)
    widest = None if rule.max_aspect_ratio is None else parse_aspect_ratio(rule.max_aspect_ratio)
    if (narrowest is not None and shape < narrowest) or (widest is not None and shape > widest):
        return f"width:height must be between {rule.min_aspect_ratio} and {rule.max_aspect_ratio}"
    # The video rule's range is only the widest and narrowest feed shape: 4:3 is inside it.
    if (
        rule.content_type is ContentType.VIDEO
        and post_format_for_video(asset.width_px, asset.height_px) is not PostFormat.FEED_VIDEO
    ):
        return f"width:height must be one of {', '.join(FEED_VIDEO_ASPECT_RATIOS)}"
    return None
