# The account-list summary for LinkedIn accounts (NRC-36). The full matrix, limits and evidence
# are the registry record (app/services/channel_capabilities/linkedin.py); this module stays
# free of the LinkedIn services so the shared account listing (NRC-13) can import it.

from types import MappingProxyType
from typing import Final

from app.models.channel_accounts import AccountChannel
from app.models.enums import PostFormat
from app.schemas.channel_accounts import ChannelCapabilities
from app.services.channel_capabilities.linkedin import IMAGE_TYPES, RECORD

CAPABILITIES: Final = MappingProxyType(
    {
        AccountChannel.LINKEDIN: ChannelCapabilities(
            version=RECORD.version,
            text_only=True,
            requires_media=False,
            image=True,
            # The publisher can upload video, but the app has no video media yet (NRC-3).
            video=False,
            formats=[PostFormat.FEED_IMAGE],
            image_mime_types=list(IMAGE_TYPES),
            max_image_bytes=None,
            min_aspect_ratio=None,
            max_aspect_ratio=None,
            caption_max_chars=RECORD.text_max_chars,
            # The Posts API publishes immediately; scheduling is the app's own (NRC-14).
            schedule=False,
            delete=False,
        )
    }
)
