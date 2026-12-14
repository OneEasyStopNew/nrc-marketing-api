"""The coverage manifest of a video validation, and what it does to the outcome (NRC-9).

Pure functions: no database, no network, no model, no settings. The job runner gathers the pieces
(frame sampling, which frames' OCR failed, the transcript or why there is none, the disclosure
check) and calls:

- build_coverage: the manifest the run stores and the frontend shows.
- apply_video_coverage: a mandatory rule that would PASS becomes UNABLE_TO_ASSESS when something
  that could hide a violation went unexamined (the policy bundle's "Retrieval gaps" contract,
  applied the way rules.apply_policy_context does); FAIL stays FAIL.
- apply_disclosure_check: the disclosure check's rule result merged into the disclosure rule's
  result by rules.with_results (FAIL over UNABLE_TO_ASSESS over NEEDS_REVIEW over PASS).
- video_findings: the judge's findings with their place in the video.

A technical restriction on the media (the asset is not accepted by the current limits) is not a
coverage matter: use rules.with_media_hold, the same hold the image runs use.

A silent clip (NO_AUDIO) is reported in the manifest and does not block PASS: no speech means no
unspoken claim, and nothing unknown hides behind it. Sampling is never described as all-frame
verification (SAMPLING_NOTE).
"""

from collections import defaultdict
from collections.abc import Collection, Iterable, Mapping, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import dataclass, replace
from math import ceil
from typing import Final

from app.models.enums import (
    AudioStatus,
    CheckOutcome,
    FrameStrategy,
    ValueSource,
    VideoCoverageReason,
    VideoFindingSource,
    VideoGapKind,
)
from app.schemas.validations import (
    MAX_EVIDENCE_FRAMES,
    MAX_TRANSCRIPT_EXCERPT_CHARS,
    AudioCoverage,
    CoverageGap,
    DisclosureAppearance,
    DisclosureCoverage,
    Finding,
    FrameCoverage,
    ImageRegion,
    RuleResultValue,
    TimeSpan,
    VideoCoverage,
    VideoEvidence,
)
from app.services import rules
from app.services.providers.video import Transcript
from app.services.video_checks import (
    DisclosureCheck,
    TextSighting,
    VideoCheckInputError,
    to_rule_outcome,
)
from app.services.video_frames import Sampling
from app.services.video_judging import (
    TIME_SLACK_MS,
    VideoFindingResult,
    VideoJudgement,
    padded_words,
)
from app.services.video_timeline import Timeline

# Shown with every manifest: the ticket forbids describing sparse sampling as all-frame checking.
SAMPLING_NOTE: Final = (
    "Frames are sampled at a fixed interval. This is not all-frame verification: text shown "
    "between two sampled frames can be missed."
)
# A gap in the video's coverage, saved with the rule result. {code} is a VideoCoverageReason.
VIDEO_COVERAGE_GAP: Final = "The video's coverage is incomplete ({code}{detail})."
DISCLOSURE_BELOW_VALUE: Final = (
    "The required wording was on screen for a shorter time, or smaller or fainter, than the "
    "{source} values ask."
)
DISCLOSURE_NOT_FOUND: Final = (
    "The required wording was not found in the sampled frames; a person must look."
)
DISCLOSURE_RULE_MISSING: Final = (
    "The run selected no disclosure rule, so the disclosure check could not be recorded on one: "
    "{reason}"
)
DISCLOSURE_UNDETERMINED: Final = (
    "The sampling could not show whether the required wording met the values."
)
_GAP_DETAILS: Final[Mapping[VideoCoverageReason, str]] = {
    VideoCoverageReason.TRANSCRIPT_FAILED: "the speech could not be transcribed",
    VideoCoverageReason.LANGUAGE_NOT_SUPPORTED: "speech in a language that is not supported",
    VideoCoverageReason.LANGUAGE_UNVERIFIED: "the language of the speech could not be confirmed",
    VideoCoverageReason.AUDIO_UNDECODABLE: "the audio could not be decoded",
    VideoCoverageReason.NO_FRAMES: "no frame was sampled",
    VideoCoverageReason.OCR_FAILED: "the text of some frames could not be read",
    VideoCoverageReason.UNEXAMINED_SPANS: "part of the video was not sampled",
}
_AUDIO_REASONS: Final[Mapping[AudioStatus, VideoCoverageReason]] = {
    AudioStatus.TRANSCRIPT_FAILED: VideoCoverageReason.TRANSCRIPT_FAILED,
    AudioStatus.LANGUAGE_NOT_SUPPORTED: VideoCoverageReason.LANGUAGE_NOT_SUPPORTED,
    AudioStatus.LANGUAGE_UNVERIFIED: VideoCoverageReason.LANGUAGE_UNVERIFIED,
    AudioStatus.AUDIO_UNDECODABLE: VideoCoverageReason.AUDIO_UNDECODABLE,
}


@dataclass(frozen=True, slots=True)
class AudioInput:
    """What happened to the sound. `transcript` None on audio that decodes means the
    transcription failed."""

    has_audio: bool
    decodable: bool = True
    transcript: Transcript | None = None
    # What the judge, which hears the sound itself, reported it could not assess. Transcribe is
    # only offered English and Spanish, so speech in another language comes back as junk English
    # and is marked processed; the judge's verified language or decoding gap catches it.
    judge_gaps: frozenset[VideoGapKind] = frozenset()
    # The transcript met the language floor (video_language.language_is_clear): enough confident
    # words to say the speech is in a language the transcription was offered. Without it, only a
    # completed language check (transcript.language_checked) can confirm the language. The judge's
    # gap above is not independent: it is a net, never the evidence.
    language_clear: bool = True


@dataclass(frozen=True, slots=True)
class CoverageInput:
    duration_ms: int
    interval_ms: int
    sampling: Sampling
    # Instants (SampledFrame.ms) of the frames whose OCR failed.
    ocr_failed_ms: frozenset[int]
    audio: AudioInput
    # Primary language subtags the run can judge (settings: English first, 23 Nov decision).
    supported_languages: frozenset[str]
    # None when the study requires no disclosure wording.
    disclosure: DisclosureCheck | None = None


def _merged(spans: Iterable[tuple[int, int]]) -> list[TimeSpan]:
    merged: list[tuple[int, int]] = []
    for start, end in sorted(spans):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return [TimeSpan(start_ms=start, end_ms=end) for start, end in merged]


def _language_confirmed(audio: AudioInput, transcript: Transcript) -> bool:
    # Clear by the floor, or named by the language check: that check found some language, or heard
    # no words at all (a silent or music-only sound has no language to confirm). A check that
    # heard words and named none confirms nothing.
    if audio.language_clear:
        return True
    return transcript.language_checked and (bool(transcript.languages) or not transcript.words)


def _audio(audio: AudioInput, duration_ms: int, supported: Collection[str]) -> AudioCoverage:
    transcript = audio.transcript
    languages = [] if transcript is None else sorted(transcript.languages)
    if not audio.has_audio:
        status = AudioStatus.NO_AUDIO
    elif not audio.decodable:
        status = AudioStatus.AUDIO_UNDECODABLE
    elif transcript is None:
        status = AudioStatus.TRANSCRIPT_FAILED
    elif (
        not set(languages) <= set(supported)
        or VideoGapKind.LANGUAGE_NOT_SUPPORTED in audio.judge_gaps
    ):
        status = AudioStatus.LANGUAGE_NOT_SUPPORTED
    elif VideoGapKind.AUDIO_UNDECODABLE in audio.judge_gaps:
        status = AudioStatus.AUDIO_UNDECODABLE
    elif not _language_confirmed(audio, transcript):
        status = AudioStatus.LANGUAGE_UNVERIFIED
    else:
        # A judge gap "no_audio" on a clip that has sound changes nothing: the probe decides that.
        status = AudioStatus.PROCESSED
    # The whole sound goes through transcription or none of it does.
    transcribed = (
        transcript is not None
        and audio.has_audio
        and audio.decodable
        and status is not AudioStatus.AUDIO_UNDECODABLE
    )
    return AudioCoverage(
        status=status,
        processed_ms=duration_ms if transcribed else 0,
        languages=languages,
        engine_version=None if transcript is None else transcript.engine_version,
    )


def _disclosure(check: DisclosureCheck) -> DisclosureCoverage:
    return DisclosureCoverage(
        value_source=check.values.value_source,
        min_visible_ms=check.values.min_visible_ms,
        min_contrast_ratio=check.values.min_contrast_ratio,
        min_text_height_fraction=check.values.min_text_height_fraction,
        sample_interval_ms=check.sample_interval_ms,
        complete_coverage=check.complete_coverage,
        duration=check.duration,
        height=check.height,
        contrast=check.contrast,
        overall=check.overall,
        appearances=[
            DisclosureAppearance(
                first_ms=item.first_ms,
                last_ms=item.last_ms,
                lower_ms=item.lower_ms,
                upper_ms=item.upper_ms,
                height_fraction=item.height_fraction,
                lowest_contrast=item.lowest_contrast,
                contrast_unmeasured=item.contrast_unmeasured,
                duration=item.duration,
                height=item.height,
                contrast=item.contrast,
                overall=item.overall,
            )
            for item in check.appearances
        ],
    )


def build_coverage(inputs: CoverageInput) -> VideoCoverage:
    """The manifest: what was processed, sampled, read and left unexamined.

    Each sampled frame stands for one interval from its instant (Sampling.covered_ms), so the
    time between two samples is covered by the declared strategy and is NOT unexamined. These are:
    the tail after the last frame's interval up to the end of the clip (which is where the frames
    left out by the frame cap would have been), the interval of every frame whose OCR failed, and
    the whole clip when no frame was sampled. unreadable_spans holds the OCR-failed frames'
    intervals (and the whole clip without frames). The sound has its own status in `audio`.
    """
    sampling = inputs.sampling
    duration, interval = inputs.duration_ms, inputs.interval_ms
    if duration <= 0 or interval <= 0:
        raise VideoCheckInputError("duration_ms and interval_ms must be positive")
    instants = {frame.ms for frame in sampling.frames}
    if not inputs.ocr_failed_ms <= instants:
        raise VideoCheckInputError("ocr_failed_ms names a frame that was not sampled")
    unreadable = [(ms, min(ms + interval, duration)) for ms in inputs.ocr_failed_ms]
    unexamined = list(unreadable)
    if not instants:
        unreadable.append((0, duration))
        unexamined.append((0, duration))
    elif sampling.covered_ms < duration:
        unexamined.append((sampling.covered_ms, duration))
    return VideoCoverage(
        duration_ms=duration,
        audio=_audio(inputs.audio, duration, inputs.supported_languages),
        frames=FrameCoverage(
            strategy=FrameStrategy.FIXED_INTERVAL,
            interval_ms=interval,
            sampled=len(instants),
            skipped=sampling.skipped_count,
            covered_ms=sampling.covered_ms,
            ocr_read=len(instants) - len(inputs.ocr_failed_ms),
            ocr_failed=len(inputs.ocr_failed_ms),
        ),
        unreadable_spans=_merged(unreadable),
        unexamined_spans=_merged(unexamined),
        disclosure=None if inputs.disclosure is None else _disclosure(inputs.disclosure),
        sampling_note=SAMPLING_NOTE,
    )


def blocking_reasons(coverage: VideoCoverage) -> tuple[VideoCoverageReason, ...]:
    """Why this coverage can't support a PASS; empty when it can. A silent clip is not a reason."""
    reasons: list[VideoCoverageReason] = []
    audio_reason = _AUDIO_REASONS.get(coverage.audio.status)
    if audio_reason is not None:
        reasons.append(audio_reason)
    if coverage.frames.sampled == 0:
        reasons.append(VideoCoverageReason.NO_FRAMES)
        return tuple(reasons)
    if coverage.frames.ocr_failed:
        reasons.append(VideoCoverageReason.OCR_FAILED)
    if coverage.frames.covered_ms < coverage.duration_ms:
        reasons.append(VideoCoverageReason.UNEXAMINED_SPANS)
    return tuple(reasons)


def _gap(reason: VideoCoverageReason) -> str:
    return VIDEO_COVERAGE_GAP.format(code=reason.value, detail=f": {_GAP_DETAILS[reason]}")


def apply_video_coverage(
    evaluation: rules.Evaluation,
    coverage: VideoCoverage,
    rule_infos: Mapping[str, rules.RuleInfo],
) -> rules.Evaluation:
    """The evaluation with what the coverage couldn't settle made part of the saved result.

    When blocking_reasons is not empty, every mandatory rule that PASSes becomes UNABLE_TO_ASSESS
    and every mandatory rule gets a coverage gap per reason (the code in its text); FAIL stays
    FAIL, NEEDS_REVIEW stays (a reviewer still has the gap in front of them), and the run and its
    gates can't pass even when no mandatory rule exists. Without reasons it returns `evaluation`.
    """
    reasons = blocking_reasons(coverage)
    if not reasons:
        return evaluation
    mandatory = [rule_id for rule_id, rule in rule_infos.items() if rule.mandatory]
    passing = {
        result.rule_id
        for result in evaluation.rule_results
        if result.result is RuleResultValue.PASS
    }
    changes = {
        rule_id: (RuleResultValue.UNABLE_TO_ASSESS, _gap(reasons[0]))
        for rule_id in mandatory
        if rule_id in passing
    }
    # Without a mandatory rule the gap is the run's (no rule id), so the reason is not lost.
    owners: list[str | None] = [*mandatory] or [None]
    gaps = [
        CoverageGap(rule_id=rule_id, reason=_gap(reason))
        for rule_id in owners
        for reason in reasons
    ]
    return rules.without_pass(rules.with_results(evaluation, rule_infos, changes, gaps))


def _disclosure_result(check: DisclosureCheck) -> tuple[RuleResultValue, str | None]:
    result = to_rule_outcome(check)
    match check.overall:
        case CheckOutcome.MET:
            return result, None
        case CheckOutcome.BELOW_VALUE:
            source = "approved" if check.values.value_source is ValueSource.APPROVED else "demo"
            return result, DISCLOSURE_BELOW_VALUE.format(source=source)
        case CheckOutcome.MISSING:
            return result, DISCLOSURE_NOT_FOUND
        case _:
            return result, DISCLOSURE_UNDETERMINED


def apply_disclosure_check(
    evaluation: rules.Evaluation,
    check: DisclosureCheck,
    rule_infos: Mapping[str, rules.RuleInfo],
    disclosure_rule_ids: AbstractSet[str],
) -> rules.Evaluation:
    """Merge the disclosure check into the result of each disclosure rule the run selected, by
    rules.with_results: the stricter of the two stands (FAIL over UNABLE_TO_ASSESS over
    NEEDS_REVIEW over PASS), so a FAIL is never weakened and an unknown is never turned into
    PASS. A FAIL of the check becomes what the rule's on_violation says (rules.violation_result).
    UNABLE_TO_ASSESS comes with a coverage gap, as everywhere else; a new FAIL comes with a
    finding at the appearance that came closest to the values.

    When the run selected none of the rules the check's result is a coverage gap of the run, which
    then can't pass: a missing rule never hides what the check found.
    """
    result, reason = _disclosure_result(check)
    if result is RuleResultValue.PASS or reason is None:
        return evaluation
    present = sorted(rule_id for rule_id in disclosure_rule_ids if rule_id in rule_infos)
    if not present:
        gap = CoverageGap(reason=DISCLOSURE_RULE_MISSING.format(reason=reason))
        return rules.without_pass(
            replace(evaluation, coverage_gaps=[*evaluation.coverage_gaps, gap])
        )
    for rule_id in present:
        evaluation = _merge_disclosure(evaluation, check, rule_infos, rule_id, result, reason)
    return evaluation


def _merge_disclosure(
    evaluation: rules.Evaluation,
    check: DisclosureCheck,
    rule_infos: Mapping[str, rules.RuleInfo],
    rule_id: str,
    result: RuleResultValue,
    reason: str,
) -> rules.Evaluation:
    rule = rule_infos[rule_id]
    value = rules.violation_result(rule, result)
    if value is RuleResultValue.PASS:
        # The policy only advises on a violation of this rule: nothing to merge.
        return evaluation
    gaps = (
        [CoverageGap(rule_id=rule_id, reason=reason)]
        if value is RuleResultValue.UNABLE_TO_ASSESS
        else []
    )
    merged = rules.with_results(evaluation, rule_infos, {rule_id: (value, reason)}, gaps)
    # A finding of this rule is already there (the judge's, or a text hit): not a second one.
    found_before = any(
        item.rule_id == rule_id and item.result is RuleResultValue.FAIL
        for item in evaluation.rule_results
    ) or any(item.rule_id == rule_id for item in evaluation.findings)
    if result is not RuleResultValue.FAIL or found_before or not check.appearances:
        return merged
    # With several wordings the longest appearance can be the one that was fine: look among the
    # appearances that fell short first.
    short = [item for item in check.appearances if item.overall is not CheckOutcome.MET]
    nearest = max(short or check.appearances, key=lambda item: item.lower_ms)
    finding = Finding(
        rule_id=rule.rule_id,
        rule_version=rule.rule_version,
        severity=rule.severity,
        explanation=reason,
        source=rule.source,
        needs_human_decision=not rule.mandatory or value is not RuleResultValue.FAIL,
        video=VideoEvidence(
            start_ms=nearest.first_ms,
            end_ms=nearest.last_ms,
            source=VideoFindingSource.OVERLAY,
            frame_ms=sorted({nearest.first_ms, nearest.last_ms}),
        ),
    )
    return replace(merged, findings=[*merged.findings, finding])


def _nearest_frames(frame_ms: Sequence[int], start: int, end: int) -> list[int]:
    # The frames inside the finding; when it falls between two samples, the one each side.
    inside = sorted(ms for ms in frame_ms if start <= ms <= end)
    if not inside:
        before = [ms for ms in frame_ms if ms < start]
        after = [ms for ms in frame_ms if ms > end]
        return ([max(before)] if before else []) + ([min(after)] if after else [])
    step = ceil(len(inside) / MAX_EVIDENCE_FRAMES)
    return inside[::step]


def _union(boxes: Sequence[tuple[float, float, float, float]]) -> ImageRegion | None:
    if not boxes:
        return None
    x0, y0 = min(box[0] for box in boxes), min(box[1] for box in boxes)
    x1, y1 = max(box[2] for box in boxes), max(box[3] for box in boxes)
    return ImageRegion(x=x0, y=y0, width=x1 - x0, height=y1 - y0)


def _spoken(transcript: Transcript | None, start: int, end: int) -> str | None:
    if transcript is None:
        return None
    words = [
        word.text for word in transcript.words if word.start_ms <= end and word.end_ms >= start
    ]
    return " ".join(words)[:MAX_TRANSCRIPT_EXCERPT_CHARS] or None


def evidence_for(
    item: VideoFindingResult,
    frame_ms: Sequence[int],
    transcript: Transcript | None,
    sightings: Sequence[TextSighting],
) -> VideoEvidence:
    # Public: the job also places the findings the code checks made (a phrase in the timeline).
    start, end = item.span
    quote = None if item.excerpt is None else padded_words(item.excerpt).strip()
    seen = [
        sighting
        for sighting in sightings
        if start <= sighting.ms <= end
        and (quote is None or f" {quote} " in padded_words(sighting.text))
    ]
    spoken = _spoken(transcript, start, end)
    if item.where is not None:
        source = item.where
    elif item.excerpt is None:
        source = VideoFindingSource.VISUAL
    elif seen or spoken is None:
        # A quote that is nowhere to be located is taken as text that was shown.
        source = VideoFindingSource.OVERLAY
    else:
        source = VideoFindingSource.AUDIO
    is_overlay = source is VideoFindingSource.OVERLAY
    return VideoEvidence(
        start_ms=start,
        end_ms=end,
        source=source,
        frame_ms=_nearest_frames(frame_ms, start, end),
        transcript_text=spoken if source is VideoFindingSource.AUDIO else None,
        region=_union([sighting.box for sighting in seen]) if is_overlay and quote else None,
    )


def _snapped(item: VideoFindingResult, timeline: Timeline | None) -> VideoFindingResult:
    """A quoted finding at the place the quote really is. The verifier only knows the quote is
    somewhere in the timeline, so a judge that quotes the right words with the wrong time would
    send the reviewer to the wrong second. A quote the judge placed on an item that holds it, or
    that is not found in any item, keeps the judge's interval; otherwise the nearest item that
    holds it gives the interval and the source."""
    if item.excerpt is None or timeline is None:
        return item
    quote = padded_words(item.excerpt)
    hits = [
        entry
        for entry in timeline.entries
        if quote in padded_words(timeline.text[entry.first : entry.last])
    ]
    start, end = item.span
    # An item ends at the last sampled frame that read it, and the text stays up until the next
    # sample: a time within one slack after it is still on the item.
    if not hits or any(
        entry.start_ms - TIME_SLACK_MS <= end and entry.end_ms + TIME_SLACK_MS >= start
        for entry in hits
    ):
        return item
    nearest = min(hits, key=lambda entry: abs(entry.start_ms - start))
    return VideoFindingResult(item.excerpt, (nearest.start_ms, nearest.end_ms), nearest.source)


def video_findings(
    evaluation: rules.Evaluation,
    judgement: VideoJudgement,
    *,
    frame_ms: Sequence[int],
    transcript: Transcript | None,
    sightings: Sequence[TextSighting],
    timeline: Timeline | None = None,
) -> rules.Evaluation:
    """The judge's findings with their place in the video, as `_with_regions` does for images.

    The runner makes one hit per verified finding, in the verdict's order, so a rule's k-th
    finding takes the k-th finding of its verdict: its interval (original timebase), its source,
    the sampled frames nearest it, the words spoken for an audio finding and, for an overlay
    quote found in a frame inside the interval, the box OCR gave. A finding the judge gave no
    interval for (a rule failed for something missing, with no finding) and findings from other
    checks are kept as they are, with `video` unset: an unlocalised finding, like an image
    finding without a region.
    """
    answer = judgement.answer
    if answer is None:
        return evaluation
    position: defaultdict[str, int] = defaultdict(int)
    findings: list[Finding] = []
    for finding in evaluation.findings:
        index = position[finding.rule_id]
        position[finding.rule_id] += 1
        verdict = answer.verdicts.get(finding.rule_id)
        if (
            verdict is None
            or verdict.result is not RuleResultValue.FAIL
            or index >= len(verdict.findings)
            or finding.video is not None
        ):
            findings.append(finding)
            continue
        placed = _snapped(verdict.findings[index], timeline)
        evidence = evidence_for(placed, frame_ms, transcript, sightings)
        findings.append(finding.model_copy(update={"video": evidence}))
    return replace(evaluation, findings=findings)
