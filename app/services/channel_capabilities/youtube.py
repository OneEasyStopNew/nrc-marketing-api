# YouTube channels. Connector: NRC-37 (replaces this baseline with its verified values).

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
    network=Network.YOUTUBE,
    display_name="YouTube channel",
    version="youtube-v3-2026-12-01",
    api_version="YouTube Data API v3",
    verified_on=date(2026, 12, 1),
    account_types=("youtube_channel",),
    scopes=("https://www.googleapis.com/auth/youtube.upload",),
    pkce=PkceSupport.NOT_DOCUMENTED,
    access_expiry="Access token about 1 h; refresh token (access_type=offline) until revoked, "
    "unused for 6 months, or 7 days while the Google project is in Testing.",
    text_max_chars=5000,
    daily_post_cap=None,
    formats=(
        FormatRule(
            content_type=ContentType.TEXT,
            support=Support.RESTRICTED,
            enabled=False,
            note="Community posts: pilot for select partners since 16 Nov 2026.",
        ),
        FormatRule(
            content_type=ContentType.IMAGE,
            support=Support.RESTRICTED,
            enabled=False,
            note="Community posts only (partner pilot).",
        ),
        FormatRule(
            content_type=ContentType.MULTI_IMAGE, support=Support.UNSUPPORTED, enabled=False
        ),
        FormatRule(
            content_type=ContentType.VIDEO,
            support=Support.SUPPORTED,
            enabled=False,
            note="videos.insert; title 100 characters, description 5,000 bytes.",
            max_items=1,
            mime_types=("video/*", "application/octet-stream"),
            max_bytes=256 * 1024 * MB,
        ),
        FormatRule(
            content_type=ContentType.SHORT_VIDEO,
            support=Support.SUPPORTED,
            enabled=False,
            note="No separate endpoint: square or vertical uploads up to 3 minutes become Shorts.",
            max_items=1,
            max_duration_seconds=180,
            min_aspect_ratio="9:16",
            max_aspect_ratio="1:1",
        ),
        FormatRule(content_type=ContentType.STORY, support=Support.UNSUPPORTED, enabled=False),
        FormatRule(content_type=ContentType.LINK, support=Support.UNSUPPORTED, enabled=False),
    ),
    operations=Operations(
        schedule=Support.SUPPORTED,
        update=Support.SUPPORTED,
        delete=Support.SUPPORTED,
        analytics=Support.SUPPORTED,
    ),
    restrictions=(
        "Quota: 100 videos.insert calls per day by default; 10,000 units for other calls.",
        "Scheduling (status.publishAt) works only for private videos never published before.",
        "Since 16 Nov 2026 paidProductPlacementDetails.hasPaidProductPlacement must be set on "
        "insert and update.",
        "Analytics use the separate YouTube Analytics API (not checked yet).",
    ),
    connector_ticket="NRC-37",
    evidence=(
        "https://developers.google.com/youtube/v3/docs/videos/insert",
        "https://developers.google.com/youtube/v3/docs/videos",
        "https://developers.google.com/youtube/v3/getting-started",
        "https://developers.google.com/youtube/v3/revision_history",
        "https://developers.google.com/identity/protocols/oauth2/web-server",
        "https://support.google.com/youtube/answer/15424877",
    ),
)
