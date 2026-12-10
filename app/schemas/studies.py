# Studies, their approved snapshots, and what drafts may use.

from enum import StrEnum
from uuid import UUID

from pydantic import Field

from app.models.enums import CallToAction, Language
from app.schemas.common import ApiModel
from app.schemas.tenancy import PostFormatOption, StudySnapshotRead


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


class StudyPage(ApiModel):
    items: list[StudyRead]
    next_cursor: UUID | None = Field(description="Pass as cursor for the next page.")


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
