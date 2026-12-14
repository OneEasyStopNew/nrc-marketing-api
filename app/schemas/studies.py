# Studies, their approved snapshots, and what drafts may use.

from enum import StrEnum
from typing import Literal, Self
from uuid import UUID

from pydantic import Field, model_validator

from app.models.enums import CallToAction, Language, StudyWording
from app.schemas.common import ApiModel, RequestModel
from app.schemas.tenancy import PostFormatOption, StudySnapshotRead
from app.schemas.workspace_search import MAX_PAGE, Day, PageSize, SearchText


class StudyAvailability(StrEnum):
    # The latest snapshot's status read against its approved dates, at the time of the request.
    # closed is the source's explicit decision; recruitment_ended means the approved end date
    # passed; no_approved_snapshot means the study's facts are not in yet.
    RECRUITING = "recruiting"
    NOT_YET_RECRUITING = "not_yet_recruiting"
    RECRUITMENT_ENDED = "recruitment_ended"
    CLOSED = "closed"
    NO_APPROVED_SNAPSHOT = "no_approved_snapshot"


class StudyRead(ApiModel):
    study_id: UUID
    title: str = Field(
        description="The current title (the latest snapshot's). Older snapshots keep the title "
        "they were approved with."
    )
    external_ref: str | None
    availability: StudyAvailability = Field(
        description="The latest snapshot's recruitment_status read against its recruitment "
        "dates now. recruiting and not_yet_recruiting studies accept new drafts; "
        "recruitment_ended and closed studies do not, and their drafts and snapshot history "
        "stay readable."
    )
    latest_snapshot: StudySnapshotRead | None = Field(
        description="Null until an approved snapshot is imported."
    )
    internal_draft: bool = Field(
        description="true while the latest snapshot has no approved claims or no required "
        "disclosures (or there is no snapshot). Drafts can be written for it, but image "
        "generation, publishing and ads are refused with reason STUDY_NOT_READY until a new "
        "snapshot brings both."
    )
    missing_wording: list[StudyWording] = Field(
        description="What the latest snapshot lacks; empty when the study may advertise."
    )


class StudyPage(ApiModel):
    items: list[StudyRead]
    next_cursor: UUID | None = Field(description="Pass as cursor for the next page.")


class StudySearchQuery(RequestModel):
    """A search of the studies the caller may use (web app's StudySearchQuery). Arrays mean any
    of these; empty or left out means any. Days are whole UTC days, both ends included."""

    sort: Literal["title", "approved_at"] = Field(
        description="approved_at is the latest snapshot's; studies without one sort last."
    )
    direction: Literal["asc", "desc"]
    page: int = Field(
        ge=1, le=MAX_PAGE, description="From 1. A page past the end returns the last."
    )
    page_size: PageSize
    q: SearchText | None = Field(
        default=None, description="Words of the title or the external reference; any case."
    )
    availability: list[StudyAvailability] = Field(
        default_factory=list, max_length=len(StudyAvailability)
    )
    approved_from: Day | None = Field(
        default=None, description="Latest snapshot approved on or after this day."
    )
    approved_to: Day | None = Field(
        default=None, description="Latest snapshot approved on or before this day."
    )

    @model_validator(mode="after")
    def _range_in_order(self) -> Self:
        if (
            self.approved_from is not None
            and self.approved_to is not None
            and self.approved_from > self.approved_to
        ):
            raise ValueError("approved_from must not be after approved_to")
        return self


class StudySearchPage(ApiModel):
    items: list[StudyRead]
    total: int = Field(ge=0, description="Studies matching every filter.")
    page: int = Field(ge=1)
    page_size: int = Field(ge=1)


class StudySnapshotPage(ApiModel):
    items: list[StudySnapshotRead]
    next_cursor: int | None = Field(description="Pass as cursor for the next (older) page.")


class TextLimits(ApiModel):
    prompt_max_chars: int
    caption_max_chars: int
    image_text_max_chars: int
    image_text_max_lines: int
    video_script_max_chars: int = Field(description="Video formats only (NRC-9).")
    headline_max_chars: int
    audience_max_chars: int
    visual_instructions_max_chars: int
    destination_url_max_chars: int
    generation_text_max_chars: int = Field(
        description="Ideogram's limit on the whole prompt it receives: the style template, the "
        "brief and the image text. Not checked as such: generation enforces the room left for "
        "the brief, `max_brief_chars` of `GET /generation-models`, when `POST /creative-jobs` is "
        "called, not on save, because drafts that are only validated never generate."
    )


class PlatformCapabilities(ApiModel):
    languages: list[Language]
    post_formats: list[PostFormatOption]
    call_to_actions: list[CallToAction]
    text_limits: TextLimits
