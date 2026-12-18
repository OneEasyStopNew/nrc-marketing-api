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
# Wan 2.7 and Wan 3.0 also take 4:3 and 3:4; Seedance adds 21:9 (docs.higgsfield.ai, 14 Dec 2026).
_WAN_ASPECT_RATIOS: Final = frozenset({"16:9", "9:16", "1:1", "4:3", "3:4"})
_SEEDANCE_ASPECT_RATIOS: Final = _WAN_ASPECT_RATIOS | {"21:9"}
# Room kept in the prompt for the style template (video-audio-v1 is about 1,400 characters, so
# there is headroom to grow it). The brief gets what is left of the model's prompt limit.
VIDEO_TEMPLATE_RESERVE_CHARS: Final = 2000


@dataclass(frozen=True, slots=True)
class AudioSwitch:
    # The request field a model reads for sound and the values it takes. Higgsfield names it
    # differently per model family: Kling `sound` "on"/"off", Wan 3.0 and Seedance
    # `generate_audio` true/false. A model without one has none: its sound is not ours to switch.

    field: str
    on: str | bool
    off: str | bool


@dataclass(frozen=True, slots=True)
class VideoRequestSpec:
    # Which fields a model's request body carries, from its input schema in the public docs
    # (read 14 Dec 2026, `_context/video-model-request-fields-2026-12-14.md`). Higgsfield ignores
    # an unknown field without an error, so a field sent to a model that has none is lost without
    # a word: the body is built from this table and nothing else.

    # `resolution` is sent only where the schema has it; Kling picks the tier with the endpoint.
    sends_resolution: bool
    # `aspect_ratio` is sent only where the schema has it (Wan 2.6 has none).
    sends_aspect_ratio: bool
    audio_switch: AudioSwitch | None


_KLING_SOUND: Final = AudioSwitch("sound", "on", "off")
_GENERATE_AUDIO: Final = AudioSwitch("generate_audio", True, False)
_KLING_SPEC: Final = VideoRequestSpec(
    sends_resolution=False, sends_aspect_ratio=True, audio_switch=_KLING_SOUND
)
# Wan 2.7 and 2.6 have no audio field (only `audio_url`, to supply a track), yet 2.7 clips carry
# sound: the style template is the only control we have for them.
_WAN_NO_SWITCH_SPEC: Final = VideoRequestSpec(
    sends_resolution=True, sends_aspect_ratio=True, audio_switch=None
)
_WAN_26_SPEC: Final = VideoRequestSpec(
    sends_resolution=True, sends_aspect_ratio=False, audio_switch=None
)
_GENERATE_AUDIO_SPEC: Final = VideoRequestSpec(
    sends_resolution=True, sends_aspect_ratio=True, audio_switch=_GENERATE_AUDIO
)
# Kling 4.0 and 4.0 Flash have no public docs page: the fields below are the ones the paid
# probes and the free estimate accepted, with no audio field known.
_KLING_4_SPEC: Final = _WAN_NO_SWITCH_SPEC


@dataclass(frozen=True, slots=True)
class DurationRule:
    # The clip lengths, in whole seconds, a model accepts: a fixed list or a min-to-max range.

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
    # The approved configuration of one video model at one pinned resolution.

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
    spec: VideoRequestSpec
    # Room kept for the style template; the brief gets the rest of max_prompt_chars. A model with
    # a short prompt limit keeps less than the default, so its brief is not squeezed to nothing.
    template_reserve_chars: int = VIDEO_TEMPLATE_RESERVE_CHARS
    quality: VideoQuality | None = field(default=None)
    # Every ratio the model's schema lists (adaptive and auto left out: they pick no shape).
    aspect_ratios: frozenset[str] = LAUNCH_ASPECT_RATIOS

    def __post_init__(self) -> None:
        # A priced sound switch needs a request field to carry it; a model with no field can't
        # be listed as one that takes the switch.
        if self.audio is VideoAudioSupport.OPTIONAL and self.spec.audio_switch is None:
            raise ValueError(f"{self.label} lists a sound price but has no audio field")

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
    spec: VideoRequestSpec,
    rate_with_audio: str | None = None,
    max_prompt_chars: int = _PROMPT_CHARS,
    aspect_ratios: frozenset[str] = LAUNCH_ASPECT_RATIOS,
    template_reserve_chars: int = VIDEO_TEMPLATE_RESERVE_CHARS,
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
        spec=spec,
        aspect_ratios=aspect_ratios,
        template_reserve_chars=template_reserve_chars,
    )


# Kling 3.0 cuts a prompt at 2,500 characters without an error, and the sound sentence of the style
# template is the last line: a longer prompt would lose it. The templates measure about 1,300
# (silent) and 1,400 (with sound) characters, so 1,450 is kept and the brief gets 1,050.
_KLING_3_PROMPT_CHARS: Final = 2500
_KLING_3_TEMPLATE_RESERVE_CHARS: Final = 1450

# Keyed by the Higgsfield endpoint, in the order GET /video-models lists them. Rates are the exact
# per-second rates in Higgsfield's quote (9 Dec 2026). Kling 4.0 Flash quotes dollars, so its rate
# (0.094) is checked against that quote instead of the rate text (HiggsfieldVideoProvider
# .estimate_cost_usd: the quoted dollars must equal rate times seconds).
PINNED_VIDEO_MODELS: Final[Mapping[str, PinnedVideoModel]] = MappingProxyType(
    {
        "kling-video/v3.0/std/text-to-video": _model(
            "Kling 3.0 Std",
            "720p",
            _range(3, 15),
            "0.0714",
            _KLING_SPEC,
            "0.1071",
            max_prompt_chars=_KLING_3_PROMPT_CHARS,
            template_reserve_chars=_KLING_3_TEMPLATE_RESERVE_CHARS,
        ),
        "kling-video/v3.0/pro/text-to-video": _model(
            "Kling 3.0 Pro",
            "1080p",
            _range(3, 15),
            "0.0962",
            _KLING_SPEC,
            "0.1443",
            max_prompt_chars=_KLING_3_PROMPT_CHARS,
            template_reserve_chars=_KLING_3_TEMPLATE_RESERVE_CHARS,
        ),
        "kling-video/v2.6/pro/text-to-video": _model(
            "Kling 2.6 Pro", "1080p", _fixed(5, 10), "0.0666", _KLING_SPEC, "0.1332"
        ),
        # Longest lengths found with the free /estimate (9 Dec): the error text names the maximum.
        "alibaba/wan-3.0/text-to-video": _model(
            "Wan 3.0",
            "720p",
            _range(2, 30),
            "0.0750",
            _GENERATE_AUDIO_SPEC,
            aspect_ratios=_WAN_ASPECT_RATIOS,
        ),
        "wan/v2.7/text-to-video": _model(
            "Wan 2.7",
            "720p",
            _range(2, 15),
            "0.0750",
            _WAN_NO_SWITCH_SPEC,
            aspect_ratios=_WAN_ASPECT_RATIOS,
        ),
        # No aspect_ratio field in the docs: the clip comes in the model's own shape, which is not
        # verified, so only 16:9 is offered and no ratio is sent.
        "wan/v2.6/text-to-video": _model(
            "Wan 2.6",
            "720p",
            _fixed(5, 10, 15),
            "0.0752",
            _WAN_26_SPEC,
            aspect_ratios=frozenset({"16:9"}),
        ),
        "kling-video/v4.0/text-to-video": _model(
            "Kling 4.0", "720p", _range(3, 30), "0.1257", _KLING_4_SPEC
        ),
        "kling-video/v4.0-flash/text-to-video": _model(
            "Kling 4.0 Flash", "720p", _range(3, 20), "0.094", _KLING_4_SPEC
        ),
        # 10 s at 720p is $2.65, over the $2.50 cap: 9 s is the longest clip that fits.
        "bytedance/seedance-2.5/text-to-video": _model(
            "Seedance 2.5",
            "720p",
            _range(4, 30),
            "0.2647",
            _GENERATE_AUDIO_SPEC,
            aspect_ratios=_SEEDANCE_ASPECT_RATIOS,
        ),
        "bytedance/seedance-2.0/text-to-video": _model(
            "Seedance 2.0",
            "720p",
            _range(4, 15),
            "0.1735",
            _GENERATE_AUDIO_SPEC,
            aspect_ratios=_SEEDANCE_ASPECT_RATIOS,
        ),
    }
)


def max_video_brief_chars(model: PinnedVideoModel) -> int:
    return model.max_prompt_chars - model.template_reserve_chars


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
