# Instagram professional accounts. Connector: NRC-13 (connect), NRC-15 / NRC-32 (publish).

from datetime import date
from typing import Final

from app.schemas.channel_capabilities import (
    CapabilityRecord,
    ContentType,
    FormatRule,
    Network,
    Operations,
    PkceSupport,
    Support,
)
from app.services.channel_capabilities.facebook import MB, META_CAPABILITY_VERSION
from app.services.meta_graph import INSTAGRAM_SCOPES

RECORD: Final = CapabilityRecord(
    network=Network.INSTAGRAM,
    display_name="Instagram professional account",
    version=META_CAPABILITY_VERSION,
    api_version="Graph API v26.0 (Instagram API with Facebook Login)",
    verified_on=date(2026, 12, 1),
    account_types=("instagram_business", "instagram_creator"),
    scopes=INSTAGRAM_SCOPES,
    pkce=PkceSupport.NOT_DOCUMENTED,
    access_expiry="Publishes with the linked Facebook Page's token (see facebook).",
    text_max_chars=2200,
    daily_post_cap=100,
    formats=(
        FormatRule(
            content_type=ContentType.TEXT,
            support=Support.UNSUPPORTED,
            enabled=False,
            note="Every Instagram post needs media.",
        ),
        FormatRule(
            content_type=ContentType.IMAGE,
            support=Support.SUPPORTED,
            enabled=False,
            note="Feed image. Built by NRC-15.",
            max_items=1,
            mime_types=("image/jpeg",),
            max_bytes=8 * MB,
            min_aspect_ratio="4:5",
            max_aspect_ratio="1.91:1",
        ),
        FormatRule(
            content_type=ContentType.MULTI_IMAGE,
            support=Support.SUPPORTED,
            enabled=False,
            note="Carousel of images and/or videos; cropped to the first item's ratio. NRC-32.",
            min_items=2,
            max_items=20,
            mime_types=("image/jpeg",),
            max_bytes=8 * MB,
        ),
        FormatRule(
            content_type=ContentType.VIDEO,
            support=Support.SUPPORTED,
            enabled=False,
            note="Feed video is published as a Reel (share_to_feed). NRC-32.",
            mime_types=("video/mp4", "video/quicktime"),
            max_bytes=300 * MB,
            min_duration_seconds=3,
            max_duration_seconds=900,
        ),
        FormatRule(
            content_type=ContentType.SHORT_VIDEO,
            support=Support.SUPPORTED,
            enabled=False,
            note="Reels: 9:16 recommended, 23-60 fps. NRC-32.",
            max_items=1,
            mime_types=("video/mp4", "video/quicktime"),
            max_bytes=300 * MB,
            min_duration_seconds=3,
            max_duration_seconds=900,
            min_aspect_ratio="0.01:1",
            max_aspect_ratio="10:1",
        ),
        FormatRule(
            content_type=ContentType.STORY,
            support=Support.SUPPORTED,
            enabled=False,
            note="Image JPEG 8 MB; video 3-60 s, 100 MB. NRC-32.",
            max_items=1,
            min_duration_seconds=3,
            max_duration_seconds=60,
            max_bytes=100 * MB,
        ),
        FormatRule(
            content_type=ContentType.LINK,
            support=Support.UNSUPPORTED,
            enabled=False,
            note="No link parameter; links in captions are not clickable.",
        ),
    ),
    operations=Operations(
        schedule=Support.UNSUPPORTED,
        update=Support.RESTRICTED,
        delete=Support.SUPPORTED,
        analytics=Support.SUPPORTED,
    ),
    restrictions=(
        "Meta App Review and Advanced Access, as for Facebook Pages.",
        "Account must be a professional (business or creator) account linked to a Page.",
        "Cap: 100 API-published posts per 24 h (the carousel section of the same page says 50; "
        "read content_publishing_limit per account before publishing).",
        "No native scheduling: the NRC-14 scheduler holds the post. Update covers only "
        "comment_enabled. Delete needs instagram_manage_contents (not requested yet).",
    ),
    connector_ticket="NRC-15",
    evidence=(
        "https://developers.facebook.com/docs/instagram-platform/content-publishing/",
        "https://developers.facebook.com/docs/instagram-platform/instagram-graph-api/reference/ig-user/media",
        "https://developers.facebook.com/docs/instagram-platform/reference/instagram-media",
        "https://developers.facebook.com/blog/post/2025/12/03/instragram-api-updates/",
    ),
)
