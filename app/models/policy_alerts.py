# In-app alerts about Meta's ad policies (NRC-70).
#
# policy_alerts: one row per ad Meta disapproved. The hourly ad spend sync (marketing_worker)
# opens and refreshes them; logins that manage rules list and dismiss them (marketing_app never
# inserts). policy_review_reminders: when each login last dismissed the weekly "review Meta's ad
# rules" reminder. No row means never dismissed.

from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    String,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base
from app.models.enums import PolicyAlertKind, enum_column


class PolicyAlert(Base):
    """An alert that Meta disapproved one of the tenant's ads.

    One row per ad, ever (tenant, kind, meta_ad_id): a later disapproval of the same ad reopens
    the row instead of adding one. resolved_at is set when Meta stops disapproving the ad;
    dismissed_at when a login hides it.
    """

    __tablename__ = "policy_alerts"
    __table_args__ = (
        UniqueConstraint("tenant_id", "id"),
        UniqueConstraint("tenant_id", "kind", "meta_ad_id", name="uq_policy_alerts_ad"),
        ForeignKeyConstraint(
            ["tenant_id", "social_set_id"], ["social_sets.tenant_id", "social_sets.id"]
        ),
        CheckConstraint(
            "(dismissed_at IS NULL) = (dismissed_by IS NULL)", name="dismissed_by_matches_at"
        ),
        Index("ix_policy_alerts_tenant_id_opened_at", "tenant_id", "opened_at"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    tenant_id: Mapped[UUID] = mapped_column(ForeignKey("tenants.id"))
    social_set_id: Mapped[UUID]
    ad_account_id: Mapped[str] = mapped_column(String(64))
    kind: Mapped[PolicyAlertKind] = mapped_column(enum_column(PolicyAlertKind))
    meta_ad_id: Mapped[str] = mapped_column(String(64))
    ad_name: Mapped[str] = mapped_column(String(400))
    # Meta's reasons for the disapproval, as short texts.
    reasons: Mapped[list[str]] = mapped_column(JSONB, server_default=text("'[]'::jsonb"))
    opened_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    # The last sync that still saw the ad disapproved.
    last_seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    # Meta shows the ad ACTIVE again.
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    dismissed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # The login (token subject) that dismissed it.
    dismissed_by: Mapped[str | None] = mapped_column(String(128))
    # When this alert's email was queued (NRC-100); NULL means not queued yet. Alerts that existed
    # before the column carry the migration time, so turning email on sends no backlog. The API
    # cannot write it.
    email_queued_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class PolicyReviewReminder(Base):
    # When one login last dismissed the weekly reminder to review Meta's ad rules.

    __tablename__ = "policy_review_reminders"

    tenant_id: Mapped[UUID] = mapped_column(ForeignKey("tenants.id"), primary_key=True)
    # The login's token subject, as in tenant_ad_controls.changed_by.
    user_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    last_dismissed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
