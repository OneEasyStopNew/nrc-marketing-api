# Tenants and the memberships that grant users access to them.

from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import (
    ARRAY,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    String,
    false,
    func,
    true,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class Tenant(Base):
    __tablename__ = "tenants"

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    name: Mapped[str] = mapped_column(String(200))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    # NRC-65: one login holding every capability may approve and activate its own work. Only
    # the owner changes it (scripts/set_one_person_mode.py); the API role can only read it.
    one_person_mode: Mapped[bool] = mapped_column(server_default=false())
    one_person_mode_changed_by: Mapped[str | None] = mapped_column(String(200))
    one_person_mode_changed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class OnePersonModeEvent(Base):
    # Every time an operator turns one-person mode on or off, kept for good (NRC-65): the
    # tenant row only holds the latest change. Written by the owner script only; the API and
    # worker roles have no grant.

    __tablename__ = "one_person_mode_events"

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    tenant_id: Mapped[UUID] = mapped_column(ForeignKey("tenants.id"), index=True)
    from_mode: Mapped[bool]
    to_mode: Mapped[bool]
    changed_by: Mapped[str] = mapped_column(String(200))
    # The sign-off this change rests on: who approved it, and for which scope.
    reference: Mapped[str] = mapped_column(String(500))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Membership(Base):
    # A user's current access to one tenant. It is checked on every request, not cached.

    __tablename__ = "memberships"

    tenant_id: Mapped[UUID] = mapped_column(ForeignKey("tenants.id"), primary_key=True)
    user_sub: Mapped[str] = mapped_column(String(128), primary_key=True, index=True)
    roles: Mapped[list[str]] = mapped_column(ARRAY(String(32)))
    # Shown instead of the Cognito sub wherever the UI names who did something.
    display_name: Mapped[str | None] = mapped_column(String(200))
    is_active: Mapped[bool] = mapped_column(server_default=true())
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class MembershipStudy(Base):
    # Grants a member access to one study inside the tenant.

    __tablename__ = "membership_studies"
    __table_args__ = (
        ForeignKeyConstraint(
            ["tenant_id", "user_sub"],
            ["memberships.tenant_id", "memberships.user_sub"],
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(["tenant_id", "study_id"], ["studies.tenant_id", "studies.id"]),
    )

    tenant_id: Mapped[UUID] = mapped_column(primary_key=True)
    user_sub: Mapped[str] = mapped_column(String(128), primary_key=True)
    study_id: Mapped[UUID] = mapped_column(primary_key=True)
