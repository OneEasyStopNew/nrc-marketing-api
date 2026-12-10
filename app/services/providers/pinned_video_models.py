# Approved Higgsfield text-to-video models and their pinned settings (NRC-10, 9 Dec 2026).
# Plain data with no client imports, like pinned_models.py, so the API can list models without
# loading the provider adapter. Prices and duration rules come from the free /estimate on our
# account (9 Dec 2026); nothing was generated. Quality is filled only from our own evaluation.

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from types import MappingProxyType
from typing import Final

from app.models.enums import VideoAudioSupport

LAUNCH_ASPECT_RATIOS: Final = frozenset({"16:9", "9:16", "1:1"})
# Room kept in the prompt for the style template (video-audio-v1 is about 1,400 characters, so
# there is headroom to grow it). The brief gets what is left of the model's prompt limit.
VIDEO_TEMPLATE_RESERVE_CHARS: Final = 2000


@dataclass(frozen=True, slots=True)
class DurationRule:
    """The clip lengths, in whole seconds, a model accepts: a fixed list or a min-to-max range."""

    fixed: tuple[int, ...] = ()
    min_seconds: int = 0
    max_seconds: int = 0

    def __post_init__(self) -> None:
        # An empty rule would allow 0 seconds: a catalogue row needs a list or a 1..max range.
        if not self.fixed and not 1 <= self.min_seconds <= self.max_seconds:
            raise ValueError("DurationRule needs a fixed list or 1 <= min_seconds <= max_seconds")
        if any(seconds < 1 for seconds in self.fixed):
            raise ValueError("DurationRule lengths must be at least one second")

    def allows(self, seconds: int) -> bool:
        if self.fixed:
            return seconds in self.fixed
        return self.min_seconds <= seconds <= self.max_seconds

    def allowed(self) -> tuple[int, ...]:
        return self.fixed or tuple(range(self.min_seconds, self.max_seconds + 1))


def _fixed(*seconds: int) -> DurationRule:
    return DurationRule(fixed=seconds)


def _range(min_seconds: int, max_seconds: int) -> DurationRule:
    return DurationRule(min_seconds=min_seconds, max_seconds=max_seconds)


@dataclass(frozen=True, slots=True)
class VideoQuality:
    # Our own score for one evaluation set. Never copied from a public leaderboard.
    score: Decimal
    eval_set: str
    measured_on: date


@dataclass(frozen=True, slots=True)
class PinnedVideoModel:
    """The approved configuration of one video model at one pinned resolution."""

    label: str
    resolution: str
    audio: VideoAudioSupport
    durations: DurationRule
    # Whole prompt sent (style template plus brief). 5,000 is our bound for every model: Wan 2.6
    # took 2,427 characters at submit and /estimate accepts 10,000 (PixVerse 6, which enforced
    # 5,000, was removed). Lower it for a model whose submit rejects a length.
    max_prompt_chars: int
    # Provider estimate in USD per second of video at the pinned resolution, audio off and on
    # (None: no audio option). An estimate, never the billed amount.
    usd_per_second: Decimal
    usd_per_second_with_audio: Decimal | None
    price_checked_at: date
    quality: VideoQuality | None = field(default=None)
    # Ratios offered at launch (Firoz, 9 Dec): every model accepts these three (free probe).
    aspect_ratios: frozenset[str] = LAUNCH_ASPECT_RATIOS

    def rate(self, *, audio: bool) -> Decimal:
        # Callers check `audio` against `self.audio` first; asking for sound a model has no
        # price for is a bug, not a free upgrade.
        if not audio:
            return self.usd_per_second
        if self.usd_per_second_with_audio is None:
            raise ValueError(f"{self.label} has no audio price")
        return self.usd_per_second_with_audio


_CHECKED: Final = date(2026, 12, 9)
_PROMPT_CHARS: Final = 5000


def _model(
    label: str,
    resolution: str,
    durations: DurationRule,
    rate: str,
    rate_with_audio: str | None = None,
    max_prompt_chars: int = _PROMPT_CHARS,
) -> PinnedVideoModel:
    # Audio support follows from the audio price, so a row cannot show a sound price next to
    # "none" or an audio switch with no price.
    return PinnedVideoModel(
        label=label,
        resolution=resolution,
        audio=VideoAudioSupport.OPTIONAL if rate_with_audio else VideoAudioSupport.NONE,
        durations=durations,
        max_prompt_chars=max_prompt_chars,
        usd_per_second=Decimal(rate),
        usd_per_second_with_audio=Decimal(rate_with_audio) if rate_with_audio else None,
        price_checked_at=_CHECKED,
    )


# Keyed by the Higgsfield endpoint, in the order GET /video-models lists them. Rates are the exact
# per-second rates in Higgsfield's quote (9 Dec 2026). Kling 4.0 Flash quotes dollars, so its rate
# (0.094) is checked against that quote instead of the rate text (HiggsfieldVideoProvider
# .estimate_cost_usd: the quoted dollars must equal rate times seconds).
PINNED_VIDEO_MODELS: Final[Mapping[str, PinnedVideoModel]] = MappingProxyType(
    {
        "kling-video/v3.0/std/text-to-video": _model(
            "Kling 3.0 Std", "720p", _range(3, 15), "0.0714", "0.1071"
        ),
        "kling-video/v3.0/pro/text-to-video": _model(
            "Kling 3.0 Pro", "1080p", _range(3, 15), "0.0962", "0.1443"
        ),
        "kling-video/v2.6/pro/text-to-video": _model(
            "Kling 2.6 Pro", "1080p", _fixed(5, 10), "0.0666", "0.1332"
        ),
        # Longest lengths found with the free /estimate (9 Dec): the error text names the maximum.
        "alibaba/wan-3.0/text-to-video": _model("Wan 3.0", "720p", _range(2, 30), "0.0750"),
        "wan/v2.7/text-to-video": _model("Wan 2.7", "720p", _range(2, 15), "0.0750"),
        "wan/v2.6/text-to-video": _model("Wan 2.6", "720p", _fixed(5, 10, 15), "0.0752"),
        "kling-video/v4.0/text-to-video": _model("Kling 4.0", "720p", _range(3, 30), "0.1257"),
        "kling-video/v4.0-flash/text-to-video": _model(
            "Kling 4.0 Flash", "720p", _range(3, 20), "0.094"
        ),
        # 10 s at 720p is $2.65, over the $2.50 cap: 9 s is the longest clip that fits.
        "bytedance/seedance-2.5/text-to-video": _model(
            "Seedance 2.5", "720p", _range(4, 30), "0.2647"
        ),
        "bytedance/seedance-2.0/text-to-video": _model(
            "Seedance 2.0", "720p", _range(4, 15), "0.1735"
        ),
    }
)


def max_video_brief_chars(model: PinnedVideoModel) -> int:
    return model.max_prompt_chars - VIDEO_TEMPLATE_RESERVE_CHARS


def unpinned_video_models(enabled: tuple[str, ...]) -> tuple[str, ...]:
    # Names in VIDEO_MODELS the catalogue does not have (a typo); the API and worker refuse to
    # start on them instead of listing fewer models without a word.
    return tuple(model for model in enabled if model not in PINNED_VIDEO_MODELS)


_QUOTED_RATE = re.compile(r"\$(\d+\.\d+)")


def quote_states_rates(model: PinnedVideoModel, quote_text: str) -> bool:
    """True when the model's pinned rates all appear as dollar amounts in its rate text.

    A rate that changed makes the job fail closed instead of running at a price the catalogue and
    the cap never saw. The audio rate counts only for a model with an audio switch. It does not
    tell which resolution a rate belongs to (a quote may list several): a model that ignores the
    pinned resolution is caught by the billed amount, not by this check.
    """
    quoted = {Decimal(amount) for amount in _QUOTED_RATE.findall(quote_text)}
    pinned = {model.usd_per_second}
    if model.usd_per_second_with_audio is not None:
        pinned.add(model.usd_per_second_with_audio)
    return pinned <= quoted


def clip_cost_usd(model: PinnedVideoModel, seconds: int, *, audio: bool) -> Decimal:
    # Rate times seconds; the job's own /estimate stays the figure a job is admitted on.
    return model.rate(audio=audio) * seconds


def max_seconds_under_cap(model: PinnedVideoModel, cap_usd: Decimal, *, audio: bool) -> int | None:
    # The longest allowed clip whose cost is within the cap; None when even the shortest is over.
    fitting = [
        seconds
        for seconds in model.durations.allowed()
        if clip_cost_usd(model, seconds, audio=audio) <= cap_usd
    ]
    return max(fitting) if fitting else None
