# TikTok creator accounts. Connector: NRC-35 (Login Kit connect, token refresh, publish client).
#
# Checked against Login Kit (OAuth v2) and Content Posting API v2 on 1 Dec 2026 (pages in
# `evidence`). Enabled content types are the ones app.services.tiktok_publishing builds and the
# fake TikTok tests prove; live posting still needs NRC-14 to route TikTok publications to it,
# a TikTok developer app with Direct Post, and TikTok's audit (until then every post is private).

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

VIDEO_MIME_TYPES: Final = ("video/mp4", "video/quicktime", "video/webm")
PHOTO_MIME_TYPES: Final = ("image/jpeg", "image/webp")
# TikTok writes "4 GB" and "20 MB"; the decimal reading is the stricter one.
MAX_VIDEO_BYTES: Final = 4_000_000_000
MAX_PHOTO_BYTES: Final = 20_000_000
MAX_PHOTOS: Final = 35
# "Developer uploads can be up to 10 minutes"; each creator's own limit comes from creator_info.
MAX_VIDEO_SECONDS: Final = 600
MIN_FRAME_RATE: Final = 23
MAX_FRAME_RATE: Final = 60
MIN_VIDEO_SIDE_PX: Final = 360
MAX_VIDEO_SIDE_PX: Final = 4096
MAX_PHOTO_SIDE_PX: Final = 1080
# UTF-16 code units, as TikTok counts them.
VIDEO_TITLE_MAX_CHARS: Final = 2200
PHOTO_TITLE_MAX_CHARS: Final = 90
PHOTO_DESCRIPTION_MAX_CHARS: Final = 4000

_VIDEO_NOTE: Final = (
    "Direct Post or send to the creator's inbox; file upload in chunks or pull from a verified "
    "URL. 23-60 fps, 360-4096 px a side. The creator's own maximum duration "
    "(creator_info max_video_post_duration_sec) is checked before each post."
)

RECORD: Final = CapabilityRecord(
    network=Network.TIKTOK,
    display_name="TikTok account",
    version="tiktok-v2-2026-12-01-nrc35",
    api_version="Login Kit OAuth v2, Content Posting API v2",
    verified_on=date(2026, 12, 1),
    account_types=("tiktok_creator",),
    scopes=("video.publish",),
    # The token endpoint requires code_verifier for mobile and desktop apps only. This is a
    # confidential server-side web client (client secret, hashed one-time state), and the Login
    # Kit for Web page documents no code_challenge, so the web flow does not send one.
    pkce=PkceSupport.OPTIONAL,
    access_expiry="Access token 2 h (expires_in); refresh token 180 days "
    "(refresh_expires_in), replaced on every refresh. Revoked on disconnect.",
    text_max_chars=VIDEO_TITLE_MAX_CHARS,
    # TikTok gives "around 15 posts per creator per day", varying per creator: not a fixed cap.
    daily_post_cap=None,
    formats=(
        FormatRule(content_type=ContentType.TEXT, support=Support.UNSUPPORTED, enabled=False),
        FormatRule(
            content_type=ContentType.IMAGE,
            support=Support.SUPPORTED,
            enabled=True,
            note="Photo post (media_type PHOTO), pulled from a verified URL prefix only. Title 90 "
            "and description 4,000 UTF-16 units; up to 1080p.",
            max_items=1,
            min_items=1,
            mime_types=PHOTO_MIME_TYPES,
            max_bytes=MAX_PHOTO_BYTES,
        ),
        FormatRule(
            content_type=ContentType.MULTI_IMAGE,
            support=Support.SUPPORTED,
            enabled=True,
            note="Photo post with several images and a chosen cover; verified URL prefix only.",
            max_items=MAX_PHOTOS,
            min_items=2,
            mime_types=PHOTO_MIME_TYPES,
            max_bytes=MAX_PHOTO_BYTES,
        ),
        FormatRule(
            content_type=ContentType.VIDEO,
            support=Support.SUPPORTED,
            enabled=True,
            note=_VIDEO_NOTE,
            max_items=1,
            min_items=1,
            mime_types=VIDEO_MIME_TYPES,
            max_bytes=MAX_VIDEO_BYTES,
            max_duration_seconds=MAX_VIDEO_SECONDS,
        ),
        FormatRule(
            content_type=ContentType.SHORT_VIDEO,
            support=Support.SUPPORTED,
            enabled=True,
            note="Every TikTok video; the same post and limits as video.",
            max_items=1,
            min_items=1,
            mime_types=VIDEO_MIME_TYPES,
            max_bytes=MAX_VIDEO_BYTES,
            max_duration_seconds=MAX_VIDEO_SECONDS,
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
        "Unaudited clients: every post is private (SELF_ONLY), the creator's account must be "
        "private, and at most 5 users may post in 24 h. Such posts never count as published.",
        "Direct Post must follow TikTok's content-sharing UX: creator nickname shown, no default "
        "privacy, interactions off by default, commercial-content disclosure, Music Usage "
        "Confirmation, preview and explicit consent. Part of the audit.",
        "Around 15 Direct Posts per creator per day, shared across all apps "
        "(spam_risk_too_many_posts); 6 init requests per minute and 30 status reads per minute "
        "per user token.",
        "Sending to the inbox (MEDIA_UPLOAD) needs video.upload too, allows 5 pending shares per "
        "24 h, and stays ACTION_REQUIRED until the creator posts it in TikTok.",
        "PULL_FROM_URL needs a verified domain or URL prefix, HTTPS, no redirects, reachable "
        "for one hour. Photos can only be pulled.",
        "Post ids come back only for public posts that passed moderation.",
        "Analytics (video.list scope) covers public videos only; not requested by this app yet.",
    ),
    connector_ticket="NRC-35",
    evidence=(
        "https://developers.tiktok.com/doc/login-kit-web",
        "https://developers.tiktok.com/doc/oauth-get-a-user-access-token",
        "https://developers.tiktok.com/docs/en/oauth-refresh-a-user-access-token",
        "https://developers.tiktok.com/docs/en/oauth-revoke-a-user-access-token",
        "https://developers.tiktok.com/doc/content-posting-api-get-started",
        "https://developers.tiktok.com/doc/content-posting-api-reference-query-creator-info",
        "https://developers.tiktok.com/doc/content-posting-api-reference-direct-post",
        "https://developers.tiktok.com/doc/content-posting-api-reference-upload-video",
        "https://developers.tiktok.com/doc/content-posting-api-reference-photo-post",
        "https://developers.tiktok.com/doc/content-posting-api-reference-get-video-status",
        "https://developers.tiktok.com/doc/content-posting-api-media-transfer-guide",
        "https://developers.tiktok.com/doc/content-sharing-guidelines",
    ),
)
