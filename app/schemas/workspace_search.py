# Workspace list searches (web PR #17): POST /creatives/search and POST /approvals/search.
#
# Field names, enum values and nullability follow the web app's zod schemas in
# src/api/workspace.ts (DraftSummary, DraftPage, ApprovalRequest, ApprovalPage), so its responses
# parse there unchanged. See docs/workspace-search.md for where each field comes from.

import re
import unicodedata
from datetime import date, datetime
from enum import StrEnum
from typing import Annotated, Final, Literal, Self
from uuid import UUID

from pydantic import AfterValidator, AwareDatetime, BeforeValidator, Field, model_validator

from app.models.enums import CreativeKind
from app.schemas.common import ApiModel, RequestModel

# The page sizes the web app offers (listState.PAGE_SIZES, agreed 4 Dec 2026).
PageSize = Literal[10, 20, 30, 50]
# The web app never asks past this page (listState.MAX_PAGE); it also keeps OFFSET bounded.
MAX_PAGE: Final = 1_000_000
MAX_QUERY_CHARS: Final = 200
_DAY = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", re.ASCII)


class DraftValidation(StrEnum):
    """The latest check of a draft's current version, as the drafts list shows it."""

    NOT_RUN = "NOT_RUN"
    PASS = "PASS"  # noqa: S105  validation outcome, not a credential
    FAIL = "FAIL"
    NEEDS_REVIEW = "NEEDS_REVIEW"
    # The latest run is for an older version or an older policy.
    STALE = "STALE"
    RUNNING = "RUNNING"


class ReviewStatus(StrEnum):
    """Where a draft, or one version in the review queue, stands with the reviewers."""

    NOT_SUBMITTED = "NOT_SUBMITTED"
    PENDING = "PENDING"
    APPROVED = "APPROVED"
    CHANGES_REQUESTED = "CHANGES_REQUESTED"
    REJECTED = "REJECTED"
    STALE = "STALE"


class ApprovalCheck(StrEnum):
    """A queue entry's check: its outcome, or STALE when it is not for the current version and
    active policy."""

    PASS = "PASS"  # noqa: S105  validation outcome, not a credential
    FAIL = "FAIL"
    NEEDS_REVIEW = "NEEDS_REVIEW"
    STALE = "STALE"


class CheckOutcome(StrEnum):
    PASS = "PASS"  # noqa: S105  validation outcome, not a credential
    FAIL = "FAIL"
    NEEDS_REVIEW = "NEEDS_REVIEW"


def _day(value: object) -> object:
    # Only YYYY-MM-DD: no datetimes, timestamps or other ISO forms (a typo must not widen a range).
    if isinstance(value, str) and _DAY.fullmatch(value):
        return value
    raise ValueError("must be a date as YYYY-MM-DD")


def _search_words(value: str) -> str | None:
    # NFC so composed and decomposed letters find each other (PY-120); blank means no search.
    value = unicodedata.normalize("NFC", value).strip()
    return value or None


Day = Annotated[date, BeforeValidator(_day)]
SearchText = Annotated[
    str,
    Field(max_length=MAX_QUERY_CHARS, description="Search words; case does not matter."),
    AfterValidator(_search_words),
]


def _check_range(start: date | None, end: date | None, name: str) -> None:
    if start is not None and end is not None and start > end:
        raise ValueError(f"{name}_from must not be after {name}_to")


class _PageQuery(RequestModel):
    direction: Literal["asc", "desc"]
    page: int = Field(
        ge=1, le=MAX_PAGE, description="From 1. A page past the end returns the last."
    )
    page_size: PageSize
    q: SearchText | None = None


class DraftQuery(_PageQuery):
    """A search of the drafts. Arrays mean any of these; empty or left out means any. Days are
    whole UTC days, both ends included."""

    sort: Literal["updated_at", "created_at", "prompt_preview"]
    validation: list[DraftValidation] = Field(default_factory=list, max_length=len(DraftValidation))
    review: list[ReviewStatus] = Field(default_factory=list, max_length=len(ReviewStatus))
    study_id: UUID | None = None
    created_by: str | None = Field(default=None, min_length=1, max_length=128)
    updated_from: Day | None = None
    updated_to: Day | None = None
    created_from: Day | None = None
    created_to: Day | None = None

    @model_validator(mode="after")
    def _ranges_in_order(self) -> Self:
        _check_range(self.updated_from, self.updated_to, "updated")
        _check_range(self.created_from, self.created_to, "created")
        return self


class ApprovalQuery(_PageQuery):
    """A search of the review queue. Arrays mean any of these; empty or left out means any. Days
    are whole UTC days, both ends included."""

    sort: Literal["submitted_at", "due_at", "creative_id"]
    state: list[ReviewStatus] = Field(default_factory=list, max_length=len(ReviewStatus))
    validation: list[ApprovalCheck] = Field(default_factory=list, max_length=len(ApprovalCheck))
    submitted_from: Day | None = None
    submitted_to: Day | None = None
    exclude_own: bool = Field(
        default=False,
        description="Leave out versions the caller wrote or generated. A caller acting alone in "
        "one-person mode (acts_alone in /context) may approve those, so leaves this off.",
    )
    due_before: AwareDatetime | None = Field(
        default=None,
        description="Only entries due before this moment. There are no due dates yet, so any "
        "value matches nothing.",
    )
    decided_from: Day | None = None

    @model_validator(mode="after")
    def _ranges_in_order(self) -> Self:
        _check_range(self.submitted_from, self.submitted_to, "submitted")
        return self


# NRC-40: lists hold generated posts and the client's own checked posts side by side.
_KIND_DESCRIPTION: Final = (
    "creative: generated (open it under /creatives). client_creative: the client's own post, "
    "uploaded and checked, not generated (open it under /client-creatives and send this kind in "
    "POST /approvals)."
)


class DraftSummary(ApiModel):
    id: UUID
    creative_kind: CreativeKind = Field(description=_KIND_DESCRIPTION)
    study_id: UUID
    study_title: str
    version: int
    prompt_preview: str = Field(
        description="The first 80 characters of the current prompt; of the caption for a "
        "client_creative, which has no prompt."
    )
    caption_preview: str | None = Field(
        description="The first 80 characters of the current version's caption; null when it has "
        "none."
    )
    updated_at: datetime
    created_at: datetime
    created_by: str = Field(description="Token subject of who created the draft.")
    validation: DraftValidation
    review: ReviewStatus
    has_image: bool = Field(
        description="The current version has a generated image, or an uploaded one for a "
        "client_creative."
    )


class _Page(ApiModel):
    total: int = Field(ge=0, description="Rows that match every filter.")
    page: int = Field(ge=1, description="The page returned; lower than asked past the end.")
    page_size: int = Field(ge=1)


class DraftPage(_Page):
    items: list[DraftSummary]
    counts: dict[DraftValidation, int] = Field(
        description="Drafts matching every filter except validation, per check result. Results "
        "with no draft are left out."
    )


class ApprovalRequestCheck(ApiModel):
    outcome: CheckOutcome = Field(description="The strictest latest outcome of the version.")
    is_current: bool = Field(description="For the current version and the active policy.")
    run_id: str = Field(
        description="The version's latest brief run (another kind without one); for a "
        "client_creative, the validation report the approval gate uses."
    )
    open_findings: int = Field(ge=0, description="Findings in the version's latest runs.")


class ApprovalRequest(ApiModel):
    approval_id: str = Field(
        description="The latest decision's id, or '<creative_id>:v<version>' for a version "
        "waiting for its first decision (no decision exists yet)."
    )
    creative_kind: CreativeKind = Field(description=_KIND_DESCRIPTION)
    creative_id: UUID
    creative_version: int
    study_title: str
    caption: str = Field(description="Empty when the version has no caption.")
    prompt: str = Field(description="Empty for a client_creative, which has no prompt.")
    channel_label: str
    submitted_by: str = Field(description="Token subject of who wrote this version.")
    submitted_at: datetime = Field(
        description="When this version was saved; there is no separate submit step."
    )
    due_at: datetime | None = Field(description="Always null: reviews have no due date yet.")
    state: ReviewStatus
    validation: ApprovalRequestCheck
    decided_by: str | None = Field(description="Token subject of the latest decision's reviewer.")
    decided_at: datetime | None
    reason: str | None
    post_for_ad: bool = Field(
        description="The latest decision is an approval the reviewer marked as an ad; "
        "false for a version waiting for its first decision. IRB details are in the history."
    )
    is_own: bool = Field(
        description="The caller wrote a version up to this one or generated its image, so "
        "approving it would be refused (SELF_APPROVAL_NOT_ALLOWED), unless the caller acts "
        "alone in one-person mode (acts_alone in /context), who may approve their own."
    )


class ApprovalPage(_Page):
    items: list[ApprovalRequest]
    counts: dict[ReviewStatus, int] = Field(
        description="Entries matching every filter except state, per state. States with no "
        "entry are left out."
    )
