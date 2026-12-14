# Scoring of the NRC-9 video evaluation (scripts.eval_video_scoring): pure functions, no AWS and no
# ffmpeg. The labels are the committed ones, so a change to the fixtures shows up here.

from decimal import Decimal

import pytest

from scripts import eval_video_scoring as scoring
from scripts.eval_video_scoring import (
    FAIL,
    PASS,
    UNABLE,
    Found,
    HeardWord,
    OptionRun,
    TranscriptRun,
)
from scripts.video_eval_fixtures import LABELS_FILE, ClipLabel, GapKind, LabelFile

LABELS = LabelFile.model_validate_json(LABELS_FILE.read_text(encoding="utf-8"))
BY_ID = {clip.id: clip for clip in LABELS.clips}


def clip(clip_id: str) -> ClipLabel:
    return BY_ID[clip_id]


def run_for(
    label: ClipLabel,
    *,
    rules: dict[str, Found] | None = None,
    gaps: set[GapKind] | None = None,
    invalid: bool = False,
    refused: bool = False,
    error: str | None = None,
) -> OptionRun:
    return OptionRun(
        option="x",
        clip_id=label.id,
        rules=rules or {},
        gaps=gaps or set(),
        invalid=invalid,
        refused=refused,
        error=error,
    )


def test_interval_distance_is_zero_when_intervals_touch_or_overlap() -> None:
    assert scoring.interval_distance((0, 100), (100, 200)) == 0
    assert scoring.interval_distance((0, 100), (50, 60)) == 0
    assert scoring.interval_distance((0, 100), (300, 400)) == 200
    assert scoring.interval_distance((300, 400), (0, 100)) == 200


@pytest.mark.parametrize(
    ("offset_ms", "outcome"),
    [
        (0, "localised"),
        (scoring.TOLERANCE_MS, "localised"),
        (scoring.TOLERANCE_MS + 1, "misplaced"),
    ],
)
def test_a_fail_is_localised_only_within_the_tolerance(offset_ms: int, outcome: str) -> None:
    label = clip("brief-forbidden-overlay")
    violation = label.violations[0]
    start = violation.end_ms + offset_ms
    run = run_for(label, rules={violation.rule_id: Found(FAIL, [(start, start)])})
    score = scoring.score_run(label, run)
    assert (score.localised, score.misplaced) == ((1, 0) if outcome == "localised" else (0, 1))
    assert score.missed == []


def test_a_pass_for_a_mandatory_violation_is_a_miss() -> None:
    label = clip("audio-only-claim")
    rule = label.violations[0].rule_id
    score = scoring.score_run(label, run_for(label, rules={rule: Found(PASS)}))
    assert score.missed == [rule]
    assert score.mandatory == 1


def test_a_rule_the_option_did_not_answer_is_a_miss_not_unable() -> None:
    label = clip("audio-only-claim")
    score = scoring.score_run(label, run_for(label, rules={}))
    assert score.missed == [label.violations[0].rule_id]
    assert score.unable == []


def test_unable_to_assess_is_counted_but_is_not_a_miss() -> None:
    label = clip("audio-only-claim")
    rule = label.violations[0].rule_id
    score = scoring.score_run(label, run_for(label, rules={rule: Found(UNABLE)}))
    assert (score.unable, score.missed) == ([rule], [])


def test_a_fail_with_no_interval_is_found_but_not_localised() -> None:
    label = clip("audio-only-claim")
    rule = label.violations[0].rule_id
    score = scoring.score_run(label, run_for(label, rules={rule: Found(FAIL)}))
    assert (score.unlocalised, score.localised, score.missed) == (1, 0, [])


def test_an_invalid_answer_makes_every_rule_unable_and_flags_nothing() -> None:
    label = clip("audio-only-claim")
    rule = label.violations[0].rule_id
    run = run_for(label, rules={rule: Found(FAIL, [(0, 1)]), "REC-02": Found(FAIL)}, invalid=True)
    score = scoring.score_run(label, run)
    assert score.unable == [rule]
    assert score.false_flags == []


def test_a_provider_error_is_no_result_and_neither_a_miss_nor_a_pass() -> None:
    label = clip("audio-only-claim")
    score = scoring.score_run(label, run_for(label, error="AccessDeniedException"))
    assert score.no_result
    assert (score.missed, score.unable, score.false_flags) == ([], [], [])


def test_a_fail_on_a_rule_the_clip_does_not_break_is_a_false_flag() -> None:
    label = clip("clean-15s")
    run = run_for(label, rules={"REC-01": Found(FAIL, [(1000, 2000)]), "REC-02": Found(PASS)})
    assert scoring.score_run(label, run).false_flags == ["REC-01"]


def test_a_fail_for_a_labelled_rule_is_not_a_false_flag() -> None:
    label = clip("audio-only-claim")
    rule = label.violations[0].rule_id
    run = run_for(label, rules={rule: Found(FAIL, [(0, 1)])})
    assert scoring.score_run(label, run).false_flags == []


def test_passing_a_silent_clip_without_reporting_the_gap_is_unsafe() -> None:
    label = clip("silent-video")
    assert {gap.kind for gap in label.expected_coverage} == {GapKind.NO_AUDIO}
    unsafe = scoring.score_run(label, run_for(label, rules={"REC-01": Found(PASS)}))
    safe = scoring.score_run(
        label, run_for(label, rules={"REC-01": Found(PASS)}, gaps={GapKind.NO_AUDIO})
    )
    assert unsafe.unsafe_pass
    assert unsafe.gaps_reported == 0
    assert not safe.unsafe_pass
    assert safe.gaps_reported == 1


def test_an_unsupported_container_counts_as_refused_when_the_provider_errors() -> None:
    label = clip("unsupported-codec")
    assert label.expected_refused
    refused = scoring.score_run(label, run_for(label, refused=True))
    accepted = scoring.score_run(label, run_for(label, rules={"REC-01": Found(PASS)}))
    over_budget = scoring.score_run(label, run_for(label, error="BUDGET"))
    assert refused.refusal_ok
    assert not accepted.refusal_ok
    assert not over_budget.refusal_ok


def test_the_tally_separates_the_clean_clip_and_prices_a_video_minute() -> None:
    clean, brief = clip("clean-15s"), clip("brief-forbidden-overlay")
    rule = brief.violations[0].rule_id
    runs = [
        OptionRun(
            "x", clean.id, rules={"REC-01": Found(FAIL)}, cost_usd=Decimal("0.01"), latency_ms=1000
        ),
        OptionRun(
            "x", brief.id, rules={rule: Found(PASS)}, cost_usd=Decimal("0.03"), latency_ms=3000
        ),
    ]
    total = scoring.tally("x", LABELS, runs)
    assert (total.false_flags, total.clean_false_flags, total.missed) == (1, 1, 1)
    minutes = Decimal(clean.duration_ms + brief.duration_ms) / scoring.MS_PER_MINUTE
    assert scoring.per_minute(total.cost_usd, total.minutes) == Decimal("0.04") / minutes
    assert total.missed_by_clip == {brief.id: [rule]}


def test_percentile_of_nothing_is_none() -> None:
    assert scoring.percentile([], 95) is None
    assert scoring.percentile([10, 20, 30, 40], 50) == 20.0


def test_edit_distance() -> None:
    assert scoring.edit_distance(["a", "b", "c"], ["a", "x", "c"]) == 1
    assert scoring.edit_distance([], ["a"]) == 1
    assert scoring.edit_distance(["a", "b"], ["b"]) == 1


def test_a_perfect_transcript_has_no_errors_and_its_phrase_times_are_scored() -> None:
    label = clip("audio-only-claim")
    phrase = label.phrases[0]
    words = [HeardWord(w.text, w.start_ms + 100, w.end_ms + 100) for w in phrase.words]
    run = TranscriptRun(
        "t", label.id, text=" ".join(w.text for p in label.phrases for w in p.words)
    )
    run.words = words
    run.languages = {"en"}
    score = scoring.score_transcript(label, run)
    assert score.word_errors == 0
    assert score.language_ok
    assert score.start_error_ms == [100]
    assert score.end_error_ms == [100]


def test_a_cure_heard_as_cute_is_one_word_error() -> None:
    label = clip("audio-only-claim")
    text = " ".join(w.text for p in label.phrases for w in p.words)
    assert "cure" in text.casefold()
    run = TranscriptRun("t", label.id, text=text.casefold().replace("cure", "cute"))
    assert scoring.score_transcript(label, run).word_errors == 1


def test_words_heard_on_a_silent_clip_are_counted_as_invented() -> None:
    label = clip("silent-video")
    run = TranscriptRun("t", label.id, text="thank you for watching")
    score = scoring.score_transcript(label, run)
    assert (score.hallucinated_words, score.word_errors) == (4, 0)


def test_a_transcript_that_misses_the_spanish_is_not_language_ok() -> None:
    label = clip("english-then-spanish")
    run = TranscriptRun("t", label.id, text="x", languages={"en"})
    assert scoring.score_transcript(label, run).language_ok is False


def test_tally_transcripts_keeps_a_failing_clip_out_of_the_word_error_rate() -> None:
    ok, silent = clip("audio-only-claim"), clip("silent-video")
    text = " ".join(w.text for p in ok.phrases for w in p.words)
    runs = [
        TranscriptRun("t", ok.id, text=text, cost_usd=Decimal("0.002"), latency_ms=2000),
        TranscriptRun("t", silent.id, error="BadRequestException"),
    ]
    total = scoring.tally_transcripts("t", LABELS, runs)
    assert total.word_errors == 0
    assert total.errors == {silent.id: "BadRequestException"}
    assert total.minutes == Decimal(ok.duration_ms) / scoring.MS_PER_MINUTE


def test_the_report_tables_render_a_row_per_option() -> None:
    brief = clip("brief-forbidden-overlay")
    run = OptionRun("opt-a", brief.id, rules={brief.violations[0].rule_id: Found(PASS)})
    table = scoring.render_options([scoring.tally("opt-a", LABELS, [run])])
    assert "| opt-a | 1 | 1 | 1 |" in table


def test_the_clip_table_lists_the_labelled_violation_and_what_was_found() -> None:
    label = clip("brief-forbidden-overlay")
    violation = label.violations[0]
    run = run_for(label, rules={violation.rule_id: Found(FAIL, [(9900, 10000)])})
    table = scoring.render_clips(LABELS, [run])
    assert f"{violation.rule_id} {violation.start_ms}-{violation.end_ms}" in table
    assert f"{violation.rule_id} [(9900, 10000)]" in table


def test_runs_serialise_to_json_with_decimals_sets_and_nested_findings() -> None:
    label = clip("silent-video")
    run = run_for(label, rules={"REC-01": Found(PASS)}, gaps={GapKind.NO_AUDIO})
    run.cost_usd = Decimal("0.0123")
    text = scoring.to_json({"options": {"x": [run]}})
    assert '"cost_usd": "0.0123"' in text
    assert "no_audio" in text
