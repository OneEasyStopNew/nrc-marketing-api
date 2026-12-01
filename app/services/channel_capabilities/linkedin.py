# LinkedIn organization Pages and members. Connector: NRC-36 (values checked against the docs
# below on 1 Dec 2026, Marketing version 202611).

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

# Limits the publisher enforces (app/services/linkedin_publishing.py). Where LinkedIn says "MB"
# the decimal reading is used, so a file accepted here is never over LinkedIn's limit.
IMAGE_TYPES: Final = ("image/jpeg", "image/png", "image/gif")
# "Images with less than 36,152,320 pixels"; GIFs up to 250 frames.
MAX_IMAGE_PIXELS: Final = 36_152_320
MULTI_IMAGE_MIN: Final = 2
MULTI_IMAGE_MAX: Final = 20
VIDEO_TYPES: Final = ("video/mp4",)
VIDEO_MIN_BYTES: Final = 75 * 1024
VIDEO_MAX_BYTES: Final = 500_000_000
VIDEO_MIN_SECONDS: Final = 3
VIDEO_MAX_SECONDS: Final = 1800

# Permissions this app requests: Pages (post, read the member's Page roles and Page names, read
# the Page's posts back for status and reconciliation), and members only when member posting is
# switched on (LINKEDIN_MEMBER_POSTING).
ORGANIZATION_SCOPES: Final = (
    "rw_organization_admin",
    "w_organization_social",
    "r_organization_social",
)
MEMBER_SCOPES: Final = ("r_basicprofile", "w_member_social")

RECORD: Final = CapabilityRecord(
    network=Network.LINKEDIN,
    display_name="LinkedIn page or member",
    version="linkedin-202611-nrc36-2026-12-01",
    api_version="Posts, Images and Videos APIs, Linkedin-Version 202611",
    verified_on=date(2026, 12, 1),
    account_types=("organization", "member"),
    scopes=ORGANIZATION_SCOPES + MEMBER_SCOPES,
    pkce=PkceSupport.NOT_DOCUMENTED,
    access_expiry="Access token 60 days. Refresh tokens (365 days, not extended by refreshing) "
    "only for apps LinkedIn enables programmatic refresh for; otherwise reconnect.",
    text_max_chars=None,
    daily_post_cap=None,
    formats=(
        FormatRule(
            content_type=ContentType.TEXT,
            support=Support.SUPPORTED,
            enabled=True,
            note="Reserved characters are escaped; #words stay hashtags. Links go in the text.",
        ),
        FormatRule(
            content_type=ContentType.IMAGE,
            support=Support.SUPPORTED,
            enabled=True,
            note="JPG, GIF or PNG under 36,152,320 pixels; file size not stated. Uploaded with "
            "the Images API, posted once AVAILABLE.",
            min_items=1,
            max_items=1,
            mime_types=IMAGE_TYPES,
        ),
        FormatRule(
            content_type=ContentType.MULTI_IMAGE,
            support=Support.SUPPORTED,
            enabled=True,
            note="Organic MultiImage post. Carousels are sponsored-only.",
            min_items=MULTI_IMAGE_MIN,
            max_items=MULTI_IMAGE_MAX,
            mime_types=IMAGE_TYPES,
        ),
        FormatRule(
            content_type=ContentType.VIDEO,
            support=Support.SUPPORTED,
            enabled=False,
            note="The publisher uploads 4 MB parts and finalizes; not enabled until the app has "
            "a video media source (uploads take images only, NRC-3).",
            min_items=1,
            max_items=1,
            mime_types=VIDEO_TYPES,
            max_bytes=VIDEO_MAX_BYTES,
            min_duration_seconds=VIDEO_MIN_SECONDS,
            max_duration_seconds=VIDEO_MAX_SECONDS,
        ),
        FormatRule(
            content_type=ContentType.SHORT_VIDEO,
            support=Support.SUPPORTED,
            enabled=False,
            note="No separate type: a vertical video post (see video).",
            min_items=1,
            max_items=1,
            mime_types=VIDEO_TYPES,
            max_bytes=VIDEO_MAX_BYTES,
            min_duration_seconds=VIDEO_MIN_SECONDS,
            max_duration_seconds=VIDEO_MAX_SECONDS,
        ),
        FormatRule(content_type=ContentType.STORY, support=Support.UNSUPPORTED, enabled=False),
        FormatRule(
            content_type=ContentType.LINK,
            support=Support.SUPPORTED,
            enabled=False,
            note="Article card: LinkedIn does not scrape URLs, so title and an uploaded "
            "thumbnail must be sent. Not built; a link in a text post works.",
        ),
    ),
    operations=Operations(
        schedule=Support.UNSUPPORTED,
        update=Support.SUPPORTED,
        delete=Support.SUPPORTED,
        analytics=Support.RESTRICTED,
    ),
    restrictions=(
        "Community Management API access must be applied for (registered legal organization, "
        "verified Page). Development tier: 500 calls per app and 100 per member per 24 h; "
        "Standard tier needs a screencast review.",
        "Organic Page posts need the ADMINISTRATOR or CONTENT_ADMINISTRATOR role "
        "(DIRECT_SPONSORED_CONTENT_POSTER is for sponsored posts). The Images API lists only "
        "ADMIN or DSC for Page-owned uploads: confirm a content admin on the test Page.",
        "Member posts cannot be read back (r_member_social is closed), so an unclear member "
        "submit needs an operator.",
        "Document posts (PDF, PPT(X), DOC(X), up to 100 MB and 300 pages) are supported by "
        "LinkedIn; the registry has no document content type yet.",
        "Analytics: organization statistics need rw_organization_admin; member post analytics "
        "need r_member_postAnalytics (not requested: unknown, not zero).",
        "Linkedin-Version 202601 is sunset on 15 Jan 2027; versions live at least a year.",
    ),
    connector_ticket="NRC-36",
    evidence=(
        "https://learn.microsoft.com/en-us/linkedin/marketing/community-management/shares/posts-api",
        "https://learn.microsoft.com/en-us/linkedin/marketing/community-management/shares/multiimage-post-api",
        "https://learn.microsoft.com/en-us/linkedin/marketing/community-management/shares/images-api",
        "https://learn.microsoft.com/en-us/linkedin/marketing/community-management/shares/videos-api",
        "https://learn.microsoft.com/en-us/linkedin/marketing/community-management/shares/documents-api",
        "https://learn.microsoft.com/en-us/linkedin/marketing/community-management/shares/little-text-format",
        "https://learn.microsoft.com/en-us/linkedin/marketing/community-management/organizations/organization-access-control-by-role",
        "https://learn.microsoft.com/en-us/linkedin/marketing/community-management/community-management-overview",
        "https://learn.microsoft.com/en-us/linkedin/marketing/versioning",
        "https://learn.microsoft.com/en-us/linkedin/shared/authentication/authorization-code-flow",
        "https://learn.microsoft.com/en-us/linkedin/shared/authentication/programmatic-refresh-tokens",
        "https://learn.microsoft.com/en-us/linkedin/shared/authentication/token-introspection",
    ),
)
