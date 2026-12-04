# Snapchat Public Profiles. Connector: NRC-38 (Firoz; replaces this baseline).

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

ALLOWLIST: Final = "Public Profile API is allowlist-only."

RECORD: Final = CapabilityRecord(
    network=Network.SNAPCHAT,
    display_name="Snapchat Public Profile",
    version="snapchat-ppapi-v1-2026-12-01",
    api_version="Public Profile API v1",
    verified_on=date(2026, 12, 1),
    account_types=("snapchat_public_profile",),
    scopes=("snapchat-profile-api",),
    pkce=PkceSupport.NOT_DOCUMENTED,
    access_expiry="Access token 1 h; refresh returns a new refresh token (lifetime not stated).",
    text_max_chars=250,
    daily_post_cap=None,
    formats=(
        FormatRule(content_type=ContentType.TEXT, support=Support.UNSUPPORTED, enabled=False),
        FormatRule(
            content_type=ContentType.IMAGE,
            support=Support.RESTRICTED,
            enabled=False,
            note=f"Story snap, letterboxed to 9:16. {ALLOWLIST}",
            max_items=1,
        ),
        FormatRule(
            content_type=ContentType.MULTI_IMAGE, support=Support.UNSUPPORTED, enabled=False
        ),
        FormatRule(
            content_type=ContentType.VIDEO,
            support=Support.RESTRICTED,
            enabled=False,
            note=f"Story or Saved Story video; 9:16 when it has a link or captions. {ALLOWLIST}",
            max_items=1,
            mime_types=("video/mp4",),
            max_bytes=1024 * MB,
            min_duration_seconds=5,
            max_duration_seconds=300,
        ),
        FormatRule(
            content_type=ContentType.SHORT_VIDEO,
            support=Support.RESTRICTED,
            enabled=False,
            note=f"Spotlight video; description 160 characters. {ALLOWLIST}",
            max_items=1,
            mime_types=("video/mp4",),
            max_bytes=1024 * MB,
            min_duration_seconds=5,
            max_duration_seconds=300,
        ),
        FormatRule(
            content_type=ContentType.STORY,
            support=Support.RESTRICTED,
            enabled=False,
            note=f"Story image or video, live 1 day to 1 week. {ALLOWLIST}",
            max_items=1,
        ),
        FormatRule(
            content_type=ContentType.LINK,
            support=Support.RESTRICTED,
            enabled=False,
            note=f"Link sticker on a Story or Spotlight (40 characters). {ALLOWLIST}",
        ),
    ),
    operations=Operations(
        schedule=Support.RESTRICTED,
        update=Support.UNSUPPORTED,
        delete=Support.RESTRICTED,
        analytics=Support.SUPPORTED,
    ),
    restrictions=(
        f"{ALLOWLIST} The client id has to be allowlisted by a Snap contact.",
        "Scheduling only for Spotlight (go_live_timestamp). Delete only Spotlight and Saved "
        "Stories, not Stories.",
        "Uploads are AES-256-CBC encrypted multipart (32 MB parts) and expire after 24 h.",
    ),
    connector_ticket="NRC-38",
    evidence=(
        "https://developers.snap.com/api/marketing-api/Public-Profile-API/Introduction",
        "https://developers.snap.com/api/marketing-api/Public-Profile-API/GetStarted",
        "https://developers.snap.com/api/marketing-api/Public-Profile-API/ProfileAssetManagement",
        "https://developers.snap.com/api/marketing-api/Public-Profile-API/Metrics",
    ),
)
