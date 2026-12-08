"""Deterministic video checks (NRC-9): is the required disclosure shown long enough and readable?

Pure functions: no database, no network, no settings. OCR sightings are sampled over time at a
fixed interval; the caller passes the approved values (minimum visible time, minimum contrast,
optional minimum text height) with a `ValueSource`. Nothing here invents a universal threshold.

Sampling makes every duration uncertain: text seen first at t1 and last at t2 was visible for at
least t2 - t1 and at most that plus one interval at each end. So an appearance is MET only when
its lower bound reaches the minimum, BELOW_VALUE only when even its upper bound does not, and
UNDETERMINED in between. A coarse interval therefore never turns into a pass.

"Missing" can only mean "not seen in the sampled frames". Without `complete_coverage` (every
part of the clip was sampled and read) the result is UNDETERMINED instead, and even with it OCR
can miss text, so `to_rule_outcome` sends MISSING to NEEDS_REVIEW, never to FAIL.
"""

import math
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Final

# ValueSource and CheckOutcome live with the enums because they reach the stored coverage
# manifest; they are re-exported here for the checks' callers.
from app.models.enums import CheckOutcome as CheckOutcome
from app.models.enums import ValueSource as ValueSource
from app.schemas.validations import RuleResultValue

# Two sightings are one appearance when their gap is at most 1.5 sample intervals (3 / 2).
_GAP_NUMERATOR: Final = 3
_GAP_DENOMINATOR: Final = 2
# Most consecutive lines of one frame joined to find a disclosure that wraps.
_MAX_WRAPPED_LINES: Final = 6
# Each end of an appearance may hide up to one sample interval, so the upper bound adds two.
_UNSEEN_INTERVALS: Final = 2
_MAX_CHANNEL: Final = 255
# WCAG 2.x: sRGB linearisation and luminance weights, contrast offset. Contrast runs 1..21.
_SRGB_KNEE: Final = 0.04045
_SRGB_LINEAR_SLOPE: Final = 12.92
_SRGB_OFFSET: Final = 0.055
_SRGB_GAMMA: Final = 2.4
_LUMA_WEIGHTS: Final = (0.2126, 0.7152, 0.0722)
_CONTRAST_OFFSET: Final = 0.05
MIN_CONTRAST_RATIO: Final = 1.0
MAX_CONTRAST_RATIO: Final = 21.0

Rgb = tuple[int, int, int]
Box = tuple[float, float, float, float]


class VideoCheckInputError(ValueError):
    """An input to a video check is out of range (NaN, negative, inverted box and so on)."""


def _fraction(name: str, value: float) -> float:
    if not math.isfinite(value) or not 0.0 <= value <= 1.0:
        raise VideoCheckInputError(f"{name} must be a finite number from 0 to 1")
    return value


def _whole_ms(name: str, value: int, *, minimum: int) -> None:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise VideoCheckInputError(f"{name} must be a whole number of milliseconds >= {minimum}")


def _ratio(name: str, value: float) -> None:
    if not math.isfinite(value) or not MIN_CONTRAST_RATIO <= value <= MAX_CONTRAST_RATIO:
        raise VideoCheckInputError(
            f"{name} must be a finite number from {MIN_CONTRAST_RATIO} to {MAX_CONTRAST_RATIO}"
        )


@dataclass(frozen=True, slots=True)
class TextSighting:
    """Text an OCR pass read in the frame sampled at `ms`; `box` is x0, y0, x1, y1 as 0..1."""

    ms: int
    text: str
    box: Box
    contrast_ratio: float | None = None

    def __post_init__(self) -> None:
        _whole_ms("ms", self.ms, minimum=0)
        x0, y0, x1, y1 = (_fraction("box", edge) for edge in self.box)
        if x0 >= x1 or y0 >= y1:
            raise VideoCheckInputError("box must have x0 < x1 and y0 < y1")
        if self.contrast_ratio is not None:
            _ratio("contrast_ratio", self.contrast_ratio)


@dataclass(frozen=True, slots=True)
class VideoCheckValues:
    """The values to check against; None for a readability minimum means it is not checked."""

    min_visible_ms: int
    value_source: ValueSource
    min_contrast_ratio: float | None = None
    min_text_height_fraction: float | None = None

    def __post_init__(self) -> None:
        _whole_ms("min_visible_ms", self.min_visible_ms, minimum=0)
        if self.min_contrast_ratio is not None:
            _ratio("min_contrast_ratio", self.min_contrast_ratio)
        if self.min_text_height_fraction is not None:
            _fraction("min_text_height_fraction", self.min_text_height_fraction)


@dataclass(frozen=True, slots=True)
class Appearance:
    """Consecutive sightings of the required text, with the bounds on how long it was shown."""

    first_ms: int
    last_ms: int
    lower_ms: int
    upper_ms: int
    # The smallest height and contrast over the appearance; contrast is None when none was
    # measured, and `contrast_unmeasured` says some sighting had none.
    height_fraction: float
    lowest_contrast: float | None
    contrast_unmeasured: bool
    duration: CheckOutcome
    height: CheckOutcome
    contrast: CheckOutcome
    overall: CheckOutcome


@dataclass(frozen=True, slots=True)
class DisclosureCheck:
    """Everything the caller stores as evidence. `overall` is never NOT_CHECKED."""

    values: VideoCheckValues
    sample_interval_ms: int
    duration_ms: int
    complete_coverage: bool
    appearances: tuple[Appearance, ...]
    duration: CheckOutcome
    height: CheckOutcome
    contrast: CheckOutcome
    overall: CheckOutcome


def contrast_ratio(foreground: Rgb, background: Rgb) -> float:
    """WCAG 2.x contrast ratio between two sRGB colours (channels 0..255), from 1.0 to 21.0."""
    first, second = (_luminance(colour) for colour in (foreground, background))
    lighter, darker = max(first, second), min(first, second)
    return (lighter + _CONTRAST_OFFSET) / (darker + _CONTRAST_OFFSET)


def _luminance(colour: Rgb) -> float:
    if len(colour) != len(_LUMA_WEIGHTS):
        raise VideoCheckInputError("a colour needs three channels")
    total = 0.0
    for channel, weight in zip(colour, _LUMA_WEIGHTS, strict=True):
        _whole_ms("colour channel", channel, minimum=0)
        if channel > _MAX_CHANNEL:
            raise VideoCheckInputError(f"colour channel must be at most {_MAX_CHANNEL}")
        level = channel / _MAX_CHANNEL
        if level <= _SRGB_KNEE:
            linear = level / _SRGB_LINEAR_SLOPE
        else:
            linear = ((level + _SRGB_OFFSET) / (1 + _SRGB_OFFSET)) ** _SRGB_GAMMA
        total += weight * linear
    return total


def _compare(values: Sequence[float | None], minimum: float | None) -> CheckOutcome:
    # A value below the minimum is a shortfall even when another value is unknown.
    if minimum is None:
        return CheckOutcome.NOT_CHECKED
    known = [value for value in values if value is not None]
    if any(value < minimum for value in known):
        return CheckOutcome.BELOW_VALUE
    return CheckOutcome.UNDETERMINED if len(known) < len(values) else CheckOutcome.MET


def _duration_outcome(lower: int, upper: int, minimum: int) -> CheckOutcome:
    if lower >= minimum:
        return CheckOutcome.MET
    return CheckOutcome.BELOW_VALUE if upper < minimum else CheckOutcome.UNDETERMINED


def _worst(parts: Iterable[CheckOutcome]) -> CheckOutcome:
    # One appearance has to satisfy every checked rule at once, not one rule each.
    checked = {part for part in parts if part is not CheckOutcome.NOT_CHECKED}
    for outcome in (CheckOutcome.BELOW_VALUE, CheckOutcome.UNDETERMINED):
        if outcome in checked:
            return outcome
    return CheckOutcome.MET


def _any_met(outcomes: Sequence[CheckOutcome]) -> CheckOutcome:
    # MET if any appearance is; BELOW_VALUE only when none is still undetermined.
    if set(outcomes) == {CheckOutcome.NOT_CHECKED}:
        return CheckOutcome.NOT_CHECKED
    if CheckOutcome.MET in outcomes:
        return CheckOutcome.MET
    if CheckOutcome.UNDETERMINED not in outcomes and CheckOutcome.BELOW_VALUE in outcomes:
        return CheckOutcome.BELOW_VALUE
    return CheckOutcome.UNDETERMINED


def _appearance(
    group: Sequence[TextSighting], values: VideoCheckValues, interval: int, clip_ms: int
) -> Appearance:
    first_ms, last_ms = group[0].ms, group[-1].ms
    lower = last_ms - first_ms
    upper = min(lower + _UNSEEN_INTERVALS * interval, clip_ms)
    heights = [sighting.box[3] - sighting.box[1] for sighting in group]
    contrasts = [sighting.contrast_ratio for sighting in group]
    known = [value for value in contrasts if value is not None]
    duration = _duration_outcome(lower, upper, values.min_visible_ms)
    height = _compare(heights, values.min_text_height_fraction)
    contrast = _compare(contrasts, values.min_contrast_ratio)
    return Appearance(
        first_ms=first_ms,
        last_ms=last_ms,
        lower_ms=lower,
        upper_ms=upper,
        height_fraction=min(heights),
        lowest_contrast=min(known) if known else None,
        contrast_unmeasured=len(known) < len(contrasts),
        duration=duration,
        height=height,
        contrast=contrast,
        overall=_worst((duration, height, contrast)),
    )


def _group(sightings: Sequence[TextSighting], interval: int) -> list[list[TextSighting]]:
    groups: list[list[TextSighting]] = []
    for sighting in sorted(sightings, key=lambda item: item.ms):
        gap = sighting.ms - groups[-1][-1].ms if groups else None
        if gap is not None and gap * _GAP_DENOMINATOR <= interval * _GAP_NUMERATOR:
            groups[-1].append(sighting)
        else:
            groups.append([sighting])
    return groups


def _phrase_pattern(required_text: str) -> re.Pattern[str]:
    # Whole words only ("cure" is not in "secure"); lookarounds, not \b, so a phrase that
    # starts or ends with a symbol still anchors. Whitespace runs match any whitespace.
    words = required_text.split()
    if not words:
        raise VideoCheckInputError("required_text must not be blank")
    body = r"\s+".join(re.escape(word) for word in words)
    return re.compile(rf"(?<!\w){body}(?!\w)", re.IGNORECASE)


def _joined(lines: Sequence[TextSighting]) -> TextSighting:
    # One wrapped disclosure as a single sighting. Its box keeps the shortest line's height, so the
    # text-height check measures the smallest letters, not the height of every line together; its
    # contrast is unmeasured when any line's is.
    if len(lines) == 1:
        return lines[0]
    shortest = min(lines, key=lambda item: item.box[3] - item.box[1])
    contrasts = [item.contrast_ratio for item in lines]
    return TextSighting(
        ms=lines[0].ms,
        text=" ".join(item.text for item in lines),
        box=(
            min(item.box[0] for item in lines),
            shortest.box[1],
            max(item.box[2] for item in lines),
            shortest.box[3],
        ),
        contrast_ratio=None if None in contrasts else min(c for c in contrasts if c is not None),
    )


def _matching(sightings: Sequence[TextSighting], pattern: re.Pattern[str]) -> list[TextSighting]:
    """The sightings that show the wording, one per place it is shown: a line, or the shortest run
    of consecutive lines of one frame whose joined text holds it (a wrapped caption is several OCR
    lines)."""
    frames: dict[int, list[TextSighting]] = {}
    for item in sightings:
        frames.setdefault(item.ms, []).append(item)
    found: list[TextSighting] = []
    for lines in frames.values():
        texts = [" ".join(item.text.split()) for item in lines]
        runs: list[tuple[int, int]] = []
        for start in range(len(lines)):
            for end in range(start + 1, min(len(lines), start + _MAX_WRAPPED_LINES) + 1):
                if pattern.search(" ".join(texts[start:end])):
                    runs.append((start, end))
                    break
        # A run that holds a shorter run is the same place shown with extra lines around it.
        minimal = [
            run
            for run in runs
            if not any(other != run and run[0] <= other[0] and other[1] <= run[1] for other in runs)
        ]
        found.extend(_joined(lines[start:end]) for start, end in minimal)
    return found


def check_disclosure(
    sightings: Sequence[TextSighting],
    *,
    required_text: str,
    sample_interval_ms: int,
    duration_ms: int,
    values: VideoCheckValues,
    complete_coverage: bool,
) -> DisclosureCheck:
    """Check the required text against `values` using the sampled OCR sightings of one clip."""
    _whole_ms("sample_interval_ms", sample_interval_ms, minimum=1)
    _whole_ms("duration_ms", duration_ms, minimum=1)
    pattern = _phrase_pattern(required_text)
    if any(sighting.ms > duration_ms for sighting in sightings):
        raise VideoCheckInputError("a sighting is later than the end of the clip")
    matching = _matching(sightings, pattern)
    appearances = tuple(
        _appearance(group, values, sample_interval_ms, duration_ms)
        for group in _group(matching, sample_interval_ms)
    )
    if appearances:
        duration, height, contrast, overall = (
            _any_met([getattr(item, name) for item in appearances])
            for name in ("duration", "height", "contrast", "overall")
        )
    else:
        # Not seen in the sampled frames: a miss only when every part of the clip was read.
        duration = overall = (
            CheckOutcome.MISSING if complete_coverage else CheckOutcome.UNDETERMINED
        )
        unchecked = CheckOutcome.NOT_CHECKED
        height = duration if values.min_text_height_fraction is not None else unchecked
        contrast = duration if values.min_contrast_ratio is not None else unchecked
    return DisclosureCheck(
        values=values,
        sample_interval_ms=sample_interval_ms,
        duration_ms=duration_ms,
        complete_coverage=complete_coverage,
        appearances=appearances,
        duration=duration,
        height=height,
        contrast=contrast,
        overall=overall,
    )


# What several wordings' outcomes for one aspect come to, worst first: a shortfall that is certain,
# then something the sampling could not show, then wording not found in a fully read clip.
_WORST_FIRST: Final = (CheckOutcome.BELOW_VALUE, CheckOutcome.UNDETERMINED, CheckOutcome.MISSING)


def _every(outcomes: Sequence[CheckOutcome]) -> CheckOutcome:
    # MET only when each wording is; NOT_CHECKED when the aspect is not checked for any.
    if set(outcomes) == {CheckOutcome.NOT_CHECKED}:
        return CheckOutcome.NOT_CHECKED
    return next((worst for worst in _WORST_FIRST if worst in outcomes), CheckOutcome.MET)


def check_disclosures(
    sightings: Sequence[TextSighting],
    *,
    required_texts: Sequence[str],
    sample_interval_ms: int,
    duration_ms: int,
    values: VideoCheckValues,
    complete_coverage: bool,
) -> DisclosureCheck:
    """Check every required wording, each by itself: a study with two can show them on different
    screens, which one phrase made of both would never match. The result is met only when each
    wording is; its appearances are those of every wording, wording by wording. Blank wordings are
    ignored.

    Raises:
        VideoCheckInputError: no wording is left, or an input is out of range.
    """
    texts = [text for text in required_texts if text.strip()]
    if not texts:
        raise VideoCheckInputError("at least one required text is needed")
    checks = [
        check_disclosure(
            sightings,
            required_text=text,
            sample_interval_ms=sample_interval_ms,
            duration_ms=duration_ms,
            values=values,
            complete_coverage=complete_coverage,
        )
        for text in texts
    ]
    if len(checks) == 1:
        return checks[0]
    return DisclosureCheck(
        values=values,
        sample_interval_ms=sample_interval_ms,
        duration_ms=duration_ms,
        complete_coverage=complete_coverage,
        appearances=tuple(item for check in checks for item in check.appearances),
        duration=_every([check.duration for check in checks]),
        height=_every([check.height for check in checks]),
        contrast=_every([check.contrast for check in checks]),
        overall=_every([check.overall for check in checks]),
    )


def to_rule_outcome(check: DisclosureCheck) -> RuleResultValue:
    """Map to the repo's rule vocabulary (the same split `rules.py` uses for gaps).

    UNABLE_TO_ASSESS is a gap in what was measured (interval too coarse, no contrast reading,
    partial coverage). NEEDS_REVIEW is a finding a person must judge: a shortfall against DEMO
    values (not approved policy, never FAIL) and text not found in a fully sampled clip (OCR
    can miss it). A shortfall against APPROVED values is FAIL.
    """
    match check.overall:
        case CheckOutcome.MET:
            return RuleResultValue.PASS
        case CheckOutcome.BELOW_VALUE:
            if check.values.value_source is ValueSource.APPROVED:
                return RuleResultValue.FAIL
            return RuleResultValue.NEEDS_REVIEW
        case CheckOutcome.MISSING:
            return RuleResultValue.NEEDS_REVIEW
        case _:
            return RuleResultValue.UNABLE_TO_ASSESS
