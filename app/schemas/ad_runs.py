# Running a published Page post as a Meta ad (NRC-52): requests and responses.
# Money is an integer in the ad account currency's basic unit (cents for USD), as Meta takes it.

from datetime import date, datetime
from decimal import Decimal
from enum import StrEnum
from typing import Annotated, Self
from uuid import UUID

from pydantic import AwareDatetime, BeforeValidator, Field, StringConstraints, model_validator

from app.core.config import AdsMode
from app.models.ad_runs import (
    AdOperation,
    AdRunAction,
    AdRunState,
    AdStep,
    BudgetType,
    PauseReason,
)
from app.schemas.ad_spend import RecruitmentFigures
from app.schemas.common import ApiModel, DestinationUrl, RequestModel

MAX_BUDGET = 100_000_000
SiteKey = Annotated[str, StringConstraints(pattern=r"^[a-z0-9][a-z0-9-]{0,63}$")]
CampaignCode = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_-]{1,64}$")]
IrbNumber = Annotated[
    str, StringConstraints(strip_whitespace=True, pattern=r"^[A-Za-z0-9][A-Za-z0-9 ./_-]{1,63}$")
]


def _blank_to_none(value: object) -> object:
    # NRC-65: a cleared IRB field in the form arrives as "" or spaces; store it as no IRB number.
    if isinstance(value, str) and not value.strip():
        return None
    return value


OptionalIrbNumber = Annotated[IrbNumber | None, BeforeValidator(_blank_to_none)]


class AdAudienceInput(RequestModel):
    """Who sees the ad: a radius around a study site and an age range (NRC-53 checks these)."""

    site_key: SiteKey = Field(description="A site preset key, e.g. doral.")
    radius_miles: int = Field(ge=1, le=50, description="Radius around the site, in miles.")
    age_min: int = Field(ge=18, le=65)
    age_max: int = Field(
        ge=18,
        le=65,
        description="Meta reads 65 as 65 and over, so an ad never sends it: 65 is refused for "
        "every study (409 AD_NOT_ALLOWED, rule AGE_OUTSIDE_STUDY). The highest age is 64, or the "
        "study's top age when that is lower.",
    )

    @model_validator(mode="after")
    def _ages_in_order(self) -> Self:
        if self.age_min > self.age_max:
            raise ValueError("age_min must not be above age_max")
        return self


class AdRunCreate(RequestModel):
    publication_id: UUID = Field(description="A PUBLISHED Facebook publication (NRC-14).")
    audience: AdAudienceInput
    budget_type: BudgetType
    budget_amount: int = Field(
        ge=1, le=MAX_BUDGET, description="Basic currency unit (cents for USD), per day or total."
    )
    start_at: AwareDatetime
    end_at: AwareDatetime
    campaign_code: CampaignCode | None = Field(
        default=None,
        description="NRC-63: code added to clicks on the apply link (url_tags). Leave it out and "
        "the module makes one for a run with an apply link. Refused for a run without one.",
    )

    @model_validator(mode="after")
    def _dates_in_order(self) -> Self:
        if self.end_at <= self.start_at:
            raise ValueError("end_at must be after start_at")
        return self


class AdBudgetChangeCreate(RequestModel):
    budget_amount: int = Field(ge=1, le=MAX_BUDGET, description="New amount, same budget type.")


class AdStopCreate(RequestModel):
    reason: str = Field(min_length=1, max_length=500)


class StudyAdSettingsWrite(RequestModel):
    irb_number: OptionalIrbNumber = Field(
        default=None,
        description="NRC-65: optional. The study's IRB number as on its approval letter; leave "
        "it out (or send null or blank) when the study has none. Ads never wait for it.",
    )
    monthly_spend_cap: int = Field(
        ge=100, le=MAX_BUDGET, description="Most the study may spend on ads per calendar month."
    )
    currency: str = Field(pattern=r"^[A-Z]{3}$", description="Must be the ad account's currency.")
    apply_url: DestinationUrl | None = Field(
        default=None,
        description="NRC-63: the study's page on NRC's Apply to Study site (https, host in "
        "ADS_APPLY_HOSTS). The study's ads send people there with their campaign code. Leave it "
        "out and the study's ads run without a link (engagement).",
    )


class StudyAdSettingsRead(ApiModel):
    study_id: UUID
    irb_number: str | None = Field(description="Null when the study has no IRB number.")
    monthly_spend_cap: int
    currency: str
    apply_url: str | None
    version: int
    updated_by: str
    updated_at: datetime


class AdAudienceRead(ApiModel):
    site_key: str
    site_label: str
    latitude: Decimal
    longitude: Decimal
    radius_miles: int
    age_min: int
    age_max: int


class MetaIdsRead(ApiModel):
    ad_account_id: str
    campaign_id: str | None
    ad_set_id: str | None
    creative_id: str | None
    ad_id: str | None
    object_story_id: str = Field(description="The published post: <page id>_<post id>.")


class PendingBudgetRead(ApiModel):
    budget_amount: int
    requested_by: str
    requested_at: datetime


class AdOperatorAction(StrEnum):
    # A person has to act: Meta refused a stop, so pause the campaign in Meta Ads Manager,
    # then press Pause again here to record it.
    PAUSE_IN_ADS_MANAGER = "PAUSE_IN_ADS_MANAGER"


class AdRunRead(ApiModel):
    ad_run_id: UUID
    publication_id: UUID
    study_id: UUID
    approval_id: UUID
    social_set_id: UUID
    state: AdRunState
    state_code: str | None = Field(
        description="Why it is FAILED, UNKNOWN or paused: e.g. META_REFUSED, OUTCOME_UNKNOWN, "
        "ACTIVATION_UNCONFIRMED, PAUSE_UNCONFIRMED, EMERGENCY_STOP, RECRUITMENT_ENDED. "
        "UNKNOWN with PAUSE_UNCONFIRMED: a stop Meta has not confirmed; the ad may still be "
        "spending and the worker keeps retrying until Meta confirms (then PAUSED). UNKNOWN with "
        "PAUSE_REFUSED: Meta refused the stop for good; the ad may still be spending, "
        "state_message has Meta's reason and operator_action says what to do."
    )
    state_message: str | None = Field(description="Shown as is to the user.")
    pause_reason: PauseReason | None
    pending_operation: AdOperation | None = Field(
        description="A change sent to Meta whose outcome is not known yet."
    )
    pending_step: AdStep | None
    may_be_spending: bool = Field(
        description="True while the ad may be delivering: ACTIVE, or UNKNOWN after an "
        "activation or a stop Meta has not confirmed or has refused."
    )
    operator_action: AdOperatorAction | None = Field(
        description="Set when the worker will not fix it alone and a person has to act."
    )
    version: int = Field(description='Send it as If-Match: "<version>".')
    objective: str
    optimization_goal: str
    audience: AdAudienceRead
    budget_type: BudgetType
    budget_amount: int
    currency: str
    start_at: datetime
    end_at: datetime
    apply_url: str | None = Field(
        description="NRC-63: where the ad sends people (the post's own apply link, else the "
        "study's apply page). Null: the run promotes the post for engagement, without a link."
    )
    campaign_code: str | None = Field(
        description="Added to every click on apply_url as ADS_CAMPAIGN_CODE_PARAM (nrc_cc)."
    )
    pending_budget: PendingBudgetRead | None
    meta: MetaIdsRead
    simulated: bool = Field(description="True: sent to the labelled simulator, not to Meta.")
    created_by: str
    created_at: datetime
    activated_by: str | None
    activated_at: datetime | None
    paused_by: str | None
    paused_at: datetime | None
    updated_at: datetime


class AdRunResultsRead(ApiModel):
    """NRC-63: what one ad brought in: NRC-54's synced Meta figures for its ad id, and NRC's
    recorded recruitment totals for its campaign code."""

    ad_run_id: UUID
    publication_id: UUID
    apply_url: str | None
    campaign_code: str | None
    currency: str
    spend: Decimal = Field(description="In the ad account currency, e.g. 12.34.")
    impressions: int
    clicks: int = Field(description="Clicks as Meta reports them for the ad (NRC-54 sync).")
    days_synced: int = Field(description="Days with figures; 0 before the first sync.")
    first_day: date | None
    last_day: date | None
    last_synced_at: datetime | None = Field(
        description="When Meta's figures for this ad were last read. Null: not synced yet."
    )
    leads: int | None = Field(
        ge=0,
        description="Deprecated: kept for Web #27 through the recruitment rollout; read "
        "recruitment.leads instead. Leads for the run's campaign code: the recorded lead "
        "total (0 is a real zero) once reported, null while recruitment is NOT_REPORTED. "
        "Never 0 for unknown. Always equal to recruitment.leads.",
        json_schema_extra={"deprecated": True},
    )
    recruitment: RecruitmentFigures = Field(
        description="NRC-54: leads, screened and enrolled recorded for the run's campaign "
        "code (every day), and spend / enrolled. NOT_REPORTED until totals are recorded."
    )

    @model_validator(mode="after")
    def _leads_match_recruitment(self) -> Self:
        # The deprecated top-level figure is only ever a copy of recruitment.leads.
        if self.leads != self.recruitment.leads:
            raise ValueError("leads must equal recruitment.leads (null while NOT_REPORTED)")
        return self


class AdRunPage(ApiModel):
    items: list[AdRunRead]
    next_before: datetime | None


class AdRunEventRead(ApiModel):
    action: AdRunAction
    actor: str | None = Field(description="Null for the worker (auto-pause).")
    occurred_at: datetime
    details: dict[str, object]


class AdRunEventList(ApiModel):
    items: list[AdRunEventRead]


class AdPauseOutcome(ApiModel):
    ad_run_id: UUID
    paused: bool
    error_code: str | None


class AdControlsRead(ApiModel):
    ads_mode: AdsMode = Field(description="off, simulator (labelled fake) or live.")
    stopped: bool
    reason: str | None
    changed_by: str | None
    changed_at: datetime | None
    pause_results: list[AdPauseOutcome] = Field(
        description="On stop: each run that was delivering and whether Meta paused it. The "
        "worker keeps pausing the ones that failed."
    )
