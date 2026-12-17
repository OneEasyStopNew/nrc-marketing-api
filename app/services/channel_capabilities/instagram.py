# Instagram professional accounts. Connector: NRC-13 (connect), NRC-15 (single image and Reels),
# NRC-32 (carousels and Stories).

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
from app.services.meta_graph import INSTAGRAM_SCOPES

# Its own version (NRC-15 enabled image and short video, NRC-32 carousels and Stories); Instagram
# accounts store it when they connect (app.services.channel_accounts.CAPABILITY_VERSIONS).
INSTAGRAM_CAPABILITY_VERSION: Final = "instagram-v26.0-2026-12-17"
CAPTION_MAX_CHARS: Final = 2200
# IG User Media reference, caption: at most 30 hashtags and 20 @ mentions.
CAPTION_MAX_HASHTAGS: Final = 30
CAPTION_MAX_MENTIONS: Final = 20
# IG User Media reference, image specifications: 320 to 1440 px wide (Meta rescales outside
# that; uploads are rescaled before approval instead, app.services.creative_media).
IMAGE_MIN_WIDTH_PX: Final = 320
IMAGE_MAX_WIDTH_PX: Final = 1440
# The content_publishing_limit reference shows quota_total 50 per 86400 s; the content
# publishing guide says 100. The worker reads the account's real quota before every publish.
DAILY_PUBLISH_CAP: Final = 50
# Carousel size this app sends. Meta allows up to 20 items and states no minimum; one item is not
# a carousel, and NRC-32's scope is 2 to 10.
CAROUSEL_MIN_ITEMS: Final = 2
CAROUSEL_MAX_ITEMS: Final = 10

RECORD: Final = CapabilityRecord(
    network=Network.INSTAGRAM,
    display_name="Instagram professional account",
    version=INSTAGRAM_CAPABILITY_VERSION,
    api_version="Graph API v26.0 (Instagram API with Facebook Login)",
    verified_on=date(2026, 12, 17),
    account_types=("instagram_business", "instagram_creator"),
    scopes=INSTAGRAM_SCOPES,
    pkce=PkceSupport.NOT_DOCUMENTED,
    access_expiry="Publishes with the linked Facebook Page's token (see facebook).",
    text_max_chars=CAPTION_MAX_CHARS,
    daily_post_cap=DAILY_PUBLISH_CAP,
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
            enabled=True,
            note="Feed image: container (image_url), status FINISHED, media_publish. Caption up "
            "to 2,200 characters, 30 hashtags, 20 @mentions. Built by NRC-15.",
            max_items=1,
            mime_types=("image/jpeg",),
            max_bytes=8 * MB,
            min_aspect_ratio="4:5",
            max_aspect_ratio="1.91:1",
        ),
        FormatRule(
            content_type=ContentType.MULTI_IMAGE,
            support=Support.SUPPORTED,
            enabled=True,
            note="Carousel of 2-10 items (Meta allows 20; this app sends at most 10): JPEG "
            "images and MP4/MOV videos in any mix, each within the image or video rule. Item "
            "containers (is_carousel_item), then a CAROUSEL container (children, caption), "
            "status FINISHED, quota (a carousel is one post), media_publish. Instagram crops "
            "every item to the first item's ratio, so items must share its width:height (within "
            "1%; mixed framing is refused, CAROUSEL_MIXED_FRAMING). Captions go on the "
            "carousel only. Built by NRC-32.",
            min_items=CAROUSEL_MIN_ITEMS,
            max_items=CAROUSEL_MAX_ITEMS,
            mime_types=("image/jpeg", "video/mp4", "video/quicktime"),
        ),
        FormatRule(
            content_type=ContentType.VIDEO,
            support=Support.SUPPORTED,
            enabled=True,
            note="Feed video (post format feed_video) is published as a Reel with share_to_feed "
            "true, as for short_video: the Content Publishing API has no other video type for "
            "a feed post. Same container, quota and file limits as the Reel (MP4/MOV, 300 MB, "
            "3-900 s). Meta takes 0.01:1 to 10:1 and a carousel item meets this rule too, so no "
            "width:height is set here; the post format feed_video takes only 4:5, 1:1 and 16:9 "
            "(a 9:16 video is a short_video), checked when the video is attached. Whether a "
            "Reel shows in the feed or the Reels tab is Instagram's choice. Built by NRC-9.",
            max_items=1,
            mime_types=("video/mp4", "video/quicktime"),
            max_bytes=300 * MB,
            min_duration_seconds=3,
            max_duration_seconds=900,
        ),
        FormatRule(
            content_type=ContentType.SHORT_VIDEO,
            support=Support.SUPPORTED,
            enabled=True,
            note="Reel: container (media_type REELS, video_url, share_to_feed), status FINISHED, "
            "media_publish. 9:16 recommended, 23-60 fps, H.264/HEVC, AAC; duration and codecs "
            "are checked by Instagram (container ERROR). Built by NRC-15.",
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
            enabled=True,
            note="Story: container (media_type STORIES, image_url or video_url), status "
            "FINISHED, media_publish. Image JPEG 8 MB (9:16 suggested); video MP4/MOV, 3-60 s, "
            "100 MB, 0.1:1 to 10:1. The Stories API takes no caption, so none is sent. Stories "
            "disappear after 24 h. Built by NRC-32.",
            max_items=1,
            mime_types=("image/jpeg", "video/mp4", "video/quicktime"),
            max_bytes=100 * MB,
            min_duration_seconds=3,
            max_duration_seconds=60,
            min_aspect_ratio="0.1:1",
            max_aspect_ratio="10:1",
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
        "Account must be a professional (business or creator) account linked to a Page; the "
        "person needs the Page's MANAGE or CREATE_CONTENT task.",
        "Cap: the content_publishing_limit reference shows 50 API-published posts per 24 h, the "
        "content publishing guide 100; the worker reads the account's quota before each publish.",
        "Media must be reachable by Instagram at a public URL (a short-lived signed S3 URL); "
        "containers expire after 24 h; an account may create 400 containers per 24 h (each "
        "carousel item is one).",
        "No native scheduling: the NRC-14 scheduler holds the post. Update covers only "
        "comment_enabled. Delete needs instagram_manage_contents (not requested; removing a "
        "live post is not built).",
    ),
    connector_ticket="NRC-15",
    evidence=(
        "https://developers.facebook.com/docs/instagram-platform/content-publishing/",
        "https://developers.facebook.com/docs/instagram-platform/instagram-graph-api/reference/ig-user/media",
        "https://developers.facebook.com/docs/instagram-platform/instagram-graph-api/reference/ig-user/media_publish",
        "https://developers.facebook.com/docs/instagram-platform/instagram-graph-api/reference/ig-container",
        "https://developers.facebook.com/docs/instagram-platform/instagram-graph-api/reference/ig-user/content_publishing_limit",
        "https://developers.facebook.com/docs/instagram-platform/instagram-graph-api/reference/error-codes",
        "https://developers.facebook.com/docs/instagram-platform/reference/instagram-media",
        "https://developers.facebook.com/blog/post/2025/12/03/instragram-api-updates/",
    ),
)
