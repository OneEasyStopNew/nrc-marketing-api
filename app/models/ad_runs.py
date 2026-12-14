# Running a published Facebook Page post as a Meta ad (NRC-52): the ad run (campaign, ad set,
# creative and ad on the social set's ad account), the study's ad settings (IRB number and
# monthly cap), the tenant's emergency stop and the audit trail.

from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from typing import Final
from uuid import UUID, uuid4

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Numeric,
    SmallInteger,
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

AD_STATE_MESSAGE_MAX_CHARS: Final = 500
AD_REASON_MAX_CHARS: Final = 500
META_ID_MAX_CHARS: Final = 64
IRB_NUMBER_MAX_CHARS: Final = 64
CAMPAIGN_CODE_MAX_CHARS: Final = 64


class AdRunState(StrEnum):
    """Where an ad run is. Shown to the UI, so the values are part of the API.

    CREATING: the Meta objects are being created (all PAUSED). UNKNOWN: a Meta call may have
    reached Meta and its answer was lost: reconcile looks it up, nothing is sent again blindly.
    FAILED: Meta refused a step; retry continues from the step that failed. PAUSED: everything
    exists on Meta and nothing delivers. ACTIVE: a second person activated it.
    """

    CREATING = "CREATING"
    UNKNOWN = "UNKNOWN"
    FAILED = "FAILED"
    PAUSED = "PAUSED"
    ACTIVE = "ACTIVE"


class AdStep(StrEnum):
    """The Meta objects of a run, in creation order."""

    CAMPAIGN = "CAMPAIGN"
    AD_SET = "AD_SET"
    CREATIVE = "CREATIVE"
    AD = "AD"


class AdOperation(StrEnum):
    """A change sent to Meta. Recorded (committed) before the call, cleared on its outcome."""

    CREATE = "CREATE"
    ACTIVATE = "ACTIVATE"
    PAUSE = "PAUSE"
    BUDGET = "BUDGET"


class BudgetType(StrEnum):
    DAILY = "DAILY"
    LIFETIME = "LIFETIME"


class PauseReason(StrEnum):
    MANUAL = "MANUAL"
    EMERGENCY_STOP = "EMERGENCY_STOP"
    RECRUITMENT_ENDED = "RECRUITMENT_ENDED"


class AdRunAction(StrEnum):
    """Audit actions (ad_run_events.action)."""

    CREATE_REQUESTED = "CREATE_REQUESTED"
    META_OBJECT_CREATED = "META_OBJECT_CREATED"
    CREATED_PAUSED = "CREATED_PAUSED"
    META_REFUSED = "META_REFUSED"
    OUTCOME_UNKNOWN = "OUTCOME_UNKNOWN"
    RECONCILED = "RECONCILED"
    ACTIVATED = "ACTIVATED"
    PAUSED = "PAUSED"
    BUDGET_CHANGE_REQUESTED = "BUDGET_CHANGE_REQUESTED"
    BUDGET_CHANGE_REJECTED = "BUDGET_CHANGE_REJECTED"
    BUDGET_CHANGED = "BUDGET_CHANGED"
    EMERGENCY_STOP = "EMERGENCY_STOP"
    EMERGENCY_STOP_LIFTED = "EMERGENCY_STOP_LIFTED"
    STUDY_AD_SETTINGS_CHANGED = "STUDY_AD_SETTINGS_CHANGED"


class StudyAdSettings(Base):
    """What a study needs before it may advertise: a monthly spend cap, and its IRB number if any.

    Studies are imported (NRC-1) and carry no IRB number, so it is kept here, set by a tenant
    admin. It is optional (NRC-65): the regulatory team handles IRB by email and ads never wait
    for it. The cap is in the ad account currency's basic unit (cents for USD); runs whose
    budgets could exceed it in any calendar month (UTC) are refused (docs/ads.md).
    """

    __tablename__ = "study_ad_settings"
    __table_args__ = (
        ForeignKeyConstraint(["tenant_id", "study_id"], ["studies.tenant_id", "studies.id"]),
        CheckConstraint("monthly_spend_cap > 0", name="cap_positive"),
    )

    tenant_id: Mapped[UUID] = mapped_column(primary_key=True)
    study_id: Mapped[UUID] = mapped_column(primary_key=True)
    irb_number: Mapped[str | None] = mapped_column(String(IRB_NUMBER_MAX_CHARS))
    monthly_spend_cap: Mapped[int] = mapped_column(BigInteger)
    currency: Mapped[str] = mapped_column(String(3))
    # NRC-63: the study's page on NRC's "Apply to Study" site (https, host in ADS_APPLY_HOSTS).
    # An ad of this study sends people there with its campaign code; None: no link ads.
    apply_url: Mapped[str | None] = mapped_column(Text)
    # The ETag that updates check (If-Match).
    version: Mapped[int] = mapped_column(server_default=text("1"))
    updated_by: Mapped[str] = mapped_column(String(128))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class AdRun(Base):
    """One published Page post run as one Meta ad: campaign, ad set, creative and ad.

    Every Meta object is created PAUSED with a name carrying this run's id, so a lost answer is
    found again by name instead of being created twice. The step in flight is committed before
    each Meta call (pending_operation, pending_step, pending_since) and the returned id is
    committed right after it. One run per publication.
    """

    __tablename__ = "ad_runs"
    __table_args__ = (
        UniqueConstraint("tenant_id", "id"),
        UniqueConstraint("tenant_id", "publication_id"),
        ForeignKeyConstraint(
            ["tenant_id", "publication_id"], ["publications.tenant_id", "publications.id"]
        ),
        ForeignKeyConstraint(["tenant_id", "study_id"], ["studies.tenant_id", "studies.id"]),
        ForeignKeyConstraint(
            ["tenant_id", "ad_account_ref"],
            ["social_set_ad_accounts.tenant_id", "social_set_ad_accounts.id"],
        ),
        CheckConstraint("age_min >= 18 AND age_max <= 65 AND age_min <= age_max", name="ages"),
        CheckConstraint("radius_miles BETWEEN 1 AND 50", name="radius"),
        CheckConstraint("budget_amount > 0", name="budget_positive"),
        CheckConstraint(
            "pending_budget_amount IS NULL OR pending_budget_amount > 0",
            name="pending_budget_positive",
        ),
        CheckConstraint("end_at > start_at", name="dates_in_order"),
        Index("ix_ad_runs_tenant_id_created_at", "tenant_id", "created_at"),
        # NRC-54's recruitment writer finds a campaign code's runs (and their ad account).
        Index("ix_ad_runs_campaign_code", "tenant_id", "campaign_code"),
        # The sweep and the monthly cap read the runs that may still spend.
        Index(
            "ix_ad_runs_tenant_id_study_id_live",
            "tenant_id",
            "study_id",
            postgresql_where=text("state <> 'FAILED' OR meta_campaign_id IS NOT NULL"),
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    tenant_id: Mapped[UUID] = mapped_column(ForeignKey("tenants.id"))
    study_id: Mapped[UUID]
    publication_id: Mapped[UUID]
    # The NRC-12 approval of the published version; its guard is re-run before create and
    # activate.
    approval_id: Mapped[UUID]
    channel_account_id: Mapped[UUID]
    social_set_id: Mapped[UUID]
    # social_set_ad_accounts.id (NRC-51) and Meta's account id at creation.
    ad_account_ref: Mapped[UUID]
    meta_ad_account_id: Mapped[str] = mapped_column(String(META_ID_MAX_CHARS))
    currency: Mapped[str] = mapped_column(String(3))
    # "<page id>_<post id>" of the published post.
    object_story_id: Mapped[str] = mapped_column(String(130))
    # Base of every Meta object name: "NRC-<run id>".
    name: Mapped[str] = mapped_column(String(64))
    objective: Mapped[str] = mapped_column(String(32))
    optimization_goal: Mapped[str] = mapped_column(String(32))
    # Audience (NRC-53 seam): a site preset and a radius around it, and an age range.
    site_key: Mapped[str] = mapped_column(String(64))
    site_label: Mapped[str] = mapped_column(String(120))
    latitude: Mapped[Decimal] = mapped_column(Numeric(9, 6))
    longitude: Mapped[Decimal] = mapped_column(Numeric(10, 6))
    radius_miles: Mapped[int] = mapped_column(SmallInteger)
    age_min: Mapped[int] = mapped_column(SmallInteger)
    age_max: Mapped[int] = mapped_column(SmallInteger)
    # Money in the ad account currency's basic unit (cents for USD).
    budget_type: Mapped[BudgetType] = mapped_column(enum_column(BudgetType))
    budget_amount: Mapped[int] = mapped_column(BigInteger)
    start_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    end_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    # NRC-63 seam: the post's apply link (host allow-listed) and the code added to clicks.
    apply_url: Mapped[str | None] = mapped_column(Text)
    campaign_code: Mapped[str | None] = mapped_column(String(CAMPAIGN_CODE_MAX_CHARS))
    # NRC-63: a link ad is its own copy of the approved post (the organic post can't get a link
    # or button). The approved caption and image, fixed when the run is created; the image URL
    # Meta fetches is signed only when the creative is made, never stored.
    ad_message: Mapped[str | None] = mapped_column(Text)
    ad_image_bucket: Mapped[str | None] = mapped_column(String(255))
    ad_image_key: Mapped[str | None] = mapped_column(Text)
    ad_image_version_id: Mapped[str | None] = mapped_column(String(1024))
    state: Mapped[AdRunState] = mapped_column(enum_column(AdRunState))
    # Why it is FAILED/UNKNOWN or paused (a code the UI switches on).
    state_code: Mapped[str | None] = mapped_column(String(64))
    state_message: Mapped[str | None] = mapped_column(String(AD_STATE_MESSAGE_MAX_CHARS))
    pause_reason: Mapped[PauseReason | None] = mapped_column(enum_column(PauseReason))
    # Bumped on every change: the ETag commands check (If-Match), and the claim on a Meta call.
    version: Mapped[int] = mapped_column(server_default=text("1"))
    pending_operation: Mapped[AdOperation | None] = mapped_column(enum_column(AdOperation))
    pending_step: Mapped[AdStep | None] = mapped_column(enum_column(AdStep))
    pending_since: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Identifies the change in flight: whoever finishes it checks the claim is still theirs (a
    # pause may take over from an activation or a budget change).
    pending_claim: Mapped[UUID | None]
    # Who asked for the change in flight (null for the worker's auto-pause).
    pending_by: Mapped[str | None] = mapped_column(String(128))
    meta_campaign_id: Mapped[str | None] = mapped_column(String(META_ID_MAX_CHARS))
    meta_ad_set_id: Mapped[str | None] = mapped_column(String(META_ID_MAX_CHARS))
    meta_creative_id: Mapped[str | None] = mapped_column(String(META_ID_MAX_CHARS))
    meta_ad_id: Mapped[str | None] = mapped_column(String(META_ID_MAX_CHARS))
    # A budget change waiting for a second person (approval:decide).
    pending_budget_amount: Mapped[int | None] = mapped_column(BigInteger)
    budget_requested_by: Mapped[str | None] = mapped_column(String(128))
    budget_requested_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # True when the run went to the labelled simulator (ADS_MODE=simulator): nothing on Meta.
    simulated: Mapped[bool] = mapped_column(server_default=text("false"))
    created_by: Mapped[str] = mapped_column(String(128))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    activated_by: Mapped[str | None] = mapped_column(String(128))
    activated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    paused_by: Mapped[str | None] = mapped_column(String(128))
    paused_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class TenantAdControl(Base):
    """A tenant's emergency stop for ads: while stopped, every run is paused on Meta and none
    can be activated. The row stays after the stop is lifted so the last change is visible."""

    __tablename__ = "tenant_ad_controls"

    tenant_id: Mapped[UUID] = mapped_column(ForeignKey("tenants.id"), primary_key=True)
    stopped: Mapped[bool]
    # Free text: shown in the API, never logged.
    reason: Mapped[str | None] = mapped_column(String(AD_REASON_MAX_CHARS))
    changed_by: Mapped[str] = mapped_column(String(128))
    changed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class AdRunEvent(Base):
    """Append-only audit of ads: who did what, when, with Meta ids and amounts in details.

    actor is null for the worker (auto-pause). ad_run_id is null for tenant-wide events (the
    emergency stop) and study settings changes (study_id set).
    """

    __tablename__ = "ad_run_events"
    __table_args__ = (
        ForeignKeyConstraint(["tenant_id", "ad_run_id"], ["ad_runs.tenant_id", "ad_runs.id"]),
        Index("ix_ad_run_events_tenant_id_ad_run_id", "tenant_id", "ad_run_id", "occurred_at"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, server_default=text("gen_random_uuid()"))
    tenant_id: Mapped[UUID] = mapped_column(ForeignKey("tenants.id"))
    ad_run_id: Mapped[UUID | None]
    study_id: Mapped[UUID | None]
    action: Mapped[AdRunAction] = mapped_column(enum_column(AdRunAction))
    actor: Mapped[str | None] = mapped_column(String(128))
    occurred_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    details: Mapped[dict[str, object]] = mapped_column(JSONB, server_default=text("'{}'::jsonb"))
