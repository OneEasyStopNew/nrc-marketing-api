# Threads profiles. Connector: NRC-34 (replaces this baseline with its verified values).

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
    network=Network.THREADS,
    display_name="Threads profile",
    version="threads-v1.0-2026-12-01",
    api_version="Threads API v1.0",
    verified_on=date(2026, 12, 1),
    account_types=("threads_profile",),
    scopes=("threads_basic", "threads_content_publish"),
    pkce=PkceSupport.NOT_DOCUMENTED,
    access_expiry="Short-lived 1 h; long-lived 60 days, refreshed with th_refresh_token once "
    "at least 24 h old (each refresh restarts the 60 days).",
    text_max_chars=500,
    daily_post_cap=250,
    formats=(
        FormatRule(content_type=ContentType.TEXT, support=Support.SUPPORTED, enabled=False),
        FormatRule(
            content_type=ContentType.IMAGE,
            support=Support.SUPPORTED,
            enabled=False,
            max_items=1,
            mime_types=("image/jpeg", "image/png"),
            max_bytes=8 * MB,
            max_aspect_ratio="10:1",
        ),
        FormatRule(
            content_type=ContentType.MULTI_IMAGE,
            support=Support.SUPPORTED,
            enabled=False,
            note="Carousel of images and/or videos; counts as one post.",
            min_items=2,
            max_items=20,
        ),
        FormatRule(
            content_type=ContentType.VIDEO,
            support=Support.SUPPORTED,
            enabled=False,
            mime_types=("video/mp4", "video/quicktime"),
            max_bytes=1024 * MB,
            max_duration_seconds=300,
            min_aspect_ratio="0.01:1",
            max_aspect_ratio="10:1",
        ),
        FormatRule(
            content_type=ContentType.SHORT_VIDEO,
            support=Support.SUPPORTED,
            enabled=False,
            note="No separate type: a vertical video post.",
            max_duration_seconds=300,
        ),
        FormatRule(content_type=ContentType.STORY, support=Support.UNSUPPORTED, enabled=False),
        FormatRule(
            content_type=ContentType.LINK,
            support=Support.SUPPORTED,
            enabled=False,
            note="link_attachment on text posts; at most 5 links per post.",
        ),
    ),
    operations=Operations(
        schedule=Support.UNSUPPORTED,
        update=Support.UNSUPPORTED,
        delete=Support.SUPPORTED,
        analytics=Support.SUPPORTED,
    ),
    restrictions=(
        "Without Advanced Access for threads_content_publish the app posts only for Threads "
        "testers.",
        "Caps per 24 h: 250 posts, 1,000 replies, 100 deletions. Delete needs threads_delete; "
        "insights need threads_manage_insights.",
        "Text length counts emoji by UTF-8 bytes. Wait about 30 s between container and publish.",
    ),
    connector_ticket="NRC-34",
    evidence=(
        "https://developers.facebook.com/docs/threads/posts",
        "https://developers.facebook.com/docs/threads/overview",
        "https://developers.facebook.com/docs/threads/get-started/long-lived-tokens",
        "https://developers.facebook.com/docs/threads/insights",
    ),
)
