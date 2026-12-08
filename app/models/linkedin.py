# LinkedIn login sessions that bind organization Pages and member profiles (NRC-36).

from datetime import datetime
from enum import StrEnum
from uuid import UUID, uuid4

from sqlalchemy import ARRAY, DateTime, ForeignKey, String, Text, UniqueConstraint, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base
from app.models.enums import enum_column


class LinkedInConnectStatus(StrEnum):
    WAITING_FOR_LINKEDIN = "WAITING_FOR_LINKEDIN"
    AWAITING_SELECTION = "AWAITING_SELECTION"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"


class LinkedInConnectSession(Base):
    """One LinkedIn login started by one user in one tenant.

    Same shape as the Meta login (NRC-13): the browser carries only "<tenant>.<secret>" as the
    OAuth state and the row keeps the secret's SHA-256. The callback stores the member's tokens
    encrypted and the organizations LinkedIn listed for that member; nothing is bound until the
    same user picks accounts. The tokens are wiped on completion.
    """

    __tablename__ = "linkedin_connect_sessions"
    __table_args__ = (UniqueConstraint("state_hash"),)

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    tenant_id: Mapped[UUID] = mapped_column(ForeignKey("tenants.id"))
    state_hash: Mapped[str] = mapped_column(String(64))
    initiated_by: Mapped[str] = mapped_column(String(128))
    # Set when the login refreshes one existing account instead of adding new ones.
    reconnect_account_id: Mapped[UUID | None]
    return_path: Mapped[str] = mapped_column(String(200))
    status: Mapped[LinkedInConnectStatus] = mapped_column(enum_column(LinkedInConnectStatus))
    error_code: Mapped[str | None] = mapped_column(String(64))
    # The member's person id; LinkedIn scopes it to this LinkedIn app.
    member_id: Mapped[str | None] = mapped_column(String(64))
    # Access and refresh token together, encrypted (app.core.crypto), bound to this row.
    tokens_encrypted: Mapped[str | None] = mapped_column(Text)
    granted_scopes: Mapped[list[str] | None] = mapped_column(ARRAY(String(64)))
    # Safe fields only (ids, names, vanity names, roles, missing permissions); never a token.
    candidates: Mapped[list[dict[str, object]] | None] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    callback_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
