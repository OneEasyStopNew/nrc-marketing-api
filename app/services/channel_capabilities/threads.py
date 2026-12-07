# Threads profiles. Connector: NRC-34 (connect, token refresh and the publish client).
#
# Checked against Threads API v1.0 on 1 Dec 2026 (pages in `evidence`). Enabled content types are
# the ones app.services.threads_publishing builds and the fake Threads tests prove; live posting
# still needs NRC-14 to route Threads publications to it and Advanced Access for
# threads_content_publish (until then only Threads testers of the app can be published to).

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

IMAGE_MIME_TYPES: Final = ("image/jpeg", "image/png")
VIDEO_MIME_TYPES: Final = ("video/mp4", "video/quicktime")
CAROUSEL_MIN_ITEMS: Final = 2
CAROUSEL_MAX_ITEMS: Final = 20
TEXT_MAX_CHARS: Final = 500

RECORD: Final = CapabilityRecord(
    network=Network.THREADS,
    display_name="Threads profile",
    version="threads-v1.0-2026-12-01-nrc34",
    api_version="Threads API v1.0",
    verified_on=date(2026, 12, 1),
    account_types=("threads_profile",),
    scopes=("threads_basic", "threads_content_publish"),
    pkce=PkceSupport.NOT_DOCUMENTED,
    access_expiry="Short-lived 1 h; long-lived 60 days, refreshed with th_refresh_token once "
    "at least 24 h old (each refresh restarts the 60 days). The permission grant lasts 90 days "
    "and a refresh extends it only for public profiles.",
    text_max_chars=TEXT_MAX_CHARS,
    daily_post_cap=250,
    formats=(
        FormatRule(
            content_type=ContentType.TEXT,
            support=Support.SUPPORTED,
            enabled=True,
            note="Up to 500 characters; emoji count as their UTF-8 bytes.",
        ),
        FormatRule(
            content_type=ContentType.IMAGE,
            support=Support.SUPPORTED,
            enabled=True,
            max_items=1,
            mime_types=IMAGE_MIME_TYPES,
            max_bytes=8 * MB,
            max_aspect_ratio="10:1",
            note="Threads downloads image_url from a public URL; min width 320 (scaled up).",
        ),
        FormatRule(
            content_type=ContentType.MULTI_IMAGE,
            support=Support.SUPPORTED,
            enabled=True,
            note="Carousel of images and/or videos; counts as one post.",
            min_items=CAROUSEL_MIN_ITEMS,
            max_items=CAROUSEL_MAX_ITEMS,
        ),
        FormatRule(
            content_type=ContentType.VIDEO,
            support=Support.SUPPORTED,
            enabled=True,
            max_items=1,
            mime_types=VIDEO_MIME_TYPES,
            max_bytes=1024 * MB,
            max_duration_seconds=300,
            min_aspect_ratio="0.01:1",
            max_aspect_ratio="10:1",
            note="H.264/HEVC, 23-60 fps, max 1920 px wide; Threads downloads video_url while it "
            "processes the container.",
        ),
        FormatRule(
            content_type=ContentType.SHORT_VIDEO,
            support=Support.SUPPORTED,
            enabled=False,
            note="No separate type: publish a vertical video as VIDEO.",
            max_duration_seconds=300,
        ),
        FormatRule(content_type=ContentType.STORY, support=Support.UNSUPPORTED, enabled=False),
        FormatRule(
            content_type=ContentType.LINK,
            support=Support.SUPPORTED,
            enabled=True,
            note="link_attachment on text posts; at most 5 distinct links per post.",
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
        "insights need threads_manage_insights (this app requests neither).",
        "Container then publish: wait about 30 s, check status at most once a minute for 5 min; "
        "an unpublished container expires after 24 h.",
        "The AI label (is_made_with_ai) goes on the post, never on a carousel item.",
        "No native scheduling: the NRC-14 scheduler holds the post.",
    ),
    connector_ticket="NRC-34",
    evidence=(
        "https://developers.facebook.com/documentation/threads/posts",
        "https://developers.facebook.com/documentation/threads/overview",
        "https://developers.facebook.com/documentation/threads/troubleshooting",
        "https://developers.facebook.com/documentation/threads/reference/publishing",
        "https://developers.facebook.com/documentation/threads/get-started/"
        "get-access-tokens-and-permissions",
        "https://developers.facebook.com/documentation/threads/get-started/long-lived-tokens",
        "https://developers.facebook.com/documentation/threads/reference/debug",
        "https://developers.facebook.com/docs/threads/insights",
    ),
)
