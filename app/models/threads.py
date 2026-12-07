# Threads login sessions (NRC-34). Connected Threads accounts live in channel_accounts (NRC-13).

from datetime import datetime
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
from app.models.channel_accounts import ConnectStatus
from app.models.enums import enum_column


class ThreadsConnectSession(Base):
    """One Threads login started by one admin in one tenant.

    Same shape of protection as the Meta login: the browser carries "<tenant>.<secret>" as the
    OAuth state and the row keeps only the secret's SHA-256. The callback stores the long-lived
    token encrypted together with the Threads profile it belongs to; nothing is bound until the
    admin who started the login confirms that profile. The token is wiped on completion.
    """

    __tablename__ = "threads_connect_sessions"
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
    initiated_by: Mapped[str] = mapped_column(String(128))
    reconnect_account_id: Mapped[UUID | None]
    return_path: Mapped[str] = mapped_column(String(200))
    status: Mapped[ConnectStatus] = mapped_column(enum_column(ConnectStatus))
    error_code: Mapped[str | None] = mapped_column(String(64))
    # The profile the login returned; shown to the admin before anything is bound.
    threads_user_id: Mapped[str | None] = mapped_column(String(64))
    username: Mapped[str | None] = mapped_column(String(300))
    profile_name: Mapped[str | None] = mapped_column(String(300))
    granted_scopes: Mapped[list[str] | None] = mapped_column(ARRAY(String(64)))
    user_token_encrypted: Mapped[str | None] = mapped_column(Text)
    token_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    callback_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
