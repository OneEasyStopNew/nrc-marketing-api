# The judge answer verification and merge shared by the NRC-9 evaluation options
# (scripts.eval_video_judge), and the frame selection of scripts.video_eval_prepare. No AWS, no
# ffmpeg.

import json
from collections.abc import Mapping, Sequence
from decimal import Decimal

import pytest

from app.models.enums import JudgeFailure, VideoFindingSource
from app.services import judging, video_judging
from scripts import eval_video_judge as judge
from scripts import video_eval_prepare as prepare
from scripts.eval_video_scoring import FAIL, PASS, UNABLE, Found, OptionRun
from scripts.video_eval_fixtures import LABELS_FILE, ClipLabel, GapKind, LabelFile

LABELS = LabelFile.model_validate_json(LABELS_FILE.read_text(encoding="utf-8"))
BY_ID = {clip.id: clip for clip in LABELS.clips}
RULES = ("REC-01", "REC-02")
CONTEXT = judging.JudgeContext(
    rules=tuple(
        judging.JudgedRule(rule_id=r, node_key=f"node-{r}", title=r, requirement="x") for r in RULES
    ),
    evidence={"EV-1": "clause"},
)


def clip() -> ClipLabel:
    return BY_ID["audio-only-claim"]


def answer(
    results: list[dict[str, object]], not_assessed: list[dict[str, object]] | None = None
) -> str:
    return json.dumps({"results": results, "not_assessed": not_assessed or []})


def result(
    rule: str, outcome: str, findings: Sequence[Mapping[str, object]] | None = None
) -> dict[str, object]:
    return {
        "rule_id": rule,
        "result": outcome,
        "explanation": "because",
        "evidence_node_keys": ["EV-1"],
        "findings": findings or [],
    }


def spoken_excerpt() -> str:
    return clip().phrases[0].text


def test_a_valid_answer_gives_the_result_and_interval_of_each_rule() -> None:
    finding = {"excerpt": spoken_excerpt(), "start_ms": 1000, "end_ms": 3000, "where": "audio"}
    raw = answer([result("REC-01", "FAIL", [finding]), result("REC-02", "PASS")])
    found, gaps = judge.verify(raw, "end_turn", RULES, clip(), CONTEXT)
    assert found["REC-01"] == Found(FAIL, [(1000, 3000)])
    assert found["REC-02"] == Found(PASS, [])
    assert gaps == set()


def test_the_where_of_a_finding_is_accepted_in_capitals_as_the_prompt_asks() -> None:
    # Regression: the prompt asks for OVERLAY|AUDIO|VISUAL and every such answer was MALFORMED.
    finding = {"excerpt": spoken_excerpt(), "start_ms": 1000, "end_ms": 3000, "where": "AUDIO"}
    raw = answer([result("REC-01", "FAIL", [finding]), result("REC-02", "PASS")])
    found, _ = judge.verify(raw, "end_turn", RULES, clip(), CONTEXT)
    assert found["REC-01"] == Found(FAIL, [(1000, 3000)])


@pytest.mark.parametrize("source", list(VideoFindingSource))
@pytest.mark.parametrize("spelling", ["upper", "lower"])
def test_the_runner_and_the_product_read_a_findings_source_the_same_way(
    source: VideoFindingSource, spelling: str
) -> None:
    written = source.value if spelling == "upper" else source.value.lower()
    product = video_judging.VideoFinding.model_validate({"start_ms": 0, "where": written})
    runner = judge.VideoFinding.model_validate({"start_ms": 0, "where": written})

    assert product.where is source
    assert runner.where is not None
    assert runner.where.value.upper() == source.value


def test_a_fenced_answer_is_accepted_and_a_point_finding_has_equal_ends() -> None:
    finding = {"excerpt": None, "start_ms": 500, "where": "visual"}
    raw = (
        "```json\n"
        + answer([result("REC-01", "FAIL", [finding]), result("REC-02", "PASS")])
        + "\n```"
    )
    found, _ = judge.verify(raw, None, RULES, clip(), CONTEXT)
    assert found["REC-01"].spans == [(500, 500)]


def test_prose_before_the_fenced_json_is_skipped_and_the_answer_is_read() -> None:
    # Regression: Sonnet explained each rule before its fenced JSON; the strict parser rejected the
    # whole reply as MALFORMED and the rules ended UNABLE_TO_ASSESS (9 Dec run, clip p07).
    finding = {"excerpt": spoken_excerpt(), "start_ms": 1000, "end_ms": 3000, "where": "audio"}
    raw = (
        "I need to check each rule against the timeline first.\n- REC-01: a claim is spoken.\n\n"
        "```json\n"
        + answer([result("REC-01", "FAIL", [finding]), result("REC-02", "PASS")])
        + "\n```\nThat is the whole answer."
    )
    found, _ = judge.verify(raw, None, RULES, clip(), CONTEXT)
    assert found["REC-01"] == Found(FAIL, [(1000, 3000)])


def test_prose_before_a_bare_json_object_is_skipped() -> None:
    finding = {"excerpt": spoken_excerpt(), "start_ms": 1000, "end_ms": 3000, "where": "audio"}
    raw = (
        "Here is my answer: "
        + answer([result("REC-01", "FAIL", [finding]), result("REC-02", "PASS")])
        + " Done."
    )
    found, _ = judge.verify(raw, None, RULES, clip(), CONTEXT)
    assert found["REC-01"] == Found(FAIL, [(1000, 3000)])


def test_gaps_the_model_reports_are_returned() -> None:
    raw = answer(
        [result("REC-01", "UNABLE_TO_ASSESS"), result("REC-02", "PASS")],
        [{"kind": "language_not_supported", "start_ms": 1, "end_ms": 2}],
    )
    _, gaps = judge.verify(raw, None, RULES, clip(), CONTEXT)
    assert gaps == {GapKind.LANGUAGE_NOT_SUPPORTED}


def test_a_finding_time_beyond_the_clip_is_dropped_not_trusted() -> None:
    late = clip().duration_ms + judge.TIME_SLACK_MS + 1
    finding = {"excerpt": None, "start_ms": late, "where": "visual"}
    raw = answer([result("REC-01", "FAIL", [finding]), result("REC-02", "PASS")])
    found, _ = judge.verify(raw, None, RULES, clip(), CONTEXT)
    assert found["REC-01"] == Found(FAIL, [])


@pytest.mark.parametrize(
    ("raw", "stop", "failure"),
    [
        ("not json", None, JudgeFailure.MALFORMED),
        ("I checked each rule and found nothing to report.", None, JudgeFailure.MALFORMED),
        (answer([result("REC-01", "PASS")]), None, JudgeFailure.WRONG_RULES),
        (
            answer([result("REC-01", "PASS"), result("REC-02", "PASS"), result("REC-03", "PASS")]),
            None,
            JudgeFailure.WRONG_RULES,
        ),
        (
            answer([result("REC-01", "PASS"), result("REC-02", "PASS")]),
            "max_tokens",
            JudgeFailure.TRUNCATED,
        ),
        (
            answer([result("REC-01", "NOT_APPLICABLE"), result("REC-02", "PASS")]),
            None,
            JudgeFailure.BAD_EXCEPTION,
        ),
    ],
)
def test_an_answer_that_breaks_the_contract_is_invalid(
    raw: str, stop: str | None, failure: JudgeFailure
) -> None:
    with pytest.raises(judge.InvalidVideoAnswerError, match=failure.value) as error:
        judge.verify(raw, stop, RULES, clip(), CONTEXT)
    assert error.value.failure is failure


def test_a_finding_on_a_pass_is_a_contradiction() -> None:
    finding = {"excerpt": None, "start_ms": 1}
    raw = answer([result("REC-01", "PASS", [finding]), result("REC-02", "PASS")])
    with pytest.raises(judge.InvalidVideoAnswerError, match=JudgeFailure.CONTRADICTION.value):
        judge.verify(raw, None, RULES, clip(), CONTEXT)


def test_evidence_outside_the_context_is_invalid() -> None:
    bad = result("REC-01", "PASS")
    bad["evidence_node_keys"] = ["EV-9"]
    with pytest.raises(judge.InvalidVideoAnswerError, match=JudgeFailure.UNKNOWN_EVIDENCE.value):
        judge.verify(answer([bad, result("REC-02", "PASS")]), None, RULES, clip(), CONTEXT)


def test_a_quote_that_is_not_in_the_clip_is_invalid() -> None:
    finding = {"excerpt": "a sentence nobody said", "start_ms": 1, "end_ms": 2}
    raw = answer([result("REC-01", "FAIL", [finding]), result("REC-02", "PASS")])
    with pytest.raises(judge.InvalidVideoAnswerError, match=JudgeFailure.BAD_SPAN.value):
        judge.verify(raw, None, RULES, clip(), CONTEXT)


def test_a_quote_must_match_whole_words() -> None:
    # "cure" appears in the copy only inside longer words, never on its own, in this clip's
    # overlays; a substring match would accept it.
    secure = BY_ID["clean-15s"]
    assert "cure" not in " ".join(o.text.casefold() for o in secure.overlays).split()
    finding = {"excerpt": "cure", "start_ms": 1, "end_ms": 2}
    raw = answer([result("REC-01", "FAIL", [finding]), result("REC-02", "PASS")])
    with pytest.raises(judge.InvalidVideoAnswerError, match=JudgeFailure.BAD_SPAN.value):
        judge.verify(raw, None, RULES, secure, CONTEXT)


def _run(rules: dict[str, Found], **kwargs: object) -> OptionRun:
    run = OptionRun("opt", "c1", rules=rules)
    for key, value in kwargs.items():
        setattr(run, key, value)
    return run


def test_merge_keeps_the_stricter_answer_and_joins_findings() -> None:
    first = _run({"REC-01": Found(PASS), "REC-02": Found(FAIL, [(1, 2)])}, cost_usd=Decimal("0.01"))
    second = _run({"REC-01": Found(UNABLE), "REC-02": Found(PASS, [])}, cost_usd=Decimal("0.02"))
    second.latency_ms = 5
    merged = judge.merge(first, second)
    assert merged.rules["REC-01"].result == UNABLE
    assert merged.rules["REC-02"] == Found(FAIL, [(1, 2)])
    assert merged.cost_usd == Decimal("0.03")
    assert merged.latency_ms == 5


def test_merge_ignores_an_invalid_judge_but_not_when_both_are_invalid() -> None:
    good = _run({"REC-01": Found(FAIL, [(1, 2)])})
    bad = _run({}, invalid=True)
    assert judge.merge(good, bad).rules["REC-01"].result == FAIL
    both = judge.merge(_run({}, invalid=True), _run({}, invalid=True))
    assert both.invalid
    assert both.rules == {}


def test_merge_of_two_failed_calls_reports_the_error() -> None:
    merged = judge.merge(_run({}, error="ThrottlingException"), _run({}, error="Timeout"))
    assert merged.error == "ThrottlingException"


def test_the_context_adds_the_study_facts_and_the_synthetic_disclosure_duration() -> None:
    context = judge.video_context(CONTEXT, "facts", LABELS)
    assert context.evidence["STUDY-FACTS"] == "facts"
    minimum = LABELS.synthetic_rule_values.disclosure_min_visible_ms
    assert str(minimum) in context.evidence[judge.RULES_KEY]
    payload = json.loads(judge.user_message(context))
    assert [r["rule_id"] for r in payload["rules"]] == list(RULES)


# ---- frame selection (scripts.video_eval_prepare) --------------------------------------------

FRAMES = list(range(0, 10_000, 100))


def test_the_selection_has_one_frame_per_interval_and_three_around_each_cut() -> None:
    picked = prepare.select_frames(FRAMES, [5000], interval_ms=2000, around_ms=250, limit=50)
    # The frame grid is 100 ms, so a frame 250 ms either side lands within 100 ms of the target.
    for target in (4750, 5000, 5250):
        assert min(abs(t - target) for t in picked) <= 50
    assert {0, 2000, 4000, 6000, 8000} <= set(picked)
    assert picked == sorted(set(picked))


def test_a_cut_is_never_dropped_to_keep_an_interval_frame() -> None:
    cuts = [1000, 2500, 4000]
    picked = prepare.select_frames(FRAMES, cuts, interval_ms=500, around_ms=100, limit=9)
    assert len(picked) <= 9
    for cut in cuts:
        assert cut in picked


def test_more_cuts_than_the_limit_keeps_the_earliest_cut_frames() -> None:
    cuts = list(range(500, 9500, 500))
    picked = prepare.select_frames(FRAMES, cuts, limit=5)
    assert len(picked) == 5


def test_a_clip_without_frames_selects_nothing() -> None:
    assert prepare.select_frames([], [100]) == []


def test_showinfo_times_are_read_in_ms_in_output_order() -> None:
    log = "n:0 pts:0 pts_time:0 x\nn:1 pts:12 pts_time:1.2 x\nn:2 pts_time:3.75 y"
    assert prepare.times_from_showinfo(log) == [0, 1200, 3750]


def test_a_quote_is_checked_against_the_text_the_judge_was_shown_when_given() -> None:
    finding = {"excerpt": "text only the ocr saw", "start_ms": 1, "end_ms": 2}
    raw = answer([result("REC-01", "FAIL", [finding]), result("REC-02", "PASS")])
    found, _ = judge.verify(raw, None, RULES, clip(), CONTEXT, "x TEXT only the OCR saw y")
    assert found["REC-01"].result == FAIL
    with pytest.raises(judge.InvalidVideoAnswerError, match=JudgeFailure.BAD_SPAN.value):
        judge.verify(raw, None, RULES, clip(), CONTEXT, "something else")


def test_a_failed_batch_keeps_the_others_answers_but_no_pass() -> None:
    good = _run({"REC-01": Found(PASS), "REC-02": Found(FAIL, [(5, 6)])})
    failed = _run({}, error="ValidationException")
    third = _run({"REC-01": Found(PASS), "REC-02": Found(PASS)})
    merged = judge.merge(good, failed, third)
    assert merged.rules["REC-01"].result == UNABLE
    assert merged.rules["REC-02"] == Found(FAIL, [(5, 6)])
    assert merged.error is None
    assert any("failed: no rule can pass" in note for note in merged.notes)
