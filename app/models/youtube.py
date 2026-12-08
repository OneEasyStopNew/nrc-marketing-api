# Google sign-ins that connect YouTube channels (NRC-37). The connected channel itself is a row in
# channel_accounts (channel = youtube), so social sets and publications reference it like any
# other account. Upload progress is kept by the publication scheduler (NRC-14), not here.

from datetime import datetime
from enum import StrEnum
from uuid import UUID, uuid4

from sqlalchemy import (
    ARRAY,
    DateTime,
    ForeignKey,
    Index,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base
from app.models.channel_accounts import ChannelAccount
from app.models.enums import enum_column


class YouTubeConnectStatus(StrEnum):
    WAITING_FOR_GOOGLE = "WAITING_FOR_GOOGLE"
    AWAITING_SELECTION = "AWAITING_SELECTION"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"


class YouTubeConnectSession(Base):
    """One Google sign-in started by one admin in one tenant to connect YouTube channels.

    The browser carries only "<tenant>.<secret>" as the OAuth state; the row keeps the secret's
    SHA-256 and the PKCE verifier (encrypted). The callback stores the refresh token encrypted and
    the channels it can see; nothing is bound until the same admin picks a channel.
    """

    __tablename__ = "youtube_connect_sessions"
    __table_args__ = (UniqueConstraint("state_hash"),)

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    tenant_id: Mapped[UUID] = mapped_column(ForeignKey("tenants.id"))
    state_hash: Mapped[str] = mapped_column(String(64))
    code_verifier_encrypted: Mapped[str] = mapped_column(Text)
    initiated_by: Mapped[str] = mapped_column(String(128))
    # Set when the sign-in refreshes one existing channel instead of adding new ones.
    reconnect_account_id: Mapped[UUID | None]
    return_path: Mapped[str] = mapped_column(String(200))
    status: Mapped[YouTubeConnectStatus] = mapped_column(enum_column(YouTubeConnectStatus))
    error_code: Mapped[str | None] = mapped_column(String(64))
    refresh_token_encrypted: Mapped[str | None] = mapped_column(Text)
    granted_scopes: Mapped[list[str] | None] = mapped_column(ARRAY(String(128)))
    # Safe fields only (channel id, title, handle, what is missing); never a token.
    candidates: Mapped[list[dict[str, object]] | None] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    callback_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


# A YouTube channel may be connected in one tenant at a time. Unique indexes apply across RLS, so
# a second tenant's bind fails here without either tenant seeing the other's row.
Index(
    "uq_channel_accounts_youtube_active",
    ChannelAccount.provider_account_id,
    unique=True,
    postgresql_where=text("channel = 'youtube' AND state <> 'DISCONNECTED'"),
)
