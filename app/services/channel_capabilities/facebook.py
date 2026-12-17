# Facebook Pages. Connector: NRC-13 (connect), NRC-14 (publish), NRC-32 (multi-photo posts,
# Page Stories).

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
from app.services.meta_graph import FACEBOOK_SCOPES

# Equal to app.services.channel_accounts.CAPABILITY_VERSIONS[facebook] (tests/
# test_channel_capabilities.py checks it): Facebook accounts store that value when they connect,
# so the two move together. Instagram has its own (instagram.py).
META_CAPABILITY_VERSION: Final = "meta-v26.0-2026-12-17"
MB: Final = 1024 * 1024
# Multi-photo size this app sends: Meta states no maximum; one photo is a photo post.
MULTI_PHOTO_MIN_ITEMS: Final = 2
MULTI_PHOTO_MAX_ITEMS: Final = 10

RECORD: Final = CapabilityRecord(
    network=Network.FACEBOOK,
    display_name="Facebook Page",
    version=META_CAPABILITY_VERSION,
    api_version="Graph API v26.0",
    verified_on=date(2026, 12, 17),
    account_types=("facebook_page",),
    scopes=FACEBOOK_SCOPES,
    pkce=PkceSupport.NOT_DOCUMENTED,
    access_expiry="Long-lived user token about 60 days, no refresh token; Page tokens made "
    "from it have no expiry but can be invalidated (password change, removed task).",
    text_max_chars=None,
    daily_post_cap=None,
    formats=(
        FormatRule(
            content_type=ContentType.TEXT,
            support=Support.SUPPORTED,
            enabled=True,
            note="message on /{page}/feed. Built by NRC-14.",
        ),
        FormatRule(
            content_type=ContentType.IMAGE,
            support=Support.SUPPORTED,
            enabled=True,
            note="/{page}/photos. The feed_image post format.",
            max_items=1,
            mime_types=("image/jpeg", "image/png"),
            max_bytes=10 * MB,
        ),
        FormatRule(
            content_type=ContentType.MULTI_IMAGE,
            support=Support.SUPPORTED,
            enabled=True,
            note="Each photo uploaded unpublished (/{page}/photos published=false; Meta deletes "
            "unused ones after 24 h), then one /{page}/feed post with attached_media. Meta "
            "states no maximum; this app sends 2-10 photos. Built by NRC-32.",
            min_items=MULTI_PHOTO_MIN_ITEMS,
            max_items=MULTI_PHOTO_MAX_ITEMS,
            mime_types=("image/jpeg", "image/png"),
            max_bytes=10 * MB,
        ),
        FormatRule(
            content_type=ContentType.VIDEO,
            support=Support.SUPPORTED,
            enabled=True,
            note="Feed video (post format feed_video): POST /{page}/videos with file_url "
            "(hosted file), description, published=true; the answer is the video id. Meta states "
            "no size, duration, codec or width:height limit for this endpoint (the Page videos "
            "and video publishing guides name none), so none is set here and Meta's own checks "
            "apply; the upload limits still apply first. No width:height is set here because a "
            "carousel item meets this rule too; the post format feed_video takes only 4:5, 1:1 "
            "and 16:9 (a 9:16 video is a Reel), checked when the video is attached. "
            "shortcut: file size, duration and codecs unverified for /{page}/videos, set them "
            "once Meta documents them or a staging upload shows them. Built by NRC-9.",
            max_items=1,
            mime_types=("video/mp4",),
        ),
        FormatRule(
            content_type=ContentType.SHORT_VIDEO,
            support=Support.SUPPORTED,
            enabled=True,
            note="Page Reel via /{page}/video_reels (start, hosted-file upload, finish); 30 "
            "API-published Reels per Page per 24 h. Built by NRC-14.",
            max_items=1,
            mime_types=("video/mp4",),
            min_duration_seconds=3,
            max_duration_seconds=90,
            min_aspect_ratio="9:16",
            max_aspect_ratio="9:16",
        ),
        FormatRule(
            content_type=ContentType.STORY,
            support=Support.SUPPORTED,
            enabled=True,
            note="Page Stories API. Photo: uploaded unpublished, then /{page}/photo_stories; "
            "JPEG/PNG, 10 MB. Video: /{page}/video_stories start, hosted-file upload, finish; "
            "MP4, 9:16, 3-60 s. The media must not have been in a published post. No caption "
            "is sent. Built by NRC-32.",
            max_items=1,
            mime_types=("image/jpeg", "image/png", "video/mp4"),
            min_duration_seconds=3,
            max_duration_seconds=60,
            min_aspect_ratio="9:16",
            max_aspect_ratio="9:16",
        ),
        FormatRule(
            content_type=ContentType.LINK,
            support=Support.SUPPORTED,
            enabled=False,
            note="link on /{page}/feed. Built by NRC-14.",
        ),
    ),
    operations=Operations(
        schedule=Support.SUPPORTED,
        update=Support.SUPPORTED,
        delete=Support.SUPPORTED,
        analytics=Support.SUPPORTED,
    ),
    restrictions=(
        "Meta App Review and Advanced Access are needed before people without a role on the "
        "Meta app can connect (NRC-13 shows TEST_ONLY / PENDING_APP_REVIEW until then).",
        "The person needs the Page's Create content task.",
        "Scheduling window: 10 minutes to 30 days in the Pages API guide, 75 days in the "
        "page/feed reference; use the shorter one.",
        "Graph API v27.0 is current; this app pins v26.0 (META_GRAPH_VERSION).",
        "A photo or video published as a Page Story must not have been in a published post.",
    ),
    connector_ticket="NRC-14",
    evidence=(
        "https://developers.facebook.com/docs/pages-api/posts",
        "https://developers.facebook.com/docs/graph-api/reference/page/feed",
        "https://developers.facebook.com/docs/graph-api/reference/page/photos",
        "https://developers.facebook.com/docs/video-api/guides/publishing",
        "https://developers.facebook.com/docs/graph-api/reference/page/videos/",
        "https://developers.facebook.com/docs/video-api/guides/reels-publishing",
        "https://developers.facebook.com/docs/page-stories-api",
        "https://developers.facebook.com/docs/graph-api/reference/page/photos/",
        "https://developers.facebook.com/docs/facebook-login/guides/access-tokens/get-long-lived",
    ),
)
