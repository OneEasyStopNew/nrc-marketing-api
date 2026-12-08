import copy
import json
from pathlib import Path

import jsonschema
import pytest

from tests.nrc_policy_ref.contract import (
    BundleError,
    build_graph,
    check_vocabulary,
    content_sha256,
    evaluate,
    fold,
    legacy_id_map,
    load_bundle,
    phrase_hits,
    select_rules,
)

DATA = Path(__file__).parents[2] / "scripts" / "data"
BUNDLE_PATH = DATA / "nrc-ipb-bundle-v1.0.json"
OLD_BUNDLE_PATH = DATA / "nrc-ipb-candidate-bundle-v0.3.json"
SCHEMA_PATH = Path(__file__).parent / "bundle.schema.json"
FIXTURE_DOC = json.loads(
    (Path(__file__).parent / "fixtures" / "labelled_fixtures.json").read_text(encoding="utf-8")
)
FIXTURES = FIXTURE_DOC["fixtures"]
BUNDLE = load_bundle(BUNDLE_PATH)
BASE = next(f for f in FIXTURES if f["fixture_id"] == "FX-01")
# Never PASS in a fixture by design: reference-only or prohibited channels, advisory rules.
NEVER_PASS = {"CH-04", "CH-05", "CH-08", "CH-09", "ORG-01", "FED-09"}


def run(fixture, bundle=BUNDLE, **overrides):
    args = dict(
        semantic_results=fixture["semantic_results"],
        semantic_hits=tuple(fixture["semantic_hits"]),
        resolutions=fixture["resolutions"],
    )
    args.update(overrides)
    return evaluate(bundle, fixture["context"], tuple(fixture["stages"]), **args)


def rule_of(data, rule_id):
    return next(r for r in data["rules"] if r["rule_id"] == rule_id)


def write(tmp_path, data):
    (tmp_path / "b.json").write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return tmp_path / "b.json"


def raw():
    return json.loads(BUNDLE_PATH.read_text(encoding="utf-8"))


# ---- import guards ----
def test_draft_bundle_refused_at_runtime():
    with pytest.raises(BundleError, match="runtime needs APPROVED"):
        load_bundle(BUNDLE_PATH, mode="runtime")


def test_tampered_bundle_refused(tmp_path):
    data = raw()
    rule_of(data, "FED-02")["outcome_policy"]["mandatory"] = False  # a mandatory rule
    with pytest.raises(BundleError, match="content_sha256"):
        load_bundle(write(tmp_path, data))


def quote_text_appended(quote):
    quote["text"] += " (edited)"


def quote_text_one_character(quote):
    quote["text"] = quote["text"].replace(quote["text"][0], chr(ord(quote["text"][0]) + 1), 1)


def quote_hash_replaced(quote):
    quote["text_sha256"] = "0" * 64


@pytest.mark.parametrize(
    "tamper", [quote_text_appended, quote_text_one_character, quote_hash_replaced]
)
def test_tampered_quotation_refused(tmp_path, tamper):
    data = raw()
    tamper(rule_of(data, "FED-02")["source_quotations"][0])
    data["bundle"]["content_sha256"] = content_sha256(data)  # the document hash is made consistent
    with pytest.raises(BundleError, match="FED-02: quotation checksum"):
        load_bundle(write(tmp_path, data))


def test_tampered_document_hash_refused(tmp_path):
    data = raw()
    data["bundle"]["content_sha256"] = "0" * 64
    with pytest.raises(BundleError, match="content_sha256 mismatch"):
        load_bundle(write(tmp_path, data))


def test_v03_bundle_loads_but_is_not_evaluated():
    old = load_bundle(OLD_BUNDLE_PATH)  # schema, hashes and quotations are unchanged since v0.3
    assert old["bundle"]["bundle_version"] == "0.3.0"
    with pytest.raises(BundleError, match=r"targets bundle 1\.x; got 0\.3\.0"):
        select_rules(old, BASE["context"], tuple(BASE["stages"]))


def test_any_non_en_is_not_a_language():
    data = copy.deepcopy(BUNDLE)
    data["scope"]["enabled_languages"] = ["any_non_en"]
    with pytest.raises(jsonschema.ValidationError, match="any_non_en"):
        jsonschema.validate(data, json.loads(SCHEMA_PATH.read_text(encoding="utf-8")))


# ---- vocabulary and legacy ids ----
def test_every_predicate_and_input_word_is_known():
    check_vocabulary(BUNDLE)


@pytest.mark.parametrize(
    ("section", "key"), [("applicability", "study.new_predicate"), ("check", "new_input")]
)
def test_unknown_word_refused(section, key):
    data = copy.deepcopy(BUNDLE)
    rule = rule_of(data, "FED-02")
    if section == "applicability":
        rule["applicability"][key] = True
    else:
        rule["check"]["inputs"].append(key)
    with pytest.raises(BundleError, match=r"FED-02: unknown predicate or input"):
        check_vocabulary(data)


def test_legacy_ids_map_to_their_rules():
    assert legacy_id_map(BUNDLE) == {"REC-07": "FACT-02", "REC-09": "IMG-01", "CH-06": "CTRL-02"}


@pytest.mark.parametrize("old", ["FED-02", "REC-07"])
def test_legacy_id_collision_refused(old):
    data = copy.deepcopy(BUNDLE)
    rule_of(data, "FED-03")["legacy_ids"] = [
        old
    ]  # an existing rule id, then a second claim on REC-07
    with pytest.raises(BundleError, match=f"legacy id {old} collides"):
        legacy_id_map(data)


def test_a_result_under_a_legacy_id_is_used():
    results = {**BASE["semantic_results"], "REC-09": "VIOLATION"}
    del results["IMG-01"]
    assert run(BASE, semantic_results=results).results["IMG-01"][0] == "NEEDS_REVIEW"


# ---- structure ----
def test_source_quotes_never_used_as_post_wording():
    for rule in BUNDLE["rules"]:
        wording = rule["required_post_wording"]
        if wording:
            assert (
                wording["source"].startswith("study_snapshot.")
                and wording["nrc_supplies_text"] is False
            )
        assert all(q["use"] == "EVIDENCE_ONLY" for q in rule["source_quotations"])


def test_every_rule_has_explicit_outcomes():
    for rule in BUNDLE["rules"]:
        pol = rule["outcome_policy"]
        assert isinstance(pol["mandatory"], bool), rule["rule_id"]
        assert pol["on_violation"] and pol["on_missing_evidence"]
        if pol["mandatory"]:
            assert "UNABLE_TO_ASSESS" in pol["blocks_readiness_when"]


def test_scope_gates():
    scope = BUNDLE["scope"]
    assert scope["enabled_languages"] == ["en", "es"]
    assert {"x", "reddit", "pinterest", "snapchat"}.isdisjoint(scope["enabled_channels"])


# ---- retrieval independent of semantic top-k ----
def test_mandatory_selection_independent_of_topk():
    stages = tuple(BASE["stages"])
    baseline = {
        s.rule_id
        for s in select_rules(BUNDLE, BASE["context"], stages)
        if s.status != "NOT_APPLICABLE"
    }
    every_id = [r["rule_id"] for r in BUNDLE["rules"]]
    for hits in ([], ["FED-09"], every_id, ["NOT-A-RULE"], list(reversed(every_id))):
        selected = select_rules(BUNDLE, BASE["context"], stages, tuple(hits))
        mandatory = {
            s.rule_id
            for s in selected
            if s.status != "NOT_APPLICABLE"
            and rule_of(BUNDLE, s.rule_id)["outcome_policy"]["mandatory"]
        }
        assert mandatory == baseline


def test_correction_rule_is_not_selected_in_validation_stages():
    selected = {s.rule_id for s in select_rules(BUNDLE, BASE["context"], tuple(BASE["stages"]))}
    assert "FACT-03" not in selected


# ---- once per snapshot ----
def test_ctx_01_is_the_only_snapshot_rule_and_needs_no_post():
    study = copy.deepcopy(BASE["context"]["study"])
    alone = {"study": study}  # no post at all
    scoped = [s.rule_id for s in select_rules(BUNDLE, alone, ("context",)) if s.scope == "snapshot"]
    assert scoped == ["CTX-01"]
    assert [r["rule_id"] for r in BUNDLE["rules"] if r["stage"] == "context"] == ["CTX-01"]
    assert evaluate(BUNDLE, alone, ("context",)).results["CTX-01"] == ("PASS", "")
    for fixture in FIXTURES:  # the same study gives the same verdict whatever the post
        if fixture["context"]["study"] == study:
            result = evaluate(BUNDLE, fixture["context"], ("context",))
            assert result.results["CTX-01"] == ("PASS", ""), fixture["fixture_id"]
    del study["compensation_statement"]
    result = evaluate(BUNDLE, {"study": study}, ("context",))
    assert result.results["CTX-01"] == ("UNABLE_TO_ASSESS", "missing: study.compensation_statement")


# ---- missing context can never produce PASS ----
REQUIRED_STUDY_KEYS = [
    "approved_languages",
    "approved_contacts",
    "required_disclosures",
    "compensation_statement",
]
INFORMATIONAL_STUDY_KEYS = [
    "regulatory_applicability",
    "has_test_article",
    "irb_of_record",
    "l2_rules_status",
]


@pytest.mark.parametrize("key", REQUIRED_STUDY_KEYS + ["facts.condition", "facts.eligibility"])
def test_missing_study_context_blocks(key):
    fixture = copy.deepcopy(BASE)
    node = fixture["context"]["study"]
    *path, last = key.split(".")
    for part in path:
        node = node[part]
    node.pop(last)
    result = run(fixture)
    assert result.ready is False
    assert result.results["CTX-01"] == ("UNABLE_TO_ASSESS", f"missing: study.{key}")


@pytest.mark.parametrize("key", INFORMATIONAL_STUDY_KEYS)
def test_informational_study_fields_do_not_block(key):
    fixture = copy.deepcopy(BASE)
    fixture["context"]["study"].pop(key)
    result = run(fixture)
    assert result.ready is True and result.results["CTX-01"][0] == "PASS"


@pytest.mark.parametrize("key", ["language", "channel", "distribution"])
def test_missing_post_context_blocks(key):
    fixture = copy.deepcopy(BASE)
    fixture["context"]["post"].pop(key)
    assert run(fixture).ready is False


def test_record_without_a_creative_version_is_not_a_valid_record():
    fixture = copy.deepcopy(BASE)
    fixture["context"]["post"].pop("creative_version_id")
    result = run(fixture, semantic_hits=("FED-01",))
    assert result.results["FED-01"] == ("NOT_EVALUATED", "NO_VALID_RECORD")
    assert result.ready is True  # optional record (D-02)


def test_dropping_any_semantic_result_blocks():
    applicable = {
        rid for rid, (outcome, _) in run(BASE).results.items() if outcome != "NOT_APPLICABLE"
    }
    for rid in BASE["semantic_results"]:
        if rid not in applicable:
            continue  # e.g. CH-02/CH-03 do not apply to a Facebook post
        results = {k: v for k, v in BASE["semantic_results"].items() if k != rid}
        assert run(BASE, semantic_results=results).ready is False, rid


# ---- labelled fixtures ----
@pytest.mark.parametrize("fixture", FIXTURES, ids=[f["fixture_id"] for f in FIXTURES])
def test_labelled_fixture(fixture):
    result = run(fixture)
    expected = fixture["expected"]
    for rid, outcome in expected["outcomes"].items():
        assert result.results[rid][0] == outcome, (rid, result.results[rid])
    if "ready" in expected:
        assert result.ready is expected["ready"], result.results
        assert sorted(result.blocking) == expected["blocking"], result.results
        for rid, reason in expected["reasons"].items():
            assert result.results[rid][1] == reason
        assert sorted(result.basis_flags) == expected["basis_flags"], result.basis_flags


def test_fixtures_are_for_this_bundle_and_cover_every_rule():
    assert (
        FIXTURE_DOC["bundle_version"] == BUNDLE["bundle"]["bundle_version"]
    )  # regenerate when it moves
    covered = {rid for f in FIXTURES for rid in f["expected"]["outcomes"]}
    assert {r["rule_id"] for r in BUNDLE["rules"]} - covered == set()
    passing = {rid for f in FIXTURES for rid, o in f["expected"]["outcomes"].items() if o == "PASS"}
    assert {r["rule_id"] for r in BUNDLE["rules"]} - passing == NEVER_PASS


def test_every_spanish_case_of_the_bundle_runs():
    cases = BUNDLE["language_artifacts"]["fixtures"]["cases"]
    spanish = {f["fixture_id"]: f for f in FIXTURES if f["fixture_id"].startswith("ES-")}
    assert set(spanish) == {c["fixture_id"] for c in cases}
    assert all(spanish[c["fixture_id"]]["expected"]["outcomes"] == c["expected"] for c in cases)


# ---- Spanish matching (language_artifacts.matching_rules) ----
def test_fold_drops_accents_and_inverted_marks_but_keeps_n_tilde():
    assert fold("¿Curación Rápida?  Sí!") == "curacion rapida? si!"
    assert fold("año") == "año"
    assert fold("é") == "e"  # decomposed accents fold the same way


@pytest.mark.parametrize(
    ("text", "terms", "hits"),
    [
        ("Resultados garantizados y curacion rapida", ["curación"], ["curación"]),
        ("This secure portal", ["cure"], []),
        ("La curación llega", ["cura"], []),  # no stemming: every inflection is listed
        ("el ano", ["año"], []),
        ("Participe y reciba tratamiento gratis.", ["tratamiento gratis"], ["tratamiento gratis"]),
    ],
)
def test_phrase_hits(text, terms, hits):
    assert phrase_hits(text, terms) == hits


# ---- GraphRAG mapping ----
def test_graph_mapping():
    nodes, edges = build_graph(BUNDLE)
    rule_nodes = {n["id"] for n in nodes if n["type"] == "Rule"}
    assert "CH-06" not in rule_nodes  # retired
    assert not [e for e in edges if e["type"] == "HAS_EXCEPTION"]  # nothing approved yet
    _, sandbox_edges = build_graph(BUNDLE, include_proposed_exceptions=True)
    assert [e for e in sandbox_edges if e["type"] == "HAS_EXCEPTION"]
    sourced = {e["from"] for e in edges if e["type"] == "DERIVED_FROM"}
    assert {
        r["rule_id"] for r in BUNDLE["rules"] if r["provenance_status"] != "NRC_CONTROL_PROPOSED"
    } <= sourced


def test_reviewer_resolution_only_for_needs_review_rules():
    for rule in BUNDLE["rules"]:
        rr = rule["outcome_policy"]["review_resolution"]
        if rr["allowed"]:
            assert rule["outcome_policy"]["on_violation"] == "NEEDS_REVIEW", rule["rule_id"]


def test_paraphrased_rules_have_source_locations():
    for rule in BUNDLE["rules"]:
        if rule["provenance_status"] == "SOURCE_PARAPHRASED":
            assert rule["source_locations"], rule["rule_id"]


def test_rule_approval_records_pending():
    assert all(
        r["approval"]["status"] == "PENDING" and r["approval"]["approved_by"] is None
        for r in BUNDLE["rules"]
    )


def test_cross_references_resolve():
    ids = {r["rule_id"] for r in BUNDLE["rules"]}
    refs = {x["ref_id"] for x in BUNDLE["external_references"]}
    for d in BUNDLE["decisions"]:
        assert set(d["affects"]) - {"ALL"} <= ids, d["decision_id"]
    for c in BUNDLE["channel_readiness"]:
        assert set(c["paid"]["rules"]) | set(c["organic"]["rules"]) <= ids
        assert set(c["paid"]["sources"]) <= refs
    for r in BUNDLE["rules"]:
        assert {loc["source_ref"] for loc in r["source_locations"]} <= refs


def test_incomplete_traversal_blocks_every_mandatory_rule():
    fixture = copy.deepcopy(BASE)
    fixture["context"]["retrieval_manifest"] = {
        "gaps": [{"rule_id": "*", "type": "INCOMPLETE_TRAVERSAL"}]
    }
    result = run(fixture)
    assert result.ready is False
    mandatory = {r["rule_id"] for r in BUNDLE["rules"] if r["outcome_policy"]["mandatory"]}
    assert all(
        out[0] in ("UNABLE_TO_ASSESS", "NOT_APPLICABLE", "FAIL")
        for rid, out in result.results.items()
        if rid in mandatory
    )


def test_governance_roles_separated():
    roles = BUNDLE["governance"]["roles"]
    assert "activate a bundle" in roles["policy_owner"]["may_not"]
    assert any("approve" in x for x in roles["policy_admin"]["may_not"])
    assert BUNDLE["bundle"]["approval"]["required_role"] == "policy_owner"
    assert BUNDLE["bundle"]["activation"]["required_role"] == "policy_admin"


def test_required_wording_validated_by_its_own_approval_not_source_quotes():
    for rule in BUNDLE["rules"]:
        wording = rule["required_post_wording"]
        if wording:
            assert wording["provenance_type"] == "STUDY_APPROVED_WORDING"
            assert {"version", "approval", "text_sha256"} <= set(wording["fields"])


def test_tiktok_provisional():
    # PROVISIONAL_GATED is a bundle value; it stays pinned until the bundle itself changes (see README)
    tiktok = next(c for c in BUNDLE["channel_readiness"] if c["channel"] == "tiktok")
    assert tiktok["paid"]["status"] == "PROVISIONAL_GATED"
    assert tiktok["paid"]["reason_code"] == "PAID_ELIGIBILITY_UNVERIFIED"
