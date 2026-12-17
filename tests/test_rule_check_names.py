# Rules name their computed check (CheckName, NRC-7): a rule with any id runs the check it names,
# a rule stored before check names resolves by its id exactly as before, and the API, the bundle
# importer and the graph importer carry the name. No database.

import copy
from typing import Any

import pytest
from pydantic import ValidationError

from app.models.enums import CheckName, CheckType, Gate, Outcome, Severity, ViolationOutcome
from app.schemas.policies import PolicyRule
from app.schemas.policy_admin import RuleCreate, RuleUpdate
from app.schemas.tenancy import StudyFacts
from app.schemas.validations import RuleResultValue, SourceReference
from app.services import rules
from scripts.import_policy_bundle import (
    BUNDLE_V1_2_PATH,
    content_sha256,
    load_document,
    to_graph,
    verify_document,
)
from scripts.import_policy_graph import PolicyGraphImportError, RuleImport
from scripts.seed_demo import DEMO_POLICY_RULES, SYNTHETIC_FACTS

FACTS = StudyFacts.model_validate(SYNTHETIC_FACTS)
POST_EN = rules.PostContext("en", frozenset({"en", "es"}))
# An id no code knows: only its check name can give it a computed check.
NEW_ID = "NEW-01"


def _rule(
    rule_id: str = NEW_ID,
    *,
    check_name: CheckName | None = None,
    gate: Gate = Gate.COMPLETENESS,
    on_violation: ViolationOutcome = ViolationOutcome.FAIL,
) -> rules.GraphRule:
    return rules.GraphRule(
        rule_id=rule_id,
        rule_version=1,
        node_key=rule_id,
        mandatory=True,
        gate=gate,
        severity=Severity.CRITICAL,
        source=SourceReference(source_id="synthetic:test", clause=rule_id),
        check_type=CheckType.DETERMINISTIC,
        content=rules.RuleContent(
            title="Test rule", requirement="Test.", exact_wording=None, prohibited_phrases=()
        ),
        violation_outcome=on_violation,
        check_name=check_name,
    )


def _result(evaluation: rules.Evaluation, rule_id: str = NEW_ID) -> RuleResultValue:
    return next(r.result for r in evaluation.rule_results if r.rule_id == rule_id)


# ---- a named check runs whatever the rule's id ---------------------------------------------------


def test_a_new_rule_naming_required_wording_is_checked_like_fact_02() -> None:
    rule = _rule(check_name=CheckName.REQUIRED_WORDING)
    wording = FACTS.required_disclosures[0]

    with_it = rules.evaluate_graph_rules(f"Join us. {wording}", [rule], FACTS)
    without = rules.evaluate_graph_rules("Join us.", [rule], FACTS)

    assert (_result(with_it), _result(without)) == (RuleResultValue.PASS, RuleResultValue.FAIL)
    (finding,) = without.findings
    assert finding.suggested_correction == wording


def test_a_new_rule_naming_contact_match_fails_another_contact() -> None:
    rule = _rule(check_name=CheckName.CONTACT_MATCH)

    evaluation = rules.evaluate_graph_rules("Apply at https://evil.example now.", [rule], FACTS)

    assert _result(evaluation) is RuleResultValue.FAIL
    (finding,) = evaluation.findings
    assert finding.offending_excerpt == "https://evil.example"


def test_a_new_rule_naming_contact_match_is_unassessed_without_a_study_contact() -> None:
    rule = _rule(check_name=CheckName.CONTACT_MATCH)
    no_contact = FACTS.model_copy(update={"contact_url": None})

    evaluation = rules.evaluate_graph_rules("Join us.", [rule], no_contact)

    assert _result(evaluation) is RuleResultValue.UNABLE_TO_ASSESS
    assert [gap.reason for gap in evaluation.coverage_gaps] == [rules.NO_CONTACT_URL]


def test_a_new_rule_naming_study_facts_fails_an_age_range_outside_the_snapshot() -> None:
    rule = _rule(check_name=CheckName.STUDY_FACTS, gate=Gate.STUDY_FACTS)
    text = f"Adults aged {FACTS.min_age} to {(FACTS.max_age or 0) + 20} may join."

    evaluation = rules.evaluate_graph_rules(text, [rule], FACTS)

    assert _result(evaluation) is RuleResultValue.FAIL


def test_a_new_rule_naming_snapshot_complete_reads_the_snapshot() -> None:
    rule = _rule(check_name=CheckName.SNAPSHOT_COMPLETE)

    complete = rules.evaluate_graph_rules("Any text.", [rule], FACTS, post=POST_EN)
    missing = rules.evaluate_graph_rules(
        "Any text.", [rule], FACTS.model_copy(update={"condition": ""}), post=POST_EN
    )

    assert (_result(complete), _result(missing)) == (RuleResultValue.PASS, RuleResultValue.FAIL)


def test_a_new_rule_naming_post_language_fails_a_language_the_policy_does_not_enable() -> None:
    rule = _rule(check_name=CheckName.POST_LANGUAGE)

    evaluation = rules.evaluate_graph_rules(
        "Any text.", [rule], FACTS, post=rules.PostContext("en", frozenset({"es"}))
    )

    assert _result(evaluation) is RuleResultValue.FAIL


def test_a_new_rule_naming_suggestion_only_is_not_applicable_to_a_run() -> None:
    evaluation = rules.evaluate_graph_rules(
        "Any text.", [_rule(check_name=CheckName.SUGGESTION_ONLY)], FACTS
    )

    assert _result(evaluation) is RuleResultValue.NOT_APPLICABLE
    assert evaluation.outcome is Outcome.PASS


def test_a_new_rule_naming_study_facts_catches_ages_that_differ_across_texts() -> None:
    rule = _rule(check_name=CheckName.STUDY_FACTS, gate=Gate.STUDY_FACTS)
    low, high = FACTS.min_age, FACTS.max_age
    parts = [
        rules.TextPart("the caption", f"Adults aged {low} to {high} may join."),
        rules.TextPart("the image", f"Adults aged {low} to {(high or 0) - 5}."),
    ]

    evaluation = rules.evaluate_graph_rules_across(parts, [rule], FACTS)

    assert _result(evaluation) is RuleResultValue.FAIL
    assert any("age ranges differ" in finding.explanation for finding in evaluation.findings)


def test_the_named_check_wins_over_the_check_its_id_had() -> None:
    # FACT-02's id resolves to REQUIRED_WORDING; a rule with that id naming CONTACT_MATCH runs the
    # contact check, so text without the disclosure but with no contact passes.
    rule = _rule("FACT-02", check_name=CheckName.CONTACT_MATCH)

    evaluation = rules.evaluate_graph_rules("Join us.", [rule], FACTS)

    assert _result(evaluation, "FACT-02") is RuleResultValue.PASS


# ---- rules stored before check names keep their check ------------------------------------------


@pytest.mark.parametrize(
    ("rule_id", "name"),
    [
        ("REC-07", CheckName.RESEARCH_AND_VOLUNTARY),
        ("FACT-02", CheckName.REQUIRED_WORDING),
        ("REC-08", CheckName.AGES_AND_PAYMENT),
        ("FACT-01", CheckName.STUDY_FACTS),
        ("CTRL-01", CheckName.CONTACT_MATCH),
        ("CTX-01", CheckName.SNAPSHOT_COMPLETE),
        ("FED-11", CheckName.POST_LANGUAGE),
        ("FACT-03", CheckName.SUGGESTION_ONLY),
    ],
)
def test_a_rule_without_a_check_name_resolves_by_its_id_as_before(
    rule_id: str, name: CheckName
) -> None:
    assert rules.check_name_of(_rule(rule_id)) is name


def test_the_id_map_is_frozen_to_the_rules_that_had_a_check_before() -> None:
    assert set(rules.LEGACY_CHECK_NAMES) == {
        "REC-07",
        "FACT-02",
        "REC-08",
        "FACT-01",
        "CTRL-01",
        "CTX-01",
        "FED-11",
        "FACT-03",
    }
    # The id-keyed text checks the legacy path and the components read are the same as before.
    assert set(rules.FACT_CHECKS) == {"REC-07", "FACT-02", "REC-08", "FACT-01", "CTRL-01"}


def test_a_new_rule_with_no_check_name_and_nothing_to_check_is_never_a_pass() -> None:
    evaluation = rules.evaluate_graph_rules("Join us.", [_rule()], FACTS)

    assert _result(evaluation) is RuleResultValue.UNABLE_TO_ASSESS
    assert [gap.reason for gap in evaluation.coverage_gaps] == [rules.NOT_CHECKED]


def test_every_check_name_has_a_check() -> None:
    # A new name without its code would let a rule name a check nothing runs.
    covered = {
        *rules.NAMED_TEXT_CHECKS,
        *rules._NAMED_SNAPSHOT_CHECKS,
        CheckName.SUGGESTION_ONLY,
    }
    assert covered == set(CheckName)


# ---- the API and the importers carry the name ----------------------------------------------------


def _rule_body(**changes: object) -> dict[str, object]:
    return {
        "rule_id": NEW_ID,
        "title": "New rule",
        "requirement": "The post carries the study's wording.",
        "gate": "completeness",
        "severity": "critical",
        "mandatory": True,
        "check_type": "deterministic",
        "text": "The post carries the study's wording.",
        **changes,
    }


def test_a_new_rule_takes_a_check_name_and_refuses_one_the_code_does_not_have() -> None:
    assert RuleCreate.model_validate(_rule_body(check_name="REQUIRED_WORDING")).check_name is (
        CheckName.REQUIRED_WORDING
    )
    assert RuleCreate.model_validate(_rule_body()).check_name is None
    with pytest.raises(ValidationError, match="check_name"):
        RuleCreate.model_validate(_rule_body(check_name="SPELLING"))


def test_a_rule_edit_can_clear_its_check_name_but_not_a_required_field() -> None:
    cleared = RuleUpdate.model_validate({"check_name": None})

    assert cleared.model_dump(exclude_unset=True) == {"check_name": None}
    with pytest.raises(ValidationError, match="title"):
        RuleUpdate.model_validate({"title": None})


def _bundle_with_check_name(rule_id: str, name: str) -> dict[str, Any]:
    document = copy.deepcopy(load_document(BUNDLE_V1_2_PATH))
    rule = next(item for item in document["rules"] if item["rule_id"] == rule_id)
    rule["check"]["check_name"] = name
    document["bundle"]["content_sha256"] = content_sha256(document)
    return document


def test_a_bundle_rule_check_name_reaches_the_graph_and_others_stay_unnamed() -> None:
    graph = to_graph(verify_document(_bundle_with_check_name("FACT-02", "REQUIRED_WORDING")))

    names = {rule.rule_id: rule.check_name for rule in graph.rules}
    assert names["FACT-02"] is CheckName.REQUIRED_WORDING
    assert {rule_id for rule_id, name in names.items() if name is not None} == {"FACT-02"}


def test_a_bundle_naming_a_check_the_code_does_not_have_is_refused() -> None:
    with pytest.raises(PolicyGraphImportError, match="check_name"):
        verify_document(_bundle_with_check_name("FACT-02", "SPELLING"))


def test_bundle_1_2_0_as_published_names_no_check() -> None:
    graph = to_graph(verify_document(load_document(BUNDLE_V1_2_PATH)))

    assert all(rule.check_name is None for rule in graph.rules)


def test_a_graph_file_rule_takes_an_optional_check_name() -> None:
    base = {
        "node_key": NEW_ID,
        "rule_id": NEW_ID,
        "rule_version": 1,
        "title": "New rule",
        "requirement": "Test.",
        "gate": "completeness",
        "severity": "critical",
        "mandatory": True,
        "check_type": "deterministic",
    }

    assert RuleImport.model_validate(base).check_name is None
    named = RuleImport.model_validate({**base, "check_name": "CONTACT_MATCH"})
    assert named.check_name is CheckName.CONTACT_MATCH


@pytest.mark.parametrize("check_type", ["manual_attestation", "irb_flag"])
def test_a_rule_no_code_checks_takes_no_check_name(check_type: str) -> None:
    with pytest.raises(ValidationError, match="runs no computed check"):
        RuleCreate.model_validate(_rule_body(check_type=check_type, check_name="CONTACT_MATCH"))
    with pytest.raises(ValidationError, match="runs no computed check"):
        RuleUpdate.model_validate({"check_type": check_type, "check_name": "CONTACT_MATCH"})
    assert RuleCreate.model_validate(_rule_body(check_type=check_type)).check_name is None


def test_a_bundle_naming_a_check_on_an_irb_flag_rule_is_refused() -> None:
    with pytest.raises(PolicyGraphImportError, match="IRB-01: A irb_flag rule"):
        to_graph(verify_document(_bundle_with_check_name("IRB-01", "CONTACT_MATCH")))


# ---- the video's disclosure check follows the check names ---------------------------------------


def test_the_video_disclosure_check_settles_the_rules_naming_a_disclosure_check() -> None:
    named = _rule(check_name=CheckName.REQUIRED_WORDING)
    legacy = _rule("REC-07")
    other = _rule("CTRL-01")
    infos: dict[str, rules.RuleInfo] = {r.rule_id: r for r in (named, legacy, other)}

    assert rules.video_disclosure_rule_ids(infos) == {NEW_ID, "REC-07"}
    assert rules.rules_naming([named, legacy, other], {CheckName.REQUIRED_WORDING}) == {NEW_ID}


def test_without_policy_context_the_video_disclosure_check_uses_the_disclosure_ids() -> None:
    # The legacy path's rules are the bundle's PolicyRule rows: no stored check names.
    legacy: dict[str, rules.RuleInfo] = {
        rule.rule_id: rule for rule in (PolicyRule.model_validate(r) for r in DEMO_POLICY_RULES)
    }

    assert rules.video_disclosure_rule_ids(legacy) == {"REC-07"}
