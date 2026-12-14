"""Bundle v1.2.0: the video input on the rules a video is checked against (NRC-4, NRC-9, D-20).

No database: these read the bundle files and the importer's graph mapping. The stored side is in
`test_policy_bundle_import.py`.
"""

import copy
import json
from typing import Any

import pytest

from app.models.enums import ValidationInputKind
from app.schemas.tenancy import StudyFacts
from scripts.import_policy_bundle import (
    BUNDLE_V1_1_PATH,
    BUNDLE_V1_2_PATH,
    content_sha256,
    load_document,
    to_graph,
    verify_document,
)
from scripts.import_policy_graph import PolicyGraphImportError

V1_1 = load_document(BUNDLE_V1_1_PATH)
V1_2 = load_document(BUNDLE_V1_2_PATH)

# D-20 (14 Dec 2026): the validation-stage content rules that read the words or the picture.
VIDEO_RULES = frozenset(
    {
        *(f"FED-0{n}" for n in range(2, 10)),
        "FACT-01",
        "FACT-02",
        "CTRL-01",
        "IMG-01",
        "CHV-01",
        "CHV-02",
        "CHV-03",
        "IRB-01",
    }
)


def rule_of(document: dict[str, Any], rule_id: str) -> dict[str, Any]:
    return next(rule for rule in document["rules"] if rule["rule_id"] == rule_id)


def with_inputs(rule_id: str, inputs: list[str]) -> dict[str, Any]:
    document = copy.deepcopy(V1_2)
    rule_of(document, rule_id)["check"]["inputs"] = inputs
    document["bundle"]["content_sha256"] = content_sha256(document)
    return document


def node_kinds(document: dict[str, Any], node_key: str) -> list[ValidationInputKind]:
    graph = to_graph(verify_document(document))
    return next(node.input_kinds for node in graph.nodes if node.node_key == node_key)


def test_v1_2_adds_video_to_the_decided_rules_and_changes_nothing_else() -> None:
    assert V1_2["bundle"]["bundle_version"] == "1.2.0"
    assert V1_2["bundle"]["supersedes"] == "1.1.0"
    assert V1_2["bundle"]["bundle_id"] == V1_1["bundle"]["bundle_id"]
    assert [r["rule_id"] for r in V1_2["rules"]] == [r["rule_id"] for r in V1_1["rules"]]
    assert {r["rule_id"] for r in V1_2["rules"] if "video" in r["check"].get("inputs", [])} == (
        VIDEO_RULES
    )
    for old in V1_1["rules"]:
        new = copy.deepcopy(rule_of(V1_2, old["rule_id"]))
        if old["rule_id"] == "CTRL-01":
            # Its contact field and the words that name it change (see the test below); its
            # version goes up once, with the video input.
            for holder, key in (
                (new["applicability"], "requires_context"),
                (new["check"], "reads_snapshot_fields"),
            ):
                assert "study.contact_url" in holder[key]
                holder[key] = [
                    "study.approved_contacts" if f == "study.contact_url" else f
                    for f in holder[key]
                ]
            assert new["title"] != old["title"]
            assert new["requirement"] != old["requirement"]
            new["title"], new["requirement"] = old["title"], old["requirement"]
        if old["rule_id"] == "CTX-01":
            # Only its contact field changes: contact_url, not approved_contacts (see the test
            # below), with the rule version one higher.
            assert new["rule_version"] == old["rule_version"] + 1
            new["rule_version"] = old["rule_version"]
            for holder, key in (
                (new["applicability"], "requires_context"),
                (new["check"], "reads_snapshot_fields"),
            ):
                assert "study.contact_url" in holder[key]
                holder[key] = [
                    "study.approved_contacts" if f == "study.contact_url" else f
                    for f in holder[key]
                ]
        if old["rule_id"] in VIDEO_RULES:
            assert new["check"]["inputs"] == [*old["check"]["inputs"], "video"]
            assert new["rule_version"] == old["rule_version"] + 1
            assert "deferred" not in new["check"].get("input_note", "")
            new["check"]["inputs"] = old["check"]["inputs"]
            new["rule_version"] = old["rule_version"]
            if "input_note" in old["check"]:
                new["check"]["input_note"] = old["check"]["input_note"]
        assert new == old, old["rule_id"]


def test_v1_2_records_the_decision_and_the_change() -> None:
    decision = next(d for d in V1_2["decisions"] if d["decision_id"] == "D-20")
    assert set(decision["affects"]) == VIDEO_RULES | {"CTX-01"}
    assert "contact_url" in decision["decision"]
    assert decision["status"] == "DECIDED"
    assert "Needs confirmation" in decision["rationale"]
    assert [d["decision_id"] for d in V1_2["decisions"]] == [
        *(d["decision_id"] for d in V1_1["decisions"]),
        "D-20",
    ]
    assert "D-20" in V1_2["changelog_1_2"][0]["change"]
    assert "deferred" not in V1_2["evaluation_contract"]["input_tokens"]
    # Nothing else in the document moved: only the bundle header, the decisions, the changelog,
    # the input tokens, the rules and the contact references differ from v1.1.0.
    changed = {key for key in V1_2 if V1_2[key] != V1_1.get(key)}
    assert changed == {
        "bundle",
        "rules",
        "decisions",
        "changelog_1_2",
        "evaluation_contract",
        "language_artifacts",
        "study_context_schema",
    }


def test_the_study_contact_is_contact_url_and_names_a_real_study_fact() -> None:
    # A snapshot field named in the bundle must exist on the model it points into, so the
    # pointer resolves (the importer's study pointers are checked the same way).
    assert "contact_url" in StudyFacts.model_fields
    assert "approved_contacts" not in StudyFacts.model_fields
    assert "approved_contacts" not in V1_2["study_context_schema"]
    assert "contact_url" in V1_2["study_context_schema"]
    for rule_id in ("CTX-01", "CTRL-01"):
        rule = rule_of(V1_2, rule_id)
        for fields in (
            rule["applicability"]["requires_context"],
            rule["check"]["reads_snapshot_fields"],
        ):
            assert fields.count("study.contact_url") == 1, rule_id
            assert "study.approved_contacts" not in fields, rule_id
    slots = V1_2["language_artifacts"]["correction_phrase_library"]["slots"]
    assert next(s for s in slots if s["slot_id"] == "approved_contact")["source"] == (
        "study_snapshot.contact_url"
    )
    # What still says approved_contacts is the record of the earlier decision (D-08) and v1.1.0.
    scrubbed = copy.deepcopy(V1_2)
    scrubbed["decisions"] = [d for d in scrubbed["decisions"] if d["decision_id"] != "D-08"]
    for key in ("changelog_1_2",):
        scrubbed.pop(key)
    scrubbed["decisions"] = [d for d in scrubbed["decisions"] if d["decision_id"] != "D-20"]
    assert "approved_contacts" not in json.dumps(scrubbed, ensure_ascii=False)


def test_ctrl_01_stays_a_mandatory_exact_match_on_contact_url() -> None:
    rule = rule_of(V1_2, "CTRL-01")
    assert rule["outcome_policy"]["mandatory"] is True
    assert rule["outcome_policy"]["on_violation"] == "FAIL"
    assert rule["outcome_policy"]["on_missing_evidence"] == "UNABLE_TO_ASSESS"
    assert "contact_url" in rule["requirement"]
    assert "approved_contacts" not in rule["requirement"]
    assert rule["check"]["inputs"] == ["text", "image_ocr", "video"]
    graph = to_graph(verify_document(V1_2))
    graph_rule = next(r for r in graph.rules if r.rule_id == "CTRL-01")
    assert graph_rule.mandatory is True
    # Its provenance node (the interpretation) is still imported, unapproved.
    assert any(n.node_key == "CTRL-01-I1" and not n.approved for n in graph.nodes)
    # The Spanish fixtures written for it are kept.
    cases = V1_2["language_artifacts"]["fixtures"]["cases"]
    assert {"ES-01", "ES-10"} <= {c["fixture_id"] for c in cases}
    assert next(c for c in cases if c["fixture_id"] == "ES-10")["expected"]["CTRL-01"] == "FAIL"


def test_the_real_v1_2_bundle_maps_video_onto_exactly_the_decided_rule_nodes() -> None:
    graph = to_graph(verify_document(V1_2))
    with_video = {
        node.node_key for node in graph.nodes if ValidationInputKind.VIDEO in node.input_kinds
    }
    assert with_video == VIDEO_RULES
    kinds = {node.node_key: node.input_kinds for node in graph.nodes}
    assert kinds["FED-02"] == [
        ValidationInputKind.BRIEF,
        ValidationInputKind.TEXT,
        ValidationInputKind.IMAGE_TEXT,
        ValidationInputKind.VIDEO,
    ]
    assert kinds["FACT-02"] == [ValidationInputKind.TEXT, ValidationInputKind.VIDEO]
    assert kinds["IMG-01"] == [ValidationInputKind.IMAGE, ValidationInputKind.VIDEO]
    assert kinds["CTRL-01"] == [
        ValidationInputKind.TEXT,
        ValidationInputKind.IMAGE_TEXT,
        ValidationInputKind.IMAGE,
        ValidationInputKind.VIDEO,
    ]
    assert kinds["IRB-01"] == [
        ValidationInputKind.BRIEF,
        ValidationInputKind.TEXT,
        ValidationInputKind.IMAGE_TEXT,
        ValidationInputKind.VIDEO,
    ]
    # Context and correction rules read no media and stay unrestricted or as they were.
    assert ValidationInputKind.VIDEO not in kinds["CTX-01"]
    assert ValidationInputKind.VIDEO not in kinds["FACT-03"]
    # The rule versions the runtime pins follow the document.
    versions = {rule.rule_id: rule.rule_version for rule in graph.rules}
    assert versions["FED-02"] == rule_of(V1_2, "FED-02")["rule_version"]
    assert versions["IRB-01"] == rule_of(V1_2, "IRB-01")["rule_version"]


def test_v1_1_still_maps_without_video() -> None:
    graph = to_graph(verify_document(V1_1))
    assert not any(ValidationInputKind.VIDEO in node.input_kinds for node in graph.nodes)


def test_a_rule_listing_only_video_runs_on_video_alone() -> None:
    assert node_kinds(with_inputs("FED-02", ["video"]), "FED-02") == [ValidationInputKind.VIDEO]


def test_video_beside_an_unread_caption_file_still_maps_to_video() -> None:
    document = with_inputs("FED-02", ["video", "video_captions"])
    assert node_kinds(document, "FED-02") == [ValidationInputKind.VIDEO]


def test_a_rule_only_for_caption_files_is_refused() -> None:
    with pytest.raises(
        PolicyGraphImportError, match="FED-02: applies only to inputs not supported"
    ):
        to_graph(verify_document(with_inputs("FED-02", ["video_captions"])))


def test_a_misspelt_video_input_is_refused() -> None:
    with pytest.raises(PolicyGraphImportError, match=r"FED-02: unknown input \['vidoe'\]"):
        to_graph(verify_document(with_inputs("FED-02", ["text", "vidoe"])))
