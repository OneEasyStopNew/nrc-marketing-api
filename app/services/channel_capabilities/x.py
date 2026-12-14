# X (formerly Twitter) accounts, checked against X API v2 on 10 Dec 2026 (pages in `evidence`).
# Connector: NRC-71 (OAuth 2.0 with PKCE, token refresh and revoke, app.services.x_publishing).
# Enabled content types are the ones that publisher builds and the fake X tests prove: text, and
# text with one JPEG or PNG. X still waits for platform approval (WAITING_FOR_PLATFORM_APPROVAL)
# until NRC's X app has API access, and NRC-14 does not route X publications yet.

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

IMAGE_MIME_TYPES: Final = ("image/jpeg", "image/png", "image/gif", "image/webp")
# What NRC-71 sends: one still image through the one-request media upload.
UPLOAD_IMAGE_MIME_TYPES: Final = ("image/jpeg", "image/png")
VIDEO_MIME_TYPES: Final = ("video/mp4",)
# Accounts without X Premium; Premium accounts can post longer text.
TEXT_MAX_CHARS: Final = 280
IMAGE_MAX_BYTES: Final = 5 * MB
IMAGES_MAX_ITEMS: Final = 20

RECORD: Final = CapabilityRecord(
    network=Network.X,
    display_name="X account",
    version="x-api-v2-2026-12-10-nrc71",
    api_version="X API v2",
    verified_on=date(2026, 12, 10),
    account_types=("x_user",),
    scopes=("tweet.read", "tweet.write", "users.read", "media.write", "offline.access"),
    # X's authorization code flow requires code_challenge; NRC-71 always sends S256.
    pkce=PkceSupport.REQUIRED,
    access_expiry="OAuth 2.0 user access token lasts 2 h; offline.access issues a refresh token "
    "so the app renews it without asking the user again.",
    text_max_chars=TEXT_MAX_CHARS,
    daily_post_cap=None,
    formats=(
        FormatRule(
            content_type=ContentType.TEXT,
            support=Support.SUPPORTED,
            enabled=True,
            note="Up to 280 characters unless the account has X Premium; a link counts as 23 and "
            "CJK characters and emoji count as 2. Longer text is refused, never shortened.",
        ),
        FormatRule(
            content_type=ContentType.IMAGE,
            support=Support.SUPPORTED,
            enabled=True,
            max_items=1,
            mime_types=UPLOAD_IMAGE_MIME_TYPES,
            max_bytes=IMAGE_MAX_BYTES,
            note="Text plus one JPEG or PNG (NRC-71). X also takes GIF and WEBP, and an animated "
            "GIF up to 15 MB through the chunked upload; those are not built.",
        ),
        FormatRule(
            content_type=ContentType.MULTI_IMAGE,
            support=Support.SUPPORTED,
            enabled=False,
            min_items=2,
            max_items=IMAGES_MAX_ITEMS,
            mime_types=IMAGE_MIME_TYPES,
            max_bytes=IMAGE_MAX_BYTES,
            note="X allows up to 20 photos per post; not planned for NRC-71's first release.",
        ),
        FormatRule(
            content_type=ContentType.VIDEO,
            support=Support.SUPPORTED,
            enabled=False,
            max_items=1,
            mime_types=VIDEO_MIME_TYPES,
            max_bytes=512 * MB,
            max_duration_seconds=20 * 60,
            min_aspect_ratio="1:3",
            max_aspect_ratio="3:1",
            note="0.5 s to 20 min for standard accounts (Premium: up to 6 h, 16 GB); H.264 High "
            "Profile, AAC, at most 1280x1024 and 60 fps.",
        ),
        FormatRule(
            content_type=ContentType.SHORT_VIDEO,
            support=Support.SUPPORTED,
            enabled=False,
            note="No separate type: publish a vertical video as VIDEO.",
        ),
        FormatRule(content_type=ContentType.STORY, support=Support.UNSUPPORTED, enabled=False),
        FormatRule(
            content_type=ContentType.LINK,
            support=Support.SUPPORTED,
            enabled=False,
            note="Links go in the post text and are shortened with t.co (23 characters).",
        ),
    ),
    operations=Operations(
        schedule=Support.UNSUPPORTED,
        update=Support.UNSUPPORTED,
        delete=Support.SUPPORTED,
        analytics=Support.SUPPORTED,
    ),
    restrictions=(
        "Needs an X developer account and app (console.x.com) with OAuth 2.0 credentials; API "
        "use is billed pay-per-use. Until that is approved, no X account can be connected or "
        "published to.",
        "POST /2/tweets: 100 requests per 15 min per user and 10,000 per 24 h per app. DELETE: "
        "50 per 15 min per user.",
        "Media is uploaded first (POST /2/media/upload) and attached by media_ids.",
        "No native scheduling: the NRC-14 scheduler holds the post.",
    ),
    connector_ticket="NRC-71",
    evidence=(
        "https://docs.x.com/x-api/posts/create-post",
        "https://docs.x.com/x-api/media/quickstart/best-practices",
        "https://docs.x.com/resources/fundamentals/authentication/oauth-2-0/authorization-code",
        "https://docs.x.com/x-api/fundamentals/rate-limits",
        "https://docs.x.com/x-api/getting-started/getting-access",
    ),
)
