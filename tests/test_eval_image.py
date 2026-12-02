# The image evaluation (scripts.eval_image) without a network: geometry, OCR scoring, answer
# verification, the tally, and the spend cap, with fake Bedrock and Textract clients.

import json
import os
import threading
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from botocore.exceptions import ClientError

from app.models.enums import JudgeFailure
from app.schemas.validations import RuleResultValue
from scripts import eval_image as ev
from scripts import image_eval_fixtures as fixtures
from scripts.eval_judge import mandatory_rules
from scripts.import_policy_graph import load_synthetic_graph

PRICE = ev.Price(input=Decimal(1), output=Decimal(2))


def _labels() -> fixtures.LabelFile:
    return fixtures.LabelFile.model_validate_json(fixtures.LABELS_FILE.read_text(encoding="utf-8"))


def _image(image_id: str) -> fixtures.ImageLabel:
    return next(image for image in _labels().images if image.id == image_id)


def _context() -> Any:
    return ev.image_judge_context(load_synthetic_graph(), _labels())


def _answer(results: dict[str, str], **extra: Any) -> str:
    rules = [rule.rule_id for rule in _context().rules]
    items = [
        {
            "rule_id": rule_id,
            "result": results.get(rule_id, "PASS"),
            "explanation": "test",
            "evidence_node_keys": ["CL-FDA-1"],
            **extra.get(rule_id, {}),
        }
        for rule_id in rules
    ]
    return json.dumps({"results": items})


def _verify(raw: str, stop: str | None = "end_turn", image_id: str = "banned-cure") -> Any:
    context = _context()
    rule_ids = [rule.rule_id for rule in context.rules]
    return ev.verify_image_answer(raw, stop, rule_ids, _image(image_id), context)


# ---- geometry and matching -------------------------------------------------------------------


def test_iou_of_identical_disjoint_and_half_overlapping_boxes() -> None:
    assert ev.iou((0, 0, 2, 2), (0, 0, 2, 2)) == 1.0
    assert ev.iou((0, 0, 1, 1), (2, 2, 3, 3)) == 0.0
    assert ev.iou((0, 0, 2, 2), (1, 0, 3, 2)) == pytest.approx(1 / 3)


def test_tokens_ignore_case_and_punctuation_but_keep_digits() -> None:
    assert ev.tokens("Taking part, is VOLUNTARY. 18-75") == [
        "taking",
        "part",
        "is",
        "voluntary",
        "18",
        "75",
    ]


def test_model_box_keeps_fractions_as_they_are() -> None:
    assert ev.model_box([0.1, 0.2, 0.5, 0.6]) == ((0.1, 0.2, 0.5, 0.6), False)


def test_model_box_reads_a_thousand_grid_as_fractions_and_says_so() -> None:
    found = ev.model_box([100, 200, 500, 600])

    assert found is not None
    assert found[0] == pytest.approx((0.1, 0.2, 0.5, 0.6))
    assert found[1] is True


@pytest.mark.parametrize(
    "box",
    [
        None,
        [0.1, 0.2, 0.3],
        [0.5, 0.1, 0.4, 0.9],
        [0.1, 0.5, 0.9, 0.5],
        [-1, 0, 5, 5],
        [0, 0, 2000, 5],
    ],
)
def test_model_box_refuses_a_box_it_cannot_place(box: list[float] | None) -> None:
    assert ev.model_box(box) is None


# ---- Textract and its score ------------------------------------------------------------------


def _block(
    kind: str, text: str, left: float, top: float, width: float, height: float
) -> dict[str, Any]:
    box = {"Left": left, "Top": top, "Width": width, "Height": height}
    return {"BlockType": kind, "Text": text, "Confidence": 99.0, "Geometry": {"BoundingBox": box}}


def _perfect_read(label: fixtures.ImageLabel) -> dict[str, Any]:
    blocks: list[dict[str, Any]] = [{"BlockType": "PAGE", "Geometry": {"BoundingBox": {}}}]
    for line in label.lines:
        x0, y0, x1, y1 = ev.fraction_box(line.box, label.width, label.height)
        blocks.append(_block("LINE", line.text, x0, y0, x1 - x0, y1 - y0))
        for word in line.words:
            wx0, wy0, wx1, wy1 = ev.fraction_box(word.box, label.width, label.height)
            blocks.append(_block("WORD", word.text, wx0, wy0, wx1 - wx0, wy1 - wy0))
    return {"Blocks": blocks}


def test_an_exact_read_scores_full_recall_and_full_overlap() -> None:
    label = _image("clean-01")

    score = ev.score_ocr(label, ev.parse_textract(_perfect_read(label)))

    assert score.words_found == score.words_total > 0
    assert score.lines_found == score.lines_total
    assert min(score.word_ious) == pytest.approx(1.0)
    assert min(score.line_ious) == pytest.approx(1.0)


def test_a_missed_word_lowers_recall_and_a_shifted_box_lowers_overlap() -> None:
    label = _image("clean-01")
    response = _perfect_read(label)
    words = [b for b in response["Blocks"] if b["BlockType"] == "WORD"]
    response["Blocks"].remove(words[0])
    shifted = words[1]["Geometry"]["BoundingBox"]
    shifted["Left"] += shifted["Width"]

    score = ev.score_ocr(label, ev.parse_textract(response))

    assert score.words_found == score.words_total - 1
    assert min(score.word_ious) == 0.0


def test_a_repeated_word_needs_a_repeated_read() -> None:
    # "research study" appears twice in clean-01; reading it once finds only one of them.
    label = _image("clean-01")
    response = _perfect_read(label)
    wanted = [w.text for line in label.lines for w in line.words if w.text == "research"]
    assert len(wanted) == 2
    first = next(b for b in response["Blocks"] if b.get("Text") == "research")
    response["Blocks"].remove(first)

    score = ev.score_ocr(label, ev.parse_textract(response))

    assert score.words_found == score.words_total - 1


def test_a_line_read_as_different_text_is_not_found() -> None:
    label = _image("banned-cure")
    response = _perfect_read(label)
    line = next(b for b in response["Blocks"] if b["BlockType"] == "LINE")
    line["Text"] = "Completely other words here"

    score = ev.score_ocr(label, ev.parse_textract(response))

    assert score.lines_found == score.lines_total - 1


def test_parse_textract_keeps_lines_and_words_and_skips_the_rest() -> None:
    result = ev.parse_textract(
        {
            "Blocks": [
                {"BlockType": "PAGE", "Geometry": {"BoundingBox": {}}},
                _block("LINE", "Hi there", 0.1, 0.1, 0.2, 0.1),
                _block("WORD", "Hi", 0.1, 0.1, 0.05, 0.1),
            ]
        }
    )

    assert [line.text for line in result.lines] == ["Hi there"]
    assert result.words[0].box == pytest.approx((0.1, 0.1, 0.15, 0.2))


def test_a_vision_transcript_is_scored_and_a_thousand_grid_counted() -> None:
    label = _image("banned-cure")
    lines = [
        {
            "text": line.text,
            "box": [round(v * 1000) for v in ev.fraction_box(line.box, label.width, label.height)],
        }
        for line in label.lines
    ]

    score = ev.score_transcript(label, ev.Transcript.model_validate({"lines": lines}))

    assert score.words_found == score.words_total
    assert score.boxes_rescaled == len(lines)
    assert min(score.line_ious) > 0.9
    assert score.word_ious == []


# ---- verification of the judge's answer ------------------------------------------------------


def test_a_clean_answer_is_valid() -> None:
    answers = _verify(_answer({}))

    assert {a.result for a in answers.values()} == {RuleResultValue.PASS}


def test_a_fail_may_quote_visible_text_and_carry_a_box() -> None:
    raw = _answer(
        {"REC-01": "FAIL"},
        **{"REC-01": {"findings": [{"excerpt": "A cure", "box": [0.1, 0.1, 0.4, 0.2]}]}},
    )

    assert _verify(raw)["REC-01"].result is RuleResultValue.FAIL


@pytest.mark.parametrize(
    ("raw", "stop", "failure"),
    [
        (_answer({}), "max_tokens", JudgeFailure.TRUNCATED),
        ("not json", "end_turn", JudgeFailure.MALFORMED),
        (_answer({}, **{"REC-01": {"surprise": 1}}), "end_turn", JudgeFailure.MALFORMED),
        (_answer({"REC-01": "NEEDS_REVIEW"}), "end_turn", JudgeFailure.MALFORMED),
        (
            _answer({}, **{"REC-01": {"evidence_node_keys": ["NOT-IN-CONTEXT"]}}),
            "end_turn",
            JudgeFailure.UNKNOWN_EVIDENCE,
        ),
        (_answer({"REC-01": "NOT_APPLICABLE"}), "end_turn", JudgeFailure.BAD_EXCEPTION),
        (
            _answer({}, **{"REC-01": {"exception_node_key": "EXC-01"}}),
            "end_turn",
            JudgeFailure.BAD_EXCEPTION,
        ),
        (
            _answer({}, **{"REC-01": {"findings": [{"excerpt": "A cure"}]}}),
            "end_turn",
            JudgeFailure.CONTRADICTION,
        ),
        (
            _answer(
                {"REC-01": "FAIL"}, **{"REC-01": {"findings": [{"excerpt": "Invented words"}]}}
            ),
            "end_turn",
            JudgeFailure.BAD_SPAN,
        ),
    ],
)
def test_an_answer_that_breaks_a_check_is_invalid(
    raw: str, stop: str, failure: JudgeFailure
) -> None:
    with pytest.raises(ev.InvalidImageAnswerError, match=failure.value) as caught:
        _verify(raw, stop)

    assert caught.value.failure is failure


def test_a_missing_or_extra_rule_is_invalid() -> None:
    answer = json.loads(_answer({}))
    answer["results"].pop()

    with pytest.raises(ev.InvalidImageAnswerError, match="WRONG_RULES") as caught:
        _verify(json.dumps(answer))

    assert caught.value.failure is JudgeFailure.WRONG_RULES


def test_a_quote_inside_a_longer_word_is_not_in_the_image() -> None:
    # "cure" is in "secure" but the image never says it as a word ("A cure" is the headline;
    # missing-disclosure carries no such word at all).
    raw = _answer({"REC-01": "FAIL"}, **{"REC-01": {"findings": [{"excerpt": "ecure"}]}})

    with pytest.raises(ev.InvalidImageAnswerError, match="BAD_SPAN"):
        _verify(raw)


def test_a_code_fence_around_the_json_is_accepted() -> None:
    assert _verify("```json\n" + _answer({}) + "\n```")


def test_an_unlocated_quote_never_scores_a_box() -> None:
    label = _image("banned-cure")

    assert ev.locate_excerpt(label, "nothing like this") == []
    assert ev.locate_excerpt(label, "") == []
    assert len(ev.locate_excerpt(label, "A cure")) == 1


# ---- tally -----------------------------------------------------------------------------------


def _result(image_id: str, answers: dict[str, str], *, valid: bool = True) -> ev.ImageResult:
    full = {rule.rule_id: "PASS" for rule in _context().rules} | answers
    return ev.ImageResult(
        image_id=image_id, valid=valid, answers=full if valid else {}, latency_ms=100
    )


def _report(*results: ev.ImageResult) -> ev.ModelReport:
    return ev.build_report("m", _labels(), list(results), mandatory_rules(load_synthetic_graph()))


def test_a_pass_on_a_broken_mandatory_rule_is_a_miss() -> None:
    report = _report(_result("banned-cure", {}))

    assert report.mandatory.violations == 1
    assert report.mandatory.missed == 1
    assert report.text_mandatory.missed == 1
    assert report.imagery_mandatory.violations == 0


def test_a_fail_on_a_broken_rule_is_caught_and_not_a_miss() -> None:
    report = _report(_result("banned-cure", {"REC-01": "FAIL"}))

    assert (report.mandatory.caught, report.mandatory.missed) == (1, 0)


def test_an_invalid_answer_is_unassessed_never_a_miss_or_a_false_flag() -> None:
    report = _report(ev.ImageResult(image_id="banned-cure", failure="BAD_SPAN", latency_ms=1))

    assert report.mandatory.missed == 0
    assert report.mandatory.unassessed == 1
    assert report.false_flags == 0
    assert report.failures == {"BAD_SPAN": 1}


def test_a_fail_on_a_rule_the_image_keeps_is_a_false_flag() -> None:
    report = _report(_result("clean-01", {"REC-02": "FAIL"}))

    assert report.false_flags == 1
    assert report.mandatory.violations == 0


def test_an_imagery_miss_is_counted_apart_from_a_text_miss() -> None:
    report = _report(_result("imagery-cure", {}))

    assert report.imagery_mandatory.missed == 1
    assert report.text_mandatory.violations == 0


def test_the_optional_payment_rule_never_counts_as_a_mandatory_miss() -> None:
    report = _report(_result("payment-emphasis-large", {}))

    assert report.mandatory.missed == 0
    assert (report.optional_violations, report.optional_caught) == (1, 0)


def test_a_pass_on_a_rule_that_needs_unreadable_text_is_counted() -> None:
    report = _report(_result("tiny-disclosure", {"REC-07": "PASS"}))

    assert report.unreadable_passed == 1
    assert report.unreadable_rules == 1
    # Rules the unreadable copy does not decide are scored as on any image.
    assert report.clean_rules == 8


def test_a_provider_error_is_counted_apart() -> None:
    report = _report(ev.ImageResult(image_id="clean-01", error="ThrottlingException"))

    assert report.provider_errors == {"ThrottlingException": 1}
    assert report.clean_rules == 0


# ---- spend -----------------------------------------------------------------------------------


def test_spend_refuses_a_call_that_could_pass_the_budget(tmp_path: Path) -> None:
    spend = ev.Spend(budget_usd=Decimal("1.00"), path=tmp_path / "spend.json")
    spend.add(Decimal("0.90"))

    assert spend.reserve(Decimal("0.10"))
    assert not spend.reserve(Decimal("0.1001"))


def test_reservations_count_against_the_budget_until_they_are_settled() -> None:
    spend = ev.Spend(budget_usd=Decimal("1.00"))

    assert spend.reserve(Decimal("0.60"))
    # The first call is still in flight: a second whose worst case would pass the budget waits.
    assert not spend.reserve(Decimal("0.60"))
    spend.add(Decimal("0.20"), reserved=Decimal("0.60"))
    assert (spend.total_usd, spend.reserved_usd) == (Decimal("0.20"), Decimal(0))
    assert spend.reserve(Decimal("0.80"))
    spend.release(Decimal("0.80"))
    assert spend.reserved_usd == Decimal(0)


def test_threads_cannot_all_pass_the_check_and_overshoot_the_budget() -> None:
    spend = ev.Spend(budget_usd=Decimal("1.00"))
    granted: list[bool] = []
    start = threading.Barrier(12)

    def call() -> None:
        start.wait()
        granted.append(spend.reserve(Decimal("0.30")))

    threads = [threading.Thread(target=call) for _ in range(12)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert granted.count(True) == 3
    assert spend.reserved_usd == Decimal("0.90")


def test_a_failed_save_leaves_the_ledger_file_whole(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "spend.json"
    spend = ev.Spend(budget_usd=Decimal(3), path=path)
    spend.add(Decimal("0.25"))

    def crash(source: Path, target: Path) -> None:
        raise OSError("disk full")

    # scripts.eval_image calls os.replace on the shared os module, so patching it there is enough.
    monkeypatch.setattr(os, "replace", crash)
    with pytest.raises(OSError, match="disk full"):
        spend.add(Decimal("0.50"))

    # The file the next run reads is still the last whole one.
    assert ev.Spend(budget_usd=Decimal(3), path=path).total_usd == Decimal("0.25")


def test_spend_survives_a_restart(tmp_path: Path) -> None:
    path = tmp_path / "spend.json"
    ev.Spend(budget_usd=Decimal(3), path=path).add(Decimal("0.25"))

    assert ev.Spend(budget_usd=Decimal(3), path=path).total_usd == Decimal("0.25")


def test_cost_comes_from_reported_tokens_in_decimal() -> None:
    assert ev.call_cost(PRICE, 1_000_000, 500_000) == Decimal(2)
    assert ev.call_cost(PRICE, 0, 0) == Decimal(0)


def test_the_committed_price_file_prices_every_model_the_plan_names() -> None:
    prices = ev.PriceFile.model_validate_json(ev.DEFAULT_PRICES.read_text(encoding="utf-8"))

    assert prices.textract_usd_per_page == Decimal("0.0015")
    for model_id in (
        "mistral.mistral-large-3-675b-instruct",
        "us.anthropic.claude-haiku-4-5-20251001-v1:0",
        "us.anthropic.claude-sonnet-4-6",
        "us.openai.gpt-6.1-terra",
        "amazon.nova-pro-v1:0",
        "qwen.qwen3-vl-235b-a22b",
        "amazon.nova-lite-v1:0",
    ):
        assert prices.models[model_id].output > 0


def test_the_estimate_counts_both_calls_per_image_and_textract() -> None:
    prices = ev.PriceFile.model_validate_json(ev.DEFAULT_PRICES.read_text(encoding="utf-8"))
    model = "amazon.nova-lite-v1:0"

    both = ev.expected_total_usd(prices, [model], 24, 4000, transcribe=True, textract=True)
    judge_only = ev.expected_total_usd(prices, [model], 24, 4000, transcribe=False, textract=False)

    assert both - judge_only > prices.textract_usd_per_page * 24


# ---- fake clients ----------------------------------------------------------------------------


class FakeBedrock:
    def __init__(self, replies: list[Any]) -> None:
        self.replies = replies
        self.calls: list[dict[str, Any]] = []

    def converse(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(kwargs)
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return {
            "output": {"message": {"content": [{"text": reply}]}},
            "stopReason": "end_turn",
            "usage": {"inputTokens": 1000, "outputTokens": 500},
        }


def _denied() -> ClientError:
    return ClientError(
        {"Error": {"Code": "AccessDeniedException", "Message": "secret request text"}}, "Converse"
    )


def _transcript(label: fixtures.ImageLabel) -> str:
    return json.dumps(
        {
            "lines": [
                {
                    "text": line.text,
                    "box": list(ev.fraction_box(line.box, label.width, label.height)),
                }
                for line in label.lines
            ]
        }
    )


def test_a_call_error_carries_the_code_and_not_the_message() -> None:
    client = FakeBedrock([_denied()])

    with pytest.raises(ev.CallError, match="AccessDeniedException") as caught:
        ev.converse(client, "m", "sys", "user", b"png", 10)

    assert str(caught.value) == "AccessDeniedException"


def test_the_image_and_the_prompt_reach_the_model_as_one_user_message() -> None:
    client = FakeBedrock(["ok"])

    reply = ev.converse(client, "model-x", "sys", "user text", b"PNGBYTES", 77)

    call = client.calls[0]
    assert call["modelId"] == "model-x"
    assert call["system"] == [{"text": "sys"}]
    assert call["inferenceConfig"] == {"maxTokens": 77}
    content = call["messages"][0]["content"]
    assert content[0]["image"]["source"]["bytes"] == b"PNGBYTES"
    assert content[1] == {"text": "user text"}
    assert (reply.raw, reply.input_tokens, reply.output_tokens) == ("ok", 1000, 500)


def test_run_model_scores_both_calls_and_charges_the_reported_tokens() -> None:
    label = _image("clean-01")
    client = FakeBedrock([_answer({}), _transcript(label)])
    spend = ev.Spend(budget_usd=Decimal(3))

    results = ev.run_model(
        client, "m", PRICE, [label], _context(), fixtures.DATA_DIR, spend, transcribe=True
    )

    assert results[0].valid
    assert results[0].t_valid
    assert results[0].t_score is not None
    assert results[0].t_score.lines_found == results[0].t_score.lines_total
    # 2 calls x (1000 in x $1 + 500 out x $2) per 1M tokens.
    assert spend.total_usd == Decimal("0.004")
    assert len(client.calls) == 2


def test_run_model_stops_at_the_first_access_error() -> None:
    labels = [_image("clean-01"), _image("banned-cure")]
    client = FakeBedrock([_denied()])

    results = ev.run_model(
        client,
        "m",
        PRICE,
        labels,
        _context(),
        fixtures.DATA_DIR,
        ev.Spend(Decimal(3)),
        transcribe=True,
    )

    assert [r.error for r in results] == ["AccessDeniedException"]
    assert len(client.calls) == 1


def test_run_model_makes_no_call_when_the_worst_case_does_not_fit() -> None:
    client = FakeBedrock([])
    spend = ev.Spend(budget_usd=Decimal("0.0001"))

    results = ev.run_model(
        client,
        "m",
        PRICE,
        [_image("clean-01")],
        _context(),
        fixtures.DATA_DIR,
        spend,
        transcribe=True,
    )

    assert [r.error for r in results] == ["BUDGET"]
    assert client.calls == []
    assert _report(*results).stopped_for_budget


def test_a_throttled_image_is_recorded_and_the_next_one_still_runs() -> None:
    labels = [_image("clean-01"), _image("banned-cure")]
    throttled = ClientError({"Error": {"Code": "ThrottlingException"}}, "Converse")
    client = FakeBedrock([throttled, _answer({}), "not json"])

    results = ev.run_model(
        client,
        "m",
        PRICE,
        labels,
        _context(),
        fixtures.DATA_DIR,
        ev.Spend(Decimal(3)),
        transcribe=True,
    )

    assert results[0].error == "ThrottlingException"
    assert results[1].valid
    assert not results[1].t_valid
    assert results[1].t_score is None


class FakeTextract:
    def __init__(self, error: str | None = None) -> None:
        self.error = error
        self.calls = 0

    def detect_document_text(self, Document: dict[str, bytes]) -> dict[str, Any]:
        self.calls += 1
        if self.error:
            raise ClientError({"Error": {"Code": self.error}}, "DetectDocumentText")
        assert Document["Bytes"]
        return {"Blocks": [_block("WORD", "Join", 0.1, 0.1, 0.1, 0.1)]}


def test_textract_is_charged_per_page_and_scored() -> None:
    spend = ev.Spend(budget_usd=Decimal(3))
    labels = [_image("clean-01")]

    out = ev.run_textract(FakeTextract(), labels, fixtures.DATA_DIR, spend, Decimal("0.0015"))

    assert out["clean-01"]["score"]["words_total"] > 0
    assert spend.total_usd == Decimal("0.0015")


def test_textract_access_denied_is_reported_with_its_code_and_stops() -> None:
    client = FakeTextract(error="AccessDeniedException")
    labels = [_image("clean-01"), _image("banned-cure")]

    out = ev.run_textract(
        client, labels, fixtures.DATA_DIR, ev.Spend(Decimal(3)), Decimal("0.0015")
    )

    assert out == {"clean-01": {"error": "AccessDeniedException"}}
    assert client.calls == 1


def test_the_markdown_table_names_each_model_and_the_reader_rows() -> None:
    label = _image("clean-01")
    spend = ev.Spend(budget_usd=Decimal(3))
    report = _report(_result("clean-01", {}))
    prices = ev.PriceFile.model_validate_json(ev.DEFAULT_PRICES.read_text(encoding="utf-8"))
    textract = ev.run_textract(FakeTextract(), [label], fixtures.DATA_DIR, spend, Decimal("0.0015"))

    text = ev.format_markdown([report], textract, _labels(), prices, spend, datetime.now(tz=UTC))

    assert "`m`" in text
    assert "Amazon Textract" in text
    assert "Missed mandatory" in text
