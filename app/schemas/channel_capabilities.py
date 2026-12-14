# The channel capability registry's shapes (NRC-31). One record per network, versioned.

from datetime import date
from enum import StrEnum
from uuid import UUID

from pydantic import ConfigDict, Field

from app.models.channel_accounts import AccountState
from app.schemas.common import ApiModel


class Network(StrEnum):
    """Every network the product plans to publish to.

    A channel's AccountChannel value (app/models/channel_accounts.py) must be one of these, with
    the same spelling, and must have a record in app/services/channel_capabilities/.
    """

    FACEBOOK = "facebook"
    INSTAGRAM = "instagram"
    THREADS = "threads"
    TIKTOK = "tiktok"
    LINKEDIN = "linkedin"
    YOUTUBE = "youtube"
    PINTEREST = "pinterest"
    SNAPCHAT = "snapchat"
    # NRC-31 adds the record; NRC-71 builds the connector.
    X = "x"


class ContentType(StrEnum):
    TEXT = "text"
    IMAGE = "image"
    # Carousel, multi-photo or multi-image post.
    MULTI_IMAGE = "multi_image"
    VIDEO = "video"
    # Reel, Short, TikTok video, Spotlight: vertical short-form video.
    SHORT_VIDEO = "short_video"
    STORY = "story"
    LINK = "link"


class Support(StrEnum):
    # What the provider's API allows a third-party app to do, independent of this app.
    SUPPORTED = "supported"
    # Only with extra approval, a partner programme, or for some account types; see the note.
    RESTRICTED = "restricted"
    UNSUPPORTED = "unsupported"


class PkceSupport(StrEnum):
    REQUIRED = "required"
    OPTIONAL = "optional"
    NOT_DOCUMENTED = "not_documented"


class Availability(StrEnum):
    """One account's publishing availability, most specific reason first.

    A channel icon on screen never implies AVAILABLE: only this value (with can_publish) does.
    """

    AVAILABLE = "available"
    TEST_ONLY = "test_only"
    APP_REVIEW_PENDING = "app_review_pending"
    SCOPE_MISSING = "scope_missing"
    EXPIRED = "expired"
    REVOKED = "revoked"
    DISCONNECTED = "disconnected"
    # The connector for this network has not shipped in this app yet.
    NOT_BUILT = "not_built"


class ConnectionState(StrEnum):
    """The one connection state every channel's accounts show (NRC-31).

    Derived from the stored AccountState and the channel; nothing new is stored. Only
    publishing_available says whether this app publishes to the account now.
    """

    # Connected, and this app publishes to this channel now.
    READY = "ready"
    # Connected, but this app does not publish to this channel yet (publish flow not built).
    CONNECTED = "connected"
    # Only the provider app's own test accounts can be published to.
    TEST_ONLY = "test_only"
    # The provider has not approved this app yet (app review, developer access or credentials).
    WAITING_FOR_PLATFORM_APPROVAL = "waiting_for_platform_approval"
    SCOPE_MISSING = "scope_missing"
    EXPIRED = "expired"
    REVOKED = "revoked"
    DISCONNECTED = "disconnected"


class ChannelStatus(StrEnum):
    # A channel's own status, before any account is connected.
    # ready: this app publishes to the channel now (accounts still need their own checks).
    READY = "ready"
    # The provider has not given this app access yet, so no account can publish.
    WAITING_FOR_PLATFORM_APPROVAL = "waiting_for_platform_approval"
    # The connector or the publish flow for this channel has not shipped yet.
    NOT_BUILT = "not_built"


class FrozenApiModel(ApiModel):
    # Registry values are shared by every request; frozen so no caller can change them.
    model_config = ConfigDict(from_attributes=True, frozen=True)


class FormatRule(FrozenApiModel):
    content_type: ContentType
    support: Support
    enabled: bool = Field(
        description="This app publishes this content type to this network now. Set by the "
        "connector ticket when it ships; false means the post is refused."
    )
    note: str | None = None
    max_items: int | None = Field(default=None, description="Media items per post.")
    min_items: int | None = None
    mime_types: tuple[str, ...] = ()
    max_bytes: int | None = Field(default=None, description="Per media file.")
    min_duration_seconds: int | None = None
    max_duration_seconds: int | None = None
    min_aspect_ratio: str | None = Field(default=None, description="Narrowest width:height.")
    max_aspect_ratio: str | None = Field(default=None, description="Widest width:height.")


class Operations(FrozenApiModel):
    # Provider API support for each operation on a published post.
    schedule: Support = Field(description="The provider holds a post until a set time.")
    update: Support
    delete: Support
    analytics: Support


class CapabilityRecord(FrozenApiModel):
    """What a network's API allows and what this app has built, with the evidence for it.

    Values the provider's docs do not state are null, never guessed.
    """

    network: Network
    display_name: str
    version: str = Field(
        description="Changes whenever a value here changes. Scheduling records it; dispatch "
        "refuses a post scheduled under another version."
    )
    api_version: str = Field(description="Provider API version this record was checked against.")
    verified_on: date = Field(description="When the evidence links were last checked.")
    account_types: tuple[str, ...]
    scopes: tuple[str, ...] = Field(description="Permissions publishing needs, exact names.")
    pkce: PkceSupport
    access_expiry: str = Field(description="How long provider access lasts and how it renews.")
    text_max_chars: int | None = Field(description="Caption or post text limit.")
    daily_post_cap: int | None = Field(description="Provider cap per account per 24 hours.")
    formats: tuple[FormatRule, ...]
    operations: Operations
    restrictions: tuple[str, ...] = Field(description="App review, audits, allowlists, caveats.")
    connector_ticket: str = Field(description="Jira ticket that builds publishing here.")
    evidence: tuple[str, ...] = Field(description="Official documentation URLs.")


class ChannelCapabilityRead(CapabilityRecord):
    """A network's record plus whether this app publishes to that channel now.

    The extra fields are not part of the versioned record, so changing them never makes
    approved posts stale.
    """

    status: ChannelStatus
    publishing_available: bool = Field(
        description="This app publishes to this channel now. False means every post to it is "
        "refused, whatever the formats say; a channel icon alone never means publishing works."
    )
    status_reason: str | None = Field(description="Why publishing is not available; null if it is.")
    publishable_content_types: list[ContentType] = Field(
        description="Content types this app publishes to this channel now (empty unless "
        "publishing_available). Each account's own state can still block them."
    )


class CapabilityRegistryRead(ApiModel):
    items: list[ChannelCapabilityRead]


class AccountCapabilityRead(ApiModel):
    """One connected account's capabilities now: the network record plus the account's state."""

    account_id: UUID
    network: Network
    account_state: AccountState
    availability: Availability
    connection_state: ConnectionState
    can_publish: bool = Field(
        description="Availability allows publishing and at least one content type is enabled. "
        "Kept for older clients; use publishing_available."
    )
    publishing_available: bool = Field(
        description="This app publishes to this account now: ready or test_only, on a channel "
        "whose publish flow is built. The only field that means a post can be sent."
    )
    granted_scopes: list[str]
    missing_permissions: list[str]
    capability_version: str = Field(description="Current version of the network record.")
    connected_under_version: str = Field(
        description="Version the account was connected or refreshed under."
    )
    capability_stale: bool = Field(
        description="The record changed since the account was connected; run a check or "
        "reconnect before relying on older approvals."
    )
    social_set_id: UUID | None = Field(description="The set this account belongs to, if any.")
    publishable_content_types: list[ContentType] = Field(
        description="Content types this app can publish here now (empty unless can_publish)."
    )
    record: CapabilityRecord
