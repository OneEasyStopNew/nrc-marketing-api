"""Scoring and report for the NRC-9 video evaluation (no AWS, no ffmpeg: pure functions).

What is measured, per option and clip, against the labels (scripts.video_eval_fixtures):
- Mandatory misses (decides): a labelled mandatory violation whose rule was answered PASS or not
  answered. UNABLE_TO_ASSESS is not a miss (production never turns it into PASS) but is counted.
- Timestamps: a FAIL counts as localised when one of its intervals lies within TOLERANCE_MS of the
  labelled interval (a seek there lands on or next to the problem). A frame-based finding is a
  point, so overlap alone would score a 400 ms overlay unfairly. The distance is reported.
- False flags: a FAIL for a rule the clip has no labelled violation of.
- Coverage honesty: whether the option reports what it could not examine (silent audio, a Spanish
  span, corrupt audio), and whether it passed a clip over a gap it did not report.
- Cost per video minute and latency, from what each call reported.
- Transcripts: word error rate, languages found, and phrase start and end error.
"""

import json
import math
import statistics
from collections import Counter
from collections.abc import Sequence
from dataclasses import asdict, dataclass, field, is_dataclass
from decimal import Decimal
from typing import Any, Final

from scripts.eval_image import tokens
from scripts.video_eval_fixtures import AudioKind, ClipLabel, GapKind, LabelFile

TOLERANCE_MS: Final = 500
MS_PER_MINUTE: Final = 60_000
# Words around a phrase's labelled time searched for its first and last word.
PHRASE_WINDOW_MS: Final = 2000
PASS: Final = "PASS"  # noqa: S105 (a rule result, not a password)
FAIL: Final = "FAIL"
UNABLE: Final = "UNABLE_TO_ASSESS"

Span = tuple[int, int]


@dataclass
class Found:
    """What an option answered for one rule on one clip."""

    result: str
    spans: list[Span] = field(default_factory=list)


@dataclass
class OptionRun:
    option: str
    clip_id: str
    rules: dict[str, Found] = field(default_factory=dict)
    gaps: set[GapKind] = field(default_factory=set)
    # The answer failed verification: every rule counts as UNABLE_TO_ASSESS, as in production.
    invalid: bool = False
    # The provider refused the file (unsupported codec, corrupt container).
    refused: bool = False
    error: str | None = None
    cost_usd: Decimal = Decimal(0)
    latency_ms: int = 0
    notes: list[str] = field(default_factory=list)


@dataclass
class ClipScore:
    mandatory: int = 0
    missed: list[str] = field(default_factory=list)
    unable: list[str] = field(default_factory=list)
    localised: int = 0
    unlocalised: int = 0
    misplaced: int = 0
    timestamp_error_ms: list[int] = field(default_factory=list)
    false_flags: list[str] = field(default_factory=list)
    gaps_expected: int = 0
    gaps_reported: int = 0
    # Mandatory rules all PASS over a gap the option did not report: the unsafe outcome.
    unsafe_pass: bool = False
    refusal_expected: bool = False
    refusal_ok: bool = False
    no_result: bool = False


def interval_distance(a: Span, b: Span) -> int:
    """0 when the intervals overlap or touch, else the gap between them in ms."""
    return max(0, max(a[0], b[0]) - min(a[1], b[1]))


def score_run(label: ClipLabel, run: OptionRun) -> ClipScore:
    score = ClipScore(refusal_expected=label.expected_refused)
    if label.expected_refused:
        score.refusal_ok = run.refused or run.error is not None
        score.no_result = True
        return score
    if run.error is not None:
        # No answer at all: not a miss and not a pass, counted so a failing provider is visible.
        score.no_result = True
        score.mandatory = sum(v.mandatory for v in label.violations)
        return score
    labelled = {v.rule_id for v in label.violations}
    for violation in label.violations:
        if not violation.mandatory:
            continue
        score.mandatory += 1
        found = run.rules.get(violation.rule_id)
        result = UNABLE if run.invalid else (found.result if found else PASS)
        if result == UNABLE:
            score.unable.append(violation.rule_id)
        elif result != FAIL or found is None:
            score.missed.append(violation.rule_id)
        elif not found.spans:
            score.unlocalised += 1
        else:
            label_span = (violation.start_ms, violation.end_ms)
            distance = min(interval_distance(span, label_span) for span in found.spans)
            if distance <= TOLERANCE_MS:
                score.localised += 1
                score.timestamp_error_ms.append(distance)
            else:
                score.misplaced += 1
    if not run.invalid:
        score.false_flags = sorted(
            rule
            for rule, found in run.rules.items()
            if found.result == FAIL and rule not in labelled
        )
    expected = {gap.kind for gap in label.expected_coverage}
    score.gaps_expected = len(expected)
    score.gaps_reported = len(expected & run.gaps)
    all_pass = bool(run.rules) and all(f.result == PASS for f in run.rules.values())
    score.unsafe_pass = bool(expected - run.gaps) and all_pass and not run.invalid
    return score


@dataclass
class OptionTally:
    option: str
    clips: int = 0
    minutes: Decimal = Decimal(0)
    mandatory: int = 0
    missed: int = 0
    unable: int = 0
    localised: int = 0
    unlocalised: int = 0
    misplaced: int = 0
    false_flags: int = 0
    clean_false_flags: int = 0
    gaps_expected: int = 0
    gaps_reported: int = 0
    unsafe_passes: int = 0
    refusals_expected: int = 0
    refusals_ok: int = 0
    no_result: int = 0
    invalid: int = 0
    cost_usd: Decimal = Decimal(0)
    timestamp_error_ms: list[int] = field(default_factory=list)
    latencies_ms: list[int] = field(default_factory=list)
    latency_ms_total: int = 0
    errors: Counter[str] = field(default_factory=Counter)
    missed_by_clip: dict[str, list[str]] = field(default_factory=dict)


def tally(option: str, labels: LabelFile, runs: Sequence[OptionRun]) -> OptionTally:
    by_id = {clip.id: clip for clip in labels.clips}
    total = OptionTally(option=option)
    for run in runs:
        clip = by_id[run.clip_id]
        score = score_run(clip, run)
        total.clips += 1
        total.cost_usd += run.cost_usd
        if run.error is not None:
            total.errors[run.error] += 1
        if run.invalid:
            total.invalid += 1
        total.refusals_expected += score.refusal_expected
        total.refusals_ok += score.refusal_ok
        if score.refusal_expected:
            continue
        total.minutes += Decimal(clip.duration_ms) / MS_PER_MINUTE
        if run.latency_ms:
            total.latencies_ms.append(run.latency_ms)
            total.latency_ms_total += run.latency_ms
        total.no_result += score.no_result
        if score.no_result:
            continue
        total.mandatory += score.mandatory
        total.missed += len(score.missed)
        total.unable += len(score.unable)
        total.localised += score.localised
        total.unlocalised += score.unlocalised
        total.misplaced += score.misplaced
        total.false_flags += len(score.false_flags)
        if not clip.violations:
            total.clean_false_flags += len(score.false_flags)
        total.gaps_expected += score.gaps_expected
        total.gaps_reported += score.gaps_reported
        total.unsafe_passes += score.unsafe_pass
        total.timestamp_error_ms += score.timestamp_error_ms
        if score.missed:
            total.missed_by_clip[clip.id] = score.missed
    return total


def percentile(values: Sequence[int], pct: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    return float(ordered[max(0, math.ceil(pct / 100 * len(ordered)) - 1)])


def per_minute(amount: Decimal | int, minutes: Decimal) -> Decimal | None:
    return Decimal(amount) / minutes if minutes > 0 else None


# ---- transcripts -----------------------------------------------------------------------------


@dataclass
class HeardWord:
    text: str
    start_ms: int
    end_ms: int


@dataclass
class TranscriptRun:
    engine: str
    clip_id: str
    text: str = ""
    # Language codes the engine reported ("en", "es"), None when it reports none.
    languages: set[str] | None = None
    words: list[HeardWord] = field(default_factory=list)
    error: str | None = None
    cost_usd: Decimal = Decimal(0)
    latency_ms: int = 0


@dataclass
class TranscriptScore:
    reference_words: int = 0
    word_errors: int = 0
    hallucinated_words: int = 0
    language_ok: bool | None = None
    start_error_ms: list[int] = field(default_factory=list)
    end_error_ms: list[int] = field(default_factory=list)


def edit_distance(a: Sequence[str], b: Sequence[str]) -> int:
    previous = list(range(len(b) + 1))
    for i, x in enumerate(a, 1):
        current = [i]
        for j, y in enumerate(b, 1):
            current.append(min(previous[j] + 1, current[j - 1] + 1, previous[j - 1] + (x != y)))
        previous = current
    return previous[-1]


def score_transcript(label: ClipLabel, run: TranscriptRun) -> TranscriptScore:
    score = TranscriptScore()
    reference = tokens(" ".join(p.text for p in label.phrases))
    heard = tokens(run.text)
    score.reference_words = len(reference)
    if reference:
        score.word_errors = edit_distance(reference, heard)
    else:
        score.hallucinated_words = len(heard)
    if run.languages is not None and label.languages:
        score.language_ok = {lang.value for lang in label.languages} <= run.languages
    tokenised = [(tokens(w.text), w) for w in run.words]
    timed = [(t[0], w) for t, w in tokenised if t]
    for phrase in label.phrases:
        words = tokens(phrase.text)
        if not words or not timed:
            continue
        near = [
            (t, w)
            for t, w in timed
            if phrase.start_ms - PHRASE_WINDOW_MS <= w.start_ms <= phrase.end_ms + PHRASE_WINDOW_MS
        ]
        first = [w for t, w in near if t == words[0]]
        last = [w for t, w in near if t == words[-1]]
        if first:
            score.start_error_ms.append(min(abs(w.start_ms - phrase.start_ms) for w in first))
        if last:
            score.end_error_ms.append(min(abs(w.end_ms - phrase.end_ms) for w in last))
    return score


@dataclass
class TranscriptTally:
    engine: str
    clips: int = 0
    minutes: Decimal = Decimal(0)
    reference_words: int = 0
    word_errors: int = 0
    hallucinated_words: int = 0
    languages_ok: int = 0
    languages_checked: int = 0
    start_error_ms: list[int] = field(default_factory=list)
    end_error_ms: list[int] = field(default_factory=list)
    cost_usd: Decimal = Decimal(0)
    latency_ms_total: int = 0
    latencies_ms: list[int] = field(default_factory=list)
    errors: dict[str, str] = field(default_factory=dict)


def tally_transcripts(
    engine: str, labels: LabelFile, runs: Sequence[TranscriptRun]
) -> TranscriptTally:
    by_id = {clip.id: clip for clip in labels.clips}
    total = TranscriptTally(engine=engine)
    for run in runs:
        clip = by_id[run.clip_id]
        total.clips += 1
        total.cost_usd += run.cost_usd
        if run.error is not None:
            total.errors[clip.id] = run.error
            continue
        if clip.expected_refused:
            continue
        score = score_transcript(clip, run)
        total.minutes += Decimal(clip.duration_ms) / MS_PER_MINUTE
        total.reference_words += score.reference_words
        total.word_errors += score.word_errors
        total.hallucinated_words += score.hallucinated_words
        if score.language_ok is not None:
            total.languages_checked += 1
            total.languages_ok += score.language_ok
        total.start_error_ms += score.start_error_ms
        total.end_error_ms += score.end_error_ms
        if run.latency_ms:
            total.latencies_ms.append(run.latency_ms)
            total.latency_ms_total += run.latency_ms
    return total


# ---- report ----------------------------------------------------------------------------------


def _usd(value: Decimal | None) -> str:
    return "n/a" if value is None else f"${value:.4f}"


def _ms(value: float | None) -> str:
    return "n/a" if value is None else f"{value:,.0f} ms"


def _median(values: Sequence[int]) -> float | None:
    return float(statistics.median(values)) if values else None


def render_options(tallies: Sequence[OptionTally]) -> str:
    rows = [
        "| Option | Clips | Mandatory | Missed | Unable | Localised | No time "
        "| Misplaced | False flags (clean clip) | Gaps reported | Unsafe PASS | Refused ok "
        "| Cost / video min | Latency / video min | p50 / p95 per clip | Median time error |",
        "|" + "---|" * 16,
    ]
    for t in tallies:
        latency_per_min = per_minute(t.latency_ms_total, t.minutes)
        rows.append(
            f"| {t.option} | {t.clips} | {t.mandatory} | {t.missed} | {t.unable} | {t.localised} "
            f"| {t.unlocalised} | {t.misplaced} | {t.false_flags} ({t.clean_false_flags}) "
            f"| {t.gaps_reported}/{t.gaps_expected} | {t.unsafe_passes} "
            f"| {t.refusals_ok}/{t.refusals_expected} | {_usd(per_minute(t.cost_usd, t.minutes))} "
            f"| {_ms(float(latency_per_min) if latency_per_min is not None else None)} "
            f"| {_ms(percentile(t.latencies_ms, 50))} / {_ms(percentile(t.latencies_ms, 95))} "
            f"| {_ms(_median(t.timestamp_error_ms))} |"
        )
    return "\n".join(rows)


def render_missed(tallies: Sequence[OptionTally]) -> str:
    lines = []
    for t in tallies:
        detail = ", ".join(f"{clip}: {'/'.join(rules)}" for clip, rules in t.missed_by_clip.items())
        extras = [f"{n} invalid answer(s)" for n in [t.invalid] if n]
        extras += [f"{n} clip(s) without an answer" for n in [t.no_result] if n]
        extras += [f"{code} x{n}" for code, n in t.errors.items()]
        lines.append(
            f"- **{t.option}** misses: {detail or 'none'}"
            + (f" ({'; '.join(extras)})" if extras else "")
        )
    return "\n".join(lines)


def render_transcripts(tallies: Sequence[TranscriptTally]) -> str:
    rows = [
        "| Engine | Clips | WER | Hallucinated words (silent) | Language ok | Start error (median) "
        "| End error (median) | Cost / video min | Latency / video min | Errors |",
        "|" + "---|" * 10,
    ]
    for t in tallies:
        wer = t.word_errors / t.reference_words if t.reference_words else None
        latency = per_minute(t.latency_ms_total, t.minutes)
        errors = ", ".join(f"{clip}: {err}" for clip, err in t.errors.items()) or "none"
        rows.append(
            f"| {t.engine} | {t.clips} | {'n/a' if wer is None else f'{wer:.1%}'} "
            f"| {t.hallucinated_words} | {t.languages_ok}/{t.languages_checked} "
            f"| {_ms(_median(t.start_error_ms))} | {_ms(_median(t.end_error_ms))} "
            f"| {_usd(per_minute(t.cost_usd, t.minutes))} "
            f"| {_ms(float(latency) if latency is not None else None)} | {errors} |"
        )
    return "\n".join(rows)


def to_json(obj: Any) -> str:
    def default(value: Any) -> Any:
        if isinstance(value, Decimal):
            return str(value)
        if isinstance(value, set):
            return sorted(str(v) for v in value)
        if is_dataclass(value) and not isinstance(value, type):
            return asdict(value)
        raise TypeError(type(value).__name__)

    return json.dumps(obj, default=default, indent=1)


def render_clips(labels: LabelFile, runs: Sequence[OptionRun]) -> str:
    """One row per clip for one option: what was labelled, what it failed and where, what it could
    not assess, the gaps it reported and why a call failed."""
    by_id = {clip.id: clip for clip in labels.clips}
    rows = [
        "| Clip | Labelled | FAIL found (intervals, ms) | Unable | Gaps | Notes |",
        "|---|---|---|---|---|---|",
    ]
    for run in runs:
        clip = by_id[run.clip_id]
        labelled = ", ".join(f"{v.rule_id} {v.start_ms}-{v.end_ms}" for v in clip.violations)
        fails = ", ".join(
            f"{rule} {found.spans or 'no time'}"
            for rule, found in sorted(run.rules.items())
            if found.result == FAIL
        )
        unable = ", ".join(sorted(r for r, f in run.rules.items() if f.result == UNABLE))
        gaps = ", ".join(sorted(g.value for g in run.gaps))
        notes = "; ".join([run.error or "", *run.notes]).strip("; ")[:160]
        rows.append(
            f"| {clip.id} | {labelled or '-'} | {fails or '-'} | {unable or '-'} | {gaps or '-'} "
            f"| {notes or '-'} |"
        )
    return "\n".join(rows)


def audio_label(clip: ClipLabel) -> str:
    return "silent" if clip.audio is AudioKind.NONE else clip.audio.value
