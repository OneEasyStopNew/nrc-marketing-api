"""Reference implementation of the NRC policy-bundle contract (schema 0.2, bundle v1.0).

Covers: import guards, structured rule selection, deterministic checks, readiness aggregation, GraphRAG mapping.
Semantic judgments (model calls) are inputs here, not computed: tests feed labelled results.
"""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import jsonschema

SCHEMA = json.loads((Path(__file__).parent / "bundle.schema.json").read_text(encoding="utf-8"))
MISSING = object()


class BundleError(Exception):
    """Bundle failed an import guard."""


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def content_sha256(bundle: dict) -> str:
    body = {k: v for k, v in bundle.items() if k != "bundle"}
    return _sha(json.dumps(body, sort_keys=True, ensure_ascii=False, separators=(",", ":")))


def load_bundle(path: str | Path, *, mode: str = "sandbox") -> dict:
    """mode='runtime' only accepts an approved, ACTIVE bundle; 'sandbox' accepts drafts for fixture tests."""
    bundle = json.loads(Path(path).read_text(encoding="utf-8"))
    jsonschema.validate(bundle, SCHEMA)
    if content_sha256(bundle) != bundle["bundle"]["content_sha256"]:
        raise BundleError("content_sha256 mismatch: bundle edited after hashing")
    for rule in bundle["rules"]:
        for quote in rule["source_quotations"]:
            if _sha(quote["text"]) != quote["text_sha256"]:
                raise BundleError(f"{rule['rule_id']}: quotation checksum mismatch")
    if mode == "runtime":
        meta = bundle["bundle"]
        if (
            meta["status"] != "ACTIVE"
            or meta["activation"]["status"] != "ACTIVE"
            or meta["approval"]["status"] != "APPROVED"
        ):
            raise BundleError(
                f"bundle {meta['bundle_version']} is {meta['status']}; runtime needs APPROVED + ACTIVE"
            )
    elif mode != "sandbox":
        raise BundleError(f"unknown mode {mode}")
    return bundle


def _get(ctx: dict, dotted: str) -> Any:
    node: Any = ctx
    for part in dotted.split("."):
        if not isinstance(node, dict) or node.get(part) is None:
            return MISSING
        node = node[part]
    return node


# Words the v1.0 bundle uses; a new one fails `check_vocabulary` here, not in a worker.
INPUT_TOKENS = frozenset(
    {
        "brief",
        "text",  # caption plus words rendered in the image
        "caption",  # caption only (FACT-02)
        "image",
        "image_ocr",
        "correction",
        "study_snapshot",
        "post.language",
        "study_snapshot.approved_languages",
        "study_snapshot.required_disclosures",
        "nrc12.approval",
        "publish_request",
        "targeting",
    }
)
APPLICABILITY_KEYS = frozenset(
    {
        "study",
        "evaluation_scope",
        "requires_context",
        "informational_context",
        "study.regulatory_applicability",
        "study.has_test_article",
        "nrc_baseline_extension",
        "required_study_fact",
        "channel",
        "distribution",
        "distribution_note",
        "applies_to",
        "jurisdiction",
        "post.language",  # decided by FED-11's own check, not a selection condition
    }
)
COMBINING_TILDE = chr(0x303)  # keeps n-tilde distinct from n
INVERTED_MARKS = chr(0xBF) + chr(0xA1)  # Spanish question and exclamation openers
BASELINE_FLAG = "APPLIED_VIA_NRC_BASELINE"
NO_COMPENSATION = (None, "none")  # an explicit "none"; an absent key is not this


def check_vocabulary(bundle: dict) -> None:
    """The contract targets bundle 1.x; anything else, or a word it does not know, is refused."""
    version = bundle["bundle"]["bundle_version"]
    if version.split(".")[0] != "1":
        raise BundleError(f"reference contract targets bundle 1.x; got {version} (older shape)")
    for rule in bundle["rules"]:
        unknown = (set(rule["applicability"]) - APPLICABILITY_KEYS) | (
            set(rule["check"]["inputs"]) - INPUT_TOKENS
        )
        if unknown:
            raise BundleError(f"{rule['rule_id']}: unknown predicate or input {sorted(unknown)}")


def legacy_id_map(bundle: dict) -> dict[str, str]:
    """Old id -> bundle id (REC-07, REC-09, CH-06). An old id that collides with a rule id or two rules is refused."""
    ids = {r["rule_id"] for r in bundle["rules"]}
    out: dict[str, str] = {}
    for rule in bundle["rules"]:
        for old in rule.get("legacy_ids", []):
            if old in ids or old in out:
                raise BundleError(f"legacy id {old} collides")
            out[old] = rule["rule_id"]
    return out


def fold(text: str) -> str:
    """language_artifacts.matching_rules: NFC, lower-case, fold accents (not n-tilde), drop inverted marks."""
    out: list[str] = []
    for ch in unicodedata.normalize("NFD", text.lower()):
        if unicodedata.category(ch) == "Mn" and not (ch == COMBINING_TILDE and out[-1:] == ["n"]):
            continue
        if ch not in INVERTED_MARKS:
            out.append(ch)
    return " ".join(unicodedata.normalize("NFC", "".join(out)).split())


def phrase_hits(text: str, terms: list[str]) -> list[str]:
    """Whole-word (token boundary) matches, accent-insensitive; no stemming, so 'cure' is not in 'secure'."""
    folded = fold(text)
    return [t for t in terms if re.search(rf"(?<!\w){re.escape(fold(t))}(?!\w)", folded)]


@dataclass(frozen=True)
class Selection:
    rule_id: str
    status: str  # SELECTED | NOT_APPLICABLE | UNABLE_TO_ASSESS
    reason: str = ""
    basis_flag: str = ""
    scope: str = "post"  # "snapshot" for evaluation_scope once_per_snapshot (needs no post)


def _applies(rule: dict, ctx: dict) -> Selection:
    rid, appl = rule["rule_id"], rule["applicability"]
    scope = "snapshot" if appl.get("evaluation_scope") == "once_per_snapshot" else "post"
    baseline = (appl.get("nrc_baseline_extension") or {}).get("status") in ("DECIDED", "APPROVED")
    flag = ""
    for key, cond in appl.items():
        if key == "study.regulatory_applicability":
            ra = _get(ctx, key)
            if ra is not MISSING and any(ra.get(fw) is True for fw in cond["any_of"]):
                continue
            if not baseline:
                return Selection(rid, "NOT_APPLICABLE", "framework not applicable to study")
            flag = BASELINE_FLAG  # D-04: the rule applies to every study, flagged
        elif key == "study.has_test_article":
            if _get(ctx, key) is not True:
                if not baseline:
                    return Selection(rid, "NOT_APPLICABLE", "no test article")
                flag = BASELINE_FLAG
        elif key == "required_study_fact":
            study = ctx.get("study", {})
            if cond not in study:
                return Selection(rid, "UNABLE_TO_ASSESS", f"study.{cond} missing")
            if study[cond] in NO_COMPENSATION:
                return Selection(rid, "NOT_APPLICABLE", f"study.{cond} is none")
        elif key in ("channel", "distribution"):
            value = _get(ctx, f"post.{key}")
            if value is MISSING:
                return Selection(rid, "UNABLE_TO_ASSESS", f"post.{key} missing", scope=scope)
            if value not in cond:
                return Selection(rid, "NOT_APPLICABLE", f"{key} {value} out of scope")
    return Selection(rid, "SELECTED", basis_flag=flag, scope=scope)


def select_rules(
    bundle: dict, ctx: dict, stages: tuple[str, ...], semantic_hits: tuple[str, ...] = ()
) -> list[Selection]:
    """Mandatory rules come only from structured predicates; semantic hits may add advisory rules, never remove any."""
    check_vocabulary(bundle)
    by_id = {r["rule_id"]: r for r in bundle["rules"]}
    out = [
        _applies(r, ctx)
        for r in bundle["rules"]
        if r["stage"] in stages and r["outcome_policy"]["mandatory"]
    ]
    for rid in semantic_hits:
        rule = by_id.get(rid)
        if rule and not rule["outcome_policy"]["mandatory"] and rule["stage"] in stages:
            out.append(_applies(rule, ctx))
    return out


# email first so its "@host" is not read again as a handle
CONTACT = re.compile(
    r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+|https?://\S+|\b\d{3}[-.\s]\d{3}[-.\s]\d{4}\b|(?<![\w@])@\w+"
)
MONEY = re.compile(r"\$\s?\d")
_RANGE = r"(\d{1,3})\s*(?:%s)\s*(\d{1,3})(?!\d)"
AGE_RANGES = (  # English wording, and Spanish "de 18 a 75 años" ("de 3 a 5 días" is not an age)
    re.compile(r"(?<!\w)(?:aged?|ages)\s+" + _RANGE % "to|-|\N{EN DASH}", re.IGNORECASE),
    re.compile(
        r"(?<!\w)(?:edades(?: de)?|de|entre(?: los)?)\s+" + _RANGE % "a|y|-|\N{EN DASH}" + r"\s+años",
        re.IGNORECASE,
    ),
)


def _norm(text: str) -> str:
    return " ".join(text.split())


def _approved(item: dict) -> bool:
    """Approved wording carries its own provenance; it is never checked against source quotations."""
    appr = item.get("approval") or {}
    return bool(
        item.get("version")
        and item.get("study_id")
        and appr.get("approval_ref")
        and appr.get("approved_at")
        and item.get("text_sha256") == _sha(item.get("text", ""))
    )


GAP_OUTCOME = {
    "SOURCE_MISSING": "UNABLE_TO_ASSESS",
    "UNRESOLVED_APPLICABILITY": "UNABLE_TO_ASSESS",
    "INCOMPLETE_TRAVERSAL": "UNABLE_TO_ASSESS",
    "CONFLICT": "NEEDS_REVIEW",
}


def _gap_for(rule_id: str, ctx: dict) -> str | None:
    for gap in (ctx.get("retrieval_manifest") or {}).get("gaps", []):
        if gap["rule_id"] in (rule_id, "*"):
            return gap["type"]
    return None


def _read(post: dict, tokens: list[str]) -> str:
    """The words a rule reads: 'caption' is the caption alone, 'text' adds words rendered in the image."""
    parts = {
        "brief": [post.get("brief")],
        "caption": [post.get("caption")],
        "text": [post.get("caption"), post.get("image_text")],
        "image_ocr": [post.get("image_ocr")],
    }
    return _norm(" ".join(x for t in tokens for x in parts.get(t, []) if x))


def _by_language(rule: dict, key: str, post: dict, pol: dict) -> tuple[list[str] | None, tuple]:
    """The rule's term list for the post language, or the outcome when there is no language or list."""
    lang = post.get("language")
    if lang is None:
        return None, (pol["on_missing_evidence"], "post.language missing")
    terms = rule["check"][key].get(lang)
    if terms is None:
        return None, (pol["on_missing_evidence"], f"no {key} for language {lang}")
    return terms, ()


def _age_check(facts: dict, text: str) -> tuple[str, str] | None:
    """A stated range outside the approved ages FAILs; a narrower one inside needs review (7 Dec)."""
    low, high = facts.get("min_age"), facts.get("max_age")
    found = next((m for r in AGE_RANGES if (m := r.search(text))), None)
    if low is None or high is None or not found:
        return None
    start, end = int(found.group(1)), int(found.group(2))
    if start < low or end > high:
        return ("FAIL", f"age range {start}-{end} outside approved {low}-{high}")
    if (start, end) != (low, high):
        return ("NEEDS_REVIEW", f"age range {start}-{end} narrower than approved {low}-{high}")
    return None


def _ctx_01(rule: dict, ctx: dict, study: dict) -> list[str]:
    gaps = []
    for path in rule["applicability"]["requires_context"]:
        if path == "study.compensation_statement":  # explicit none is fine, absent is not
            present = "compensation_statement" in study
        else:
            value = _get(ctx, path)
            present = value is not MISSING and value != []
        if not present:
            gaps.append(path)
    if not all(_approved(d) for d in study.get("required_disclosures") or []):
        gaps.append("study.required_disclosures[].approval")
    return gaps


def deterministic_check(rule: dict, ctx: dict, bundle: dict) -> tuple[str, str] | None:
    """Returns (outcome, reason) for checks this reference covers; None means a semantic result is required."""
    rid, pol, study, post = (
        rule["rule_id"],
        rule["outcome_policy"],
        ctx.get("study", {}),
        ctx.get("post", {}),
    )
    chk = rule["check"]
    text = _read(post, chk["inputs"])
    if rid == "CTX-01":
        gaps = _ctx_01(rule, ctx, study)
        return ("PASS", "") if not gaps else (pol["on_violation"], "missing: " + ", ".join(gaps))
    if rid == "FED-01":  # optional record; one for another creative version is void
        rec = ctx.get("attestation")
        valid = bool(
            rec
            and rec.get("reviewer_id")
            and rec.get("attested_at_utc")
            and rec.get("creative_version_id") is not None
            and rec.get("creative_version_id") == post.get("creative_version_id")
        )
        return ("PASS", "") if valid else (pol["on_missing_evidence"], "NO_VALID_RECORD")
    if rid == "FED-11":
        lang, approved = post.get("language"), study.get("approved_languages")
        records = study.get("required_disclosures")
        for name, value in (
            ("post.language", lang),
            ("study.approved_languages", approved),
            ("study.required_disclosures", records),
        ):
            if value is None:
                return (pol["on_missing_evidence"], f"{name} missing")
        in_lang = [d for d in records if d.get("language") == lang]
        if in_lang and not all(_approved(d) for d in in_lang):
            return (pol["on_missing_evidence"], "disclosure approval record incomplete")
        enabled = lang in bundle["scope"]["enabled_languages"] and lang in approved
        return ("PASS", "") if enabled and in_lang else (pol["on_violation"], pol["reason_code"])
    if rid == "CTRL-01":  # exact match: case, scheme and a trailing slash all count
        approved = study.get("approved_contacts")
        found = [c.rstrip(".,;)") for c in CONTACT.findall(text)]
        if not found:
            return ("PASS", "")
        if approved is None:
            return (pol["on_missing_evidence"], "study.approved_contacts missing")
        stray = [c for c in found if c not in approved]
        return ("PASS", "") if not stray else ("FAIL", f"unapproved contact(s): {stray}")
    if rid == "FACT-02":  # caption only; each record of the post language, separately, by text and hash
        lang = post.get("language")
        needed = [d for d in study.get("required_disclosures", []) if d["language"] == lang]
        if not needed:
            return (pol["on_missing_evidence"], "no approved disclosure for this language")
        if not all(_approved(d) for d in needed):
            return (pol["on_missing_evidence"], "disclosure approval record incomplete")
        absent = [d["text"] for d in needed if _norm(d["text"]) not in text]
        return ("PASS", "") if not absent else ("FAIL", "required disclosure missing or altered")
    if rid == "FED-04":
        terms, early = _by_language(rule, "prohibited_phrases_by_language", post, pol)
        if terms is None:
            return early
        if not phrase_hits(text, terms):
            return ("PASS", "")
        phrases = [
            p["text"]
            for p in study.get("approved_phrases", [])
            if p["phrase_type"] == "investigational_explanation"
            and p["language"] == post["language"]
            and _approved(p)
        ]
        return (
            ("PASS", "")
            if any(_norm(p) in text for p in phrases)
            else ("FAIL", "trigger term without approved investigational explanation")
        )
    if rid == "FACT-01":
        if study.get("compensation_statement") in NO_COMPENSATION and MONEY.search(text):
            return ("FAIL", "payment amount stated but study has no approved compensation")
        return _age_check(study.get("facts", {}), text)
    if rid == "CHV-01":  # a listed cure verb and a listed disease, in the post language
        verbs, early = _by_language(rule, "cure_claim_terms_by_language", post, pol)
        diseases, early2 = _by_language(rule, "cure_claim_diseases_by_language", post, pol)
        if verbs is None or diseases is None:
            return early or early2
        disease = next(iter(phrase_hits(text, diseases)), None)
        found = disease and phrase_hits(text, verbs)
        return ("FAIL", f"cure claim for listed disease: {disease}") if found else None
    if rid == "CH-01":
        category = post.get("special_ad_category", chk["special_ad_category"])
        return None if category == chk["special_ad_category"] else ("FAIL", "SPECIAL_AD_CATEGORY")
    if rid == "CH-02":
        bad = {"customer_match", "your_data_segments", "audience_expansion", "lookalike"} & set(
            post.get("targeting", {}).get("audiences", [])
        )
        if bad:
            return ("FAIL", f"advertiser-curated audiences not allowed: {sorted(bad)}")
        certified = post.get("google_healthcare_certified")
        if certified is None:
            return (pol["on_missing_evidence"], "Google healthcare certification flag missing")
        return None if certified else ("FAIL", "no Google healthcare certification")
    if rid == "CTRL-02":
        targeting, limit = post.get("targeting", {}), chk["audience_age_limit"]
        if targeting.get("health_conditions"):
            return ("FAIL", "health-condition targeting")
        low, high = targeting.get("min_age"), targeting.get("max_age")
        if low is None or high is None:
            return (pol["on_missing_evidence"], "targeting audience age missing")
        ok = limit["min"] <= low and high <= limit["max"]
        return ("PASS", "") if ok else ("FAIL", f"audience age {low}-{high} outside the limit")
    if rid == "CH-03":
        if (ctx.get("channel_eligibility", {}).get("tiktok") or {}).get("status") != "CONFIRMED":
            return (pol["on_missing_evidence"], "PAID_ELIGIBILITY_UNVERIFIED")
        min_age = post.get("targeting", {}).get("min_age")
        if min_age is None:
            return (pol["on_missing_evidence"], "targeting.min_age missing")
        return None if min_age >= 18 else (pol["on_violation"], pol["reason_code"])
    if rid in ("CH-04", "CH-05", "CH-08", "CH-09", "ORG-01"):
        return (pol["on_violation"], pol["reason_code"])
    return None


@dataclass
class Readiness:
    ready: bool
    results: dict[str, tuple[str, str]] = field(default_factory=dict)
    blocking: list[str] = field(default_factory=list)
    basis_flags: dict[str, str] = field(default_factory=dict)


def evaluate(
    bundle: dict,
    ctx: dict,
    stages: tuple[str, ...],
    semantic_results: dict[str, str] | None = None,
    semantic_hits: tuple[str, ...] = (),
    resolutions: dict[str, dict] | None = None,
) -> Readiness:
    legacy = legacy_id_map(bundle)  # results and resolutions may still use REC-07, REC-09, CH-06
    semantic_results = {legacy.get(k, k): v for k, v in (semantic_results or {}).items()}
    resolutions = {legacy.get(k, k): v for k, v in (resolutions or {}).items()}
    semantic_hits = tuple(legacy.get(h, h) for h in semantic_hits)
    by_id = {r["rule_id"]: r for r in bundle["rules"]}
    res = Readiness(ready=True)
    for sel in select_rules(bundle, ctx, stages, semantic_hits):
        rule = by_id[sel.rule_id]
        pol = rule["outcome_policy"]
        if sel.status != "SELECTED":
            outcome = (sel.status, sel.reason)
        else:
            outcome = deterministic_check(rule, ctx, bundle) or (
                (
                    pol["on_violation"]
                    if semantic_results[sel.rule_id] == "VIOLATION"
                    else semantic_results[sel.rule_id],
                    "semantic",
                )
                if sel.rule_id in semantic_results
                else ("NOT_EVALUATED", "no semantic result")
            )
        if sel.basis_flag:
            res.basis_flags[sel.rule_id] = sel.basis_flag
        if outcome[0] == "NEEDS_REVIEW" and sel.rule_id in resolutions:
            r = resolutions[sel.rule_id]
            allowed = pol["review_resolution"]
            if (
                allowed.get("allowed")
                and allowed.get("resolves_outcome") == "NEEDS_REVIEW"
                and r.get("role") == allowed["role"]
                and r.get("rationale")
                and r.get("to") in allowed["may_resolve_to"]
            ):
                outcome = (r["to"], f"resolved by {r['role']}")
        gap = _gap_for(sel.rule_id, ctx) if pol["mandatory"] else None
        if (
            gap and outcome[0] != "FAIL"
        ):  # gaps never soften a FAIL, and are applied after review resolution
            outcome = (GAP_OUTCOME[gap], gap)
        res.results[sel.rule_id] = outcome
        if pol["mandatory"] and outcome[0] not in ("PASS", "NOT_APPLICABLE"):
            res.ready = False
            res.blocking.append(sel.rule_id)
    if "context" in stages and ctx.get("study", {}).get("l2_rules_status") == "RECORDED":
        l2 = ctx.get(
            "l2_results"
        )  # results of the study-scoped L2 bundle, evaluated in the same run
        if not l2:
            res.results["L2"] = ("UNABLE_TO_ASSESS", "L2_NOT_EVALUATED")
            res.ready = False
            res.blocking.append("L2")
        for rid, out in (l2 or {}).items():
            res.results[f"L2:{rid}"] = (out, "study-scoped L2 rule")
            if out not in ("PASS", "NOT_APPLICABLE"):
                res.ready = False
                res.blocking.append(f"L2:{rid}")
    return res


def build_graph(
    bundle: dict, *, include_proposed_exceptions: bool = False
) -> tuple[list[dict], list[dict]]:
    """Nodes/edges per graphrag_mapping. Only APPROVED exceptions become HAS_EXCEPTION edges at runtime."""
    nodes = [{"id": s["ref_id"], "type": "SourceReference"} for s in bundle["external_references"]]
    nodes += [
        {"id": d["decision_id"], "type": "Decision", "status": d["status"]}
        for d in bundle["decisions"]
    ]
    edges: list[dict] = []
    for r in bundle["rules"]:
        rid = r["rule_id"]
        nodes.append(
            {
                "id": rid,
                "type": "Rule",
                "mandatory": r["outcome_policy"]["mandatory"],
                "stage": r["stage"],
                "enabled": r["enabled_in_nrc"],
            }
        )
        edges += [
            {"from": rid, "type": "DERIVED_FROM", "to": s}
            for s in r["relations"].get("derived_from", [])
        ]
        for i, quote in enumerate(r["source_quotations"]):
            qid = f"{rid}-Q{i + 1}"
            nodes.append({"id": qid, "type": "SourceQuotation", "sha256": quote["text_sha256"]})
            edges.append({"from": rid, "type": "QUOTES", "to": qid})
        for fw in r["applicability"].get("study.regulatory_applicability", {}).get("any_of", []):
            edges.append({"from": rid, "type": "APPLIES_WHEN_FRAMEWORK", "to": fw})
        edges += [
            {"from": rid, "type": "APPLIES_TO_CHANNEL", "to": c}
            for c in r["applicability"].get("channel", [])
        ]
        for exc in r["exceptions"]:
            if exc["status"] == "APPROVED" or include_proposed_exceptions:
                nodes.append(
                    {"id": exc["exception_id"], "type": "Exception", "status": exc["status"]}
                )
                edges.append({"from": rid, "type": "HAS_EXCEPTION", "to": exc["exception_id"]})
        if r["required_post_wording"]:
            edges.append(
                {
                    "from": rid,
                    "type": "REQUIRES_DISCLOSURE",
                    "to": r["required_post_wording"]["source"],
                }
            )
        for kind in ("interprets", "implements"):
            edges += [
                {"from": rid, "type": kind.upper(), "to": t} for t in r["relations"].get(kind, [])
            ]
        ref = r["basis"].get("decision_ref")
        if ref:
            edges.append({"from": rid, "type": "DECIDED_BY", "to": ref})
    return nodes, edges
