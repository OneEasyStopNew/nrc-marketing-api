# X logins (NRC-71). Connected X accounts live in channel_accounts (channel "x", NRC-13/NRC-31).

from datetime import datetime
from enum import StrEnum
from uuid import UUID, uuid4

from sqlalchemy import (
    ARRAY,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base
from app.models.enums import enum_column


class XConnectStatus(StrEnum):
    WAITING_FOR_X = "WAITING_FOR_X"
    AWAITING_SELECTION = "AWAITING_SELECTION"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"


class XConnectSession(Base):
    """One X login started by one admin in one tenant.

    The browser carries only "<tenant>.<secret>" as the OAuth state; the row keeps the secret's
    SHA-256 and the PKCE verifier (encrypted). The callback stores the refresh token encrypted
    with the X profile it belongs to; nothing is bound until the admin who started the login
    confirms that profile. The token is wiped on completion.
    """

    __tablename__ = "x_connect_sessions"
    __table_args__ = (
        UniqueConstraint("state_hash"),
        # Same-tenant reference: a session can only refresh an account of its own tenant.
        ForeignKeyConstraint(
            ["tenant_id", "reconnect_account_id"],
            ["channel_accounts.tenant_id", "channel_accounts.id"],
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    tenant_id: Mapped[UUID] = mapped_column(ForeignKey("tenants.id"))
    state_hash: Mapped[str] = mapped_column(String(64))
    code_verifier_encrypted: Mapped[str] = mapped_column(Text)
    initiated_by: Mapped[str] = mapped_column(String(128))
    reconnect_account_id: Mapped[UUID | None]
    return_path: Mapped[str] = mapped_column(String(200))
    status: Mapped[XConnectStatus] = mapped_column(enum_column(XConnectStatus))
    error_code: Mapped[str | None] = mapped_column(String(64))
    # The profile the login returned; shown to the admin before anything is bound.
    x_user_id: Mapped[str | None] = mapped_column(String(32))
    username: Mapped[str | None] = mapped_column(String(50))
    profile_name: Mapped[str | None] = mapped_column(String(300))
    granted_scopes: Mapped[list[str] | None] = mapped_column(ARRAY(String(64)))
    refresh_token_encrypted: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    callback_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
