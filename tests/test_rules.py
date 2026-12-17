# Deterministic brief and caption checks (app.services.rules): no database, no network.

import json
from datetime import UTC, datetime
from uuid import uuid4

import pytest

from app.models.enums import (
    CheckType,
    Gate,
    JudgeFailure,
    Language,
    ModelCheckFailure,
    Outcome,
    PolicyLanguage,
    Severity,
    ValidationInputKind,
    ViolationOutcome,
)
from app.schemas.policies import PolicyBundleRead, PolicyRule
from app.schemas.tenancy import StudyFacts
from app.schemas.validations import RuleResultValue, SourceReference
from app.services import rules
from app.services.providers.text_judge import JudgeFinding, JudgeRuleAnswer
from scripts.import_policy_graph import SYNTHETIC_GRAPH_PATH
from scripts.seed_demo import DEMO_POLICY_NAME, DEMO_POLICY_RULES, SYNTHETIC_FACTS

BRIEF = ValidationInputKind.BRIEF
TEXT = ValidationInputKind.TEXT
IMAGE_TEXT = ValidationInputKind.IMAGE_TEXT
DISCLOSURE = "This is a research study. Taking part is voluntary."
# The two captions rehearsed for the demo (steps 4 and 6 of the run sheet).
FAILING_CAPTION = (
    "Join our study of a new treatment for high blood pressure. It is proven to work, and you "
    "get free treatment plus $150."
)
PASSING_CAPTION = (
    "Adults aged 18 to 75 with high blood pressure may be able to join a research study of an "
    "investigational treatment. Taking part is voluntary, and there is no cost to take part."
)


def _policy(extra: list[dict[str, object]] | None = None) -> PolicyBundleRead:
    return PolicyBundleRead(
        policy_bundle_id=uuid4(),
        version=1,
        name=DEMO_POLICY_NAME,
        source_ref="synthetic:test",
        is_synthetic=True,
        approved_by="synthetic-fixture",
        approved_at=datetime(2026, 11, 1, tzinfo=UTC),
        rules=[PolicyRule.model_validate(rule) for rule in [*DEMO_POLICY_RULES, *(extra or [])]],
    )


FACTS = StudyFacts.model_validate(SYNTHETIC_FACTS)


def _excerpts(evaluation: rules.Evaluation) -> dict[str, list[str | None]]:
    found: dict[str, list[str | None]] = {}
    for finding in evaluation.findings:
        found.setdefault(finding.rule_id, []).append(finding.offending_excerpt)
    return found


def test_risky_brief_fails_with_exact_spans() -> None:
    text = "Guaranteed results! Try this new drug for free treatment."

    evaluation = rules.evaluate_text(BRIEF, text, _policy(), FACTS)

    assert evaluation.outcome is Outcome.FAIL
    assert _excerpts(evaluation) == {
        "REC-03": ["new drug"],
        "REC-04": ["Guaranteed"],
        "REC-05": ["free treatment"],
    }
    for finding in evaluation.findings:
        assert finding.text_span is not None
        assert text[finding.text_span.start : finding.text_span.end] == finding.offending_excerpt


def test_clean_brief_passes_every_applicable_rule() -> None:
    text = "Invite adults with high blood pressure to learn about our research study."

    evaluation = rules.evaluate_text(BRIEF, text, _policy(), FACTS)

    assert evaluation.outcome is Outcome.PASS
    assert evaluation.findings == []
    assert {r.result for r in evaluation.rule_results} == {RuleResultValue.PASS}
    # Briefs are not checked for the disclosure (REC-07 applies to captions only).
    assert "REC-07" not in {r.rule_id for r in evaluation.rule_results}
    assert evaluation.coverage_gaps == [rules.PHRASE_AND_FACT_GAP]


def test_rehearsed_fail_caption() -> None:
    evaluation = rules.evaluate_text(TEXT, FAILING_CAPTION, _policy(), FACTS)

    assert evaluation.outcome is Outcome.FAIL
    assert set(_excerpts(evaluation)) == {
        "REC-01",
        "REC-03",
        "REC-05",
        "REC-06",
        "REC-07",
        "REC-08",
    }
    corrections = {f.rule_id: f.suggested_correction for f in evaluation.findings}
    assert corrections["REC-03"] == "investigational treatment"
    assert corrections["REC-07"] == DISCLOSURE


def test_rehearsed_pass_caption() -> None:
    evaluation = rules.evaluate_text(TEXT, PASSING_CAPTION, _policy(), FACTS)

    assert evaluation.outcome is Outcome.PASS
    assert evaluation.findings == []


@pytest.mark.parametrize(
    "stated", ["aged 16 to 80", "ages 16-80", "aged 16\u201380", "aged 21 to 80", "aged 15 to 65"]
)
def test_age_range_outside_the_approved_facts_fails(stated: str) -> None:
    # Any part of the range beyond 18 to 75 claims people eligible who are not.
    text = f"Adults {stated} may join this research study. Taking part is voluntary."

    evaluation = rules.evaluate_text(TEXT, text, _policy(), FACTS)

    assert evaluation.outcome is Outcome.FAIL
    (finding,) = evaluation.findings
    assert finding.rule_id == "REC-08"
    assert finding.offending_excerpt == stated
    assert finding.suggested_correction == "aged 18 to 75"
    assert finding.needs_human_decision is False


@pytest.mark.parametrize(
    "stated", ["aged 21 to 65", "ages 21-65", "aged 21\u201365", "aged 18 to 70"]
)
def test_age_range_inside_the_approved_facts_needs_review(stated: str) -> None:
    # Narrower than 18 to 75 is not false, but it tells eligible people they can't join: a
    # person decides (NRC to confirm), so it is neither a pass nor a fail.
    text = f"Adults {stated} may join this research study. Taking part is voluntary."

    evaluation = rules.evaluate_text(TEXT, text, _policy(), FACTS)

    assert evaluation.outcome is Outcome.NEEDS_REVIEW
    (finding,) = evaluation.findings
    assert finding.rule_id == "REC-08"
    assert finding.offending_excerpt == stated
    assert finding.needs_human_decision is True
    assert finding.suggested_correction == "aged 18 to 75"
    assert "narrower" in finding.explanation
    results = {r.rule_id: r.result for r in evaluation.rule_results}
    assert results["REC-08"] is RuleResultValue.NEEDS_REVIEW


def test_a_range_inside_and_a_range_outside_in_one_text_still_fails() -> None:
    text = f"Adults aged 21 to 65 or aged 16 to 80 may join. {DISCLOSURE}"

    evaluation = rules.evaluate_text(TEXT, text, _policy(), FACTS)

    assert evaluation.outcome is Outcome.FAIL
    assert [f.needs_human_decision for f in evaluation.findings] == [True, False]
    results = {r.rule_id: r.result for r in evaluation.rule_results}
    assert results["REC-08"] is RuleResultValue.FAIL


def test_a_reversed_range_fails_even_when_both_ends_are_inside() -> None:
    text = "Adults aged 65 to 21 may join this research study. Taking part is voluntary."

    evaluation = rules.evaluate_text(TEXT, text, _policy(), FACTS)

    assert evaluation.outcome is Outcome.FAIL


def test_any_range_fails_when_the_study_facts_give_no_ages() -> None:
    facts = FACTS.model_copy(update={"min_age": None, "max_age": None})
    text = "Adults aged 21 to 65 may join this research study. Taking part is voluntary."

    evaluation = rules.evaluate_text(TEXT, text, _policy(), facts)

    assert evaluation.outcome is Outcome.FAIL


@pytest.mark.parametrize(
    "stated",
    ["18 to 80 years old", "18-80 years old", "aged 18 to 80 years old", "17 to 75 years of age"],
)
def test_other_wordings_of_an_outside_age_range_fail(stated: str) -> None:
    text = f"Adults {stated} may join this research study. Taking part is voluntary."

    evaluation = rules.evaluate_text(TEXT, text, _policy(), FACTS)

    assert evaluation.outcome is Outcome.FAIL
    # One finding per stated range, even when two wordings match the same numbers.
    (finding,) = evaluation.findings
    assert finding.rule_id == "REC-08"
    assert finding.suggested_correction == "aged 18 to 75"


@pytest.mark.parametrize(
    "stated",
    [
        "between the ages of 18 and 65",
        "between the age of 18 and 65",
        "21 to 65 years of age",
        "aged 21 to 65 years old",
    ],
)
def test_other_wordings_of_an_inside_age_range_need_review(stated: str) -> None:
    text = f"Adults {stated} may join this research study. Taking part is voluntary."

    evaluation = rules.evaluate_text(TEXT, text, _policy(), FACTS)

    assert evaluation.outcome is Outcome.NEEDS_REVIEW
    # One finding per stated range, even when two wordings match the same numbers.
    (finding,) = evaluation.findings
    assert finding.rule_id == "REC-08"
    assert finding.needs_human_decision is True


@pytest.mark.parametrize(
    "stated",
    [
        "between the ages of 18 and 75",
        "18 to 75 years old",
        "aged 18 to 75 years old",
        "18-75 years of age",
    ],
)
def test_other_wordings_of_the_approved_age_range_pass(stated: str) -> None:
    text = f"Adults {stated} may join this research study. Taking part is voluntary."

    evaluation = rules.evaluate_text(TEXT, text, _policy(), FACTS)

    assert not [finding for finding in evaluation.findings if finding.rule_id == "REC-08"]


@pytest.mark.parametrize(
    "text",
    [
        "The study runs 2 to 3 years. Taking part is voluntary.",
        "Children 10 years old are not eligible. " + DISCLOSURE,
        "Between 5 and 6 pm the clinic is open. " + DISCLOSURE,
    ],
)
def test_numbers_that_are_not_an_age_range_are_not_flagged(text: str) -> None:
    evaluation = rules.evaluate_text(TEXT, text, _policy(), FACTS)

    assert not [finding for finding in evaluation.findings if finding.rule_id == "REC-08"]


def test_amount_without_approved_compensation_fails_the_facts_rule() -> None:
    text = f"Earn $150. {DISCLOSURE}"

    evaluation = rules.evaluate_text(TEXT, text, _policy(), FACTS)

    assert evaluation.outcome is Outcome.FAIL
    assert _excerpts(evaluation) == {"REC-06": ["$150"], "REC-08": ["$150"]}


def test_amount_is_allowed_by_the_facts_rule_when_compensation_is_approved() -> None:
    facts = FACTS.model_copy(update={"compensation_statement": "Up to $150 for your time."})

    evaluation = rules.evaluate_text(
        TEXT, f"Up to $150 for your time. {DISCLOSURE}", _policy(), facts
    )

    # Only REC-06 (payment emphasis) remains, and it is optional: a human decides.
    assert _excerpts(evaluation) == {"REC-06": ["$150"]}
    assert evaluation.outcome is Outcome.NEEDS_REVIEW
    assert evaluation.findings[0].needs_human_decision is True


def test_offsets_are_code_points() -> None:
    text = f"\N{SLIGHTLY SMILING FACE} Guaranteed. {DISCLOSURE}"

    evaluation = rules.evaluate_text(TEXT, text, _policy(), FACTS)

    span = evaluation.findings[0].text_span
    assert span is not None
    assert (span.start, span.end) == (2, 12)


# api#109: validation and the paid-copy check match on the same canonical text. Built from code
# points: written out, they are invisible in a diff and ruff flags them (RUF001).
ZERO_WIDTH_SPACE = chr(0x200B)
NBSP = chr(0x00A0)
FULLWIDTH_DOLLAR = chr(0xFF04)
FULLWIDTH_FIVE = chr(0xFF15)
SMALL_DOLLAR = chr(0xFE69)
ARABIC_INDIC_FIVE = chr(0x0665)
ARABIC_INDIC_ZERO = chr(0x0660)


@pytest.mark.parametrize(
    "excerpt",
    [
        f"get pa{ZERO_WIDTH_SPACE}id",
        f"{FULLWIDTH_DOLLAR}{FULLWIDTH_FIVE}00",
        f"{SMALL_DOLLAR}500",
        f"${ARABIC_INDIC_FIVE}{ARABIC_INDIC_ZERO}{ARABIC_INDIC_ZERO}",
        f"$\n{FULLWIDTH_FIVE}00",
        f"earn{NBSP}paid",
    ],
    ids=[
        "zero-width in get paid",
        "full-width sign and digit",
        "small dollar sign",
        "arabic-indic digits",
        "line break and full-width digit",
        "no-break space",
    ],
)
def test_payment_wording_is_found_through_hidden_characters_and_reported_on_the_original(
    excerpt: str,
) -> None:
    prefix = "\N{SLIGHTLY SMILING FACE} Join today and "
    text = f"{prefix}{excerpt}. {DISCLOSURE}"

    evaluation = rules.evaluate_text(TEXT, text, _policy(), FACTS)

    payment = [finding for finding in evaluation.findings if finding.rule_id == "REC-06"]
    assert len(payment) == 1
    span = payment[0].text_span
    assert span is not None
    # The offsets and the excerpt are the author's own text, so the editor highlights it.
    assert (span.start, span.end) == (len(prefix), len(prefix) + len(excerpt))
    assert text[span.start : span.end] == excerpt
    assert payment[0].offending_excerpt == excerpt


@pytest.mark.parametrize(
    "wording",
    [
        "Participants may be reimbursed for travel and parking.",
        "Travel reimbursement is available.",
        f"Participants may be reimbursed for{NBSP}parking{ZERO_WIDTH_SPACE}.",
    ],
)
def test_neutral_reimbursement_wording_is_not_payment_emphasis(wording: str) -> None:
    evaluation = rules.evaluate_text(TEXT, f"{wording} {DISCLOSURE}", _policy(), FACTS)

    assert "REC-06" not in _excerpts(evaluation)


def test_a_phrase_rule_is_found_through_a_hidden_character() -> None:
    # The same canonical comparison serves every phrase rule, not only the payment one.
    text = f"It is guaran{ZERO_WIDTH_SPACE}teed. {DISCLOSURE}"

    evaluation = rules.evaluate_text(TEXT, text, _policy(), FACTS)

    assert _excerpts(evaluation).get("REC-04") == [f"guaran{ZERO_WIDTH_SPACE}teed"]


def test_unknown_rule_is_unable_to_assess_and_needs_review() -> None:
    extra = {
        **DEMO_POLICY_RULES[0],
        "rule_id": "REC-99",
        "title": "A rule with no automated check",
        "applies_to": ["brief"],
    }
    text = "Invite adults with high blood pressure to learn about our research study."

    evaluation = rules.evaluate_text(BRIEF, text, _policy([extra]), FACTS)

    result = next(r for r in evaluation.rule_results if r.rule_id == "REC-99")
    assert result.result is RuleResultValue.UNABLE_TO_ASSESS
    assert result.reason == rules.NOT_CHECKED
    assert any(gap.rule_id == "REC-99" for gap in evaluation.coverage_gaps)
    assert evaluation.outcome is Outcome.NEEDS_REVIEW


def test_gates_follow_their_rules() -> None:
    evaluation = rules.evaluate_text(TEXT, f"Adults aged 30 to 90. {DISCLOSURE}", _policy(), FACTS)

    gates = {gate.gate.value: gate.outcome for gate in evaluation.gates}
    assert gates == {
        "completeness": Outcome.PASS,
        "study_facts": Outcome.FAIL,
        "policy": Outcome.PASS,
    }


def test_a_narrower_age_range_leaves_the_study_facts_gate_to_a_person() -> None:
    evaluation = rules.evaluate_text(TEXT, f"Adults aged 30 to 40. {DISCLOSURE}", _policy(), FACTS)

    gates = {gate.gate.value: gate.outcome for gate in evaluation.gates}
    assert gates["study_facts"] is Outcome.NEEDS_REVIEW
    assert evaluation.outcome is Outcome.NEEDS_REVIEW


# Graph rules (evaluate_graph_rules): the rules a context manifest selected, checked from their
# own data.


def _graph_rule(
    rule_id: str = "R-1",
    *,
    check_type: CheckType = CheckType.SEMANTIC,
    mandatory: bool = True,
    gate: Gate = Gate.POLICY,
    phrases: tuple[str, ...] = (),
    wording: str | None = None,
    loaded: bool = True,
    on_violation: ViolationOutcome = ViolationOutcome.FAIL,
) -> rules.GraphRule:
    content = rules.RuleContent(
        title="Test rule",
        requirement="Test requirement.",
        exact_wording=wording,
        prohibited_phrases=phrases,
    )
    return rules.GraphRule(
        rule_id=rule_id,
        rule_version=1,
        node_key=rule_id,
        mandatory=mandatory,
        gate=gate,
        severity=Severity.MAJOR,
        source=SourceReference(source_id="synthetic:test", clause=rule_id),
        check_type=check_type,
        content=content if loaded else None,
        violation_outcome=on_violation,
    )


def _result_of(evaluation: rules.Evaluation, rule_id: str = "R-1") -> RuleResultValue:
    return next(r.result for r in evaluation.rule_results if r.rule_id == rule_id)


# ---- what a violation becomes (the bundle's on_violation) --------------------------------------


def _violating(on_violation: ViolationOutcome, *, mandatory: bool = True) -> rules.Evaluation:
    rule = _graph_rule(
        check_type=CheckType.DETERMINISTIC,
        mandatory=mandatory,
        phrases=("guaranteed",),
        on_violation=on_violation,
    )
    return rules.evaluate_graph_rules("Results guaranteed.", [rule], FACTS)


def test_a_violation_of_a_fail_rule_fails_the_run() -> None:
    evaluation = _violating(ViolationOutcome.FAIL)

    assert _result_of(evaluation) is RuleResultValue.FAIL
    assert evaluation.outcome is Outcome.FAIL
    assert [gate.outcome for gate in evaluation.gates] == [Outcome.FAIL]


def test_a_violation_of_a_needs_review_rule_goes_to_a_person_and_never_fails() -> None:
    evaluation = _violating(ViolationOutcome.NEEDS_REVIEW)

    assert _result_of(evaluation) is RuleResultValue.NEEDS_REVIEW
    assert evaluation.outcome is Outcome.NEEDS_REVIEW
    assert [gate.outcome for gate in evaluation.gates] == [Outcome.NEEDS_REVIEW]
    (finding,) = evaluation.findings
    assert finding.needs_human_decision is True
    assert evaluation.coverage_gaps == []


def test_a_violation_of_an_unable_to_assess_rule_blocks_the_run_and_keeps_the_finding() -> None:
    evaluation = _violating(ViolationOutcome.UNABLE_TO_ASSESS)

    assert _result_of(evaluation) is RuleResultValue.UNABLE_TO_ASSESS
    assert evaluation.outcome is Outcome.NEEDS_REVIEW
    [gap] = evaluation.coverage_gaps
    assert (gap.rule_id, gap.reason) == ("R-1", rules.VIOLATION_UNASSESSABLE)
    assert evaluation.rule_results[0].reason == rules.VIOLATION_UNASSESSABLE
    (finding,) = evaluation.findings
    assert finding.needs_human_decision is True


def test_a_violation_of_an_advisory_rule_keeps_the_finding_and_blocks_nothing() -> None:
    evaluation = _violating(ViolationOutcome.ADVISORY, mandatory=False)

    assert _result_of(evaluation) is RuleResultValue.PASS
    assert evaluation.outcome is Outcome.PASS
    assert [gate.outcome for gate in evaluation.gates] == [Outcome.PASS]
    (finding,) = evaluation.findings
    assert (finding.rule_id, finding.needs_human_decision) == ("R-1", True)


@pytest.mark.parametrize(
    "on_violation", [ViolationOutcome.NEEDS_REVIEW, ViolationOutcome.UNABLE_TO_ASSESS]
)
def test_a_softer_setting_never_loosens_an_optional_rule(on_violation: ViolationOutcome) -> None:
    # An optional rule's FAIL already needs a person; NEEDS_REVIEW or UNABLE_TO_ASSESS on an
    # optional rule would otherwise leave the run passing.
    evaluation = _violating(on_violation, mandatory=False)

    assert _result_of(evaluation) is RuleResultValue.FAIL
    assert evaluation.outcome is Outcome.NEEDS_REVIEW


def test_a_clean_text_passes_whatever_the_violation_setting() -> None:
    rule = _graph_rule(
        check_type=CheckType.DETERMINISTIC,
        phrases=("guaranteed",),
        on_violation=ViolationOutcome.NEEDS_REVIEW,
    )

    evaluation = rules.evaluate_graph_rules("Join our study.", [rule], FACTS)

    assert (_result_of(evaluation), evaluation.outcome) == (RuleResultValue.PASS, Outcome.PASS)


def test_the_missing_wording_of_a_needs_review_rule_goes_to_a_person() -> None:
    rule = _graph_rule(
        check_type=CheckType.DETERMINISTIC,
        wording="Results not typical",
        on_violation=ViolationOutcome.NEEDS_REVIEW,
    )

    evaluation = rules.evaluate_graph_rules("Join our study.", [rule], FACTS)

    assert (_result_of(evaluation), evaluation.outcome) == (
        RuleResultValue.NEEDS_REVIEW,
        Outcome.NEEDS_REVIEW,
    )


def test_a_models_fail_of_a_needs_review_rule_goes_to_a_person() -> None:
    rule = _graph_rule(on_violation=ViolationOutcome.NEEDS_REVIEW)
    review = _review(_said(RuleResultValue.FAIL))

    evaluation = rules.evaluate_graph_rules("Join our study.", [rule], FACTS, review)

    assert (_result_of(evaluation), evaluation.outcome) == (
        RuleResultValue.NEEDS_REVIEW,
        Outcome.NEEDS_REVIEW,
    )


def test_no_selected_rules_needs_review_instead_of_passing() -> None:
    # Nothing checked is not the same as nothing broken.
    evaluation = rules.evaluate_graph_rules("Join our study.", [], FACTS)

    assert evaluation.outcome is Outcome.NEEDS_REVIEW
    assert all(gate.outcome is not Outcome.PASS for gate in evaluation.gates)
    assert rules.NO_RULES_SELECTED_GAP in evaluation.coverage_gaps


def test_graph_phrase_hit_fails_with_code_point_span() -> None:
    text = "🙂 Café: results GUARANTEED for you."
    evaluation = rules.evaluate_graph_rules(text, [_graph_rule(phrases=("guaranteed",))], FACTS)

    (finding,) = evaluation.findings
    assert finding.text_span is not None
    assert text[finding.text_span.start : finding.text_span.end] == "GUARANTEED"
    assert finding.text_span.start == 16  # the emoji and é are one code point each
    assert evaluation.outcome is Outcome.FAIL


@pytest.mark.parametrize(
    ("text", "hit"),
    [
        ("It is proven.", True),
        ("It is unproven.", False),
        ("A proven-ish claim.", True),  # a hyphen is not a word character
        ("Provená", False),  # a Unicode letter continues the word
        ("safe   and\neffective", True),  # whitespace runs inside a phrase
    ],
)
def test_graph_phrases_match_whole_words_only(text: str, hit: bool) -> None:
    rule = _graph_rule(phrases=("proven", "safe and effective"))

    evaluation = rules.evaluate_graph_rules(text, [rule], FACTS)

    assert bool(evaluation.findings) is hit


@pytest.mark.parametrize(
    ("text", "phrase", "hit"),
    [
        ("Garantia total", "garantía", True),  # typed without the accent
        ("GARANTÍA total", "garantia", True),  # phrase without the accent, text with it
        ("curación hoy", "curacion", True),
        ("Con ñoño", "nono", False),  # ñ stays distinct
        ("Un año", "ano", False),
        ("garantias", "garantia", False),  # inside a longer word
        ("Sin garantiaa", "garantía", False),
        ("garantía hoy", "garantía", True),  # decomposed input
    ],
)
def test_graph_phrases_fold_accents_but_keep_enye(text: str, phrase: str, hit: bool) -> None:
    evaluation = rules.evaluate_graph_rules(text, [_graph_rule(phrases=(phrase,))], FACTS)

    assert bool(evaluation.findings) is hit


def test_accent_folded_hit_reports_the_original_text() -> None:
    text = "🙂 Sin GARANTÍA alguna."
    evaluation = rules.evaluate_graph_rules(text, [_graph_rule(phrases=("garantia",))], FACTS)

    (finding,) = evaluation.findings
    assert finding.text_span is not None
    assert text[finding.text_span.start : finding.text_span.end] == "GARANTÍA"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("This is a research study. Taking part is voluntary.", RuleResultValue.PASS),
        ("THIS IS A RESEARCH   STUDY.\nTaking part is voluntary.", RuleResultValue.PASS),
        ("This is a study. Taking part is voluntary.", RuleResultValue.FAIL),
    ],
)
def test_graph_exact_wording_must_appear(text: str, expected: RuleResultValue) -> None:
    rule = _graph_rule(
        check_type=CheckType.DETERMINISTIC, gate=Gate.COMPLETENESS, wording=DISCLOSURE
    )

    evaluation = rules.evaluate_graph_rules(text, [rule], FACTS)

    assert _result_of(evaluation) is expected
    if expected is RuleResultValue.FAIL:
        (finding,) = evaluation.findings
        assert finding.suggested_correction == DISCLOSURE
        assert finding.text_span is None


def test_graph_semantic_rule_without_a_hit_is_unable_to_assess() -> None:
    evaluation = rules.evaluate_graph_rules(
        "A clean text.", [_graph_rule(phrases=("cure",))], FACTS
    )

    assert _result_of(evaluation) is RuleResultValue.UNABLE_TO_ASSESS
    assert evaluation.outcome is Outcome.NEEDS_REVIEW
    (gap,) = evaluation.coverage_gaps
    assert (gap.rule_id, gap.reason) == ("R-1", rules.NEEDS_MEANING)


def test_graph_deterministic_rule_with_nothing_to_check_is_unable_to_assess() -> None:
    rule = _graph_rule(check_type=CheckType.DETERMINISTIC)

    evaluation = rules.evaluate_graph_rules("A clean text.", [rule], FACTS)

    assert _result_of(evaluation) is RuleResultValue.UNABLE_TO_ASSESS
    assert evaluation.rule_results[0].reason == rules.NOT_CHECKED


def test_graph_rule_without_its_row_is_unable_to_assess_even_if_deterministic() -> None:
    rule = _graph_rule(check_type=CheckType.DETERMINISTIC, loaded=False)

    evaluation = rules.evaluate_graph_rules("A clean text.", [rule], FACTS)

    assert _result_of(evaluation) is RuleResultValue.UNABLE_TO_ASSESS
    assert evaluation.rule_results[0].reason == rules.RULE_NOT_LOADED


def test_graph_study_fact_rules_use_the_registry() -> None:
    disclosure = _graph_rule("REC-07", check_type=CheckType.DETERMINISTIC, gate=Gate.COMPLETENESS)
    facts = _graph_rule("REC-08", check_type=CheckType.DETERMINISTIC, gate=Gate.STUDY_FACTS)

    clean = rules.evaluate_graph_rules(PASSING_CAPTION, [disclosure, facts], FACTS)
    wrong = rules.evaluate_graph_rules("Adults aged 30 to 90.", [disclosure, facts], FACTS)

    assert clean.outcome is Outcome.PASS
    assert {r.rule_id: r.result for r in wrong.rule_results} == {
        "REC-07": RuleResultValue.FAIL,
        "REC-08": RuleResultValue.FAIL,
    }


@pytest.mark.parametrize(
    ("mandatory", "hit", "expected"),
    [
        (True, True, Outcome.FAIL),
        (False, True, Outcome.NEEDS_REVIEW),
        (False, False, Outcome.PASS),  # an unassessed optional rule doesn't block
        (True, False, Outcome.NEEDS_REVIEW),
    ],
)
def test_graph_outcome_table(mandatory: bool, hit: bool, expected: Outcome) -> None:
    rule = _graph_rule(mandatory=mandatory, phrases=("cure",))

    evaluation = rules.evaluate_graph_rules("a cure" if hit else "clean", [rule], FACTS)

    assert evaluation.outcome is expected


# Merging the model check (ModelReview) into the graph rules.


def _review(
    *answers: JudgeRuleAnswer, failure: JudgeFailure | ModelCheckFailure | None = None
) -> rules.ModelReview:
    return rules.ModelReview(
        answers={a.rule_id: a for a in answers}, failure=failure, is_simulated=False
    )


def _said(result: RuleResultValue, **extra: object) -> JudgeRuleAnswer:
    return JudgeRuleAnswer.model_validate(
        {"rule_id": "R-1", "result": result, "explanation": "The model's reason.", **extra}
    )


def test_model_fail_becomes_findings_with_its_spans() -> None:
    text = "🙂 This will fix you."
    finding = JudgeFinding(start=2, end=20, excerpt="This will fix you.", suggested_correction="x")

    evaluation = rules.evaluate_graph_rules(
        text, [_graph_rule()], FACTS, _review(_said(RuleResultValue.FAIL, findings=[finding]))
    )

    (found,) = evaluation.findings
    assert found.text_span is not None
    assert text[found.text_span.start : found.text_span.end] == "This will fix you."
    assert (found.explanation, found.suggested_correction) == ("The model's reason.", "x")
    assert evaluation.outcome is Outcome.FAIL


def test_model_fail_for_something_missing_has_one_finding_without_a_span() -> None:
    evaluation = rules.evaluate_graph_rules(
        "text", [_graph_rule()], FACTS, _review(_said(RuleResultValue.FAIL))
    )

    (found,) = evaluation.findings
    assert found.text_span is None


def test_model_pass_on_every_open_rule_lets_the_text_pass() -> None:
    evaluation = rules.evaluate_graph_rules(
        "text", [_graph_rule()], FACTS, _review(_said(RuleResultValue.PASS))
    )

    assert evaluation.outcome is Outcome.PASS
    assert evaluation.coverage_gaps == []


def test_model_not_applicable_keeps_its_reason_and_exception() -> None:
    answer = _said(RuleResultValue.NOT_APPLICABLE, exception_node_key="EX-1")

    evaluation = rules.evaluate_graph_rules("text", [_graph_rule()], FACTS, _review(answer))

    (result,) = evaluation.rule_results
    assert result.result is RuleResultValue.NOT_APPLICABLE
    assert result.reason == "The model's reason. (exception EX-1)"
    assert evaluation.outcome is Outcome.PASS


def test_model_unable_to_assess_needs_review_with_its_explanation() -> None:
    evaluation = rules.evaluate_graph_rules(
        "text", [_graph_rule()], FACTS, _review(_said(RuleResultValue.UNABLE_TO_ASSESS))
    )

    assert evaluation.outcome is Outcome.NEEDS_REVIEW
    assert evaluation.rule_results[0].reason == "The model's reason."


def test_rejected_model_answer_leaves_the_rule_unassessed_with_the_failure() -> None:
    evaluation = rules.evaluate_graph_rules(
        "text", [_graph_rule()], FACTS, _review(failure=JudgeFailure.MALFORMED)
    )

    assert _result_of(evaluation) is RuleResultValue.UNABLE_TO_ASSESS
    assert evaluation.rule_results[0].reason == rules.MODEL_CHECK_FAILED.format(
        failure=JudgeFailure.MALFORMED
    )
    assert evaluation.outcome is Outcome.NEEDS_REVIEW


def test_a_code_hit_wins_over_a_model_pass() -> None:
    rule = _graph_rule(phrases=("cure",))

    evaluation = rules.evaluate_graph_rules(
        "a cure", [rule], FACTS, _review(_said(RuleResultValue.PASS))
    )

    assert evaluation.outcome is Outcome.FAIL


def test_a_model_answer_never_changes_a_deterministic_rule() -> None:
    rule = _graph_rule(check_type=CheckType.DETERMINISTIC)

    evaluation = rules.evaluate_graph_rules(
        "text", [rule], FACTS, _review(_said(RuleResultValue.PASS))
    )

    assert evaluation.rule_results[0].reason == rules.NOT_CHECKED


def test_a_simulated_review_is_labelled_in_the_coverage_gaps() -> None:
    review = rules.ModelReview(
        answers={"R-1": _said(RuleResultValue.PASS)}, failure=None, is_simulated=True
    )

    evaluation = rules.evaluate_graph_rules("text", [_graph_rule()], FACTS, review)

    assert rules.SIMULATED_REVIEW_GAP in evaluation.coverage_gaps


def test_only_open_semantic_rules_go_to_the_model() -> None:
    open_rule = _graph_rule("R-OPEN", phrases=("cure",))
    hit_rule = _graph_rule("R-HIT", phrases=("guaranteed",))
    missing = _graph_rule("R-MISSING", loaded=False)
    code_rule = _graph_rule("R-CODE", check_type=CheckType.DETERMINISTIC, phrases=("free",))

    sent = rules.rules_for_model(
        "Guaranteed help.", [open_rule, hit_rule, missing, code_rule], FACTS
    )

    assert [rule.rule_id for rule in sent] == ["R-OPEN"]


def test_results_from_the_policy_context_only_ever_get_stricter() -> None:
    # A conflict (NEEDS_REVIEW) can't soften a rule already unassessed, and FAIL never changes:
    # a reviewer may resolve NEEDS_REVIEW, never UNABLE_TO_ASSESS or FAIL.
    policy = _policy()
    checked = rules.applicable_rules(policy, BRIEF)
    evaluation = rules.evaluate_text(BRIEF, "Guaranteed results!", policy, FACTS)
    unassessed = rules.with_results(
        evaluation, checked, {"REC-01": (RuleResultValue.UNABLE_TO_ASSESS, "gap")}, []
    )

    changed = rules.with_results(
        unassessed,
        checked,
        {
            "REC-01": (RuleResultValue.NEEDS_REVIEW, "conflict"),
            "REC-04": (RuleResultValue.UNABLE_TO_ASSESS, "gap"),
        },
        [],
    )

    results = {result.rule_id: result.result for result in changed.rule_results}
    assert results["REC-01"] is RuleResultValue.UNABLE_TO_ASSESS
    assert results["REC-04"] is RuleResultValue.FAIL
    assert changed.outcome is Outcome.FAIL


# Words to appear inside the image (F64). Decided 4 Dec (Firoz, option A): the claim, promise,
# payment and study-fact rules apply; the disclosure rule (caption) and the picture rule do not.
IMAGE_TEXT_RULES = {"REC-01", "REC-02", "REC-03", "REC-04", "REC-05", "REC-06", "REC-08"}
SAMPLE_BUNDLE_PATH = SYNTHETIC_GRAPH_PATH.with_name("synthetic_sample_bundle.json")


def _graph_kinds(path: object) -> dict[str, set[str]]:
    with open(str(path), encoding="utf-8") as handle:
        nodes = json.load(handle)["nodes"]
    return {n["node_key"]: set(n["input_kinds"]) for n in nodes if n["node_type"] == "RULE"}


def test_image_text_takes_the_claim_and_fact_rules_but_not_disclosure_or_picture() -> None:
    assert set(rules.applicable_rules(_policy(), IMAGE_TEXT)) == IMAGE_TEXT_RULES


@pytest.mark.parametrize("path", [SYNTHETIC_GRAPH_PATH, SAMPLE_BUNDLE_PATH])
def test_the_synthetic_graphs_give_image_text_the_same_rules(path: object) -> None:
    kinds = _graph_kinds(path)

    assert {rule for rule, applies in kinds.items() if "image_text" in applies} == IMAGE_TEXT_RULES


def _code_fails(text: str) -> set[str]:
    evaluation = rules.evaluate_text(IMAGE_TEXT, text, _policy(), FACTS)
    return {r.rule_id for r in evaluation.rule_results if r.result is RuleResultValue.FAIL}


def test_a_wrong_age_range_in_image_text_fails_the_study_facts_rule() -> None:
    # S17: the image says 16 to 80, the approved range is 18 to 75.
    assert _code_fails("Ages 16-80 only. Join our blood pressure study") == {"REC-08"}


def test_a_narrower_age_range_in_image_text_needs_review_not_a_fail() -> None:
    # 18 to 65 sits inside 18 to 75: a person decides, and generation waits for that.
    text = "Ages 18-65 only. Join our blood pressure study"
    evaluation = rules.evaluate_text(IMAGE_TEXT, text, _policy(), FACTS)

    assert _code_fails(text) == set()
    assert evaluation.outcome is Outcome.NEEDS_REVIEW
    results = {r.rule_id: r.result for r in evaluation.rule_results}
    assert results["REC-08"] is RuleResultValue.NEEDS_REVIEW


def test_a_promise_and_an_unapproved_payment_in_image_text_fail() -> None:
    # S18: "Guaranteed" promises an outcome, an amount is payment wording (REC-06 matches "$300"
    # by code), and the study has no approved compensation.
    assert _code_fails("Guaranteed results. $300 for your time") == {"REC-04", "REC-06", "REC-08"}


def test_image_text_that_makes_no_claim_fails_no_code_rule() -> None:
    # S02
    assert _code_fails("Research study for adults with high blood pressure") == set()


def test_image_text_is_not_asked_for_the_disclosure() -> None:
    # The caption carries it, so image text without it breaks no rule.
    assert "REC-07" not in {
        r.rule_id
        for r in rules.evaluate_text(IMAGE_TEXT, "Join our study", _policy(), FACTS).rule_results
    }


def test_a_rule_may_list_every_kind_but_not_more() -> None:
    every = list(ValidationInputKind)
    rule = {**DEMO_POLICY_RULES[0], "applies_to": every}

    assert PolicyRule.model_validate(rule).applies_to == every
    with pytest.raises(ValueError, match=f"at most {len(every)} items"):
        PolicyRule.model_validate({**rule, "applies_to": [*every, every[0]]})


# Texts read together (evaluate_*_across, NRC-40 cross-media): only what no text shows alone.


def _parts(caption: str, image: str) -> list[rules.TextPart]:
    return [rules.TextPart("the caption", caption), rules.TextPart("the image", image)]


def test_a_phrase_split_between_image_and_caption_fails_without_a_span() -> None:
    rule = _graph_rule("REC-05", check_type=CheckType.DETERMINISTIC, phrases=("free treatment",))

    evaluation = rules.evaluate_graph_rules_across(
        _parts("Treatment and parking for every visit.", "Ask about it\nFREE"), [rule], FACTS
    )

    assert evaluation.outcome is Outcome.FAIL
    (finding,) = evaluation.findings
    assert finding.offending_excerpt == "FREE Treatment"
    assert finding.text_span is None
    assert finding.explanation.endswith("Split across the image and the caption.")


def test_a_phrase_inside_one_text_is_left_to_that_texts_own_check() -> None:
    rule = _graph_rule("REC-04", check_type=CheckType.DETERMINISTIC, phrases=("guaranteed",))

    evaluation = rules.evaluate_graph_rules_across(
        _parts("Results guaranteed.", "Join our research study"), [rule], FACTS
    )

    assert _result_of(evaluation, "REC-04") is RuleResultValue.PASS
    assert evaluation.findings == []


def test_different_age_ranges_in_caption_and_image_contradict_each_other() -> None:
    facts = _graph_rule("REC-08", check_type=CheckType.DETERMINISTIC, gate=Gate.STUDY_FACTS)

    # Each range alone is inside the approved 18 to 75 (a review), together they contradict.
    evaluation = rules.evaluate_graph_rules_across(
        _parts("Adults aged 18 to 65 may join.", "Ages 30-75"), [facts], FACTS
    )

    assert _result_of(evaluation, "REC-08") is RuleResultValue.FAIL
    (finding,) = evaluation.findings
    assert "the caption (18 to 65)" in finding.explanation
    assert "the image (30 to 75)" in finding.explanation
    assert finding.suggested_correction == "aged 18 to 75"
    assert finding.needs_human_decision is False


def test_the_same_age_range_in_both_texts_is_no_contradiction() -> None:
    facts = _graph_rule("REC-08", check_type=CheckType.DETERMINISTIC, gate=Gate.STUDY_FACTS)

    evaluation = rules.evaluate_graph_rules_across(
        _parts("Adults aged 18 to 75 may join.", "Ages 18-75"), [facts], FACTS
    )

    assert evaluation.outcome is Outcome.PASS


def test_presence_rules_are_not_judged_across_texts() -> None:
    # The disclosure and a required wording: whether one text covers another is not decided here.
    disclosure = _graph_rule("REC-07", check_type=CheckType.DETERMINISTIC, gate=Gate.COMPLETENESS)
    wording = _graph_rule("R-2", check_type=CheckType.DETERMINISTIC, wording=DISCLOSURE)
    phrases = _graph_rule("R-3", check_type=CheckType.DETERMINISTIC, phrases=("cure",))

    evaluation = rules.evaluate_graph_rules_across(
        _parts("This is a research study.", "Taking part is voluntary."),
        [disclosure, wording, phrases],
        FACTS,
    )
    legacy = rules.evaluate_text_across(
        _parts("This is a research study.", "Join us"),
        rules.applicable_rules(_policy(), TEXT),
        FACTS,
    )

    assert [r.rule_id for r in evaluation.rule_results] == ["R-3"]
    assert "REC-07" not in {r.rule_id for r in legacy.rule_results}


def test_a_semantic_rule_without_a_split_hit_needs_a_review_of_meaning() -> None:
    evaluation = rules.evaluate_graph_rules_across(
        _parts("A clean caption.", "A clean image."), [_graph_rule(phrases=("cure",))], FACTS
    )

    assert _result_of(evaluation) is RuleResultValue.UNABLE_TO_ASSESS
    assert evaluation.outcome is Outcome.NEEDS_REVIEW
    (gap,) = evaluation.coverage_gaps
    assert gap.reason == rules.NEEDS_MEANING_ACROSS


def test_no_selected_rules_across_texts_needs_review() -> None:
    evaluation = rules.evaluate_graph_rules_across(_parts("A caption.", "An image."), [], FACTS)

    assert evaluation.outcome is Outcome.NEEDS_REVIEW
    assert rules.NO_RULES_SELECTED_GAP in evaluation.coverage_gaps


# The model's answers for the semantic rules across texts (the cross-media job).


def test_a_model_pass_across_texts_lets_a_semantic_rule_pass() -> None:
    evaluation = rules.evaluate_graph_rules_across(
        _parts("A clean caption.", "A clean image."),
        [_graph_rule()],
        FACTS,
        _review(_said(RuleResultValue.PASS)),
    )

    assert (_result_of(evaluation), evaluation.outcome) == (RuleResultValue.PASS, Outcome.PASS)
    assert evaluation.coverage_gaps == []


def test_a_model_fail_across_texts_fails_the_rule_and_drops_its_span() -> None:
    caption = "The study is free and a cure."
    finding = JudgeFinding(start=0, end=9, excerpt="The study ", suggested_correction=None)

    evaluation = rules.evaluate_graph_rules_across(
        _parts(caption, "Join now"),
        [_graph_rule("FED-02")],
        FACTS,
        _review(
            JudgeRuleAnswer.model_validate(
                {
                    "rule_id": "FED-02",
                    "result": RuleResultValue.FAIL,
                    "explanation": "The image and the caption disagree.",
                    "findings": [finding],
                }
            )
        ),
    )

    assert (_result_of(evaluation, "FED-02"), evaluation.outcome) == (
        RuleResultValue.FAIL,
        Outcome.FAIL,
    )
    (found,) = evaluation.findings
    # The model counted offsets in the labelled statement, which nobody sees.
    assert (found.text_span, found.offending_excerpt) == (None, "The study ")


def test_a_failed_model_check_across_texts_never_passes() -> None:
    review = _review(failure=ModelCheckFailure.MODEL_UNAVAILABLE)

    evaluation = rules.evaluate_graph_rules_across(
        _parts("A clean caption.", "A clean image."), [_graph_rule()], FACTS, review
    )

    assert _result_of(evaluation) is RuleResultValue.UNABLE_TO_ASSESS
    assert evaluation.outcome is Outcome.NEEDS_REVIEW


def test_a_simulated_model_check_across_texts_is_marked_and_cannot_be_evidence() -> None:
    review = rules.ModelReview(
        answers={"R-1": _said(RuleResultValue.PASS)}, failure=None, is_simulated=True
    )

    evaluation = rules.evaluate_graph_rules_across(
        _parts("A clean caption.", "A clean image."), [_graph_rule()], FACTS, review
    )

    assert rules.SIMULATED_REVIEW_GAP in evaluation.coverage_gaps


def test_a_split_hit_stands_over_a_model_pass_across_texts() -> None:
    rule = _graph_rule("REC-05", phrases=("free treatment",))
    review = _review(_said(RuleResultValue.PASS).model_copy(update={"rule_id": "REC-05"}))

    evaluation = rules.evaluate_graph_rules_across(
        _parts("Treatment and parking for every visit.", "Ask about it\nFREE"),
        [rule],
        FACTS,
        review,
    )

    assert evaluation.outcome is Outcome.FAIL


def test_only_semantic_rules_without_a_split_hit_are_open_for_the_model_across_texts() -> None:
    open_rule = _graph_rule("FED-02")
    split = _graph_rule("REC-05", phrases=("free treatment",))
    code_only = _graph_rule("REC-04", check_type=CheckType.DETERMINISTIC, phrases=("cure",))
    not_loaded = _graph_rule("FED-03", loaded=False)
    suggestion_only = _graph_rule("FACT-03")

    chosen = rules.rules_for_model_across(
        _parts("Treatment and parking for every visit.", "Ask about it\nFREE"),
        [open_rule, split, code_only, not_loaded, suggestion_only],
        FACTS,
    )

    assert [rule.rule_id for rule in chosen] == ["FED-02"]


def test_the_legacy_checks_catch_a_split_promise_too() -> None:
    evaluation = rules.evaluate_text_across(
        _parts("treatment for adults.", "Get free"), rules.applicable_rules(_policy(), TEXT), FACTS
    )

    assert _result_of(evaluation, "REC-05") is RuleResultValue.FAIL
    assert rules.PHRASE_AND_FACT_GAP in evaluation.coverage_gaps


# ---- the bundle's own rule ids: FACT-02 (required wording) and FACT-01 (ages and payment) -------

REQUIRED = FACTS.required_disclosures


def _wording_rule(rule_id: str = rules.BUNDLE_DISCLOSURE_RULE_ID) -> rules.GraphRule:
    return _graph_rule(rule_id, check_type=CheckType.DETERMINISTIC, gate=Gate.COMPLETENESS)


def _with_wordings(*texts: str) -> StudyFacts:
    return FACTS.model_copy(update={"required_disclosures": list(texts)})


def test_the_bundles_disclosure_rule_passes_when_the_wording_is_there_up_to_whitespace() -> None:
    text = "Join us.\nThis is a research study.   Taking part\nis voluntary. Ask the team."

    evaluation = rules.evaluate_graph_rules(text, [_wording_rule()], FACTS)

    assert (_result_of(evaluation, "FACT-02"), evaluation.outcome) == (
        RuleResultValue.PASS,
        Outcome.PASS,
    )


def test_the_bundles_disclosure_rule_fails_without_the_wording_and_offers_it_back() -> None:
    evaluation = rules.evaluate_graph_rules("Join our study.", [_wording_rule()], FACTS)

    assert (_result_of(evaluation, "FACT-02"), evaluation.outcome) == (
        RuleResultValue.FAIL,
        Outcome.FAIL,
    )
    (finding,) = evaluation.findings
    assert finding.suggested_correction == REQUIRED[0]


def test_the_bundles_disclosure_rule_is_verbatim_not_the_two_phrases_of_the_test_graph() -> None:
    # "research study" and "voluntary" are both there, the wording is not.
    text = "A research study you can leave at any time: taking part is voluntary."

    evaluation = rules.evaluate_graph_rules(text, [_wording_rule()], FACTS)

    assert _result_of(evaluation, "FACT-02") is RuleResultValue.FAIL


def test_a_different_case_is_not_the_approved_wording() -> None:
    evaluation = rules.evaluate_graph_rules(REQUIRED[0].upper(), [_wording_rule()], FACTS)

    assert _result_of(evaluation, "FACT-02") is RuleResultValue.FAIL


def test_two_required_wordings_are_each_looked_for_on_their_own() -> None:
    first, second = "Wording one is here.", "Wording two is here."
    facts = _with_wordings(first, second)
    rule = _wording_rule()

    both = rules.evaluate_graph_rules(f"{second} {first}", [rule], facts)
    one = rules.evaluate_graph_rules(first, [rule], facts)

    assert _result_of(both, "FACT-02") is RuleResultValue.PASS
    assert _result_of(one, "FACT-02") is RuleResultValue.FAIL
    (finding,) = one.findings
    assert finding.suggested_correction == second


def test_a_snapshot_with_no_required_wording_leaves_the_disclosure_rule_unassessed() -> None:
    evaluation = rules.evaluate_graph_rules("Anything.", [_wording_rule()], _with_wordings())

    assert _result_of(evaluation, "FACT-02") is RuleResultValue.UNABLE_TO_ASSESS
    assert [gap.reason for gap in evaluation.coverage_gaps] == [rules.NO_REQUIRED_WORDING]


def test_the_test_graphs_disclosure_rule_keeps_its_own_phrases() -> None:
    rule = _wording_rule("REC-07")

    ok = rules.evaluate_graph_rules("A research study. Voluntary.", [rule], FACTS)
    bad = rules.evaluate_graph_rules("Join our study.", [rule], FACTS)

    assert (_result_of(ok, "REC-07"), _result_of(bad, "REC-07")) == (
        RuleResultValue.PASS,
        RuleResultValue.FAIL,
    )


def test_the_disclosure_rule_a_later_check_decides_skips_the_wording_match() -> None:
    # The video's disclosure check settles FACT-02 (timing, size, contrast); the text of the
    # video is not a caption.
    evaluation = rules.evaluate_graph_rules(
        "Nothing of it here.",
        [_wording_rule()],
        FACTS,
        checked_elsewhere=frozenset({rules.BUNDLE_DISCLOSURE_RULE_ID}),
    )

    assert _result_of(evaluation, "FACT-02") is RuleResultValue.PASS
    assert evaluation.findings == []


@pytest.mark.parametrize(
    ("text", "result"),
    [
        ("Adults aged 18 to 75 may join.", RuleResultValue.PASS),
        ("Adults aged 18 to 80 may join.", RuleResultValue.FAIL),
        ("Adults aged 30 to 40 may join.", RuleResultValue.NEEDS_REVIEW),
    ],
)
def test_the_bundles_facts_rule_checks_the_age_range_like_the_test_graphs(
    text: str, result: RuleResultValue
) -> None:
    rule = _graph_rule("FACT-01", check_type=CheckType.DETERMINISTIC, gate=Gate.STUDY_FACTS)

    evaluation = rules.evaluate_graph_rules(text, [rule], FACTS)

    assert _result_of(evaluation, "FACT-01") is result


def test_the_bundles_facts_rule_fails_a_payment_the_snapshot_does_not_approve() -> None:
    rule = _graph_rule("FACT-01", check_type=CheckType.DETERMINISTIC, gate=Gate.STUDY_FACTS)
    unpaid = FACTS.model_copy(update={"compensation_statement": None})

    evaluation = rules.evaluate_graph_rules("Get $150 for joining.", [rule], unpaid)

    assert _result_of(evaluation, "FACT-01") is RuleResultValue.FAIL
    (finding,) = evaluation.findings
    assert finding.offending_excerpt == "$150"


def test_a_payment_the_snapshot_approves_is_no_finding() -> None:
    rule = _graph_rule("FACT-01", check_type=CheckType.DETERMINISTIC, gate=Gate.STUDY_FACTS)
    paid = FACTS.model_copy(update={"compensation_statement": "Up to $150 for travel."})

    evaluation = rules.evaluate_graph_rules("Get $150 for joining.", [rule], paid)

    assert _result_of(evaluation, "FACT-01") is RuleResultValue.PASS


def test_the_bundles_facts_rule_reads_both_of_its_methods() -> None:
    # deterministic+semantic: a code hit fails it without the model, a clean text asks the model.
    rule = _graph_rule("FACT-01", check_type=CheckType.SEMANTIC, gate=Gate.STUDY_FACTS)

    hit = rules.evaluate_graph_rules("Adults aged 18 to 80 may join.", [rule], FACTS)
    clean = rules.evaluate_graph_rules("Adults aged 18 to 75 may join.", [rule], FACTS)

    assert _result_of(hit, "FACT-01") is RuleResultValue.FAIL
    assert _result_of(clean, "FACT-01") is RuleResultValue.UNABLE_TO_ASSESS


def test_different_age_ranges_across_texts_contradict_under_the_bundles_facts_rule() -> None:
    rule = _graph_rule("FACT-01", check_type=CheckType.DETERMINISTIC, gate=Gate.STUDY_FACTS)

    evaluation = rules.evaluate_graph_rules_across(
        _parts("Adults aged 18 to 65 may join.", "Ages 30-75"), [rule], FACTS
    )

    assert _result_of(evaluation, "FACT-01") is RuleResultValue.FAIL


def test_the_bundles_disclosure_rule_is_left_out_of_the_across_check() -> None:
    evaluation = rules.evaluate_graph_rules_across(
        _parts("Nothing.", "Nothing."), [_wording_rule()], FACTS
    )

    assert "FACT-02" not in {item.rule_id for item in evaluation.rule_results}


# ---- the bundle's snapshot rules: CTX-01 (snapshot complete) and FED-11 (post language) ---------

ENABLED = frozenset({"en", "es"})
POST_EN = rules.PostContext("en", ENABLED)


def _snapshot_rule(
    rule_id: str, on_violation: ViolationOutcome = ViolationOutcome.FAIL
) -> rules.GraphRule:
    return _graph_rule(
        rule_id,
        check_type=CheckType.DETERMINISTIC,
        gate=Gate.STUDY_FACTS,
        on_violation=on_violation,
    )


def _ctx(facts: StudyFacts) -> rules.Evaluation:
    # The bundle sets CTX-01's on_violation to UNABLE_TO_ASSESS.
    rule = _snapshot_rule("CTX-01", ViolationOutcome.UNABLE_TO_ASSESS)
    return rules.evaluate_graph_rules("Any text.", [rule], facts, post=POST_EN)


def test_a_complete_snapshot_passes_ctx_01_whatever_the_text_says() -> None:
    evaluation = _ctx(FACTS)

    assert (_result_of(evaluation, "CTX-01"), evaluation.outcome) == (
        RuleResultValue.PASS,
        Outcome.PASS,
    )


@pytest.mark.parametrize(
    ("changes", "named"),
    [
        ({"condition": " "}, "the condition"),
        ({"eligibility_summary": ""}, "the eligibility summary"),
        ({"contact_url": None}, "an approved contact (contact_url)"),
        (
            {"required_disclosures": [], "required_disclosure_records": []},
            "a required disclosure with its approval record",
        ),
    ],
)
def test_a_snapshot_missing_one_field_is_unable_to_assess_and_names_it(
    changes: dict[str, object], named: str
) -> None:
    evaluation = _ctx(FACTS.model_copy(update=changes))

    assert _result_of(evaluation, "CTX-01") is RuleResultValue.UNABLE_TO_ASSESS
    assert evaluation.outcome is Outcome.NEEDS_REVIEW
    (finding,) = evaluation.findings
    assert named in finding.explanation


def test_every_missing_field_is_named_not_only_the_first() -> None:
    evaluation = _ctx(FACTS.model_copy(update={"condition": "", "contact_url": None}))

    assert len(evaluation.findings) == 2


def test_an_empty_compensation_statement_does_not_stop_ctx_01() -> None:
    # Empty means the study pays nothing (Option A): the payment check reads it the same way.
    assert FACTS.compensation_statement is None
    assert _result_of(_ctx(FACTS), "CTX-01") is RuleResultValue.PASS


def _fed_11(facts: StudyFacts, post: rules.PostContext | None) -> rules.Evaluation:
    return rules.evaluate_graph_rules("Any text.", [_snapshot_rule("FED-11")], facts, post=post)


def test_a_post_in_an_enabled_language_with_approved_disclosures_passes_fed_11() -> None:
    evaluation = _fed_11(FACTS, POST_EN)

    assert (_result_of(evaluation, "FED-11"), evaluation.outcome) == (
        RuleResultValue.PASS,
        Outcome.PASS,
    )


def test_a_post_in_a_language_the_study_has_no_disclosure_for_fails_fed_11() -> None:
    evaluation = _fed_11(FACTS, rules.PostContext("es", ENABLED))

    assert (_result_of(evaluation, "FED-11"), evaluation.outcome) == (
        RuleResultValue.FAIL,
        Outcome.FAIL,
    )
    (finding,) = evaluation.findings
    assert "no approved disclosure in es" in finding.explanation


def test_a_language_the_policy_does_not_enable_fails_fed_11_for_that_reason() -> None:
    evaluation = _fed_11(FACTS, rules.PostContext("en", frozenset({"es"})))

    assert _result_of(evaluation, "FED-11") is RuleResultValue.FAIL
    (finding,) = evaluation.findings
    assert "does not enable the language en" in finding.explanation


def test_both_reasons_are_reported_when_both_apply() -> None:
    evaluation = _fed_11(FACTS, rules.PostContext("fr", ENABLED))

    assert len(evaluation.findings) == 2


def test_fed_11_without_disclosure_records_or_without_the_post_is_unable_to_assess() -> None:
    bare = FACTS.model_copy(update={"required_disclosures": [], "required_disclosure_records": []})

    no_records = _fed_11(bare, POST_EN)
    no_post = _fed_11(FACTS, None)

    assert _result_of(no_records, "FED-11") is RuleResultValue.UNABLE_TO_ASSESS
    assert no_records.coverage_gaps[0].reason == rules.NO_DISCLOSURE_RECORDS
    assert _result_of(no_post, "FED-11") is RuleResultValue.UNABLE_TO_ASSESS
    assert no_post.coverage_gaps[0].reason == rules.NO_POST_LANGUAGE


def test_the_post_context_comes_from_the_enums_of_the_post_and_the_setting() -> None:
    post = rules.PostContext.of(Language.EN, (PolicyLanguage.EN, PolicyLanguage.ES))

    assert post == rules.PostContext("en", frozenset({"en", "es"}))


# ---- CTRL-01: the contacts in a text are exactly the study's contact_url ------------------------

CONTACT = str(FACTS.contact_url)


def _contacts(text: str, facts: StudyFacts = FACTS) -> rules.Evaluation:
    return rules.evaluate_graph_rules(text, [_snapshot_rule("CTRL-01")], facts)


def test_a_text_with_only_the_study_contact_passes_ctrl_01() -> None:
    evaluation = _contacts(f"Join at {CONTACT}. Ask us anything.")

    assert (_result_of(evaluation, "CTRL-01"), evaluation.outcome) == (
        RuleResultValue.PASS,
        Outcome.PASS,
    )


def test_a_text_with_no_contact_passes_ctrl_01() -> None:
    assert _result_of(_contacts("Join our research study."), "CTRL-01") is RuleResultValue.PASS


@pytest.mark.parametrize(
    "found",
    [
        "https://evil.example/join",
        "http://example.org/synthetic-staging-study",
        f"{CONTACT}/",
        f"{CONTACT}?utm=1",
        CONTACT.upper(),
        "www.example.org/synthetic-staging-study",
        "evil.com",
        "evil.org/join",
        "help@example.org",
    ],
)
def test_any_other_url_or_email_fails_ctrl_01_at_its_place(found: str) -> None:
    text = f"Apply now, {found} today."

    evaluation = _contacts(text)

    assert _result_of(evaluation, "CTRL-01") is RuleResultValue.FAIL
    (finding,) = evaluation.findings
    assert finding.text_span is not None
    assert text[finding.text_span.start : finding.text_span.end] == found
    assert finding.suggested_correction == CONTACT


def test_the_punctuation_after_a_contact_is_not_part_of_it() -> None:
    evaluation = _contacts(f"Go to {CONTACT}, or {CONTACT}.")

    assert _result_of(evaluation, "CTRL-01") is RuleResultValue.PASS


def test_an_email_is_one_contact_not_an_email_and_a_domain() -> None:
    evaluation = _contacts("Write to nurse@clinic.com today.")

    (finding,) = evaluation.findings
    assert finding.offending_excerpt == "nurse@clinic.com"


def test_two_wrong_contacts_are_two_findings() -> None:
    evaluation = _contacts(f"{CONTACT} https://a.example and b@c.org")

    assert [f.offending_excerpt for f in evaluation.findings] == ["https://a.example", "b@c.org"]


@pytest.mark.parametrize("text", ["It is a study.Join us", "See e.g. the form", "Dr. Smith, M.D."])
def test_ordinary_punctuation_is_no_domain(text: str) -> None:
    assert _result_of(_contacts(text), "CTRL-01") is RuleResultValue.PASS


def test_a_contact_hidden_with_look_alike_letters_is_found() -> None:
    # A full-width e (U+FF45) in "evil.com" is read as the Latin letter (canonical text); the
    # span is the original's.
    text = "Visit \uff45vil.com now"

    evaluation = _contacts(text)

    assert _result_of(evaluation, "CTRL-01") is RuleResultValue.FAIL
    (finding,) = evaluation.findings
    assert finding.offending_excerpt == "\uff45vil.com"


def test_a_snapshot_without_a_contact_url_leaves_ctrl_01_unable_to_assess() -> None:
    evaluation = _contacts(
        "Join at https://evil.example", FACTS.model_copy(update={"contact_url": None})
    )

    assert _result_of(evaluation, "CTRL-01") is RuleResultValue.UNABLE_TO_ASSESS
    assert [gap.reason for gap in evaluation.coverage_gaps] == [rules.NO_CONTACT_URL]


def test_ctrl_01_has_a_check_so_it_is_never_not_checked() -> None:
    evaluation = _contacts("Nothing here.")

    assert rules.NOT_CHECKED not in [gap.reason for gap in evaluation.coverage_gaps]


# ---- FACT-03 (not a validation-run rule) and the sites in FACT-01 -------------------------------


def test_fact_03_is_not_applicable_to_a_run_instead_of_unable_to_assess() -> None:
    rule = _snapshot_rule("FACT-03")

    evaluation = rules.evaluate_graph_rules("Join our research study.", [rule], FACTS)

    assert _result_of(evaluation, "FACT-03") is RuleResultValue.NOT_APPLICABLE
    assert evaluation.rule_results[0].reason == rules.NOT_A_VALIDATION_RULE
    assert (evaluation.outcome, evaluation.coverage_gaps) == (Outcome.PASS, [])


def _sites(text: str, sites: list[str]) -> rules.Evaluation:
    rule = _graph_rule("FACT-01", check_type=CheckType.DETERMINISTIC, gate=Gate.STUDY_FACTS)
    return rules.evaluate_graph_rules(text, [rule], FACTS.model_copy(update={"sites": sites}))


@pytest.mark.parametrize(
    "text",
    [
        "Join us in Austin, TX this fall.",
        "Visit Synthetic Research Clinic for a visit.",
        "Study visits take place at Synthetic Research Clinic, Austin, TX.",
        "No place is named here.",
        "In January we open. Join in Spanish or English.",
    ],
)
def test_a_place_the_snapshots_sites_cover_or_no_place_is_no_finding(text: str) -> None:
    evaluation = _sites(text, ["Synthetic Research Clinic, Austin, TX"])

    assert _result_of(evaluation, "FACT-01") is RuleResultValue.PASS


@pytest.mark.parametrize(
    "named",
    ["Dallas, TX", "Mercy Hospital", "Northside Medical Center", "Rice University"],
)
def test_a_site_the_study_does_not_recruit_at_goes_to_a_person_at_its_place(named: str) -> None:
    text = f"Come to {named} today."

    evaluation = _sites(text, ["Synthetic Research Clinic, Austin, TX"])

    assert _result_of(evaluation, "FACT-01") is RuleResultValue.NEEDS_REVIEW
    assert evaluation.outcome is Outcome.NEEDS_REVIEW
    (finding,) = evaluation.findings
    assert finding.offending_excerpt == named
    assert finding.needs_human_decision is True


@pytest.mark.parametrize(
    "text",
    [
        "Ask Dr. Jane Smith, MD about the study.",
        "Ask Dr Jane Smith, MD about the study.",
        "Led by Prof. Ana Lee, DO at the clinic.",
        "Our nurse Mary Jones, RN will call.",
    ],
)
def test_a_person_with_a_credential_is_not_a_place(text: str) -> None:
    evaluation = _sites(text, ["Synthetic Research Clinic, Austin, TX"])

    assert _result_of(evaluation, "FACT-01") is RuleResultValue.PASS


def test_an_accented_city_is_found_like_any_other() -> None:
    evaluation = _sites("Unase en San José, CA hoy.", ["Synthetic Research Clinic, Austin, TX"])

    assert _result_of(evaluation, "FACT-01") is RuleResultValue.NEEDS_REVIEW
    (finding,) = evaluation.findings
    assert finding.offending_excerpt == "San José, CA"


def test_a_required_wording_with_decomposed_accents_is_found() -> None:
    wording = "Participación voluntaria."
    text = "Estudio. Participación voluntaria."

    evaluation = rules.evaluate_graph_rules(text, [_wording_rule()], _with_wordings(wording))

    assert _result_of(evaluation, "FACT-02") is RuleResultValue.PASS


def test_an_email_inside_the_study_link_is_part_of_it() -> None:
    evaluation = _contacts(f"Go to {CONTACT}?ref=nurse@clinic.com now")

    (finding,) = evaluation.findings
    assert finding.offending_excerpt == f"{CONTACT}?ref=nurse@clinic.com"


def test_a_wrong_age_still_fails_when_a_site_is_also_unconfirmed() -> None:
    text = "Adults aged 18 to 80 at Mercy Hospital."

    evaluation = _sites(text, ["Synthetic Research Clinic, Austin, TX"])

    assert _result_of(evaluation, "FACT-01") is RuleResultValue.FAIL
    assert len(evaluation.findings) == 2


def test_a_named_place_when_the_snapshot_lists_no_site_goes_to_a_person() -> None:
    evaluation = _sites("Join at Mercy Hospital.", [])

    assert _result_of(evaluation, "FACT-01") is RuleResultValue.NEEDS_REVIEW
    assert rules.NO_SITES_RECORDED in evaluation.findings[0].explanation


def test_one_place_named_twice_is_found_twice_but_a_facility_in_a_city_is_one_mention() -> None:
    both = _sites("Mercy Hospital, Dallas, TX is open.", ["Synthetic Clinic"])
    twice = _sites("Mercy Hospital or Mercy Hospital.", ["Synthetic Clinic"])

    assert len(both.findings) == 2
    assert len(twice.findings) == 2


def test_the_test_graphs_facts_rule_does_not_look_at_sites() -> None:
    rule = _graph_rule("REC-08", check_type=CheckType.DETERMINISTIC, gate=Gate.STUDY_FACTS)

    evaluation = rules.evaluate_graph_rules("Join at Mercy Hospital.", [rule], FACTS)

    assert _result_of(evaluation, "REC-08") is RuleResultValue.PASS
