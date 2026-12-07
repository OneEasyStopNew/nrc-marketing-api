# TikTok connect flow and per-creator posting options (NRC-35).

from datetime import datetime
from enum import StrEnum
from typing import Literal
from uuid import UUID

from pydantic import Field

from app.models.channel_accounts import AccountState
from app.models.tiktok import PrivacyLevel, TikTokConnectStatus
from app.schemas.channel_accounts import ChannelAccountRead, ReturnPath
from app.schemas.common import ApiModel, RequestModel


class TikTokModeStatus(StrEnum):
    # AVAILABLE: posts can go out as chosen. PRIVATE_ONLY: the TikTok app is unaudited, so posts
    # are visible to the creator only and never count as published. NOT_GRANTED: the creator did
    # not grant the scope. BLOCKED: TikTok or the account state stops it now (see reason).
    AVAILABLE = "AVAILABLE"
    PRIVATE_ONLY = "PRIVATE_ONLY"
    NOT_GRANTED = "NOT_GRANTED"
    BLOCKED = "BLOCKED"


class TikTokModeCapability(ApiModel):
    status: TikTokModeStatus
    reason: str | None = Field(description="What to do, when status is not AVAILABLE.")


class TikTokCreatorOptions(ApiModel):
    """What the post screen must offer for this creator (format limits: GET
    /channel-accounts/{id}/capabilities). TikTok's rules for that screen: show the nickname; no
    default privacy (the user picks one of privacy_level_options); interaction toggles off by
    default and greyed out when disabled here; commercial-content disclosure off by default; the
    Music Usage Confirmation before the post button."""

    nickname: str | None
    username: str | None
    app_audit: Literal["unaudited", "audited"] = Field(
        description="unaudited: TikTok keeps every post private (SELF_ONLY)."
    )
    privacy_level_options: list[PrivacyLevel] = Field(
        description="The only values the user may pick from; already narrowed for an "
        "unaudited app. Empty when nothing can be posted."
    )
    comment_disabled: bool
    duet_disabled: bool = Field(description="Ignore for photo posts.")
    stitch_disabled: bool = Field(description="Ignore for photo posts.")
    max_video_post_duration_sec: int | None
    direct_post: TikTokModeCapability = Field(
        description="Publish straight to the profile (scope video.publish)."
    )
    upload: TikTokModeCapability = Field(
        description="Send to the creator's TikTok inbox to finish there (scope video.upload). "
        "Counts as ACTION_REQUIRED, never as published, until the creator posts it."
    )
    pull_from_url: bool = Field(
        description="Media can be pulled from this API's verified URL prefixes. Photo posts "
        "need it; without it only uploaded video files can be posted."
    )
    checked_at: datetime | None = Field(description="When TikTok was last asked.")


class TikTokAccountRead(ApiModel):
    account: ChannelAccountRead
    tiktok: TikTokCreatorOptions


class TikTokConnectStart(RequestModel):
    return_path: ReturnPath = Field(
        default="/accounts",
        description="Web app path to land on after TikTok, e.g. /accounts. Paths only, no hosts.",
    )


class TikTokConnectStarted(ApiModel):
    connection_id: UUID
    authorization_url: str = Field(description="Send the browser here (top-level navigation).")
    expires_at: datetime


class TikTokCandidate(ApiModel):
    nickname: str | None
    username: str | None
    state: AccountState = Field(description="The state the account gets when confirmed.")
    permissions: list[str] = Field(description="TikTok scopes the creator granted.")
    missing_permissions: list[str]
    already_connected: bool
    direct_post: TikTokModeCapability
    upload: TikTokModeCapability


class TikTokConnectionRead(ApiModel):
    connection_id: UUID
    status: TikTokConnectStatus
    error_code: str | None = Field(
        description="Set when status is FAILED: login_cancelled, state_expired, tiktok_error "
        "or account_mismatch (a reconnect signed in as another TikTok user)."
    )
    expires_at: datetime
    candidate: TikTokCandidate | None = Field(
        description="The TikTok account this login found; set while AWAITING_CONFIRMATION."
    )
