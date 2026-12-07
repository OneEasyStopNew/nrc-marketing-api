# The Meta ad account bound to a social set (NRC-51): one per set, chosen by a tenant admin.

from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import (
    ARRAY,
    BigInteger,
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
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base
from app.models.channel_accounts import AccountState
from app.models.enums import enum_column


class SocialSetAdAccount(Base):
    """One Meta ad account for one social set, with its encrypted token.

    The token is the long-lived user token of the admin who bound it, encrypted with the context
    "meta-ad-account:<tenant>:<id>". Unbinding keeps the row (state DISCONNECTED, token wiped)
    so history that names it stays readable; binding the set again reuses the row. Spend cap and
    amount spent are Meta's numbers in the currency's basic unit (cents for USD).
    """

    __tablename__ = "social_set_ad_accounts"
    __table_args__ = (
        UniqueConstraint("tenant_id", "id"),
        UniqueConstraint("tenant_id", "social_set_id"),
        ForeignKeyConstraint(
            ["tenant_id", "social_set_id"], ["social_sets.tenant_id", "social_sets.id"]
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    tenant_id: Mapped[UUID] = mapped_column(ForeignKey("tenants.id"))
    social_set_id: Mapped[UUID]
    # Meta's numeric account_id, without the "act_" prefix.
    ad_account_id: Mapped[str] = mapped_column(String(64))
    name: Mapped[str] = mapped_column(String(300))
    currency: Mapped[str] = mapped_column(String(3))
    timezone_name: Mapped[str] = mapped_column(String(64))
    # Meta's account_status (1 ACTIVE, 2 DISABLED, ...) and disable_reason (0 NONE, ...).
    account_status: Mapped[int] = mapped_column(Integer)
    disable_reason: Mapped[int] = mapped_column(Integer)
    spend_cap: Mapped[int | None] = mapped_column(BigInteger)
    amount_spent: Mapped[int] = mapped_column(BigInteger)
    business_id: Mapped[str | None] = mapped_column(String(64))
    business_name: Mapped[str | None] = mapped_column(String(300))
    state: Mapped[AccountState] = mapped_column(enum_column(AccountState))
    state_reason: Mapped[str | None] = mapped_column(Text)
    granted_scopes: Mapped[list[str]] = mapped_column(
        ARRAY(String(64)), server_default=text("'{}'")
    )
    missing_permissions: Mapped[list[str]] = mapped_column(
        ARRAY(String(64)), server_default=text("'{}'")
    )
    token_encrypted: Mapped[str | None] = mapped_column(Text)
    token_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    meta_user_id: Mapped[str | None] = mapped_column(String(64))
    connected_by: Mapped[str] = mapped_column(String(128))
    connected_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    last_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    disconnected_by: Mapped[str | None] = mapped_column(String(128))
    disconnected_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
