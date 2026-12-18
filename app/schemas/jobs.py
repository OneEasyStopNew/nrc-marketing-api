# Generation job contract (implemented in D3).

import unicodedata
from datetime import date, datetime
from decimal import Decimal
from enum import StrEnum
from typing import Annotated, Final, Self
from uuid import UUID

from pydantic import AfterValidator, AliasChoices, AwareDatetime, Field, model_validator

from app.models.enums import ExecutionState, ImageKind, JobStage
from app.models.jobs import REASON_MAX_CHARS, OperatorAction, ReservationState
from app.schemas.common import ApiModel, RequestModel

# Bound on a settled job's actual cost (USD 1,000): an operator typo such as 94000000 for 94000
# micros would otherwise be committed as provider spend.
MAX_ACTUAL_USD_MICROS: Final = 1_000_000_000


class JobKind(StrEnum):
    IMAGE_GENERATION = "image_generation"
    VIDEO_GENERATION = "video_generation"


class CreativeJobCreate(RequestModel):
    creative_id: UUID
    creative_version: int = Field(ge=1)
    kind: JobKind
    model: str | None = Field(
        default=None,
        # Only exact enabled names pass (MODEL_NOT_ENABLED), so no pattern is needed here.
        min_length=1,
        max_length=100,
        description="One of GET /generation-models (image) or GET /video-models (video); "
        "omitted means that list's default.",
    )
    # Video jobs only (kind video_generation): each is refused on an image job.
    duration_seconds: int | None = Field(
        default=None,
        ge=1,
        le=60,
        description="Clip length in whole seconds; required for a video, checked against the "
        "model's lengths in GET /video-models.",
    )
    audio: bool | None = Field(
        default=None,
        description="True asks for sound (models with audio `optional` only); omitted means "
        "no sound.",
    )
    aspect_ratio: str | None = Field(
        default=None,
        min_length=3,
        max_length=8,
        description="One of the model's aspect_ratios in GET /video-models (16:9, 9:16 and 1:1 "
        "everywhere; 4:3, 3:4 and 21:9 on some models); required for a video.",
    )


class GenerationModel(ApiModel):
    model: str
    is_default: bool
    text_in_image: bool = Field(
        description="True: can render a draft's image text. With `without_text` false it is "
        "used only for drafts that carry image text."
    )
    without_text: bool = Field(
        description="True: also used for drafts with no image text. False (Ideogram 4.0): only "
        "for drafts with image text; a draft without it is refused with IMAGE_TEXT_REQUIRED."
    )
    recommended_for: ImageKind | None = Field(
        description="`NO_TEXT` or `TEXT`: the model the picker leads with for that kind of "
        "draft; null for the others. `is_default` still marks the one used when a job names no "
        "model."
    )
    aspect_ratios: list[str]
    max_brief_chars: int = Field(
        description="Longest brief this model accepts; the rest is kept for the style template."
    )
    label: str = Field(description="Name to show in the model picker.")
    estimated_usd_per_image: Decimal = Field(
        description=(
            "Provider estimate in USD for one image at 1:1 with a typical prompt, as a decimal "
            "string. An estimate, not the billed amount; each job is estimated exactly before it "
            "is submitted."
        )
    )
    price_checked_at: date = Field(description="Day the estimate was last checked.")
    price_is_fixed: bool = Field(
        description="False: token-priced, so the estimate varies with the prompt and ratio."
    )


class GenerationModelList(ApiModel):
    items: list[GenerationModel]


class JobAccepted(ApiModel):
    job_id: UUID
    state: ExecutionState


class JobRead(ApiModel):
    job_id: UUID
    kind: JobKind
    creative_id: UUID
    creative_version: int
    state: ExecutionState
    stage: JobStage | None
    provider_request_id: str | None
    failure_code: str | None
    failure_message: str | None
    result_asset_id: UUID | None
    # Set on video jobs only.
    duration_seconds: int | None = None
    audio: bool | None = None
    aspect_ratio: str | None = None
    created_at: datetime
    updated_at: datetime
    completed_at: datetime | None


def _operator_reason(value: str) -> str:
    # Checked after NFC and stripping, so the stored text always fits its column.
    value = unicodedata.normalize("NFC", value).strip()
    if not value:
        raise ValueError("must not be blank")
    if len(value) > REASON_MAX_CHARS:
        raise ValueError(f"must be at most {REASON_MAX_CHARS} characters")
    return value


# Why the operator acted, for the audit trail. Free text: never logged.
OperatorReason = Annotated[str, AfterValidator(_operator_reason)]


class JobReplayRequest(RequestModel):
    reason: OperatorReason


class JobSettleRequest(RequestModel):
    # What the provider did with this job, as the operator checked it with the provider.
    billed: bool
    actual_usd_micros: int | None = Field(default=None, ge=0, le=MAX_ACTUAL_USD_MICROS)
    reason: OperatorReason

    @model_validator(mode="after")
    def _cost_only_when_billed(self) -> Self:
        if self.actual_usd_micros is not None and not self.billed:
            raise ValueError("actual_usd_micros only goes with billed: true")
        return self


class JobOperatorActionRead(ApiModel):
    # One audit row: what an operator did to a job and what it changed. The reason is not echoed.
    action_id: UUID = Field(validation_alias=AliasChoices("action_id", "id"))
    job_id: UUID
    action: OperatorAction
    operator: str
    operator_sub: str | None
    job_state_before: ExecutionState
    job_state_after: ExecutionState
    reservation_state_before: ReservationState
    reservation_state_after: ReservationState
    # The run event a replay added; null for a settlement.
    outbox_event_id: UUID | None
    created_at: AwareDatetime
