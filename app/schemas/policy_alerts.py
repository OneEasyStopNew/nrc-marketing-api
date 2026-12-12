# In-app alerts about Meta's ad policies and the weekly review reminder (NRC-70).

from uuid import UUID

from pydantic import AwareDatetime

from app.models.enums import PolicyAlertKind
from app.schemas.common import ApiModel


class PolicyAlertRead(ApiModel):
    id: UUID
    social_set_id: UUID
    ad_account_id: str
    kind: PolicyAlertKind
    meta_ad_id: str
    ad_name: str
    # Meta's reasons for the disapproval, as Meta words them.
    reasons: list[str]
    opened_at: AwareDatetime
    last_seen_at: AwareDatetime
    # Set when Meta no longer disapproves the ad.
    resolved_at: AwareDatetime | None
    dismissed_at: AwareDatetime | None
    # The login (token subject) that dismissed it.
    dismissed_by: str | None


class PolicyReviewLink(ApiModel):
    label: str
    url: str


class PolicyReminderRead(ApiModel):
    # True when this login has never dismissed the reminder, or did so a full interval ago.
    due: bool
    last_dismissed_at: AwareDatetime | None
    # When the reminder is due again; None when it never was dismissed (it is due now).
    next_due_at: AwareDatetime | None


class PolicyAlertList(ApiModel):
    items: list[PolicyAlertRead]
    next_cursor: UUID | None
    review_links: list[PolicyReviewLink]
    reminder: PolicyReminderRead
