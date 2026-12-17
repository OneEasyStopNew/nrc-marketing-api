# Which post format a client's upload gets (NRC-40). Firoz: a 9:16 video is a Reel (short_video);
# the other shapes (1:1, 4:5, 16:9) keep feed_image until the feed video formats exist.

from collections.abc import Sequence
from fractions import Fraction

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.access import TenantContext
from app.models import Asset
from app.models.enums import Channel, PostFormat, format_spec
from app.models.validation_only import MediaKind
from app.services.channel_capabilities import parse_aspect_ratio
from app.services.validation_only.ports import MediaInput
from app.services.video_formats import video_rule

# The formats a client may name for a video upload; any other format is kept as asked.
_VIDEO_UPLOAD_FORMATS = frozenset({PostFormat.FEED_IMAGE, PostFormat.SHORT_VIDEO})


def video_post_format(channel: Channel, width_px: int, height_px: int) -> PostFormat:
    """The post format of a client's video, from its shape on the channel.

    The one place that maps a video's shape to its format: when the feed video formats land,
    the non-9:16 branch is the only line to change.
    """
    rule = video_rule(channel, PostFormat.SHORT_VIDEO)
    if rule is None or format_spec(channel, PostFormat.SHORT_VIDEO) is None:
        return PostFormat.FEED_IMAGE
    if rule.min_aspect_ratio is None or rule.max_aspect_ratio is None:
        return PostFormat.FEED_IMAGE
    shape = Fraction(max(width_px, 1), max(height_px, 1))
    narrowest = parse_aspect_ratio(rule.min_aspect_ratio)
    widest = parse_aspect_ratio(rule.max_aspect_ratio)
    return PostFormat.SHORT_VIDEO if narrowest <= shape <= widest else PostFormat.FEED_IMAGE


async def post_format_for_media(
    db: AsyncSession,
    ctx: TenantContext,
    channel: Channel,
    requested: PostFormat,
    media: Sequence[MediaInput],
) -> PostFormat:
    """The format a new version of this media gets. Only new versions call this; a stored
    version's format is never recomputed.

    The shape is the upload's stored probe (the asset's width and height, set when its upload
    passed inspection), so it is known here and nothing is guessed.
    """
    if requested not in _VIDEO_UPLOAD_FORMATS:
        return requested
    video = next((item for item in media if item.kind is MediaKind.VIDEO), None)
    if video is None:
        # A Reel needs its video: a version with none (a replacement) is a feed post again.
        return PostFormat.FEED_IMAGE if requested is PostFormat.SHORT_VIDEO else requested
    shape = (
        await db.execute(
            select(Asset.width_px, Asset.height_px).where(
                Asset.tenant_id == ctx.tenant_id, Asset.id == video.asset_id
            )
        )
    ).one()
    return video_post_format(channel, shape.width_px, shape.height_px)
