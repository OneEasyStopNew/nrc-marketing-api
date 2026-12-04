# LinkedIn organization pages and members. Connector: NRC-36 (replaces this baseline).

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
    network=Network.LINKEDIN,
    display_name="LinkedIn page or member",
    version="linkedin-202611-2026-12-01",
    api_version="Posts API, Linkedin-Version 202611",
    verified_on=date(2026, 12, 1),
    account_types=("linkedin_organization", "linkedin_member"),
    scopes=("w_organization_social", "w_member_social"),
    pkce=PkceSupport.NOT_DOCUMENTED,
    access_expiry="Access token 60 days; refresh tokens (365 days, not reset on refresh) only "
    "for approved Marketing Developer Platform partners.",
    text_max_chars=None,
    daily_post_cap=None,
    formats=(
        FormatRule(content_type=ContentType.TEXT, support=Support.SUPPORTED, enabled=False),
        FormatRule(
            content_type=ContentType.IMAGE,
            support=Support.SUPPORTED,
            enabled=False,
            note="JPG, GIF or PNG under 36,152,320 pixels; file size not stated.",
            max_items=1,
            mime_types=("image/jpeg", "image/png", "image/gif"),
        ),
        FormatRule(
            content_type=ContentType.MULTI_IMAGE,
            support=Support.SUPPORTED,
            enabled=False,
            note="MultiImage post. Organic carousels (document-style) are sponsored-only.",
            min_items=2,
            max_items=20,
            mime_types=("image/jpeg", "image/png", "image/gif"),
        ),
        FormatRule(
            content_type=ContentType.VIDEO,
            support=Support.SUPPORTED,
            enabled=False,
            note="Uploaded in 4 MB parts. The spec says 75 KB-500 MB, initializeUpload says 5 GB.",
            max_items=1,
            mime_types=("video/mp4",),
            max_bytes=500 * MB,
            min_duration_seconds=3,
            max_duration_seconds=1800,
        ),
        FormatRule(
            content_type=ContentType.SHORT_VIDEO,
            support=Support.SUPPORTED,
            enabled=False,
            note="No separate type: a vertical video post.",
            max_items=1,
            mime_types=("video/mp4",),
            max_bytes=500 * MB,
            min_duration_seconds=3,
            max_duration_seconds=1800,
        ),
        FormatRule(content_type=ContentType.STORY, support=Support.UNSUPPORTED, enabled=False),
        FormatRule(
            content_type=ContentType.LINK,
            support=Support.SUPPORTED,
            enabled=False,
            note="Article post; no URL scraping, so title, description and thumbnail are sent.",
        ),
    ),
    operations=Operations(
        schedule=Support.UNSUPPORTED,
        update=Support.SUPPORTED,
        delete=Support.SUPPORTED,
        analytics=Support.RESTRICTED,
    ),
    restrictions=(
        "Community Management API access must be applied for. Development tier: 500 calls per "
        "app and 100 per member per 24 h; Standard tier needs a second application.",
        "Organization posting needs the ADMINISTRATOR, CONTENT_ADMIN or "
        "DIRECT_SPONSORED_CONTENT_POSTER role on the page.",
        "Analytics: organization stats need rw_organization_admin; member post analytics need "
        "r_member_postAnalytics.",
        "Linkedin-Version 202601 is sunset on 15 Jan 2027.",
    ),
    connector_ticket="NRC-36",
    evidence=(
        "https://learn.microsoft.com/en-us/linkedin/marketing/community-management/shares/posts-api",
        "https://learn.microsoft.com/en-us/linkedin/marketing/community-management/shares/multiimage-post-api",
        "https://learn.microsoft.com/en-us/linkedin/marketing/community-management/shares/images-api",
        "https://learn.microsoft.com/en-us/linkedin/marketing/community-management/shares/videos-api",
        "https://learn.microsoft.com/en-us/linkedin/marketing/increasing-access",
        "https://learn.microsoft.com/en-us/linkedin/shared/authentication/programmatic-refresh-tokens",
    ),
)
