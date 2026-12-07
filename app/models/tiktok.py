# TikTok login sessions and each connected TikTok account's creator settings (NRC-35). The
# account itself is a channel_accounts row (channel "tiktok"), so lists, groups and publishing
# treat it like any other channel.

from datetime import datetime
from enum import StrEnum
from uuid import UUID, uuid4

from sqlalchemy import (
    ARRAY,
    Boolean,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base
from app.models.enums import enum_column


class PrivacyLevel(StrEnum):
    # TikTok's privacy_level values. Public accounts get PUBLIC_TO_EVERYONE, private accounts
    # FOLLOWER_OF_CREATOR; both get MUTUAL_FOLLOW_FRIENDS and SELF_ONLY.
    PUBLIC_TO_EVERYONE = "PUBLIC_TO_EVERYONE"
    MUTUAL_FOLLOW_FRIENDS = "MUTUAL_FOLLOW_FRIENDS"
    FOLLOWER_OF_CREATOR = "FOLLOWER_OF_CREATOR"
    SELF_ONLY = "SELF_ONLY"


class TikTokConnectStatus(StrEnum):
    WAITING_FOR_TIKTOK = "WAITING_FOR_TIKTOK"
    AWAITING_CONFIRMATION = "AWAITING_CONFIRMATION"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"


class TikTokConnectSession(Base):
    """One TikTok login started by one admin in one tenant.

    The browser carries only "<tenant>.<secret>" as the OAuth state; the row keeps the secret's
    SHA-256. The callback stores the tokens encrypted and the creator it found; nothing is bound
    until the same admin confirms. The tokens move to the account (or are wiped) on completion.
    """

    __tablename__ = "tiktok_connect_sessions"
    __table_args__ = (UniqueConstraint("state_hash"),)

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    tenant_id: Mapped[UUID] = mapped_column(ForeignKey("tenants.id"))
    state_hash: Mapped[str] = mapped_column(String(64))
    initiated_by: Mapped[str] = mapped_column(String(128))
    # Set when the login refreshes one existing account; the TikTok user must be the same one.
    reconnect_account_id: Mapped[UUID | None]
    return_path: Mapped[str] = mapped_column(String(200))
    status: Mapped[TikTokConnectStatus] = mapped_column(enum_column(TikTokConnectStatus))
    error_code: Mapped[str | None] = mapped_column(String(64))
    open_id: Mapped[str | None] = mapped_column(String(64))
    granted_scopes: Mapped[list[str] | None] = mapped_column(ARRAY(String(64)))
    # Access and refresh token sealed together; wiped when the login completes.
    token_encrypted: Mapped[str | None] = mapped_column(Text)
    token_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    refresh_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Safe creator fields from creator_info (nickname, username, options); never a token.
    creator: Mapped[dict[str, object] | None] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    callback_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class TikTokAccountProfile(Base):
    """What TikTok last said about a connected creator (creator_info), one row per account.

    TikTok requires these to be read fresh before every Direct Post; the stored copy is for
    listing and for the UI's first render only.
    """

    __tablename__ = "tiktok_account_profiles"
    __table_args__ = (
        ForeignKeyConstraint(
            ["tenant_id", "account_id"], ["channel_accounts.tenant_id", "channel_accounts.id"]
        ),
    )

    account_id: Mapped[UUID] = mapped_column(primary_key=True)
    tenant_id: Mapped[UUID] = mapped_column(ForeignKey("tenants.id"))
    nickname: Mapped[str | None] = mapped_column(String(300))
    username: Mapped[str | None] = mapped_column(String(300))
    privacy_level_options: Mapped[list[str]] = mapped_column(
        ARRAY(String(32)), server_default=text("'{}'")
    )
    comment_disabled: Mapped[bool] = mapped_column(Boolean, server_default=text("true"))
    duet_disabled: Mapped[bool] = mapped_column(Boolean, server_default=text("true"))
    stitch_disabled: Mapped[bool] = mapped_column(Boolean, server_default=text("true"))
    max_video_post_duration_sec: Mapped[int | None] = mapped_column(Integer)
    # TikTok's error code when the creator cannot post right now (e.g. spam_risk_too_many_posts).
    posting_blocked_reason: Mapped[str | None] = mapped_column(String(64))
    refresh_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
