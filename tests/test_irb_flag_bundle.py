"""Rule IRB-01 (`irb_flag`) in bundle v1.1.0 and the importer's mapping of it (NRC-4).

No database: these read the bundle file and the graph mapping. The stored-and-activated side is
in `test_policy_bundle_import.py` and `test_policy_lifecycle.py`.
"""

import copy
from typing import Any
from uuid import uuid4

import pytest

from app.models.enums import CheckType, ValidationInputKind, ViolationOutcome
from scripts.import_policy_bundle import (
    BUNDLE_V1_1_PATH,
    BUNDLE_V1_PATH,
    content_sha256,
    load_document,
    to_graph,
    verify_document,
)
from scripts.import_policy_graph import PolicyGraphImportError

V1 = load_document(BUNDLE_V1_PATH)
V1_1 = load_document(BUNDLE_V1_1_PATH)


def rule_of(document: dict[str, Any], rule_id: str) -> dict[str, Any]:
    return next(rule for rule in document["rules"] if rule["rule_id"] == rule_id)


def rehashed(document: dict[str, Any]) -> dict[str, Any]:
    document["bundle"]["content_sha256"] = content_sha256(document)
    return document


def edited_irb(**changes: Any) -> dict[str, Any]:
    document = copy.deepcopy(V1_1)
    rule = rule_of(document, "IRB-01")
    for path, value in changes.items():
        target = rule
        *parents, last = path.split("__")
        for key in parents:
            target = target[key]
        target[last] = value
    return rehashed(document)


def test_the_next_bundle_version_adds_irb_01_and_changes_nothing_else() -> None:
    assert V1["bundle"]["bundle_version"] == "1.0.0"
    assert V1_1["bundle"]["bundle_version"] == "1.1.0"
    assert V1_1["bundle"]["supersedes"] == "1.0.0"
    assert V1_1["bundle"]["bundle_id"] == V1["bundle"]["bundle_id"]
    assert [r["rule_id"] for r in V1_1["rules"]] == [r["rule_id"] for r in V1["rules"]] + ["IRB-01"]
    for old in V1["rules"]:
        new = rule_of(V1_1, old["rule_id"])
        if old["rule_id"] == "IMG-01":
            # Only the "video is deferred" wording changed (changelog_1_1 item 3).
            assert new["requirement"] != old["requirement"]
            assert new["check"]["input_note"] != old["check"]["input_note"]
            new = copy.deepcopy(new)
            new["requirement"] = old["requirement"]
            new["check"]["input_note"] = old["check"]["input_note"]
        assert new == old
    verify_document(V1_1)


def test_irb_01_is_an_advisory_starter_rule_in_english_and_spanish() -> None:
    rule = rule_of(V1_1, "IRB-01")
    assert rule["check"]["method"] == "irb_flag"
    assert rule["outcome_policy"]["mandatory"] is False
    assert rule["outcome_policy"]["on_violation"] == "ADVISORY"
    assert rule["stage"] == "validation"
    assert rule["check"]["inputs"] == ["brief", "text"]
    assert rule["source_quotations"] == []
    assert rule["provenance_status"] == "NRC_CONTROL_PROPOSED"
    assert rule["approval"]["status"] == "PENDING"
    by_language = rule["check"]["prohibited_phrases_by_language"]
    assert set(by_language) == {"en", "es"}
    assert all(by_language[language] for language in by_language)
    # Development-authored, not confirmed by NRC: the rule text and the changelog say so.
    assert "STARTER" in rule["requirement"]
    assert "STARTER" in rule["interpretation"]
    assert any(
        "IRB-01" in item["change"] and "STARTER" in item["change"] for item in V1_1["changelog_1_1"]
    )


def test_the_importer_maps_irb_01_to_a_non_mandatory_irb_flag_rule() -> None:
    graph = to_graph(verify_document(V1_1))
    rule = next(r for r in graph.rules if r.rule_id == "IRB-01")
    assert rule.check_type is CheckType.IRB_FLAG
    assert rule.mandatory is False
    assert rule.violation_outcome is ViolationOutcome.ADVISORY
    assert (
        rule.prohibited_phrases
        == rule_of(V1_1, "IRB-01")["check"]["prohibited_phrases_by_language"]["en"]
    )
    node = next(n for n in graph.nodes if n.node_key == "IRB-01")
    assert node.input_kinds == [
        ValidationInputKind.BRIEF,
        ValidationInputKind.TEXT,
        ValidationInputKind.IMAGE_TEXT,
    ]
    assert node.study_ids == []
    # It rests on its interpretation (product control): the policy owner approves the meaning.
    assert any(n.node_key == "IRB-01-I1" and not n.approved for n in graph.nodes)


def test_irb_flag_rules_in_v1_0_style_documents_still_map_as_before() -> None:
    graph = to_graph(verify_document(V1))
    assert CheckType.IRB_FLAG not in {r.check_type for r in graph.rules}


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"outcome_policy__mandatory": True}, "IRB-01.*not mandatory"),
        ({"outcome_policy__on_violation": "FAIL"}, "IRB-01.*ADVISORY"),
        ({"outcome_policy__on_violation": "NEEDS_REVIEW"}, "IRB-01.*ADVISORY"),
        ({"check__method": "irb_flag+semantic"}, "IRB-01.*unknown check method"),
    ],
)
def test_an_irb_flag_rule_that_could_fail_or_block_is_refused(
    changes: dict[str, Any], message: str
) -> None:
    with pytest.raises(PolicyGraphImportError, match=message):
        to_graph(verify_document(edited_irb(**changes)))


@pytest.mark.parametrize("missing", ["en", "es"])
def test_an_irb_flag_rule_needs_a_term_list_in_every_enabled_language(missing: str) -> None:
    lists = copy.deepcopy(rule_of(V1_1, "IRB-01")["check"]["prohibited_phrases_by_language"])
    del lists[missing]
    document = edited_irb(check__prohibited_phrases_by_language=lists)
    with pytest.raises(PolicyGraphImportError, match=f"IRB-01.*term list for {missing}"):
        to_graph(verify_document(document))


def test_a_blank_irb_term_is_refused() -> None:
    lists = {"en": ["ibuprofen", " "], "es": ["ibuprofeno"]}
    with pytest.raises(PolicyGraphImportError, match=r"IRB-01.*blank or over"):
        to_graph(verify_document(edited_irb(check__prohibited_phrases_by_language=lists)))


def test_a_rule_scoped_to_studies_keeps_its_study_ids_in_the_graph() -> None:
    study_ids = [str(uuid4()), str(uuid4())]
    document = edited_irb(applicability__study_ids=study_ids)
    graph = to_graph(verify_document(document))
    node = next(n for n in graph.nodes if n.node_key == "IRB-01")
    assert [str(s) for s in node.study_ids] == study_ids


def test_a_study_id_that_is_not_a_uuid_is_refused() -> None:
    with pytest.raises(PolicyGraphImportError, match="study_ids"):
        to_graph(verify_document(edited_irb(applicability__study_ids=["not-a-uuid"])))


def test_img_01_text_does_not_say_video_is_deferred() -> None:
    rule = rule_of(V1_1, "IMG-01")

    assert "deferred" not in rule["requirement"]
    assert "deferred" not in rule["check"]["input_note"]
    assert "frames" in rule["requirement"]
    # Wording only in v1.1.0; v1.2.0 adds the video input (D-20, test_policy_bundle_video.py).
    assert rule["check"]["inputs"] == ["image"]
