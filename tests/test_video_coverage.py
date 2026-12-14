"""NRC-9 coverage manifest, outcome rules and finding evidence: pure unit tests, no database."""

from decimal import Decimal

import pytest

from app.models.enums import (
    AudioStatus,
    CheckType,
    Gate,
    Outcome,
    Severity,
    ValueSource,
    VideoCoverageReason,
    VideoFindingSource,
    VideoGapKind,
    ViolationOutcome,
)
from app.schemas.validations import RuleResultValue, SourceReference, VideoCoverage
from app.services import rules
from app.services.providers.video import TimedWord, Transcript
from app.services.video_checks import (
    DisclosureCheck,
    TextSighting,
    VideoCheckInputError,
    VideoCheckValues,
    check_disclosure,
    check_disclosures,
)
from app.services.video_coverage import (
    SAMPLING_NOTE,
    AudioInput,
    CoverageInput,
    apply_disclosure_check,
    apply_video_coverage,
    blocking_reasons,
    build_coverage,
    video_findings,
)
from app.services.video_frames import SampledFrame, Sampling
from app.services.video_judging import (
    VerifiedVideoAnswer,
    VideoFindingResult,
    VideoJudgement,
    VideoRuleVerdict,
)
from app.services.video_timeline import FrameText, TextLine, build_timeline

DISCLOSURE = "REC-07"
BUNDLE_DISCLOSURE = "FACT-02"
DISCLOSURE_IDS = rules.VIDEO_DISCLOSURE_RULE_IDS
OTHER = "REC-01"
OPTIONAL = "REC-09"
INTERVAL = 1000
CLIP_MS = 10_000
REQUIRED_TEXT = "Results not typical"
SUPPORTED = frozenset({"en"})


def graph_rule(
    rule_id: str,
    *,
    mandatory: bool = True,
    violation_outcome: ViolationOutcome = ViolationOutcome.FAIL,
) -> rules.GraphRule:
    return rules.GraphRule(
        rule_id=rule_id,
        rule_version=1,
        node_key=f"node-{rule_id}",
        mandatory=mandatory,
        gate=Gate.POLICY,
        severity=Severity.MAJOR,
        source=SourceReference(source_id="synthetic", clause="1"),
        check_type=CheckType.DETERMINISTIC,
        content=None,
        violation_outcome=violation_outcome,
    )


def rule_map(*rule_ids: str) -> dict[str, rules.GraphRule]:
    return {rule_id: graph_rule(rule_id) for rule_id in rule_ids}


def passing(infos: dict[str, rules.GraphRule]) -> rules.Evaluation:
    return rules.summarise(infos, {rule_id: [] for rule_id in infos}, extra_gaps=[])


def results(evaluation: rules.Evaluation) -> dict[str, RuleResultValue]:
    return {item.rule_id: item.result for item in evaluation.rule_results}


def frames(count: int, *, interval: int = INTERVAL) -> tuple[SampledFrame, ...]:
    return tuple(SampledFrame(ms=index * interval, jpeg=b"") for index in range(count))


def full_sampling(duration: int = CLIP_MS, interval: int = INTERVAL) -> Sampling:
    count = duration // interval + 1
    return Sampling(
        frames=frames(count, interval=interval),
        covered_ms=min(duration, count * interval),
        skipped_count=0,
    )


def transcript(*languages: str, words: tuple[TimedWord, ...] = ()) -> Transcript:
    return Transcript(
        text=" ".join(word.text for word in words),
        languages=frozenset(languages),
        words=words,
        engine_version="synthetic-engine-v1",
        latency_ms=1,
    )


def coverage_of(
    *,
    sampling: Sampling | None = None,
    failed: frozenset[int] = frozenset(),
    audio: AudioInput | None = None,
    duration: int = CLIP_MS,
    supported: frozenset[str] = SUPPORTED,
) -> VideoCoverage:
    inputs = CoverageInput(
        duration_ms=duration,
        interval_ms=INTERVAL,
        sampling=sampling or full_sampling(duration),
        ocr_failed_ms=failed,
        audio=audio or AudioInput(has_audio=True, transcript=transcript("en")),
        supported_languages=supported,
    )
    return build_coverage(inputs)


def disclosure_check(
    times: list[int],
    *,
    interval: int = 500,
    source: ValueSource = ValueSource.APPROVED,
    complete: bool = True,
    minimum: int = 3000,
) -> DisclosureCheck:
    sightings = [
        TextSighting(ms=ms, text=REQUIRED_TEXT, box=(0.1, 0.8, 0.9, 0.9), contrast_ratio=7.0)
        for ms in times
    ]
    return check_disclosure(
        sightings,
        required_text=REQUIRED_TEXT,
        sample_interval_ms=interval,
        duration_ms=CLIP_MS,
        values=VideoCheckValues(min_visible_ms=minimum, value_source=source),
        complete_coverage=complete,
    )


# ---- the manifest ----------------------------------------------------------------------------


def test_the_sampling_note_is_always_present_and_denies_all_frame_verification() -> None:
    cases = [
        coverage_of(),
        coverage_of(audio=AudioInput(has_audio=False)),
        coverage_of(sampling=Sampling(frames=(), covered_ms=0, skipped_count=0)),
        coverage_of(failed=frozenset({0})),
    ]

    for coverage in cases:
        assert coverage.sampling_note == SAMPLING_NOTE
        assert "not all-frame verification" in coverage.sampling_note


def test_a_healthy_clip_has_no_blocking_reason_and_nothing_unexamined() -> None:
    coverage = coverage_of()

    assert blocking_reasons(coverage) == ()
    assert (coverage.unreadable_spans, coverage.unexamined_spans) == ([], [])
    assert coverage.audio.status is AudioStatus.PROCESSED
    assert coverage.audio.processed_ms == CLIP_MS
    assert coverage.audio.languages == ["en"]
    assert coverage.audio.engine_version == "synthetic-engine-v1"
    frames_ = coverage.frames
    assert (frames_.sampled, frames_.skipped, frames_.ocr_read, frames_.ocr_failed) == (
        11,
        0,
        11,
        0,
    )
    assert (frames_.interval_ms, frames_.covered_ms) == (INTERVAL, CLIP_MS)


def test_time_between_samples_is_not_unexamined_but_a_missed_last_frame_leaves_a_tail() -> None:
    # 10.5 s with frames at 0..10 s: the last frame stands for the rest, nothing is left.
    between = coverage_of(duration=10_500)
    # The tool gave no frame at 10 s: 10.0 to 10.5 s stands for nothing.
    short = Sampling(frames=frames(10), covered_ms=10_000, skipped_count=0)
    tail = coverage_of(sampling=short, duration=10_500)

    assert between.unexamined_spans == []
    assert [(s.start_ms, s.end_ms) for s in tail.unexamined_spans] == [(10_000, 10_500)]
    assert blocking_reasons(tail) == (VideoCoverageReason.UNEXAMINED_SPANS,)


def test_frames_skipped_by_the_count_cap_put_the_tail_in_unexamined_spans() -> None:
    capped = Sampling(frames=frames(10), covered_ms=10_000, skipped_count=5)

    coverage = coverage_of(sampling=capped, duration=15_000)

    assert coverage.frames.skipped == 5
    assert [(s.start_ms, s.end_ms) for s in coverage.unexamined_spans] == [(10_000, 15_000)]
    assert coverage.unreadable_spans == []


def test_a_failed_frame_is_unreadable_and_unexamined_and_adjacent_ones_merge() -> None:
    coverage = coverage_of(failed=frozenset({2000, 3000, 7000}))

    expected = [(2000, 4000), (7000, 8000)]
    assert [(s.start_ms, s.end_ms) for s in coverage.unreadable_spans] == expected
    assert [(s.start_ms, s.end_ms) for s in coverage.unexamined_spans] == expected
    assert (coverage.frames.ocr_read, coverage.frames.ocr_failed) == (8, 3)


def test_no_frames_make_the_whole_clip_unreadable_and_unexamined() -> None:
    coverage = coverage_of(sampling=Sampling(frames=(), covered_ms=0, skipped_count=0))

    whole = [(0, CLIP_MS)]
    assert [(s.start_ms, s.end_ms) for s in coverage.unreadable_spans] == whole
    assert [(s.start_ms, s.end_ms) for s in coverage.unexamined_spans] == whole
    assert blocking_reasons(coverage) == (VideoCoverageReason.NO_FRAMES,)


def test_a_failed_frame_that_was_not_sampled_is_refused() -> None:
    with pytest.raises(VideoCheckInputError, match="was not sampled"):
        coverage_of(failed=frozenset({123_456}))


@pytest.mark.parametrize(("duration", "interval"), [(0, 1000), (-1, 1000), (1000, 0)])
def test_a_clip_or_interval_without_length_is_refused(duration: int, interval: int) -> None:
    inputs = CoverageInput(
        duration_ms=duration,
        interval_ms=interval,
        sampling=full_sampling(),
        ocr_failed_ms=frozenset(),
        audio=AudioInput(has_audio=False),
        supported_languages=SUPPORTED,
    )

    with pytest.raises(VideoCheckInputError, match="must be positive"):
        build_coverage(inputs)


@pytest.mark.parametrize(
    ("audio", "status", "processed"),
    [
        (AudioInput(has_audio=False), AudioStatus.NO_AUDIO, 0),
        (AudioInput(has_audio=True, decodable=False), AudioStatus.AUDIO_UNDECODABLE, 0),
        (AudioInput(has_audio=True), AudioStatus.TRANSCRIPT_FAILED, 0),
        (
            AudioInput(has_audio=True, transcript=transcript("en", "es")),
            AudioStatus.LANGUAGE_NOT_SUPPORTED,
            CLIP_MS,
        ),
        (AudioInput(has_audio=True, transcript=transcript("en")), AudioStatus.PROCESSED, CLIP_MS),
        # Transcribe is only offered English and Spanish, so a French voice-over comes back as
        # English junk. The judge hears the sound itself: its verified gap makes the speech
        # unchecked (api#57).
        (
            AudioInput(
                has_audio=True,
                transcript=transcript("en"),
                judge_gaps=frozenset({VideoGapKind.LANGUAGE_NOT_SUPPORTED}),
            ),
            AudioStatus.LANGUAGE_NOT_SUPPORTED,
            CLIP_MS,
        ),
        (
            AudioInput(
                has_audio=True,
                transcript=transcript("en"),
                judge_gaps=frozenset({VideoGapKind.AUDIO_UNDECODABLE}),
            ),
            AudioStatus.AUDIO_UNDECODABLE,
            0,
        ),
        # A judge that says "no audio" on a clip that has sound doesn't switch the sound off.
        (
            AudioInput(
                has_audio=True,
                transcript=transcript("en"),
                judge_gaps=frozenset({VideoGapKind.NO_AUDIO}),
            ),
            AudioStatus.PROCESSED,
            CLIP_MS,
        ),
        # Music only: audio that decodes, with no speech found, is processed.
        (AudioInput(has_audio=True, transcript=transcript()), AudioStatus.PROCESSED, CLIP_MS),
    ],
)
def test_audio_status_and_processed_time(
    audio: AudioInput, status: AudioStatus, processed: int
) -> None:
    coverage = coverage_of(audio=audio)

    assert coverage.audio.status is status
    assert coverage.audio.processed_ms == processed


def test_the_disclosure_evidence_is_carried_into_the_manifest() -> None:
    check = disclosure_check([0, 500, 1000], source=ValueSource.DEMO)
    inputs = CoverageInput(
        duration_ms=CLIP_MS,
        interval_ms=INTERVAL,
        sampling=full_sampling(),
        ocr_failed_ms=frozenset(),
        audio=AudioInput(has_audio=False),
        supported_languages=SUPPORTED,
        disclosure=check,
    )

    disclosure = build_coverage(inputs).disclosure

    assert disclosure is not None
    assert disclosure.value_source is ValueSource.DEMO
    assert (disclosure.min_visible_ms, disclosure.sample_interval_ms) == (3000, 500)
    assert disclosure.overall is check.overall
    [appearance] = disclosure.appearances
    assert (appearance.first_ms, appearance.last_ms) == (0, 1000)
    assert (appearance.lower_ms, appearance.upper_ms) == (1000, 2000)
    assert coverage_of().disclosure is None


# ---- outcome rules -----------------------------------------------------------------------------


def test_a_silent_video_is_reported_and_does_not_block_pass() -> None:
    infos = rule_map(DISCLOSURE, OTHER)
    evaluation = passing(infos)
    coverage = coverage_of(audio=AudioInput(has_audio=False))

    applied = apply_video_coverage(evaluation, coverage, infos)

    assert coverage.audio.status is AudioStatus.NO_AUDIO
    assert blocking_reasons(coverage) == ()
    assert applied is evaluation
    assert applied.outcome is Outcome.PASS


def test_spanish_speech_is_language_not_supported_and_every_pass_becomes_unable_to_assess() -> None:
    infos = rule_map(DISCLOSURE, OTHER)
    coverage = coverage_of(audio=AudioInput(has_audio=True, transcript=transcript("en", "es")))

    applied = apply_video_coverage(passing(infos), coverage, infos)

    assert coverage.audio.status is AudioStatus.LANGUAGE_NOT_SUPPORTED
    assert results(applied) == dict.fromkeys(infos, RuleResultValue.UNABLE_TO_ASSESS)
    assert applied.outcome is Outcome.NEEDS_REVIEW
    assert {gap.rule_id for gap in applied.coverage_gaps} == set(infos)
    assert all(
        VideoCoverageReason.LANGUAGE_NOT_SUPPORTED.value in gap.reason
        for gap in applied.coverage_gaps
    )


def test_spanish_speech_is_processed_when_spanish_is_a_supported_language() -> None:
    infos = rule_map(DISCLOSURE, OTHER)
    audio = AudioInput(has_audio=True, transcript=transcript("es"))

    coverage = coverage_of(audio=audio, supported=frozenset({"en", "es"}))
    applied = apply_video_coverage(passing(infos), coverage, infos)

    assert coverage.audio.status is AudioStatus.PROCESSED
    assert results(applied) == dict.fromkeys(infos, RuleResultValue.PASS)
    # A third language is still refused, with Spanish enabled.
    other = coverage_of(
        audio=AudioInput(has_audio=True, transcript=transcript("fr")),
        supported=frozenset({"en", "es"}),
    )
    assert other.audio.status is AudioStatus.LANGUAGE_NOT_SUPPORTED


@pytest.mark.parametrize(
    ("audio", "reason"),
    [
        (AudioInput(has_audio=True), VideoCoverageReason.TRANSCRIPT_FAILED),
        (AudioInput(has_audio=True, decodable=False), VideoCoverageReason.AUDIO_UNDECODABLE),
    ],
)
def test_a_failed_transcript_or_undecodable_audio_cannot_pass(
    audio: AudioInput, reason: VideoCoverageReason
) -> None:
    infos = rule_map(DISCLOSURE, OTHER)

    applied = apply_video_coverage(passing(infos), coverage_of(audio=audio), infos)

    assert set(results(applied).values()) == {RuleResultValue.UNABLE_TO_ASSESS}
    assert applied.outcome is Outcome.NEEDS_REVIEW
    assert all(reason.value in gap.reason for gap in applied.coverage_gaps)


def test_no_frames_cannot_pass() -> None:
    infos = rule_map(DISCLOSURE, OTHER)
    coverage = coverage_of(sampling=Sampling(frames=(), covered_ms=0, skipped_count=0))

    applied = apply_video_coverage(passing(infos), coverage, infos)

    assert set(results(applied).values()) == {RuleResultValue.UNABLE_TO_ASSESS}
    assert any(VideoCoverageReason.NO_FRAMES.value in gap.reason for gap in applied.coverage_gaps)


def test_an_ocr_failure_on_a_frame_cannot_pass() -> None:
    infos = rule_map(DISCLOSURE, OTHER)

    applied = apply_video_coverage(passing(infos), coverage_of(failed=frozenset({4000})), infos)

    assert set(results(applied).values()) == {RuleResultValue.UNABLE_TO_ASSESS}
    assert any(VideoCoverageReason.OCR_FAILED.value in gap.reason for gap in applied.coverage_gaps)


def test_skipped_frames_block_pass_with_the_unexamined_reason() -> None:
    infos = rule_map(DISCLOSURE)
    capped = Sampling(frames=frames(10), covered_ms=10_000, skipped_count=5)

    applied = apply_video_coverage(
        passing(infos), coverage_of(sampling=capped, duration=15_000), infos
    )

    assert results(applied) == {DISCLOSURE: RuleResultValue.UNABLE_TO_ASSESS}
    assert any(
        VideoCoverageReason.UNEXAMINED_SPANS.value in gap.reason for gap in applied.coverage_gaps
    )


def test_a_fail_is_never_weakened_by_coverage_and_a_needs_review_stays() -> None:
    infos = rule_map(DISCLOSURE, OTHER, "REC-02")
    evaluation = rules.summarise(
        infos,
        {DISCLOSURE: [rules.Hit("Missing.")], OTHER: [], "REC-02": []},
        extra_gaps=[],
    )
    evaluation = rules.with_results(
        evaluation, infos, {"REC-02": (RuleResultValue.NEEDS_REVIEW, "A conflict.")}, []
    )

    applied = apply_video_coverage(evaluation, coverage_of(failed=frozenset({0})), infos)

    assert results(applied) == {
        DISCLOSURE: RuleResultValue.FAIL,
        OTHER: RuleResultValue.UNABLE_TO_ASSESS,
        "REC-02": RuleResultValue.NEEDS_REVIEW,
    }
    assert applied.outcome is Outcome.FAIL
    assert applied.findings == evaluation.findings


def test_an_optional_rule_keeps_its_result_but_the_run_still_cannot_pass() -> None:
    infos = {OPTIONAL: graph_rule(OPTIONAL, mandatory=False)}

    applied = apply_video_coverage(passing(infos), coverage_of(failed=frozenset({0})), infos)

    assert results(applied) == {OPTIONAL: RuleResultValue.PASS}
    assert applied.outcome is Outcome.NEEDS_REVIEW
    assert all(gap.rule_id is None for gap in applied.coverage_gaps)
    assert applied.coverage_gaps


def test_a_run_with_no_rules_cannot_pass_when_coverage_is_incomplete() -> None:
    evaluation = rules.summarise({}, {}, extra_gaps=[])

    applied = apply_video_coverage(evaluation, coverage_of(failed=frozenset({0})), {})

    assert evaluation.outcome is Outcome.PASS
    assert applied.outcome is Outcome.NEEDS_REVIEW


def test_a_policy_pass_cannot_bypass_a_technical_hold() -> None:
    # The same hold the image runs use (rules.with_media_hold): the run and the media gate need a
    # person, whatever the rule results say.
    infos = rule_map(DISCLOSURE)
    evaluation = passing(infos)

    held = rules.with_media_hold(evaluation, "The asset is not accepted by the current limits.")

    assert results(held) == {DISCLOSURE: RuleResultValue.PASS}
    assert held.outcome is Outcome.NEEDS_REVIEW
    assert {gate.gate: gate.outcome for gate in held.gates}[Gate.MEDIA] is Outcome.NEEDS_REVIEW


# ---- the disclosure check merged into the disclosure rule ---------------------------------------


def test_a_disclosure_shortfall_against_demo_values_is_needs_review_not_fail() -> None:
    infos = rule_map(DISCLOSURE)
    check = disclosure_check([0, 500, 1000], source=ValueSource.DEMO)

    applied = apply_disclosure_check(passing(infos), check, infos, DISCLOSURE_IDS)

    assert results(applied) == {DISCLOSURE: RuleResultValue.NEEDS_REVIEW}
    assert applied.outcome is Outcome.NEEDS_REVIEW
    assert applied.findings == []
    assert "demo" in str(applied.rule_results[0].reason)


def test_a_disclosure_shortfall_against_approved_values_is_a_fail_with_a_finding() -> None:
    infos = rule_map(DISCLOSURE)
    check = disclosure_check([0, 500, 1000], source=ValueSource.APPROVED)

    applied = apply_disclosure_check(passing(infos), check, infos, DISCLOSURE_IDS)

    assert results(applied) == {DISCLOSURE: RuleResultValue.FAIL}
    assert applied.outcome is Outcome.FAIL
    [finding] = applied.findings
    assert finding.rule_id == DISCLOSURE
    assert finding.video is not None
    assert (finding.video.start_ms, finding.video.end_ms) == (0, 1000)
    assert finding.video.source is VideoFindingSource.OVERLAY
    assert finding.video.frame_ms == [0, 1000]


def test_the_fail_finding_of_two_wordings_points_at_the_one_that_fell_short() -> None:
    # Wording A is shown for 5 s (fine), wording B for 0.5 s (below the 3 s minimum): the finding
    # is at B, not at the longer appearance of A (api#57).
    other = "Talk to your doctor"
    sightings = [
        *(
            TextSighting(ms=ms, text=REQUIRED_TEXT, box=(0.1, 0.8, 0.9, 0.9), contrast_ratio=7.0)
            for ms in range(0, 5001, 500)
        ),
        TextSighting(ms=7000, text=other, box=(0.1, 0.8, 0.9, 0.9), contrast_ratio=7.0),
    ]
    check = check_disclosures(
        sightings,
        required_texts=(REQUIRED_TEXT, other),
        sample_interval_ms=500,
        duration_ms=CLIP_MS,
        values=VideoCheckValues(min_visible_ms=3000, value_source=ValueSource.APPROVED),
        complete_coverage=True,
    )
    infos = rule_map(DISCLOSURE)

    applied = apply_disclosure_check(passing(infos), check, infos, DISCLOSURE_IDS)

    assert results(applied) == {DISCLOSURE: RuleResultValue.FAIL}
    [finding] = applied.findings
    assert finding.video is not None
    assert (finding.video.start_ms, finding.video.end_ms) == (7000, 7000)


def test_a_met_disclosure_leaves_the_evaluation_alone() -> None:
    infos = rule_map(DISCLOSURE)
    evaluation = passing(infos)
    check = disclosure_check(list(range(0, 3501, 500)))

    assert apply_disclosure_check(evaluation, check, infos, DISCLOSURE_IDS) is evaluation


def test_text_not_seen_in_a_fully_sampled_clip_is_needs_review_and_never_pass() -> None:
    infos = rule_map(DISCLOSURE)
    check = disclosure_check([], complete=True)

    applied = apply_disclosure_check(passing(infos), check, infos, DISCLOSURE_IDS)

    assert results(applied) == {DISCLOSURE: RuleResultValue.NEEDS_REVIEW}


def test_an_undetermined_disclosure_is_unable_to_assess_with_a_gap() -> None:
    infos = rule_map(DISCLOSURE)
    # One-second sampling cannot tell: seen twice, 1 s apart, against a 3 s minimum.
    check = disclosure_check([0, 1000], interval=1000)

    applied = apply_disclosure_check(passing(infos), check, infos, DISCLOSURE_IDS)

    assert results(applied) == {DISCLOSURE: RuleResultValue.UNABLE_TO_ASSESS}
    assert [gap.rule_id for gap in applied.coverage_gaps] == [DISCLOSURE]


@pytest.mark.parametrize(
    ("current", "check_times", "source", "expected"),
    [
        # FAIL from the judge stays FAIL, whatever the check says.
        (RuleResultValue.FAIL, [0, 500, 1000], ValueSource.DEMO, RuleResultValue.FAIL),
        (RuleResultValue.FAIL, [], ValueSource.DEMO, RuleResultValue.FAIL),
        # UNABLE_TO_ASSESS outranks the check's NEEDS_REVIEW.
        (
            RuleResultValue.UNABLE_TO_ASSESS,
            [0, 500, 1000],
            ValueSource.DEMO,
            RuleResultValue.UNABLE_TO_ASSESS,
        ),
        # The check's FAIL outranks everything.
        (
            RuleResultValue.UNABLE_TO_ASSESS,
            [0, 500, 1000],
            ValueSource.APPROVED,
            RuleResultValue.FAIL,
        ),
        (
            RuleResultValue.NEEDS_REVIEW,
            [0, 500, 1000],
            ValueSource.APPROVED,
            RuleResultValue.FAIL,
        ),
        # A met check never lifts an unknown to PASS.
        (
            RuleResultValue.UNABLE_TO_ASSESS,
            list(range(0, 3501, 500)),
            ValueSource.APPROVED,
            RuleResultValue.UNABLE_TO_ASSESS,
        ),
        (
            RuleResultValue.NEEDS_REVIEW,
            list(range(0, 3501, 500)),
            ValueSource.APPROVED,
            RuleResultValue.NEEDS_REVIEW,
        ),
    ],
)
def test_the_disclosure_outcome_merges_by_precedence(
    current: RuleResultValue, check_times: list[int], source: ValueSource, expected: RuleResultValue
) -> None:
    infos = rule_map(DISCLOSURE)
    if current is RuleResultValue.FAIL:
        evaluation = rules.summarise(infos, {DISCLOSURE: [rules.Hit("x")]}, extra_gaps=[])
    else:
        evaluation = rules.with_results(
            passing(infos), infos, {DISCLOSURE: (current, "earlier")}, []
        )
    check = disclosure_check(check_times, source=source)

    applied = apply_disclosure_check(evaluation, check, infos, DISCLOSURE_IDS)

    assert results(applied) == {DISCLOSURE: expected}


def test_a_run_without_a_disclosure_rule_shows_the_check_result_as_a_gap_and_cannot_pass() -> None:
    # Was silently skipped: the shortfall was found and recorded nowhere.
    infos = rule_map(OTHER)
    evaluation = passing(infos)

    applied = apply_disclosure_check(
        evaluation, disclosure_check([0, 500, 1000]), infos, DISCLOSURE_IDS
    )

    assert results(applied) == {OTHER: RuleResultValue.PASS}
    assert applied.outcome is Outcome.NEEDS_REVIEW
    [gap] = applied.coverage_gaps
    assert gap.rule_id is None
    assert gap.reason.startswith("The run selected no disclosure rule")
    assert "shorter time" in gap.reason


def test_a_met_disclosure_needs_no_rule() -> None:
    infos = rule_map(OTHER)
    evaluation = passing(infos)
    check = disclosure_check(list(range(0, 3501, 500)))

    assert apply_disclosure_check(evaluation, check, infos, DISCLOSURE_IDS) is evaluation


def test_the_bundles_disclosure_rule_takes_the_check_like_the_test_graphs() -> None:
    infos = rule_map(BUNDLE_DISCLOSURE)

    applied = apply_disclosure_check(
        passing(infos),
        disclosure_check([0, 500, 1000], source=ValueSource.APPROVED),
        infos,
        DISCLOSURE_IDS,
    )

    assert results(applied) == {BUNDLE_DISCLOSURE: RuleResultValue.FAIL}
    assert applied.outcome is Outcome.FAIL
    [finding] = applied.findings
    assert finding.rule_id == BUNDLE_DISCLOSURE


def test_every_disclosure_rule_the_run_selected_takes_the_check() -> None:
    infos = rule_map(DISCLOSURE, BUNDLE_DISCLOSURE, OTHER)

    applied = apply_disclosure_check(
        passing(infos),
        disclosure_check([0, 500, 1000], source=ValueSource.DEMO),
        infos,
        DISCLOSURE_IDS,
    )

    assert results(applied) == {
        DISCLOSURE: RuleResultValue.NEEDS_REVIEW,
        BUNDLE_DISCLOSURE: RuleResultValue.NEEDS_REVIEW,
        OTHER: RuleResultValue.PASS,
    }


@pytest.mark.parametrize(
    ("on_violation", "expected", "run"),
    [
        (ViolationOutcome.FAIL, RuleResultValue.FAIL, Outcome.FAIL),
        (ViolationOutcome.NEEDS_REVIEW, RuleResultValue.NEEDS_REVIEW, Outcome.NEEDS_REVIEW),
        (ViolationOutcome.UNABLE_TO_ASSESS, RuleResultValue.UNABLE_TO_ASSESS, Outcome.NEEDS_REVIEW),
        (ViolationOutcome.ADVISORY, RuleResultValue.PASS, Outcome.PASS),
    ],
)
def test_the_checks_fail_becomes_what_the_rules_on_violation_says(
    on_violation: ViolationOutcome, expected: RuleResultValue, run: Outcome
) -> None:
    infos = {DISCLOSURE: graph_rule(DISCLOSURE, violation_outcome=on_violation)}

    applied = apply_disclosure_check(
        passing(infos),
        disclosure_check([0, 500, 1000], source=ValueSource.APPROVED),
        infos,
        DISCLOSURE_IDS,
    )

    assert results(applied) == {DISCLOSURE: expected}
    assert applied.outcome is run


def test_a_fail_by_the_check_does_not_duplicate_a_fail_the_judge_gave() -> None:
    infos = rule_map(DISCLOSURE)
    evaluation = rules.summarise(infos, {DISCLOSURE: [rules.Hit("Judge.")]}, extra_gaps=[])

    applied = apply_disclosure_check(
        evaluation,
        disclosure_check([0, 500, 1000], source=ValueSource.APPROVED),
        infos,
        DISCLOSURE_IDS,
    )

    assert len(applied.findings) == 1


# ---- findings with their place in the video ----------------------------------------------------


def judgement(*verdicts: VideoRuleVerdict) -> VideoJudgement:
    return VideoJudgement(
        answer=VerifiedVideoAnswer(verdicts={v.rule_id: v for v in verdicts}, gaps=()),
        failure=None,
        attempts=1,
        cost_usd=Decimal(0),
        latency_ms=0,
        model_id="synthetic-judge",
        is_simulated=True,
    )


def verdict(rule_id: str, *found: VideoFindingResult) -> VideoRuleVerdict:
    return VideoRuleVerdict(
        rule_id=rule_id,
        result=RuleResultValue.FAIL,
        explanation="Breaks the rule.",
        evidence_node_keys=(),
        findings=found,
    )


def failed(rule_id: str, hits: int = 1) -> rules.Evaluation:
    infos = rule_map(rule_id)
    return rules.summarise(
        infos, {rule_id: [rules.Hit(f"Hit {index}.") for index in range(hits)]}, extra_gaps=[]
    )


def sighting(ms: int, text: str, box: tuple[float, float, float, float]) -> TextSighting:
    return TextSighting(ms=ms, text=text, box=box)


def test_an_overlay_finding_gets_its_interval_nearest_frames_and_the_ocr_box() -> None:
    found = VideoFindingResult("cures cancer", (4200, 5600), VideoFindingSource.OVERLAY)
    sightings = [
        sighting(4000, "cures cancer", (0.1, 0.2, 0.5, 0.3)),
        sighting(5000, "Cures   cancer today", (0.2, 0.25, 0.6, 0.35)),
        sighting(6000, "cures cancer", (0.9, 0.9, 0.95, 0.95)),
    ]

    applied = video_findings(
        failed(OTHER),
        judgement(verdict(OTHER, found)),
        frame_ms=[0, 1000, 2000, 3000, 4000, 5000, 6000],
        transcript=None,
        sightings=sightings,
    )

    [finding] = applied.findings
    assert finding.video is not None
    assert (finding.video.start_ms, finding.video.end_ms) == (4200, 5600)
    assert finding.video.source is VideoFindingSource.OVERLAY
    # Only the frame inside the interval (5000); 4000 is before it.
    assert finding.video.frame_ms == [5000]
    assert finding.video.transcript_text is None
    region = finding.video.region
    assert region is not None
    assert (region.x, region.y) == (0.2, 0.25)
    assert region.width == pytest.approx(0.4)
    assert region.height == pytest.approx(0.1)
    assert finding.explanation == "Hit 0."


def _on_screen(text: str, *shown_at: int) -> list[FrameText]:
    return [FrameText(ms=ms, lines=(TextLine(text, None, None, None),)) for ms in shown_at]


def test_a_quote_the_judge_placed_at_the_wrong_second_is_moved_to_where_it_is_shown() -> None:
    # The quote is verified to be somewhere in the timeline, not near the judge's interval, so the
    # reviewer would be sent to the wrong second (api#57).
    timeline = build_timeline(_on_screen("Cures cancer", 1000, 2000), None)
    wrong = VideoFindingResult("cures cancer", (8000, 8500), VideoFindingSource.OVERLAY)

    applied = video_findings(
        failed(OTHER),
        judgement(verdict(OTHER, wrong)),
        frame_ms=[0, 1000, 2000, 8000],
        transcript=None,
        sightings=[],
        timeline=timeline,
    )

    evidence = applied.findings[0].video
    assert evidence is not None
    assert (evidence.start_ms, evidence.end_ms) == (1000, 2000)
    assert evidence.frame_ms == [1000, 2000]


def test_a_quote_moves_to_the_nearest_of_the_places_it_is_shown() -> None:
    # Nothing is on screen at 2000, so the quote is shown twice: at 1000 and from 6000 to 7000.
    timeline = build_timeline(
        [
            *_on_screen("Cures cancer", 1000),
            FrameText(ms=2000),
            *_on_screen("Cures cancer", 6000, 7000),
        ],
        None,
    )
    wrong = VideoFindingResult("cures cancer", (9500, 9900), VideoFindingSource.OVERLAY)

    applied = video_findings(
        failed(OTHER),
        judgement(verdict(OTHER, wrong)),
        frame_ms=[],
        transcript=None,
        sightings=[],
        timeline=timeline,
    )

    evidence = applied.findings[0].video
    assert evidence is not None
    assert (evidence.start_ms, evidence.end_ms) == (6000, 7000)


def test_a_spoken_quote_moves_and_takes_the_source_of_where_it_is() -> None:
    words = (TimedWord("This", 0, 400), TimedWord("cures", 500, 900), TimedWord("all", 1000, 1300))
    timeline = build_timeline([], transcript("en", words=words))
    wrong = VideoFindingResult("cures all", (8000, 8500), VideoFindingSource.OVERLAY)

    applied = video_findings(
        failed(OTHER),
        judgement(verdict(OTHER, wrong)),
        frame_ms=[],
        transcript=transcript("en", words=words),
        sightings=[],
        timeline=timeline,
    )

    evidence = applied.findings[0].video
    assert evidence is not None
    assert (evidence.start_ms, evidence.end_ms) == (0, 1300)
    assert evidence.source is VideoFindingSource.AUDIO


def test_a_quote_placed_in_the_interval_after_the_last_frame_that_read_it_is_left_alone() -> None:
    # The text was read at 1000 and 2000 and is still up until the next sample: the judge, who
    # sees the video, may be right about 2400 to 2900 (api#57).
    timeline = build_timeline(_on_screen("Cures cancer", 1000, 2000), None)
    after = VideoFindingResult("cures cancer", (2400, 2900), VideoFindingSource.OVERLAY)

    applied = video_findings(
        failed(OTHER),
        judgement(verdict(OTHER, after)),
        frame_ms=[],
        transcript=None,
        sightings=[],
        timeline=timeline,
    )

    evidence = applied.findings[0].video
    assert evidence is not None
    assert (evidence.start_ms, evidence.end_ms) == (2400, 2900)


def test_a_quote_the_judge_placed_where_it_occurs_is_left_alone() -> None:
    timeline = build_timeline(_on_screen("Cures cancer", 1000, 2000), None)
    right = VideoFindingResult("cures cancer", (1500, 1800), VideoFindingSource.OVERLAY)

    applied = video_findings(
        failed(OTHER),
        judgement(verdict(OTHER, right)),
        frame_ms=[],
        transcript=None,
        sightings=[],
        timeline=timeline,
    )

    evidence = applied.findings[0].video
    assert evidence is not None
    assert (evidence.start_ms, evidence.end_ms) == (1500, 1800)


def test_a_finding_without_a_quote_keeps_the_judges_interval() -> None:
    timeline = build_timeline(_on_screen("Cures cancer", 1000), None)
    scene = VideoFindingResult(None, (8000, 8500), VideoFindingSource.VISUAL)

    applied = video_findings(
        failed(OTHER),
        judgement(verdict(OTHER, scene)),
        frame_ms=[],
        transcript=None,
        sightings=[],
        timeline=timeline,
    )

    evidence = applied.findings[0].video
    assert evidence is not None
    assert (evidence.start_ms, evidence.end_ms) == (8000, 8500)


def test_a_brief_overlay_between_two_samples_names_the_frame_each_side() -> None:
    found = VideoFindingResult("cures", (4300, 4700), VideoFindingSource.OVERLAY)

    applied = video_findings(
        failed(OTHER),
        judgement(verdict(OTHER, found)),
        frame_ms=[0, 1000, 4000, 5000, 6000],
        transcript=None,
        sightings=[],
    )

    assert applied.findings[0].video is not None
    assert applied.findings[0].video.frame_ms == [4000, 5000]
    assert applied.findings[0].video.region is None


def test_a_spoken_finding_carries_the_words_spoken_in_its_interval() -> None:
    words = (
        TimedWord("This", 0, 400),
        TimedWord("treatment", 500, 1000),
        TimedWord("cures", 1100, 1500),
        TimedWord("everyone", 1600, 2200),
        TimedWord("later", 9000, 9400),
    )
    found = VideoFindingResult("cures", (900, 1700), VideoFindingSource.AUDIO)

    applied = video_findings(
        failed(OTHER),
        judgement(verdict(OTHER, found)),
        frame_ms=[0, 1000, 2000],
        transcript=transcript("en", words=words),
        sightings=[],
    )

    evidence = applied.findings[0].video
    assert evidence is not None
    assert evidence.source is VideoFindingSource.AUDIO
    # Words that overlap the interval at all, in order.
    assert evidence.transcript_text == "treatment cures everyone"
    assert evidence.region is None


def test_the_spoken_text_is_cut_at_the_schema_limit() -> None:
    words = tuple(TimedWord("word", ms, ms + 1) for ms in range(0, 400))
    found = VideoFindingResult(None, (0, 500), VideoFindingSource.AUDIO)

    applied = video_findings(
        failed(OTHER),
        judgement(verdict(OTHER, found)),
        frame_ms=[0],
        transcript=transcript("en", words=words),
        sightings=[],
    )

    assert applied.findings[0].video is not None
    assert len(applied.findings[0].video.transcript_text or "") == 500


def test_at_most_twenty_frames_are_named() -> None:
    found = VideoFindingResult(None, (0, 100_000), VideoFindingSource.VISUAL)

    applied = video_findings(
        failed(OTHER),
        judgement(verdict(OTHER, found)),
        frame_ms=list(range(0, 100_001, 1000)),
        transcript=None,
        sightings=[],
    )

    assert applied.findings[0].video is not None
    frames_named = applied.findings[0].video.frame_ms
    assert len(frames_named) <= 20
    assert frames_named == sorted(frames_named)


@pytest.mark.parametrize(
    ("excerpt", "seen", "spoken", "expected"),
    [
        (None, False, False, VideoFindingSource.VISUAL),
        ("cures", True, True, VideoFindingSource.OVERLAY),
        ("cures", False, True, VideoFindingSource.AUDIO),
        ("cures", False, False, VideoFindingSource.OVERLAY),
    ],
)
def test_a_finding_without_a_source_is_placed_from_what_matches_its_quote(
    excerpt: str | None, seen: bool, spoken: bool, expected: VideoFindingSource
) -> None:
    found = VideoFindingResult(excerpt, (1000, 2000), None)
    sightings = [sighting(1000, "it cures", (0.1, 0.1, 0.2, 0.2))] if seen else []
    words = (TimedWord("cures", 1000, 1500),) if spoken else ()

    applied = video_findings(
        failed(OTHER),
        judgement(verdict(OTHER, found)),
        frame_ms=[1000],
        transcript=transcript("en", words=words),
        sightings=sightings,
    )

    assert applied.findings[0].video is not None
    assert applied.findings[0].video.source is expected


def test_a_quote_inside_a_longer_word_does_not_match_a_sighting() -> None:
    found = VideoFindingResult("cure", (1000, 1000), VideoFindingSource.OVERLAY)

    applied = video_findings(
        failed(OTHER),
        judgement(verdict(OTHER, found)),
        frame_ms=[1000],
        transcript=None,
        sightings=[sighting(1000, "secure your spot", (0.1, 0.1, 0.9, 0.2))],
    )

    assert applied.findings[0].video is not None
    assert applied.findings[0].video.region is None


def test_findings_are_matched_to_their_rules_in_order_and_extras_stay_unlocalised() -> None:
    infos = rule_map(OTHER, DISCLOSURE)
    evaluation = rules.summarise(
        infos,
        {OTHER: [rules.Hit("first"), rules.Hit("second")], DISCLOSURE: [rules.Hit("missing")]},
        extra_gaps=[],
    )
    first = VideoFindingResult("a", (1000, 1500), VideoFindingSource.OVERLAY)
    second = VideoFindingResult("b", (3000, 3500), VideoFindingSource.OVERLAY)

    applied = video_findings(
        evaluation,
        # The disclosure rule failed for something missing and the judge gave no finding.
        judgement(verdict(OTHER, first, second), verdict(DISCLOSURE)),
        frame_ms=[],
        transcript=None,
        sightings=[],
    )

    by_text = {finding.explanation: finding for finding in applied.findings}
    assert by_text["first"].video is not None
    assert by_text["first"].video.start_ms == 1000
    assert by_text["second"].video is not None
    assert by_text["second"].video.start_ms == 3000
    assert by_text["missing"].video is None


def test_without_a_verified_answer_the_findings_are_unchanged() -> None:
    evaluation = failed(OTHER)
    nothing = VideoJudgement(
        answer=None,
        failure=None,
        attempts=1,
        cost_usd=Decimal(0),
        latency_ms=0,
        model_id="synthetic-judge",
        is_simulated=True,
    )

    applied = video_findings(evaluation, nothing, frame_ms=[], transcript=None, sightings=[])

    assert applied is evaluation


# ---- the language floor (Vishnu's review of api#57, 10 Dec): a language is confirmed, not assumed

SPOKEN = (TimedWord("take", 0, 300), TimedWord("part", 400, 700))


def spoken(*languages: str, checked: bool, words: tuple[TimedWord, ...] = SPOKEN) -> Transcript:
    return Transcript(
        text=" ".join(word.text for word in words),
        languages=frozenset(languages),
        words=words,
        engine_version="synthetic-engine-v1",
        latency_ms=1,
        language_checked=checked,
    )


def test_unsure_words_with_no_language_check_leave_the_language_unverified_and_block_pass() -> None:
    # French speech can come back from a restricted job as English words: "en" proves nothing.
    infos = rule_map(DISCLOSURE, OTHER)
    audio = AudioInput(has_audio=True, transcript=spoken("en", checked=False), language_clear=False)

    coverage = coverage_of(audio=audio)
    applied = apply_video_coverage(passing(infos), coverage, infos)

    assert coverage.audio.status is AudioStatus.LANGUAGE_UNVERIFIED
    assert results(applied) == dict.fromkeys(infos, RuleResultValue.UNABLE_TO_ASSESS)
    assert all(
        VideoCoverageReason.LANGUAGE_UNVERIFIED.value in gap.reason for gap in applied.coverage_gaps
    )


def test_sure_words_confirm_the_language_without_a_language_check() -> None:
    audio = AudioInput(has_audio=True, transcript=spoken("en", checked=False), language_clear=True)

    assert coverage_of(audio=audio).audio.status is AudioStatus.PROCESSED


def test_a_language_check_that_names_only_supported_languages_confirms_unsure_words() -> None:
    audio = AudioInput(has_audio=True, transcript=spoken("en", checked=True), language_clear=False)

    assert coverage_of(audio=audio).audio.status is AudioStatus.PROCESSED


@pytest.mark.parametrize("named", [("en", "hi"), ("fr",), ("es", "fr")])
def test_a_language_check_that_names_an_unsupported_language_blocks_pass(
    named: tuple[str, ...],
) -> None:
    # Mixed speech counts: one unsupported language among supported ones is enough.
    infos = rule_map(DISCLOSURE, OTHER)
    audio = AudioInput(
        has_audio=True, transcript=spoken(*named, checked=True), language_clear=False
    )

    coverage = coverage_of(audio=audio, supported=frozenset({"en", "es"}))
    applied = apply_video_coverage(passing(infos), coverage, infos)

    assert coverage.audio.status is AudioStatus.LANGUAGE_NOT_SUPPORTED
    assert results(applied) == dict.fromkeys(infos, RuleResultValue.UNABLE_TO_ASSESS)


def test_a_language_check_that_heard_words_but_named_no_language_confirms_nothing() -> None:
    audio = AudioInput(has_audio=True, transcript=spoken(checked=True), language_clear=False)

    assert coverage_of(audio=audio).audio.status is AudioStatus.LANGUAGE_UNVERIFIED


def test_a_language_check_that_heard_no_words_has_no_language_to_confirm() -> None:
    # Music or silence over an audio track: nothing was said, so nothing is unchecked.
    audio = AudioInput(
        has_audio=True, transcript=spoken(checked=True, words=()), language_clear=False
    )

    assert coverage_of(audio=audio).audio.status is AudioStatus.PROCESSED
