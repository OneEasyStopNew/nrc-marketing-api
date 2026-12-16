# The video models a creator may choose (NRC-10): the enabled, pinned ones with price and limits.

from decimal import Decimal

from app.models.enums import VideoAudioSupport
from app.schemas.video_models import (
    VideoAudioFilter,
    VideoDuration,
    VideoModel,
    VideoModelList,
    VideoQualityRead,
    VideoSort,
)
from app.services.providers.pinned_video_models import (
    PINNED_VIDEO_MODELS,
    PinnedVideoModel,
    max_seconds_under_cap,
    max_video_brief_chars,
)


def _quality_rank(pinned: PinnedVideoModel) -> tuple[bool, Decimal]:
    # Measured models by score, best first; an unmeasured model ranks after every measured one.
    if pinned.quality is None:
        return (True, Decimal(0))
    return (False, -pinned.quality.score)


def _read(
    model: str, pinned: PinnedVideoModel, cap_usd: Decimal, default: str | None
) -> VideoModel:
    has_audio = pinned.audio is VideoAudioSupport.OPTIONAL
    quality = pinned.quality
    return VideoModel(
        model=model,
        is_default=model == default,
        label=pinned.label,
        resolution=pinned.resolution,
        aspect_ratios=sorted(pinned.aspect_ratios),
        audio=pinned.audio,
        may_contain_sound=pinned.spec.audio_switch is None,
        duration=VideoDuration(
            allowed_seconds=list(pinned.durations.allowed()),
            is_fixed_list=bool(pinned.durations.fixed),
        ),
        max_prompt_chars=pinned.max_prompt_chars,
        max_brief_chars=max_video_brief_chars(pinned),
        usd_per_second=pinned.usd_per_second,
        usd_per_second_with_audio=pinned.usd_per_second_with_audio,
        max_seconds_under_cap=max_seconds_under_cap(pinned, cap_usd, audio=False),
        max_seconds_under_cap_with_audio=(
            max_seconds_under_cap(pinned, cap_usd, audio=True) if has_audio else None
        ),
        price_checked_at=pinned.price_checked_at,
        quality=(
            VideoQualityRead(
                score=quality.score, eval_set=quality.eval_set, measured_on=quality.measured_on
            )
            if quality
            else None
        ),
    )


def list_video_models(
    enabled: tuple[str, ...],
    default: str | None,
    cap: Decimal,
    audio: VideoAudioFilter | None,
    sort: VideoSort | None,
) -> VideoModelList:
    # Enabled models in the configured order; the filter and sort only narrow or reorder them.
    # Python's sort is stable, so equal prices or scores keep the configured order.
    pinned = [
        (model, PINNED_VIDEO_MODELS[model]) for model in enabled if model in PINNED_VIDEO_MODELS
    ]
    if audio is VideoAudioFilter.WITH:
        pinned = [item for item in pinned if item[1].audio is VideoAudioSupport.OPTIONAL]
    elif audio is VideoAudioFilter.WITHOUT:
        pinned = [item for item in pinned if item[1].audio is VideoAudioSupport.NONE]
    if sort is VideoSort.PRICE:
        pinned.sort(key=lambda item: item[1].usd_per_second)
    elif sort is VideoSort.QUALITY:
        pinned.sort(key=lambda item: _quality_rank(item[1]))
    return VideoModelList(
        max_cost_usd_per_clip=cap,
        items=[_read(model, item, cap, default) for model, item in pinned],
    )
