# Social sets, access groups, their grants, tenant limits and the access audit trail (NRC-31).
#
# A social set groups a tenant's connected accounts (a brand or a region). An access group is a
# list of tenant members; a grant gives one group VIEW or PUBLISH on one set. An account is in at
# most one set; moving it changes only the binding, never the account row or its token.

from datetime import datetime
from enum import StrEnum
from uuid import UUID, uuid4

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    String,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base
from app.models.enums import enum_column


class SetPermission(StrEnum):
    # VIEW: see the set's accounts and their capabilities. PUBLISH: also schedule and publish.
    VIEW = "view"
    PUBLISH = "publish"


class AccessEventAction(StrEnum):
    """What an entry in social_access_events records. Values are part of the API."""

    SET_CREATED = "SET_CREATED"
    SET_UPDATED = "SET_UPDATED"
    ACCOUNT_ADDED = "ACCOUNT_ADDED"
    ACCOUNT_MOVED = "ACCOUNT_MOVED"
    ACCOUNT_REMOVED = "ACCOUNT_REMOVED"
    GROUP_CREATED = "GROUP_CREATED"
    GROUP_UPDATED = "GROUP_UPDATED"
    MEMBER_ADDED = "MEMBER_ADDED"
    MEMBER_REMOVED = "MEMBER_REMOVED"
    GRANT_SET = "GRANT_SET"
    GRANT_REMOVED = "GRANT_REMOVED"
    # Written by the channel_accounts trigger (migration b7d1e4a9c352), for every channel.
    ACCOUNT_CONNECTED = "ACCOUNT_CONNECTED"
    ACCOUNT_RECONNECTED = "ACCOUNT_RECONNECTED"
    ACCOUNT_STATE_CHANGED = "ACCOUNT_STATE_CHANGED"
    ACCOUNT_DISCONNECTED = "ACCOUNT_DISCONNECTED"
    # The ad account of a social set (NRC-51), written by app/services/meta_ads.py.
    AD_ACCOUNT_BOUND = "AD_ACCOUNT_BOUND"
    AD_ACCOUNT_UNBOUND = "AD_ACCOUNT_UNBOUND"
    AD_ACCOUNT_STATE_CHANGED = "AD_ACCOUNT_STATE_CHANGED"
    # Ad spend pacing (NRC-54), written by app/services/ad_spend.py when a campaign's pacing
    # enters an alert state (AHEAD, OVER_BUDGET) or leaves it.
    AD_PACING_ALERT = "AD_PACING_ALERT"
    AD_PACING_CLEARED = "AD_PACING_CLEARED"
    # NRC-13: a data deletion request from Meta or Threads removed the connecting person's
    # data from the account (app/services/provider_callbacks.py). details hold no personal data.
    ACCOUNT_DATA_DELETED = "ACCOUNT_DATA_DELETED"
    # Written by the dispatch gate (app/services/dispatch_gate.py).
    DISPATCH_ALLOWED = "DISPATCH_ALLOWED"
    DISPATCH_BLOCKED = "DISPATCH_BLOCKED"


class SocialSet(Base):
    __tablename__ = "social_sets"
    __table_args__ = (
        UniqueConstraint("tenant_id", "id"),
        # name_key: NFKC + casefold of the name, so "Brand A" and "brand a" are one set.
        UniqueConstraint("tenant_id", "name_key"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    tenant_id: Mapped[UUID] = mapped_column(ForeignKey("tenants.id"))
    name: Mapped[str] = mapped_column(String(120))
    name_key: Mapped[str] = mapped_column(String(120))
    description: Mapped[str | None] = mapped_column(String(500))
    created_by: Mapped[str] = mapped_column(String(128))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class SocialSetAccount(Base):
    # The binding of one account to its set. One row per account: an account is in one set.

    __tablename__ = "social_set_accounts"
    __table_args__ = (
        ForeignKeyConstraint(
            ["tenant_id", "social_set_id"], ["social_sets.tenant_id", "social_sets.id"]
        ),
        ForeignKeyConstraint(
            ["tenant_id", "account_id"], ["channel_accounts.tenant_id", "channel_accounts.id"]
        ),
        Index("ix_social_set_accounts_tenant_id_social_set_id", "tenant_id", "social_set_id"),
    )

    tenant_id: Mapped[UUID] = mapped_column(primary_key=True)
    account_id: Mapped[UUID] = mapped_column(primary_key=True)
    social_set_id: Mapped[UUID]
    added_by: Mapped[str] = mapped_column(String(128))
    added_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class AccessGroup(Base):
    __tablename__ = "access_groups"
    __table_args__ = (
        UniqueConstraint("tenant_id", "id"),
        UniqueConstraint("tenant_id", "name_key"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    tenant_id: Mapped[UUID] = mapped_column(ForeignKey("tenants.id"))
    name: Mapped[str] = mapped_column(String(120))
    name_key: Mapped[str] = mapped_column(String(120))
    description: Mapped[str | None] = mapped_column(String(500))
    created_by: Mapped[str] = mapped_column(String(128))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class AccessGroupMember(Base):
    # A tenant member in a group. Removing the membership removes this row (cascade), and the
    # member's roles still decide what they may do: a group never adds a role, tenant or study.

    __tablename__ = "access_group_members"
    __table_args__ = (
        ForeignKeyConstraint(
            ["tenant_id", "group_id"], ["access_groups.tenant_id", "access_groups.id"]
        ),
        ForeignKeyConstraint(
            ["tenant_id", "user_sub"],
            ["memberships.tenant_id", "memberships.user_sub"],
            ondelete="CASCADE",
        ),
        Index("ix_access_group_members_tenant_id_user_sub", "tenant_id", "user_sub"),
    )

    tenant_id: Mapped[UUID] = mapped_column(primary_key=True)
    group_id: Mapped[UUID] = mapped_column(primary_key=True)
    user_sub: Mapped[str] = mapped_column(String(128), primary_key=True)
    added_by: Mapped[str] = mapped_column(String(128))
    added_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class AccessGroupGrant(Base):
    __tablename__ = "access_group_grants"
    __table_args__ = (
        ForeignKeyConstraint(
            ["tenant_id", "group_id"], ["access_groups.tenant_id", "access_groups.id"]
        ),
        ForeignKeyConstraint(
            ["tenant_id", "social_set_id"], ["social_sets.tenant_id", "social_sets.id"]
        ),
        Index("ix_access_group_grants_tenant_id_social_set_id", "tenant_id", "social_set_id"),
    )

    tenant_id: Mapped[UUID] = mapped_column(primary_key=True)
    group_id: Mapped[UUID] = mapped_column(primary_key=True)
    social_set_id: Mapped[UUID] = mapped_column(primary_key=True)
    permission: Mapped[SetPermission] = mapped_column(enum_column(SetPermission))
    granted_by: Mapped[str] = mapped_column(String(128))
    granted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class SocialEntitlement(Base):
    """Configured limits for one tenant. NULL means no limit. Set by an operator script.

    Lowering a limit never deletes anything: usage above it is reported as overage and only new
    connections, sets or set additions are refused.
    """

    __tablename__ = "social_entitlements"
    __table_args__ = (
        CheckConstraint("max_connected_accounts >= 0", name="max_connected_accounts_non_negative"),
        CheckConstraint("max_social_sets >= 0", name="max_social_sets_non_negative"),
        CheckConstraint("max_accounts_per_set >= 0", name="max_accounts_per_set_non_negative"),
    )

    tenant_id: Mapped[UUID] = mapped_column(ForeignKey("tenants.id"), primary_key=True)
    max_connected_accounts: Mapped[int | None] = mapped_column(Integer)
    max_social_sets: Mapped[int | None] = mapped_column(Integer)
    max_accounts_per_set: Mapped[int | None] = mapped_column(Integer)
    updated_by: Mapped[str] = mapped_column(String(128))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class SocialAccessEvent(Base):
    """Append-only history of sets, groups, grants, account connections and dispatch checks.

    No foreign keys: history outlives what it names. The app may insert and read, never change.
    """

    __tablename__ = "social_access_events"
    __table_args__ = (
        Index(
            "ix_social_access_events_tenant_id_account_id_occurred_at",
            "tenant_id",
            "account_id",
            "occurred_at",
        ),
        Index(
            "ix_social_access_events_tenant_id_social_set_id_occurred_at",
            "tenant_id",
            "social_set_id",
            "occurred_at",
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, server_default=text("gen_random_uuid()"))
    tenant_id: Mapped[UUID] = mapped_column(ForeignKey("tenants.id"))
    # clock_timestamp(), not now(): several events in one transaction keep their order.
    occurred_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("clock_timestamp()")
    )
    # Cognito sub of who did it; NULL for system changes (a provider check, the dispatcher).
    actor: Mapped[str | None] = mapped_column(String(128))
    action: Mapped[AccessEventAction] = mapped_column(enum_column(AccessEventAction))
    account_id: Mapped[UUID | None]
    social_set_id: Mapped[UUID | None]
    group_id: Mapped[UUID | None]
    subject_sub: Mapped[str | None] = mapped_column(String(128))
    # Safe fields only: states, versions, reasons. Never a token.
    details: Mapped[dict[str, object]] = mapped_column(JSONB, server_default=text("'{}'::jsonb"))
