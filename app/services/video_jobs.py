# Admission checks for video generation jobs (NRC-10): the model, the clip's options and its cost.
# Pure rules over the catalogue and settings; jobs.accept_creative_job runs them and stores the job.

from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.errors import GenerationRequestError
from app.models import CreativeVersion
from app.models.enums import GenerationRequestReason, VideoAudioSupport
from app.schemas.jobs import CreativeJobCreate
from app.services.providers.pinned_video_models import (
    PINNED_VIDEO_MODELS,
    PinnedVideoModel,
    clip_cost_usd,
    max_seconds_under_cap,
    max_video_brief_chars,
)


@dataclass(frozen=True, slots=True)
class VideoOptions:
    # What the job is accepted for; stored on the job so a resend builds the identical request.
    duration_seconds: int
    audio: bool
    aspect_ratio: str


def choose_model(settings: Settings, requested: str | None) -> str:
    # The requested model, or the default; only enabled, pinned models. Never another model.
    # Only a missing model means the default; "" is refused, never replaced.
    model = settings.video_model if requested is None else requested
    if (
        model is None
        or model not in settings.enabled_video_models
        or model not in PINNED_VIDEO_MODELS
    ):
        raise GenerationRequestError(
            "This video model is not available.",
            details={"reason": GenerationRequestReason.MODEL_NOT_ENABLED},
        )
    return model


async def brief_chars(db: AsyncSession, tenant_id: UUID, data: CreativeJobCreate) -> int | None:
    # Length of the draft version's brief; None when the version is not visible (the eligibility
    # check that follows reports that).
    return await db.scalar(
        select(func.char_length(CreativeVersion.prompt)).where(
            CreativeVersion.tenant_id == tenant_id,
            CreativeVersion.creative_id == data.creative_id,
            CreativeVersion.version == data.creative_version,
        )
    )


def check_options(
    settings: Settings, data: CreativeJobCreate, model: str, brief_length: int | None
) -> VideoOptions:
    """The clip's options, or GENERATION_REQUEST_INVALID naming the first one the model refuses.

    Runs before any provider call: a clip the model, the ratio or the cost cap refuses is never
    estimated or submitted.
    """
    pinned = PINNED_VIDEO_MODELS[model]
    if data.duration_seconds is None or data.aspect_ratio is None:
        missing = "duration_seconds" if data.duration_seconds is None else "aspect_ratio"
        raise GenerationRequestError(
            f"A video needs {missing}.",
            details={"reason": GenerationRequestReason.VIDEO_OPTION_MISSING, "field": missing},
        )
    audio = bool(data.audio)
    _check_duration(pinned, data.duration_seconds)
    if audio and pinned.audio is VideoAudioSupport.NONE:
        raise GenerationRequestError(
            "This model cannot add sound; ask for a silent clip or choose a model with sound.",
            details={"reason": GenerationRequestReason.AUDIO_NOT_SUPPORTED},
        )
    if data.aspect_ratio not in pinned.aspect_ratios:
        raise GenerationRequestError(
            "This model does not offer that aspect ratio.",
            details={
                "reason": GenerationRequestReason.ASPECT_RATIO_NOT_SUPPORTED,
                "aspect_ratios": sorted(pinned.aspect_ratios),
            },
        )
    room = max_video_brief_chars(pinned)
    if brief_length is not None and brief_length > room:
        raise GenerationRequestError(
            f"The brief is longer than this model's {room} characters.",
            details={"reason": GenerationRequestReason.BRIEF_TOO_LONG, "max_brief_chars": room},
        )
    _check_cost(settings, pinned, data.duration_seconds, audio)
    return VideoOptions(data.duration_seconds, audio, data.aspect_ratio)


def _check_duration(pinned: PinnedVideoModel, seconds: int) -> None:
    if not pinned.durations.allows(seconds):
        raise GenerationRequestError(
            "This model does not make clips of that length.",
            details={
                "reason": GenerationRequestReason.DURATION_NOT_ALLOWED,
                "allowed_seconds": list(pinned.durations.allowed()),
            },
        )


def _check_cost(settings: Settings, pinned: PinnedVideoModel, seconds: int, audio: bool) -> None:
    cap = settings.video_max_cost_usd_per_clip
    if clip_cost_usd(pinned, seconds, audio=audio) <= cap:
        return
    raise GenerationRequestError(
        "This clip would cost more than the per-clip limit; ask for a shorter one.",
        details={
            "reason": GenerationRequestReason.COST_ABOVE_LIMIT,
            "max_seconds": max_seconds_under_cap(pinned, cap, audio=audio),
        },
    )
