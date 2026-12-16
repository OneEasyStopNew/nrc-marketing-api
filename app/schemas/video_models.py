# Video model list contract (NRC-10): what a creator may choose before video generation exists.

from datetime import date
from decimal import Decimal
from enum import StrEnum

from pydantic import Field

from app.models.enums import VideoAudioSupport
from app.schemas.common import ApiModel


class VideoAudioFilter(StrEnum):
    # WITH: models with a priced audio switch. WITHOUT: models with none (a WITH model can also
    # be asked for a silent clip, but it is not listed here).
    WITH = "with"
    WITHOUT = "without"


class VideoSort(StrEnum):
    # QUALITY: best score first, models we have not measured last (never ranked first).
    QUALITY = "quality"
    # PRICE: cheapest per second without audio first.
    PRICE = "price"


class VideoQualityRead(ApiModel):
    score: Decimal = Field(description="Our own evaluation score, as a decimal string.")
    eval_set: str
    measured_on: date


class VideoDuration(ApiModel):
    allowed_seconds: list[int] = Field(
        description="Every clip length in whole seconds the model accepts, ascending."
    )
    is_fixed_list: bool = Field(
        description="True: only these lengths. False: any whole second from the first to the last."
    )


class VideoModel(ApiModel):
    model: str
    is_default: bool = Field(description="True: used when a job names no model.")
    label: str = Field(description="Name to show in the model picker.")
    resolution: str
    aspect_ratios: list[str] = Field(description="Ratios the model accepts, sorted as strings.")
    audio: VideoAudioSupport = Field(
        description="`optional`: the clip can carry sound, as a priced switch. `none`: no switch."
    )
    may_contain_sound: bool = Field(
        description="True: the model has no request field that turns sound off (Wan 2.7, Wan 2.6, "
        "Kling 4.0 and 4.0 Flash), so a silent clip depends on the style template and the clip "
        "can still carry sound; the stored clip says what it has. False: a silent request sends "
        "the model's own off switch."
    )
    duration: VideoDuration
    max_prompt_chars: int = Field(description="Longest whole prompt (style template plus brief).")
    max_brief_chars: int = Field(
        description="Longest brief a job may carry; the rest is kept for the style template."
    )
    usd_per_second: Decimal = Field(
        description="Provider estimate per second of silent video, as a decimal string. An "
        "estimate from rounded cent quotes (under a cent per second off), not the billed amount."
    )
    usd_per_second_with_audio: Decimal | None = Field(
        description="Estimate per second with sound; null when the model has no audio switch."
    )
    max_seconds_under_cap: int | None = Field(
        description="Longest silent clip within the per-clip cost cap; null when none fits."
    )
    max_seconds_under_cap_with_audio: int | None = Field(
        description="Longest clip with sound within the cap; null when none fits or no audio."
    )
    price_checked_at: date
    quality: VideoQualityRead | None = Field(
        description="Our own evaluation of the model; null until measured."
    )


class VideoModelList(ApiModel):
    max_cost_usd_per_clip: Decimal = Field(
        description="A clip priced above this is refused, as a decimal string."
    )
    items: list[VideoModel]
