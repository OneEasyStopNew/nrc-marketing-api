# What a video post format (NRC-9) takes on each channel. The limits are the channel's rule in
# the capability registry (NRC-31), so a Reel's type, duration and shape are stated once there.

from collections.abc import Mapping
from types import MappingProxyType
from typing import Final

from app.models.enums import Channel, PostFormat
from app.schemas.channel_capabilities import ContentType, FormatRule, Network
from app.services.channel_capabilities import RECORDS, format_rule

# The registry content type each video format is published as.
CONTENT_TYPE_BY_FORMAT: Final[Mapping[PostFormat, ContentType]] = MappingProxyType(
    {PostFormat.SHORT_VIDEO: ContentType.SHORT_VIDEO}
)


def video_rule(channel: Channel, post_format: PostFormat) -> FormatRule | None:
    # The registry rule a video of this format must meet on the channel; None for an image
    # format, or when the channel's record has no rule for it.
    content_type = CONTENT_TYPE_BY_FORMAT.get(post_format)
    record = RECORDS.get(Network(channel.value))
    if content_type is None or record is None:
        return None
    return format_rule(record, content_type)
