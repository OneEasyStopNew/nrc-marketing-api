# TikTok creator accounts. Connector: NRC-35 (replaces this baseline with its verified values).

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
from app.services.channel_capabilities.facebook import MB

RECORD: Final = CapabilityRecord(
    network=Network.TIKTOK,
    display_name="TikTok account",
    version="tiktok-v2-2026-12-01",
    api_version="Content Posting API v2",
    verified_on=date(2026, 12, 1),
    account_types=("tiktok_creator",),
    scopes=("video.publish",),
    # Required for mobile and desktop clients; this server-side web flow may use it anyway.
    pkce=PkceSupport.OPTIONAL,
    access_expiry="Access token 2 h; refresh token 180 days, rotated on every refresh.",
    text_max_chars=2200,
    daily_post_cap=None,
    formats=(
        FormatRule(content_type=ContentType.TEXT, support=Support.UNSUPPORTED, enabled=False),
        FormatRule(
            content_type=ContentType.IMAGE,
            support=Support.SUPPORTED,
            enabled=False,
            note="Photo post (media_type=PHOTO); title 90, description 4,000 characters.",
            max_items=1,
            mime_types=("image/jpeg", "image/webp"),
            max_bytes=20 * MB,
        ),
        FormatRule(
            content_type=ContentType.MULTI_IMAGE,
            support=Support.SUPPORTED,
            enabled=False,
            note="Photo post with several images.",
            max_items=35,
            mime_types=("image/jpeg", "image/webp"),
            max_bytes=20 * MB,
        ),
        FormatRule(
            content_type=ContentType.VIDEO,
            support=Support.SUPPORTED,
            enabled=False,
            note="Per-creator maximum duration: creator_info max_video_post_duration_sec.",
            max_items=1,
            mime_types=("video/mp4", "video/webm", "video/quicktime"),
            max_bytes=4096 * MB,
            max_duration_seconds=600,
        ),
        FormatRule(
            content_type=ContentType.SHORT_VIDEO,
            support=Support.SUPPORTED,
            enabled=False,
            note="Every TikTok video; same limits as video.",
            max_items=1,
            mime_types=("video/mp4", "video/webm", "video/quicktime"),
            max_bytes=4096 * MB,
            max_duration_seconds=600,
        ),
        FormatRule(content_type=ContentType.STORY, support=Support.UNSUPPORTED, enabled=False),
        FormatRule(content_type=ContentType.LINK, support=Support.UNSUPPORTED, enabled=False),
    ),
    operations=Operations(
        schedule=Support.UNSUPPORTED,
        update=Support.UNSUPPORTED,
        delete=Support.UNSUPPORTED,
        analytics=Support.SUPPORTED,
    ),
    restrictions=(
        "Unaudited clients post only private (SELF_ONLY) content, to accounts that are private, "
        "for at most 5 users per 24 h; the content-sharing UX guidelines are part of the audit.",
        "About 15 posts per creator per day, shared across all apps; 6 posting requests per "
        "minute per user token.",
        "PULL_FROM_URL needs a verified domain or URL prefix.",
        "Analytics (video.list scope) covers public videos only.",
    ),
    connector_ticket="NRC-35",
    evidence=(
        "https://developers.tiktok.com/doc/content-posting-api-get-started",
        "https://developers.tiktok.com/doc/content-posting-api-reference-direct-post",
        "https://developers.tiktok.com/doc/content-posting-api-reference-photo-post",
        "https://developers.tiktok.com/doc/content-posting-api-media-transfer-guide",
        "https://developers.tiktok.com/doc/content-sharing-guidelines",
        "https://developers.tiktok.com/doc/oauth-user-access-token-management",
        "https://developers.tiktok.com/doc/tiktok-api-v2-video-list",
    ),
)
