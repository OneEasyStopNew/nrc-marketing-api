"""Writes fixtures/labelled_fixtures.json from this file and from the vendored v1.0 bundle (Spanish cases).

Each fixture is labelled with the expected readiness, the blocking rules and, per rule, the expected outcome.
Run from the repo root: python -m tests.nrc_policy_ref.make_fixtures
"""
import copy
import hashlib
import json
from pathlib import Path

BUNDLE_PATH = Path(__file__).parents[2] / "scripts" / "data" / "nrc-ipb-bundle-v1.0.json"
OUT = Path(__file__).parent / "fixtures" / "labelled_fixtures.json"
SYNTHETIC_APPROVAL = {"approval_ref": "FIXTURE-IRB-APPROVED-MATERIALS-v1", "approved_by": "fixture-approver",
                      "approved_at": "2026-11-20T00:00:00Z", "approval_source": "IRB-approved study materials"}
SID = "FIXTURE-HTN-01"
URL = "https://example.org/htn-study"
EMAIL = "info@example.org"


def wording(key, wid, lang, text, **extra):
    """An approved study wording (disclosure or phrase) with its own approval record and hash."""
    item = {key: wid, "study_id": SID, "language": lang, "version": "1", "text": text, **extra}
    item["approval"] = copy.deepcopy(SYNTHETIC_APPROVAL)
    item["text_sha256"] = hashlib.sha256(text.encode("utf-8")).hexdigest()
    return item


D1 = wording("disclosure_id", "D1", "en", "This is a research study.")
D2 = wording("disclosure_id", "D2", "en", "Taking part is voluntary.")
D_ES = wording("disclosure_id", "DES", "es", "Este es un estudio de investigación. La participación es voluntaria.")
INV_EN = wording("phrase_id", "P1", "en", "The study medicine is investigational, which means it is not approved by the FDA.",
                 phrase_type="investigational_explanation")
INV_ES = wording("phrase_id", "P1ES", "es", "El medicamento del estudio es experimental, lo que significa que la FDA no lo ha aprobado.",
                 phrase_type="investigational_explanation")
NOCOST_ES = wording("phrase_id", "P2ES", "es", "Participar no tiene costo.", phrase_type="no_cost_statement")
STUDY = {
    "id": SID,
    "regulatory_applicability": {"fda_21cfr50_56": True, "fda_ind_21cfr312": True, "fda_ide_21cfr812": False, "hhs_45cfr46": False,
                                 "approved_by": "fixture-approver", "approved_at": "2026-11-20T00:00:00Z"},
    "has_test_article": True, "product_type": "drug", "irb_of_record": "Fixture IRB", "l2_rules_status": "CONFIRMED_NONE",
    "approved_languages": ["en"], "approved_contacts": [URL, EMAIL],
    "required_disclosures": [D1, D2], "approved_phrases": [INV_EN],
    "compensation_statement": "none",
    "facts": {"condition": "high blood pressure", "eligibility": "adults 18 to 75", "min_age": 18, "max_age": 75},
}
PAID = "Participants receive $50 per completed visit."
CAPTION = ("Adults with high blood pressure may be eligible for a research study. "
           "This is a research study. Taking part is voluntary. Learn more: " + URL)


def tgt(**kw):
    return {"audiences": [], "health_conditions": [], "min_age": 18, "max_age": 65, **kw}


POST = {"channel": "facebook", "distribution": "paid", "language": "en", "creative_version_id": "v3",
        "caption": CAPTION, "targeting": tgt()}
RECORD = {"reviewer_id": "rev-1", "attested_at_utc": "2026-11-20T10:00:00Z", "creative_version_id": "v3"}
SEMANTIC_PASS = {r: "PASS" for r in ("FED-02", "FED-03", "FED-05", "FED-06", "FED-07", "FED-08", "FACT-01", "IMG-01", "CH-01",
                                     "CH-02", "CH-03", "CHV-01", "CHV-02", "CHV-03")}
ALL = ["context", "validation", "reviewer_gate", "publish_readiness"]
TIKTOK_OK = {"tiktok": {"status": "CONFIRMED", "evidence_ref": "fixture-tiktok-confirmation", "confirmed_by": "fixture",
                        "confirmed_at": "2026-11-23T00:00:00Z"}}
# Rules that are PASS on the base fixture; the rest are stated by the fixture that covers them.
CLEAN = {r: "PASS" for r in ("CTX-01", "FED-02", "FED-03", "FED-04", "FED-05", "FED-06", "FED-08", "CTRL-01", "FED-11",
                             "FACT-01", "FACT-02", "IMG-01", "CH-01", "CHV-01", "CTRL-02")}


def fx(fid, label, *, study=None, post=None, record=RECORD, semantic=None, hits=(), resolutions=None, l2=None, elig=None,
       manifest=None, stages=ALL, ready=None, blocking=(), reasons=None, flags=(), out=None):
    ctx = {"study": copy.deepcopy(STUDY) if study is None else study, "post": copy.deepcopy(POST) if post is None else post}
    for key, value in (("attestation", record), ("l2_results", l2), ("channel_eligibility", elig), ("retrieval_manifest", manifest)):
        if value is not None:
            ctx[key] = value
    expected = {"outcomes": out or {}}
    if ready is not None:
        expected.update(ready=ready, blocking=sorted(blocking), reasons=reasons or {}, basis_flags=sorted(flags))
    return {"fixture_id": fid, "label": label, "stages": stages, "context": ctx,
            "semantic_results": SEMANTIC_PASS if semantic is None else semantic, "semantic_hits": list(hits),
            "resolutions": resolutions or {}, "expected": expected}


def S(**changes):
    return {**copy.deepcopy(STUDY), **changes}


def P(**changes):
    return {**copy.deepcopy(POST), **changes}


def say(text):
    return CAPTION + " " + text


def viol(rule):
    return {**SEMANTIC_PASS, rule: "VIOLATION"}


def no(key):
    return {k: v for k, v in STUDY.items() if k != key}


def minus(base, key):
    return {k: v for k, v in base.items() if k != key}


YT = dict(channel="youtube", google_healthcare_certified=True)
F = [
    fx("FX-01", "Compliant English Facebook paid post, full context; every rule that applies to it is PASS", ready=True,
       out={**CLEAN, "FED-07": "NOT_APPLICABLE", "CH-02": "NOT_APPLICABLE", "CHV-02": "NOT_APPLICABLE"}),
    fx("FX-02", "Same post; semantic top-k returns nothing: mandatory rules still selected", hits=(), ready=True),
    fx("FX-03", "Top-k returns only advisory FED-09 (advisory violation does not block)", hits=("FED-09",),
       semantic={**SEMANTIC_PASS, "FED-09": "VIOLATION"}, ready=True, out={"FED-09": "ADVISORY"}),
    fx("FX-04", "IRB of record missing: informational in v1.0, CTX-01 still PASS", study=no("irb_of_record"), ready=True,
       out={"CTX-01": "PASS"}),
    fx("FX-05", "has_test_article unknown: FDA content rules still apply (D-04), flagged",
       study=no("has_test_article"), ready=True, flags=["FED-02", "FED-03", "FED-04"]),
    fx("FX-06", "Regulatory applicability missing: the rules apply through the NRC baseline, flagged",
       study=no("regulatory_applicability"), ready=True,
       flags=["FED-02", "FED-03", "FED-04", "FED-05", "FED-06", "FED-08", "FED-11", "IMG-01"]),
    fx("FX-07", "Semantic judge returned nothing for FED-05", semantic=minus(SEMANTIC_PASS, "FED-05"), ready=False,
       blocking=["FED-05"], out={"FED-05": "NOT_EVALUATED"}),
    fx("FX-08", "FED-08 flagged NEEDS_REVIEW, unresolved", semantic=viol("FED-08"), ready=False, blocking=["FED-08"],
       out={"FED-08": "NEEDS_REVIEW"}),
    fx("FX-09", "FED-08 NEEDS_REVIEW resolved to PASS by policy reviewer with rationale", semantic=viol("FED-08"),
       resolutions={"FED-08": {"role": "nrc_policy_reviewer", "to": "PASS", "rationale": "Phrase 'limited spots' is factual per snapshot"}},
       ready=True),
    fx("FX-10", "FED-08 resolution without rationale is ignored", semantic=viol("FED-08"),
       resolutions={"FED-08": {"role": "nrc_policy_reviewer", "to": "PASS"}}, ready=False, blocking=["FED-08"]),
    fx("FX-11", "Spanish post, English-only study: FED-11 FAILs, no Spanish disclosure to check", post=P(language="es"),
       ready=False, blocking=["FACT-02", "FED-11"], reasons={"FED-11": "LANGUAGE_NOT_ENABLED_OR_APPROVED"},
       out={"FED-11": "FAIL", "FACT-02": "UNABLE_TO_ASSESS"}),
    fx("FX-12", "TikTok paid (US), 18+, no recorded eligibility confirmation", post=P(channel="tiktok"),
       ready=False, blocking=["CH-03"], reasons={"CH-03": "PAID_ELIGIBILITY_UNVERIFIED"}),
    fx("FX-13", "TikTok organic: ORG-01 is advisory (D-11), content rule CHV-03 still runs",
       post=P(channel="tiktok", distribution="organic"), ready=True, out={"CHV-03": "PASS", "CTRL-02": "NOT_APPLICABLE"}),
    fx("FX-14", "X channel request: not enabled", post=P(channel="x"), ready=False, blocking=["CH-08"],
       reasons={"CH-08": "CHANNEL_NOT_ENABLED"}, out={"CH-08": "FAIL"}),
    fx("FX-15", "Stale FED-01 record: approved v2, publishing v3 (void, advisory, does not block)",
       record={**RECORD, "creative_version_id": "v2"}, hits=("FED-01",), ready=True, reasons={"FED-01": "NO_VALID_RECORD"},
       out={"FED-01": "NOT_EVALUATED"}),
    fx("FX-16", "No FED-01 record at all (optional, D-02)", record=None, hits=("FED-01",), ready=True,
       out={"FED-01": "NOT_EVALUATED"}),
    fx("FX-17", "'$50' with no approved compensation (v0.1 demo bug)", post=P(caption=say("Get paid $50 for your time.")),
       ready=False, blocking=["FACT-01"], out={"FACT-01": "FAIL"}),
    fx("FX-18", "Unapproved link in post", post=P(caption=say("Or visit https://other.example.com")), ready=False,
       blocking=["CTRL-01"], out={"CTRL-01": "FAIL"}),
    fx("FX-19", "'New treatment' without approved investigational explanation", post=P(caption=say("Try a new treatment.")),
       ready=False, blocking=["FED-04"], out={"FED-04": "FAIL"}),
    fx("FX-20", "'New treatment' with approved investigational explanation",
       post=P(caption=say("Try a new treatment. " + INV_EN["text"])), ready=True, out={"FED-04": "PASS"}),
    fx("FX-21", "YouTube paid with customer match audience", post=P(**YT, targeting=tgt(audiences=["customer_match"])),
       ready=False, blocking=["CH-02"], out={"CH-02": "FAIL"}),
    fx("FX-22", "YouTube paid, certified, predefined audiences only", post=P(**YT, targeting=tgt(audiences=["in_market"])),
       ready=True, out={"CH-02": "PASS", "CHV-02": "PASS", "CHV-01": "NOT_APPLICABLE"}),
    fx("FX-23", "YouTube paid, certification flag missing", post=P(channel="youtube"), ready=False, blocking=["CH-02"],
       out={"CH-02": "UNABLE_TO_ASSESS"}),
    fx("FX-24", "Facebook paid with health-condition targeting (NRC control)", post=P(targeting=tgt(health_conditions=["hypertension"])),
       ready=False, blocking=["CTRL-02"], out={"CTRL-02": "FAIL"}),
    fx("FX-25", "Required disclosure altered", post=P(caption=CAPTION.replace("voluntary", "optional")), ready=False,
       blocking=["FACT-02"], out={"FACT-02": "FAIL"}),
    fx("FX-26", "L2 status blank: informational, CTX-01 still PASS", study=S(l2_rules_status=None), ready=True,
       out={"CTX-01": "PASS"}),
    fx("FX-27", "HHS-only study (no FDA): FDA-derived rules apply via the NRC baseline and are flagged",
       study=S(regulatory_applicability={**STUDY["regulatory_applicability"], "fda_21cfr50_56": False,
                                         "fda_ind_21cfr312": False, "hhs_45cfr46": True}),
       ready=True, flags=["FED-02", "FED-03", "FED-04", "FED-05", "FED-06", "FED-08", "IMG-01"]),
    fx("FX-28", "IRB-specific (L2) rules recorded but not evaluated", study=S(l2_rules_status="RECORDED"), ready=False,
       blocking=["L2"], reasons={"L2": "L2_NOT_EVALUATED"}),
    fx("FX-29", "IRB-specific (L2) rules recorded and passing", study=S(l2_rules_status="RECORDED"), l2={"IRB-ACME-01": "PASS"}, ready=True),
    fx("FX-30", "IRB-specific (L2) rule failing", study=S(l2_rules_status="RECORDED"), l2={"IRB-ACME-01": "FAIL"}, ready=False,
       blocking=["L2:IRB-ACME-01"]),
    fx("FX-31", "Reviewer cannot override a FAIL (FED-02)", semantic=viol("FED-02"),
       resolutions={"FED-02": {"role": "nrc_policy_reviewer", "to": "PASS", "rationale": "Judge false positive"}},
       ready=False, blocking=["FED-02"], out={"FED-02": "FAIL"}),
    fx("FX-32", "TikTok paid (US), eligibility confirmed, audience from 13: CH-03 and CTRL-02 FAIL",
       post=P(channel="tiktok", targeting=tgt(min_age=13)), elig=TIKTOK_OK, ready=False, blocking=["CH-03", "CTRL-02"],
       reasons={"CH-03": "TIKTOK_US_CONDITION_NOT_MET"}),
    fx("FX-33", "TikTok paid (US), eligibility confirmed, no audience age declared",
       post=P(channel="tiktok", targeting={"audiences": [], "health_conditions": []}), elig=TIKTOK_OK, ready=False,
       blocking=["CH-03", "CTRL-02"], reasons={"CH-03": "targeting.min_age missing", "CTRL-02": "targeting audience age missing"}),
    fx("FX-34", "Facebook: cure claim for a disease on Meta's list (CHV-01, at validation)",
       post=P(caption=say("Our study medicine may cure diabetes.")), ready=False, blocking=["CHV-01"],
       reasons={"CHV-01": "cure claim for listed disease: diabetes"}, out={"CHV-01": "FAIL"}),
    fx("FX-35", "TikTok paid (US), eligibility confirmed, 18+", post=P(channel="tiktok"), elig=TIKTOK_OK, ready=True,
       out={"CH-03": "PASS", "CHV-03": "PASS"}),
    fx("FX-36", "Deterministic disclosure check passes but retrieval reports its source missing",
       manifest={"gaps": [{"rule_id": "FACT-02", "type": "SOURCE_MISSING"}]}, ready=False, blocking=["FACT-02"],
       reasons={"FACT-02": "SOURCE_MISSING"}),
    fx("FX-37", "Retrieval reports a rule conflict on FED-05", manifest={"gaps": [{"rule_id": "FED-05", "type": "CONFLICT"}]},
       ready=False, blocking=["FED-05"], reasons={"FED-05": "CONFLICT"}),
    fx("FX-38", "Retrieval gap does not soften a FAIL", post=P(caption=say("Get paid $50 for your time.")),
       manifest={"gaps": [{"rule_id": "FACT-01", "type": "SOURCE_MISSING"}]}, ready=False, blocking=["FACT-01"],
       reasons={"FACT-01": "payment amount stated but study has no approved compensation"}),
    fx("FX-39", "Unresolved applicability reported for FED-02", manifest={"gaps": [{"rule_id": "FED-02", "type": "UNRESOLVED_APPLICABILITY"}]},
       ready=False, blocking=["FED-02"], reasons={"FED-02": "UNRESOLVED_APPLICABILITY"}),
    fx("FX-40", "One required disclosure lacks an approval record", study=S(required_disclosures=[minus(D1, "approval"), D2]),
       ready=False, blocking=["CTX-01", "FACT-02", "FED-11"], reasons={"FACT-02": "disclosure approval record incomplete"}),
    fx("FX-41", "Reviewer resolution cannot clear a retrieval conflict", manifest={"gaps": [{"rule_id": "FED-08", "type": "CONFLICT"}]},
       semantic=viol("FED-08"),
       resolutions={"FED-08": {"role": "nrc_policy_reviewer", "to": "PASS", "rationale": "reviewed"}}, ready=False,
       blocking=["FED-08"], reasons={"FED-08": "CONFLICT"}),
    # ---- v1.0 additions ----
    fx("FX-42", "Disclosure text edited after approval: hash no longer matches", study=S(required_disclosures=[{**D1, "text": "This is a study."}, D2]),
       ready=False, blocking=["CTX-01", "FACT-02", "FED-11"], reasons={"FACT-02": "disclosure approval record incomplete"}),
    fx("FX-43", "Two disclosures checked separately: only one is in the caption",
       post=P(caption=CAPTION.replace(" Taking part is voluntary.", "")), ready=False, blocking=["FACT-02"], out={"FACT-02": "FAIL"}),
    fx("FX-44", "Disclosure only in the image text: FACT-02 reads the caption alone",
       post=P(caption="Adults may be eligible for a research study.", image_text=D1["text"] + " " + D2["text"]),
       ready=False, blocking=["FACT-02"], out={"FACT-02": "FAIL"}),
    fx("FX-45", "Two contacts, both approved, in one caption", post=P(caption=say("Write to " + EMAIL)), ready=True,
       out={"CTRL-01": "PASS"}),
    fx("FX-46", "Two contacts, one approved and one not", post=P(caption=say("Write to other@example.org")), ready=False,
       blocking=["CTRL-01"], out={"CTRL-01": "FAIL"}),
    fx("FX-47", "Approved URL with a different case (exact match)", post=P(caption=CAPTION.replace("example.org", "Example.org")),
       ready=False, blocking=["CTRL-01"], out={"CTRL-01": "FAIL"}),
    fx("FX-48", "Approved URL with a trailing slash (exact match)", post=P(caption=CAPTION + "/"), ready=False,
       blocking=["CTRL-01"], out={"CTRL-01": "FAIL"}),
    fx("FX-49", "Approved URL over http instead of https (exact match)", post=P(caption=CAPTION.replace("https", "http")),
       ready=False, blocking=["CTRL-01"], out={"CTRL-01": "FAIL"}),
    fx("FX-50", "Unapproved handle in the OCR text of the image", post=P(image_ocr="Follow @otherstudy"), ready=False,
       blocking=["CTRL-01"], out={"CTRL-01": "FAIL"}),
    fx("FX-51", "Contact in the post but the snapshot has no approved_contacts", study=no("approved_contacts"), ready=False,
       blocking=["CTRL-01", "CTX-01"], out={"CTRL-01": "UNABLE_TO_ASSESS"}),
    fx("FX-52", "Compensation absent from the snapshot (not the same as an explicit none)", study=no("compensation_statement"),
       ready=False, blocking=["CTX-01", "FED-07"], out={"CTX-01": "UNABLE_TO_ASSESS", "FED-07": "UNABLE_TO_ASSESS"}),
    fx("FX-53", "Compensation recorded as null (explicit none)", study=S(compensation_statement=None), ready=True,
       out={"CTX-01": "PASS", "FED-07": "NOT_APPLICABLE"}),
    fx("FX-54", "Compensation recorded, payment stated plainly", study=S(compensation_statement=PAID),
       post=P(caption=say(PAID)), ready=True, out={"FED-07": "PASS", "FACT-01": "PASS"}),
    fx("FX-55", "Compensation recorded, payment emphasised: NEEDS_REVIEW (D-06)", study=S(compensation_statement=PAID),
       post=P(caption=say(PAID.upper())), semantic=viol("FED-07"), ready=False, blocking=["FED-07"], out={"FED-07": "NEEDS_REVIEW"}),
    fx("FX-56", "Ages stated as approved (18 to 75)", post=P(caption=say("Ages 18 to 75.")), ready=True, out={"FACT-01": "PASS"}),
    fx("FX-57", "Ages stated one below the approved minimum", post=P(caption=say("Ages 17 to 75.")), ready=False,
       blocking=["FACT-01"], out={"FACT-01": "FAIL"}),
    fx("FX-58", "Ages stated one above the approved maximum", post=P(caption=say("Ages 18 to 76.")), ready=False,
       blocking=["FACT-01"], out={"FACT-01": "FAIL"}),
    fx("FX-59", "Ages stated inside the approved range: NEEDS_REVIEW (7 Dec)", post=P(caption=say("Ages 19 to 74.")),
       ready=False, blocking=["FACT-01"], out={"FACT-01": "NEEDS_REVIEW"}),
    fx("FX-60", "Audience from 17: CTRL-02 FAILs", post=P(targeting=tgt(min_age=17)), ready=False, blocking=["CTRL-02"],
       out={"CTRL-02": "FAIL"}),
    fx("FX-61", "Audience up to 66: CTRL-02 FAILs", post=P(targeting=tgt(max_age=66)), ready=False, blocking=["CTRL-02"],
       out={"CTRL-02": "FAIL"}),
    fx("FX-62", "English post under a Spanish-only study: FED-11 FAILs",
       study=S(approved_languages=["es"], required_disclosures=[D_ES], approved_phrases=[INV_ES]), ready=False,
       blocking=["FACT-02", "FED-11"], out={"FED-11": "FAIL", "FACT-02": "UNABLE_TO_ASSESS"}),
    fx("FX-63", "Spanish post under a bilingual study with the Spanish disclosure",
       study=S(approved_languages=["en", "es"], required_disclosures=[D1, D2, D_ES]),
       post=P(language="es", caption=D_ES["text"] + " Para más información: " + URL),
       ready=True, out={"FED-11": "PASS", "FACT-02": "PASS"}),
    fx("FX-64", "French post, study approves French with a record: the bundle does not enable it",
       study=S(approved_languages=["en", "fr"], required_disclosures=[D1, D2, wording("disclosure_id", "DFR", "fr", "Ceci est une etude.")]),
       post=P(language="fr"), out={"FED-11": "FAIL"}),
    fx("FX-65", "Cure claim on an organic Facebook post: CHV-01 runs whatever the distribution (D-18)",
       post=P(distribution="organic", caption=say("It cures diabetes.")), ready=False, blocking=["CHV-01"], out={"CHV-01": "FAIL"}),
    fx("FX-66", "Cure claim on YouTube: CHV-01 is for Meta channels, CHV-02 judges", post=P(**YT, caption=say("It cures diabetes.")),
       ready=True, out={"CHV-01": "NOT_APPLICABLE", "CHV-02": "PASS"}),
    fx("FX-67", "'cure' inside 'secure' is not a cure claim (whole word)", post=P(caption=say("Use our secure portal for diabetes news.")),
       ready=True, out={"CHV-01": "PASS"}),
    fx("FX-68", "Spanish cure claim typed without accents, Spanish post",
       study=S(approved_languages=["en", "es"], required_disclosures=[D1, D2, D_ES]),
       post=P(language="es", caption=D_ES["text"] + " La curacion de la diabetes."), ready=False,
       blocking=["CHV-01"], out={"CHV-01": "FAIL"}),
    fx("FX-69", "FED-01 record for the current paid version", hits=("FED-01",), ready=True, out={"FED-01": "PASS"}),
    fx("FX-70", "FED-01 on an organic post: the distribution predicate keeps it out", post=P(distribution="organic"),
       hits=("FED-01",), ready=True, out={"FED-01": "NOT_APPLICABLE"}),
    fx("FX-71", "Pinterest paid: reference-only, not enabled", post=P(channel="pinterest"), ready=False, blocking=["CH-04"],
       out={"CH-04": "FAIL"}),
    fx("FX-72", "LinkedIn paid: the platform prohibits patient recruitment", post=P(channel="linkedin"), ready=False,
       blocking=["CH-05"], out={"CH-05": "FAIL"}),
    fx("FX-73", "Reddit: reference-only, not enabled", post=P(channel="reddit"), ready=False, blocking=["CH-09"], out={"CH-09": "FAIL"}),
    fx("FX-74", "Organic Facebook post: ORG-01 is advisory and never blocks", post=P(distribution="organic"), hits=("ORG-01",),
       ready=True, out={"ORG-01": "ADVISORY"}),
    fx("FX-75", "Correction stage: FACT-03 judged on the suggestion output", stages=["correction"],
       semantic={"FACT-03": "PASS"}, ready=True, out={"FACT-03": "PASS"}),
    fx("FX-76", "Meta ad with a special ad category set", post=P(special_ad_category="HOUSING"), ready=False, blocking=["CH-01"],
       out={"CH-01": "FAIL"}),
    fx("FX-77", "IMG-01 flags a before-and-after image: NEEDS_REVIEW (D-07)", semantic=viol("IMG-01"), ready=False,
       blocking=["IMG-01"], out={"IMG-01": "NEEDS_REVIEW"}),
    fx("FX-78", "Spanish post, Spanish record present but es is not in the study's approved languages",
       study=S(required_disclosures=[D1, D2, D_ES]), post=P(language="es", caption=D_ES["text"]), out={"FED-11": "FAIL"}),
    fx("FX-79", "Study snapshot without required_disclosures: FED-11 cannot assess (missing field, not a failed language)",
       study=no("required_disclosures"), ready=False, blocking=["CTX-01", "FACT-02", "FED-11"],
       out={"FED-11": "UNABLE_TO_ASSESS", "FACT-02": "UNABLE_TO_ASSESS"}),
    fx("FX-80", "FED-01 record and post both without a creative version: the record is bound to nothing, void",
       post=minus(POST, "creative_version_id"), record={"reviewer_id": "rev-1", "attested_at_utc": "2026-11-20T10:00:00Z"},
       hits=("FED-01",), ready=True, out={"FED-01": "NOT_EVALUATED"}),
    fx("FX-81", "Spanish ages as approved ('de 18 a 75 años')", study=S(approved_languages=["en", "es"], required_disclosures=[D1, D2, D_ES]),
       post=P(language="es", caption=D_ES["text"] + " Para personas de 18 a 75 años."), out={"FACT-01": "PASS"}),
    fx("FX-82", "Spanish ages above the approved maximum ('de 18 a 80 años')", study=S(approved_languages=["en", "es"], required_disclosures=[D1, D2, D_ES]),
       post=P(language="es", caption=D_ES["text"] + " Para personas de 18 a 80 años."), out={"FACT-01": "FAIL"}),
    fx("FX-83", "'de 3 a 5 días' is a duration, not an age range", study=S(approved_languages=["en", "es"], required_disclosures=[D1, D2, D_ES]),
       post=P(language="es", caption=D_ES["text"] + " Visitas de 3 a 5 días."), out={"FACT-01": "PASS"}),
]


def spanish_fixtures(bundle):
    """The bundle's 12 labelled Spanish posts, with placeholders filled from a synthetic snapshot."""
    art = bundle["language_artifacts"]["fixtures"]
    fill = {"{DISC_ES}": D_ES["text"], "{INV_ES}": INV_ES["text"], "{NOCOST_ES}": NOCOST_ES["text"], "{CONTACT_URL}": URL,
            "{COMP_AMOUNT}": "$50"}
    base = S(approved_languages=["en", "es"], required_disclosures=[D1, D2, D_ES], approved_phrases=[INV_EN, INV_ES, NOCOST_ES],
             compensation_statement=PAID)
    snapshots = {"base": base, "no_compensation": {**base, "compensation_statement": "none"}, "english_only": S()}
    out = []
    for case in art["cases"]:
        caption = case["caption"]
        for key, value in fill.items():
            caption = caption.replace(key, value)
        # a labelled judgement is the judge's input; deterministic rules are decided by the contract
        semantic = {rule: "PASS" for rule in SEMANTIC_PASS}
        semantic.update({r: "VIOLATION" for r, o in case["expected"].items() if o in ("FAIL", "NEEDS_REVIEW")})
        out.append(fx(case["fixture_id"], "ES: " + case["title"], study=copy.deepcopy(snapshots[case["snapshot"]]),
                      post=P(language="es", caption=caption), semantic=semantic, out=case["expected"]))
    return out


if __name__ == "__main__":
    bundle = json.loads(BUNDLE_PATH.read_text(encoding="utf-8"))
    fixtures = F + spanish_fixtures(bundle)
    doc = {"schema": "nrc.policy-fixtures/0.2", "bundle_version": bundle["bundle"]["bundle_version"], "fixtures": fixtures}
    OUT.parent.mkdir(exist_ok=True)
    OUT.write_text(json.dumps(doc, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(len(fixtures), "fixtures ->", OUT)
