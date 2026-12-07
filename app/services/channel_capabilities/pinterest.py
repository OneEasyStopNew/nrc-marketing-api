# Pinterest business accounts. Connector: NRC-33 (Firoz; replaces this baseline).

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

RECORD: Final = CapabilityRecord(
    network=Network.PINTEREST,
    display_name="Pinterest business account",
    version="pinterest-v5-2026-12-01",
    api_version="Pinterest API v5 (OpenAPI 5.32.0)",
    verified_on=date(2026, 12, 1),
    account_types=("pinterest_business",),
    scopes=("pins:read", "pins:write", "boards:read", "boards:write"),
    pkce=PkceSupport.NOT_DOCUMENTED,
    access_expiry="Access token 30 days; continuous refresh token 60 days, rotated on refresh.",
    text_max_chars=800,
    daily_post_cap=None,
    formats=(
        FormatRule(content_type=ContentType.TEXT, support=Support.UNSUPPORTED, enabled=False),
        FormatRule(
            content_type=ContentType.IMAGE,
            support=Support.SUPPORTED,
            enabled=False,
            note="Title 100, description 800, alt text 500 characters. File limits not stated "
            "in the developer docs.",
            max_items=1,
        ),
        FormatRule(
            content_type=ContentType.MULTI_IMAGE,
            support=Support.SUPPORTED,
            enabled=False,
            note="multiple_image_urls / multiple_image_base64.",
            min_items=2,
            max_items=5,
        ),
        FormatRule(
            content_type=ContentType.VIDEO,
            support=Support.SUPPORTED,
            enabled=False,
            note="Upload through /media, then pin the video_id. Limits not stated in the "
            "developer docs.",
            max_items=1,
        ),
        FormatRule(
            content_type=ContentType.SHORT_VIDEO,
            support=Support.SUPPORTED,
            enabled=False,
            note="No separate type: a vertical video Pin.",
            max_items=1,
        ),
        FormatRule(content_type=ContentType.STORY, support=Support.UNSUPPORTED, enabled=False),
        FormatRule(
            content_type=ContentType.LINK,
            support=Support.SUPPORTED,
            enabled=False,
            note="The link field of any Pin (2,048 characters); not a post type of its own.",
        ),
    ),
    operations=Operations(
        schedule=Support.UNSUPPORTED,
        update=Support.RESTRICTED,
        delete=Support.SUPPORTED,
        analytics=Support.SUPPORTED,
    ),
    restrictions=(
        "Trial access: Pins and boards are sandbox entities visible only to their creator. "
        "Standard access needs a demo video of the OAuth flow.",
        "Apps registered from 14 Sep 2026 may get PINNER_DATA_ACCESS_DENIED for non-business "
        "users; target business accounts.",
        "Pin update (PATCH) is in beta and not available to all apps.",
    ),
    connector_ticket="NRC-33",
    evidence=(
        "https://raw.githubusercontent.com/pinterest/api-description/main/v5/openapi.yaml",
        "https://developers.pinterest.com/docs/getting-started/set-up-authentication-and-authorization/",
        "https://developers.pinterest.com/docs/key-concepts/access-tiers/",
    ),
)
