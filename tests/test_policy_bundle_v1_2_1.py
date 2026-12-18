"""Bundle v1.2.1: rules name their computed check; FACT-02 reads the caption only (NRC-4, NRC-7).

No database: these read the bundle files and the importer's graph mapping. The stored side is in
`test_policy_bundle_import.py`.
"""

import copy
from typing import Any

import pytest

from app.models.enums import CheckName, CheckType, Severity, ValidationInputKind
from app.schemas.validations import SourceReference
from app.services import rules
from scripts.import_policy_bundle import (
    BUNDLE_V1_2_PATH,
    content_sha256,
    load_document,
    to_graph,
    verify_document,
)
from scripts.import_policy_graph import PolicyGraphImportError

V1_2_1_PATH = BUNDLE_V1_2_PATH.with_name("nrc-ipb-bundle-v1.2.1.json")
V1_2 = load_document(BUNDLE_V1_2_PATH)
V1_2_1 = load_document(V1_2_1_PATH)

# The rules v1.2.0 left to the engine's rule-id table, and the check each one runs.
NAMED = {
    "FACT-01": CheckName.STUDY_FACTS,
    "FACT-02": CheckName.REQUIRED_WORDING,
    "FACT-03": CheckName.SUGGESTION_ONLY,
    "CTRL-01": CheckName.CONTACT_MATCH,
    "CTX-01": CheckName.SNAPSHOT_COMPLETE,
    "FED-11": CheckName.POST_LANGUAGE,
}


def rule_of(document: dict[str, Any], rule_id: str) -> dict[str, Any]:
    return next(rule for rule in document["rules"] if rule["rule_id"] == rule_id)


def test_v1_2_1_changes_only_the_check_names_and_fact_02_inputs() -> None:
    assert V1_2_1["bundle"]["bundle_version"] == "1.2.1"
    assert V1_2_1["bundle"]["supersedes"] == "1.2.0"
    assert V1_2_1["bundle"]["bundle_id"] == V1_2["bundle"]["bundle_id"]
    assert [r["rule_id"] for r in V1_2_1["rules"]] == [r["rule_id"] for r in V1_2["rules"]]
    for old in V1_2["rules"]:
        new = copy.deepcopy(rule_of(V1_2_1, old["rule_id"]))
        if old["rule_id"] in NAMED:
            assert new["check"].pop("check_name") == NAMED[old["rule_id"]].value
            assert new["rule_version"] == old["rule_version"] + 1
            new["rule_version"] = old["rule_version"]
        if old["rule_id"] == "FACT-02":
            assert new["check"]["inputs"] == ["caption"]
            assert old["check"]["inputs"] == ["caption", "video"]
            assert "video" not in new["check"]["input_note"].split("v1.2.1")[0]
            new["check"]["inputs"] = old["check"]["inputs"]
            new["check"]["input_note"] = old["check"]["input_note"]
        assert new == old, old["rule_id"]
    # Everything outside the rules and the bundle header is v1.2.0's, plus D-21 and the changelog.
    others = {k for k in V1_2_1 if k not in {"bundle", "rules", "decisions", "changelog_1_2_1"}}
    assert {k: V1_2_1[k] for k in others} == {k: V1_2[k] for k in others}
    assert V1_2_1["decisions"][:-1] == V1_2["decisions"]


def test_v1_2_1_records_the_fact_02_decision_as_needing_confirmation() -> None:
    decision = V1_2_1["decisions"][-1]

    assert decision["decision_id"] == "D-21"
    assert decision["affects"] == ["FACT-02"]
    assert "Needs confirmation" in decision["rationale"]
    assert "D-21" in V1_2_1["changelog_1_2_1"][1]["change"]


def test_v1_2_1_checksums_hold_and_the_importer_accepts_it() -> None:
    assert content_sha256(V1_2_1) == V1_2_1["bundle"]["content_sha256"]
    assert content_sha256(V1_2_1) != V1_2["bundle"]["content_sha256"]
    assert len(verify_document(V1_2_1).rules) == len(V1_2["rules"])


def test_v1_2_1_names_the_check_of_every_rule_the_legacy_table_binds_by_id() -> None:
    graph = to_graph(verify_document(V1_2_1))

    stored = {rule.rule_id: rule.check_name for rule in graph.rules}
    in_bundle = {
        rule_id: name for rule_id, name in rules.LEGACY_CHECK_NAMES.items() if rule_id in stored
    }
    assert set(in_bundle) == set(NAMED)
    assert {rule_id: stored[rule_id] for rule_id in in_bundle} == in_bundle
    # No other rule of the bundle names a check: they run their phrases, wording or the model.
    assert {rule_id for rule_id, name in stored.items() if name is not None} == set(NAMED)


def test_v1_2_1_still_has_the_same_nineteen_runtime_rules() -> None:
    old = {rule.rule_id for rule in to_graph(verify_document(V1_2)).rules}
    new = {rule.rule_id for rule in to_graph(verify_document(V1_2_1)).rules}

    assert new == old
    assert len(new) == 19


@pytest.mark.parametrize("rule_id", sorted(NAMED))
def test_a_rule_with_the_stored_name_resolves_to_it_under_any_id(rule_id: str) -> None:
    stored_rule = next(r for r in to_graph(verify_document(V1_2_1)).rules if r.rule_id == rule_id)
    renamed = f"RENAMED-{rule_id}"
    assert renamed not in rules.LEGACY_CHECK_NAMES

    graph_rule = rules.GraphRule(
        rule_id=renamed,
        rule_version=1,
        node_key=renamed,
        mandatory=True,
        gate=stored_rule.gate,
        severity=Severity.CRITICAL,
        source=SourceReference(source_id="synthetic:test", clause=renamed),
        check_type=CheckType.DETERMINISTIC,
        content=rules.RuleContent(
            title="Renamed", requirement="Test.", exact_wording=None, prohibited_phrases=()
        ),
        check_name=stored_rule.check_name,
    )

    assert rules.check_name_of(graph_rule) is NAMED[rule_id]


def kinds_of(document: dict[str, Any], node_key: str) -> list[ValidationInputKind]:
    graph = to_graph(verify_document(document))
    return next(node.input_kinds for node in graph.nodes if node.node_key == node_key)


def test_fact_02_no_longer_applies_to_a_video_and_the_other_video_rules_still_do() -> None:
    assert ValidationInputKind.VIDEO in kinds_of(V1_2, "FACT-02")
    assert ValidationInputKind.VIDEO not in kinds_of(V1_2_1, "FACT-02")
    for rule_id in ("FACT-01", "CTRL-01", "FED-02", "IMG-01", "IRB-01"):
        assert kinds_of(V1_2_1, rule_id) == kinds_of(V1_2, rule_id), rule_id


def test_a_bundle_naming_an_unknown_check_is_still_refused() -> None:
    document = copy.deepcopy(V1_2_1)
    rule_of(document, "FACT-01")["check"]["check_name"] = "SPELLING"
    document["bundle"]["content_sha256"] = content_sha256(document)

    with pytest.raises(PolicyGraphImportError, match="check_name"):
        verify_document(document)


def test_the_published_v1_2_0_file_is_unchanged() -> None:
    # Active bundles are frozen: v1.2.0 keeps its checksum, and v1.2.1 is a separate file.
    assert V1_2["bundle"]["content_sha256"] == (
        "93023f2c612428b9853d4bda868a0ff8110ab563ef4def8d9003a2c49c9942fd"
    )
    assert V1_2_1_PATH != BUNDLE_V1_2_PATH
