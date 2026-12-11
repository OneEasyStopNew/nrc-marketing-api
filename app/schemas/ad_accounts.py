# The Meta ad account of a social set and the ads login that binds it (NRC-51).

from datetime import datetime
from enum import StrEnum
from typing import Annotated, Final
from uuid import UUID

from pydantic import Field, StringConstraints

from app.models.channel_accounts import AccountState, ConnectStatus
from app.schemas.common import ApiModel, RequestModel

AdAccountId = Annotated[str, StringConstraints(pattern=r"^[0-9]{1,64}$")]
# The ad account payment view warns from this share of the account spending limit.
NEAR_CAP_PCT: Final = 80


class AdAccountFacts(ApiModel):
    """What Meta says about an ad account. Money is in the currency's basic unit (cents for USD)."""

    ad_account_id: str = Field(description="Meta's account_id, without the act_ prefix.")
    name: str
    currency: str = Field(description="ISO 4217 code, e.g. USD.")
    timezone_name: str = Field(description="IANA time zone of the account, e.g. America/New_York.")
    account_status: int = Field(description="Meta's account_status: 1 ACTIVE, 2 DISABLED, ...")
    account_status_name: str = Field(description="account_status as a name, or UNKNOWN.")
    disable_reason: int = Field(description="Meta's disable_reason; 0 when not disabled.")
    disable_reason_name: str = Field(description="disable_reason as a name, or UNKNOWN.")
    spend_cap: int | None = Field(description="Spend cap in the basic unit; null for no cap.")
    amount_spent: int = Field(description="Amount spent in the basic unit.")
    business_id: str | None = Field(description="Business portfolio that owns it, if any.")
    business_name: str | None


class MetaAdsConnectionRead(ApiModel):
    connection_id: UUID
    status: ConnectStatus
    error_code: str | None = Field(
        description="Set when status is FAILED: login_cancelled, state_expired, meta_error or "
        "no_ad_accounts."
    )
    expires_at: datetime
    permissions: list[str] = Field(description="Ads permissions Meta granted to this login.")
    missing_permissions: list[str] = Field(description="Ads permissions the person declined.")
    ad_accounts: list[AdAccountFacts] = Field(
        description="Ad accounts the person can use, directly or through a Business portfolio."
    )


class AdAccountBindRequest(RequestModel):
    connection_id: UUID = Field(description="A finished ads login started by the same admin.")
    ad_account_id: AdAccountId = Field(description="One of the login's ad_accounts.")


class AdAccountCapabilities(ApiModel):
    """What this app may do with the ad account now. Nothing here creates or spends."""

    read_ads: bool = Field(description="Ads, statuses and review feedback can be read.")
    manage_ads: bool = Field(description="ads_management is granted and the account is usable.")
    can_deliver: bool = Field(
        description="manage_ads, Meta reports the account ACTIVE, and its spending limit in Meta "
        "is not used up (as of the last check)."
    )
    reasons: list[str] = Field(description="Why a capability is false, in plain words.")


class PaymentState(StrEnum):
    # From Meta's account_status and disable_reason as of the last check.
    OK = "OK"
    # Meta could not charge the payment method (UNSETTLED, PENDING_SETTLEMENT, IN_GRACE_PERIOD,
    # or DISABLED for RISK_PAYMENT). Ads stop until it is paid in Meta's billing settings.
    PAYMENT_FAILED = "PAYMENT_FAILED"
    UNDER_REVIEW = "UNDER_REVIEW"
    DISABLED = "DISABLED"
    CLOSED = "CLOSED"
    UNKNOWN = "UNKNOWN"


class AdAccountPaymentRead(ApiModel):
    """Money and payment state of the ad account. The module never adds or moves money: payment
    methods and funds are managed in Meta's billing settings (billing_url)."""

    state: PaymentState
    message: str | None = Field(description="What is wrong and where to fix it; null when OK.")
    spend_cap: int | None = Field(
        description="Account spending limit set in Meta, in the basic unit; null for none."
    )
    amount_spent: int = Field(description="Spent against the limit (or in total), basic unit.")
    remaining_before_cap: int | None = Field(
        description="Left before Meta pauses every campaign of the account; null without a limit."
    )
    cap_used_pct: int | None = Field(description="Share of the limit spent, 0-100+.")
    near_cap: bool = Field(description=f"True at {NEAR_CAP_PCT}% of the limit or more.")
    billing_url: str = Field(description="Meta's billing settings for this ad account.")


class SocialSetAdAccountRead(AdAccountFacts):
    id: UUID
    social_set_id: UUID
    state: AccountState
    state_reason: str | None = Field(description="What to do next, for states other than ready.")
    permissions: list[str] = Field(description="Ads permissions granted for this account.")
    missing_permissions: list[str]
    connected_by: str
    connected_at: datetime
    expires_at: datetime | None = Field(description="When the token stops working, if Meta says.")
    last_checked_at: datetime | None
    disconnected_at: datetime | None
    capabilities: AdAccountCapabilities
    payment: AdAccountPaymentRead


class RejectedAdRead(ApiModel):
    ad_id: str
    name: str
    effective_status: str = Field(description="DISAPPROVED for every ad listed here.")
    reasons: list[str] = Field(description="Meta's ad_review_feedback, as policy: text.")


class AdAccountHealthRead(ApiModel):
    ad_account: SocialSetAdAccountRead
    checked: bool = Field(description="False when nothing was asked (account disconnected).")
    recent_rejections: list[RejectedAdRead] = Field(
        description="Up to 25 recently disapproved ads; empty when ads_read is missing."
    )
