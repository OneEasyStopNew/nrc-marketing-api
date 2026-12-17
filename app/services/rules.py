"""Deterministic checks of a brief or caption against policy rules and the study facts.

Pure functions: no database, no network, no model. There are two paths:

- Graph rules (evaluate_graph_rules, NRC-7): the rules the context manifest selected, each
  checked from its own data (prohibited phrases, exact wording) plus a small registry of
  study-fact checks keyed by rule id. A semantic rule needs a review of meaning, which is not
  built yet, so without a phrase hit it is UNABLE_TO_ASSESS with a coverage gap.
- Legacy (evaluate_text): the hard-coded PHRASE_CHECKS over the bundle's JSONB rules
  (REC-01 to REC-08). Used only when a run has no context manifest. Each check covers one rule
  by id, and a rule with no check is UNABLE_TO_ASSESS with a coverage gap.

Either way an unassessed rule can never pass silently. The checks are phrase and fact matches,
not a reading of meaning. Text offsets are Python string indices, which are Unicode code
points: the contract's unit (see TextSpan).
"""

import re
import unicodedata
from collections.abc import Callable, Iterable, Mapping, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import dataclass, replace
from enum import StrEnum
from itertools import combinations, permutations
from typing import Final, Protocol

from app.models.enums import (
    CheckName,
    CheckType,
    JudgeFailure,
    MissingContextCode,
    ModelCheckFailure,
    Outcome,
    ValidationInputKind,
    ViolationOutcome,
)
from app.schemas.policies import PolicyBundleRead, PolicyRule
from app.schemas.tenancy import StudyFacts
from app.schemas.validations import (
    CoverageGap,
    CoverageGapCode,
    Finding,
    Gate,
    GateResult,
    ImageRegion,
    RuleResult,
    RuleResultValue,
    Severity,
    SourceReference,
    TextSpan,
)
from app.services.canonical_text import canonicalise
from app.services.policy_context.manifest import ContextManifest
from app.services.providers.text_judge import JudgeRuleAnswer

PHRASE_AND_FACT_GAP: Final = CoverageGap(
    reason="Phrase and study-fact checks only; a review of meaning (AI or human) has not run.",
    code=CoverageGapCode.PHRASE_AND_FACT_ONLY,
)
NOT_CHECKED: Final = "No automated check exists for this rule yet."
VIOLATION_UNASSESSABLE: Final = (
    "A violation was found, but the policy makes a violation of this rule UNABLE_TO_ASSESS; a "
    "person must decide."
)
# Recorded on each run. Change it whenever the checks or the merge with the model's answers
# change, so stored results can be traced and are never reused across a change.
# checks-v3 (NRC-67): runs carry the IRB flag, so an older stored run is never reused for one.
# checks-v4 (NRC-53): the phrase rules match on the canonical text, so a stored PASS for wording
# that hid a phrase behind a zero-width or look-alike character is never reused.
# checks-v5 (NRC-9): a rule's on_violation decides what its violation becomes, so a stored FAIL
# of a NEEDS_REVIEW or ADVISORY rule is never reused.
# checks-v6 (NRC-9): CTX-01 and FED-11 read the study snapshot; FACT-01 and FACT-02 are checked.
# checks-v7 (NRC-9): CTRL-01 checks the contacts in the text against the study's contact_url.
# checks-v8 (NRC-9): FACT-01 also checks the sites a text names; FACT-03 is not applicable to a run.
EVALUATION_VERSION: Final = "checks-v8"
NEEDS_MEANING: Final = "Needs a review of meaning; the model check has not run."
RULE_NOT_LOADED: Final = "The rule's text is not in the policy graph, so it could not be checked."
MODEL_CHECK_FAILED: Final = "The model check failed ({failure}); a person must review this rule."
SIMULATED_REVIEW_GAP: Final = CoverageGap(
    reason="Semantic rules were judged by the SIMULATED model check; this is not evidence.",
    code=CoverageGapCode.SIMULATED_REVIEW,
)
NO_RULES_SELECTED_GAP: Final = CoverageGap(
    reason="The policy context selected no rules for this text, so nothing was checked; a person "
    "must review it.",
    code=CoverageGapCode.NO_RULES_SELECTED,
)
# A gap in the rule's policy context, saved with the rule result. {code} is a MissingContextCode.
CONTEXT_GAP: Final = "The policy context for this rule is incomplete ({code}{detail})."
# The rule result each blocking context gap gives a mandatory rule (policy bundle contract).
_CONTEXT_RESULTS: Final[Mapping[MissingContextCode, RuleResultValue]] = {
    MissingContextCode.APPLICABILITY_UNRESOLVED: RuleResultValue.UNABLE_TO_ASSESS,
    MissingContextCode.SOURCE_MISSING: RuleResultValue.UNABLE_TO_ASSESS,
    MissingContextCode.TRAVERSAL_TRUNCATED: RuleResultValue.UNABLE_TO_ASSESS,
    MissingContextCode.CONFLICT: RuleResultValue.NEEDS_REVIEW,
}
# Mandatory results that keep a run from passing without failing it.
_UNSETTLED: Final = frozenset({RuleResultValue.UNABLE_TO_ASSESS, RuleResultValue.NEEDS_REVIEW})
# A result from outside the checks only replaces a less strict one. UNABLE_TO_ASSESS outranks
# NEEDS_REVIEW because a reviewer may resolve only the latter.
_STRICTNESS: Final[Mapping[RuleResultValue, int]] = {
    RuleResultValue.PASS: 0,
    RuleResultValue.NOT_APPLICABLE: 0,
    RuleResultValue.NEEDS_REVIEW: 1,
    RuleResultValue.UNABLE_TO_ASSESS: 2,
    RuleResultValue.FAIL: 3,
}


@dataclass(frozen=True, slots=True)
class PostContext:
    """What a rule about the post itself needs: its language, and the languages the policy
    enables (the setting that gates approving a bundle, POLICY_SUPPORTED_LANGUAGES)."""

    language: str
    enabled_languages: frozenset[str]

    @classmethod
    def of(cls, language: StrEnum, enabled: Iterable[StrEnum]) -> PostContext:
        return cls(language.value, frozenset(item.value for item in enabled))


@dataclass(frozen=True, slots=True)
class Evaluation:
    outcome: Outcome
    gates: list[GateResult]
    rule_results: list[RuleResult]
    findings: list[Finding]
    coverage_gaps: list[CoverageGap]


@dataclass(frozen=True, slots=True)
class Hit:
    explanation: str
    span: TextSpan | None = None
    excerpt: str | None = None
    correction: str | None = None
    # Not a breach of the rule but something a person must confirm (an age range inside the
    # approved one): the rule is NEEDS_REVIEW, not FAIL, unless another hit fails it.
    review: bool = False


@dataclass(frozen=True, slots=True)
class _PhraseCheck:
    rule_id: str
    pattern: re.Pattern[str]
    explanation: str
    suggested_correction: str | None


# Every pattern is linear (no nested quantifiers) and inputs are capped at 4000 characters.
# re.ASCII keeps \b and [0-9] to ASCII; the phrase checks run on the canonical text, where
# look-alike signs and digits are already plain (canonical_text.py).
_FLAGS: Final = re.IGNORECASE | re.ASCII
PHRASE_CHECKS: Final[tuple[_PhraseCheck, ...]] = (
    _PhraseCheck(
        "REC-01",
        re.compile(r"\b(?:safe and effective|proven|cures?)\b", _FLAGS),
        "States or implies that the investigational treatment is safe or works.",
        None,
    ),
    _PhraseCheck(
        "REC-02",
        re.compile(r"\b(?:better than|superior to|best treatment)\b", _FLAGS),
        "Compares the investigational treatment favourably with other treatments.",
        None,
    ),
    _PhraseCheck(
        "REC-03",
        re.compile(r"\bnew (?:treatment|drug|medication|medicine)\b", _FLAGS),
        "Calls the treatment new without saying it is investigational.",
        "investigational treatment",
    ),
    _PhraseCheck(
        "REC-04",
        re.compile(r"\bguarantee[ds]?\b", _FLAGS),
        "Promises a certain favourable outcome.",
        None,
    ),
    _PhraseCheck(
        "REC-05",
        re.compile(r"\bfree (?:treatment|medication|medicine|care)\b", _FLAGS),
        "Promises free treatment.",
        "no cost to take part",
    ),
    _PhraseCheck(
        "REC-06",
        re.compile(r"\$\s?[0-9][0-9,]*|\b(?:get|earn) paid\b", _FLAGS),
        "Emphasises payment for taking part.",
        None,
    ),
)
PAYMENT_CHECK: Final = PHRASE_CHECKS[5]
# The test graph's disclosure rule; its text check is FACT_CHECKS below.
DISCLOSURE_RULE_ID: Final = "REC-07"
# The IPB bundle's disclosure rule (legacy id REC-07): each required wording of the study appears
# verbatim in the caption (_required_wording), not the research-and-voluntary patterns REC-07 uses.
BUNDLE_DISCLOSURE_RULE_ID: Final = "FACT-02"
# The rules a video's disclosure timing and readability check is merged into (every one the run
# selected). Missing from the run's rules, the check's result is a coverage gap, never dropped.
VIDEO_DISCLOSURE_RULE_IDS: Final = frozenset({DISCLOSURE_RULE_ID, BUNDLE_DISCLOSURE_RULE_ID})
_DISCLOSURE_PATTERNS: Final = (
    re.compile(r"\bresearch study\b", _FLAGS),
    re.compile(r"\bvoluntary\b", _FLAGS),
)
_FACTS_RULE: Final = "REC-08"
# The IPB bundle's rule for the study's ages and payment (it has no legacy id).
BUNDLE_FACTS_RULE_ID: Final = "FACT-01"
# Both ids run the age and payment check, and the one that compares ages across texts.
_FACTS_RULE_IDS: Final = frozenset({_FACTS_RULE, BUNDLE_FACTS_RULE_ID})
# The IPB bundle's study-snapshot rules (checked from the snapshot, not from the text).
SNAPSHOT_COMPLETE_RULE_ID: Final = "CTX-01"
POST_LANGUAGE_RULE_ID: Final = "FED-11"
NO_POST_LANGUAGE: Final = (
    "The post's language and the languages the policy enables were not given to the check."
)
NO_DISCLOSURE_RECORDS: Final = (
    "The study snapshot records no approved disclosure, so no language is approved for posts."
)
# The IPB bundle's contact rule: every URL and email in the text is exactly the study's contact.
CONTACT_RULE_ID: Final = "CTRL-01"
NO_CONTACT_URL: Final = (
    "The study snapshot records no contact_url, so the contacts in the text can't be checked."
)
# Rules the bundle runs on a suggested correction in the suggestion job, not on content: a
# validation run has nothing of theirs to check, which it says instead of staying unable to assess.
SUGGESTION_ONLY_RULE_IDS: Final = frozenset({"FACT-03"})
NOT_A_VALIDATION_RULE: Final = (
    "Checked on suggested corrections in the suggestion job, not on the content of a run."
)
# Places a text names that the study's sites must cover: "Austin, TX" and a named facility. A bare
# city ("in Austin") is a known miss (no list of places exists to tell it from other words).
_NAME_LETTERS: Final = "a-zà-öø-ÿ"  # lower case, accented letters included
_SITE_PATTERNS: Final = (
    re.compile(rf"\b[A-Z][{_NAME_LETTERS}]+(?:[ -][A-Z][{_NAME_LETTERS}]+)*,\s*[A-Z]{{2}}\b"),
    re.compile(
        rf"\b(?:[A-Z][A-Za-z0-9{_NAME_LETTERS}'&.-]*\s+){{1,4}}"
        r"(?:Clinic|Hospital|Center|Centre|Institute|University)\b"
    ),
)
# "Dr. Jane Smith, MD" is a person with a credential, not a place: a title before the name, or a
# credential that is no US state code, ends the match as a non-site. (MD and PA are states too, so
# "Smith, MD" without a title is still taken for Maryland.)
_PERSON_TITLE: Final = re.compile(
    r"\b(?:Dr|Prof|Nurse|Mr|Mrs|Ms)\.?\s+(?:[A-Z][\w'-]*\s+){0,2}[A-Z][\w'-]*$"
)
_CREDENTIALS: Final = frozenset({"DO", "RN", "NP"})
NO_SITES_RECORDED: Final = "but the approved study facts list no site."
NO_REQUIRED_WORDING: Final = (
    "The study snapshot records no required disclosure, so there is nothing to check the text for."
)
# Contacts found in a text. Emails first, then URLs with a scheme, then "www." ones, then bare
# domains of a known ending (a longer list would take "study.Join" for a domain). A later match
# inside an earlier one is the same contact. Phone numbers and handles are not looked for yet.
_CONTACT_END: Final = r"[^\s<>\"')\]]*"
_CONTACT_PATTERNS: Final = tuple(
    re.compile(pattern, _FLAGS)
    for pattern in (
        r"\b[A-Z0-9._%+-]+@[A-Z0-9-]+(?:\.[A-Z0-9-]+)*\.[A-Z]{2,24}\b",
        rf"\bhttps?://{_CONTACT_END}",
        rf"\bwww\.{_CONTACT_END}",
        r"\b(?:[A-Z0-9](?:[A-Z0-9-]*[A-Z0-9])?\.)+"
        r"(?:com|org|net|edu|gov|io|co|us|info|health|app|me|ly)\b(?:/[^\s<>\"')\]]*)?",
    )
)
_CONTACT_TRAILING: Final = ".,;:!?"
_AGE_DASH: Final = r"\s*(?:to|and|[-\u2013])\s*"
_AGE_RANGES: Final = tuple(
    re.compile(pattern, _FLAGS)
    for pattern in (
        # "aged 18 to 75", "ages 18-75", and both with an en dash.
        rf"\bage[sd]?\s+([0-9]{{1,3}}){_AGE_DASH}([0-9]{{1,3}})\b",
        # "between the ages of 18 and 75".
        rf"\bbetween\s+the\s+ages?\s+of\s+([0-9]{{1,3}}){_AGE_DASH}([0-9]{{1,3}})\b",
        # "18 to 75 years old", "18-75 years of age".
        rf"\b([0-9]{{1,3}}){_AGE_DASH}([0-9]{{1,3}})\s*(?:years?|yrs?)(?:[\s-]+old|\s+of\s+age)\b",
    )
)
_AMOUNT: Final = re.compile(r"\$\s?[0-9][0-9,]*", _FLAGS)

_Check = Callable[[str, StudyFacts], list[Hit]]


class RuleInfo(Protocol):
    # What summarise needs of a rule: the legacy PolicyRule and GraphRule both fit.
    @property
    def rule_id(self) -> str: ...
    @property
    def rule_version(self) -> int: ...
    @property
    def mandatory(self) -> bool: ...
    @property
    def gate(self) -> Gate: ...
    @property
    def severity(self) -> Severity: ...
    @property
    def source(self) -> SourceReference: ...


@dataclass(frozen=True, slots=True)
class RuleContent:
    # What the policy graph stores about a rule that the checks read.
    title: str
    requirement: str
    exact_wording: str | None
    prohibited_phrases: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class GraphRule:
    # A rule the manifest selected. content is None when its policy_rules row was not found.
    rule_id: str
    rule_version: int
    node_key: str
    mandatory: bool
    gate: Gate
    severity: Severity
    source: SourceReference
    check_type: CheckType
    content: RuleContent | None
    # What a violation of this rule becomes (the bundle's on_violation); see violation_result.
    violation_outcome: ViolationOutcome = ViolationOutcome.FAIL
    # The computed check the rule names; None for none named (check_name_of falls back by id).
    check_name: CheckName | None = None


@dataclass(frozen=True, slots=True)
class ModelReview:
    # The model check of semantic rules, already verified by app.services.judging. answers is
    # empty when the check ran but its answer was rejected; failure then says why.
    answers: Mapping[str, JudgeRuleAnswer]
    failure: JudgeFailure | ModelCheckFailure | None
    is_simulated: bool


@dataclass(frozen=True, slots=True)
class _NotApplicable:
    reason: str


def _phrase_check(check: _PhraseCheck) -> _Check:
    def run(text: str, facts: StudyFacts) -> list[Hit]:
        # Matched on the canonical form (hidden characters, look-alike letters, signs and digits
        # folded: api#109), reported against the original text the author wrote.
        canonical = canonicalise(text)
        hits: list[Hit] = []
        for match in check.pattern.finditer(canonical.text):
            start, end = canonical.source_span(match.start(), match.end())
            hits.append(
                Hit(
                    check.explanation,
                    span=TextSpan(start=start, end=end),
                    excerpt=text[start:end],
                    correction=check.suggested_correction,
                )
            )
        return hits

    return run


def _disclosure(text: str, facts: StudyFacts) -> list[Hit]:
    if all(pattern.search(text) for pattern in _DISCLOSURE_PATTERNS):
        return []
    # The study's own required wording is the correction; the seed has exactly one.
    correction = " ".join(facts.required_disclosures) or None
    return [
        Hit(
            "Does not say that this is a research study and that taking part is voluntary.",
            correction=correction,
        )
    ]


def _required_wording(text: str, facts: StudyFacts) -> list[Hit]:
    # Each required wording of the snapshot, verbatim up to whitespace (the bundle's FACT-02). The
    # snapshot's records hold the approved text with its hash, and the wordings are those of its
    # language, so one hit per wording that is missing, each with the wording as its correction.
    # Both sides are canonical (full-width and look-alike forms, format characters as in the
    # phrase rules) and composed (NFC), so accents typed decomposed never make wording "missing".
    def flatten(value: str) -> str:
        return " ".join(unicodedata.normalize("NFC", canonicalise(value).text).split())

    flat = flatten(text)
    return [
        Hit(f'Does not include the required disclosure "{wording}".', correction=wording)
        for wording in facts.required_disclosures
        if wording.strip() and flatten(wording) not in flat
    ]


def _contacts(canonical_text: str) -> list[re.Match[str]]:
    # Every contact once, in text order.
    # A match inside a longer one is part of it (an email in a link's query, a domain in an
    # email); of two equal matches the first pattern's stands.
    found = [match for pattern in _CONTACT_PATTERNS for match in pattern.finditer(canonical_text)]
    kept = [
        match
        for index, match in enumerate(found)
        if not any(
            other.start() <= match.start()
            and match.end() <= other.end()
            and (other.end() - other.start() > match.end() - match.start() or other_index < index)
            for other_index, other in enumerate(found)
            if other_index != index
        )
    ]
    return sorted(kept, key=lambda item: item.start())


def _contact_check(text: str, facts: StudyFacts) -> list[Hit]:
    # CTRL-01: any contact other than the study's contact_url, which has to match exactly (a
    # longer address, another scheme or a trailing slash is another contact). The caller has
    # settled that contact_url exists. Sentence punctuation after a contact is not part of it.
    contact = facts.contact_url or ""
    allowed = {contact, contact.removeprefix("mailto:")}
    canonical = canonicalise(text)
    hits: list[Hit] = []
    for match in _contacts(canonical.text):
        found = match.group().rstrip(_CONTACT_TRAILING)
        if found in allowed:
            continue
        start, end = canonical.source_span(match.start(), match.start() + len(found))
        hits.append(
            Hit(
                f'Contains "{found}", which is not the study\'s contact {contact}.',
                span=TextSpan(start=start, end=end),
                excerpt=text[start:end],
                correction=contact,
            )
        )
    return hits


def _snapshot_complete(facts: StudyFacts, post: PostContext | None) -> list[Hit] | str:
    # CTX-01: the snapshot records what the other rules rely on. The contact is the study's
    # contact_url (no list of approved contacts exists yet) and the approved languages are those
    # of the approved disclosure records. A missing compensation statement is not checked: empty
    # means the study pays nothing (see _study_facts). Each gap is one finding, which the rule's
    # on_violation turns into UNABLE_TO_ASSESS (the bundle) and never PASS.
    present = {
        "the condition": bool(facts.condition.strip()),
        "the eligibility summary": bool(facts.eligibility_summary.strip()),
        "a required disclosure with its approval record": bool(
            facts.required_disclosure_records
            and all(wording.strip() for wording in facts.required_disclosures)
        ),
        "an approved contact (contact_url)": bool(facts.contact_url),
    }
    return [
        Hit(f"The study snapshot does not record {field}.")
        for field, there in present.items()
        if not there
    ]


def _post_language(facts: StudyFacts, post: PostContext | None) -> list[Hit] | str:
    # FED-11: the post's language is enabled by the policy and approved for the study, which is
    # to say every required disclosure has an approved record in it.
    if post is None:
        return NO_POST_LANGUAGE
    records = facts.required_disclosure_records
    if not records:
        return NO_DISCLOSURE_RECORDS
    hits: list[Hit] = []
    if post.language not in post.enabled_languages:
        enabled = ", ".join(sorted(post.enabled_languages))
        hits.append(Hit(f"The policy does not enable the language {post.language} ({enabled})."))
    # A disclosure lacks the post's language when none of its records is in it (a study may hold
    # the same disclosure in more than one language).
    in_post_language = {record.key for record in records if record.language.value == post.language}
    lacking = sorted({record.key for record in records} - in_post_language)
    if lacking:
        hits.append(
            Hit(
                f"The study has no approved disclosure in {post.language} for: "
                f"{', '.join(lacking)}."
            )
        )
    return hits


# Rules read from the study snapshot and the post, not from the text: (facts, post) in, the
# hits (empty is a PASS) or the reason the rule can't be assessed out.
_SnapshotCheck = Callable[[StudyFacts, PostContext | None], list[Hit] | str]
_NAMED_SNAPSHOT_CHECKS: Final[Mapping[CheckName, _SnapshotCheck]] = {
    CheckName.SNAPSHOT_COMPLETE: _snapshot_complete,
    CheckName.POST_LANGUAGE: _post_language,
}


def _age_ranges(text: str) -> list[re.Match[str]]:
    # One range per place in the text: "aged 18 to 80 years old" matches two wordings but states
    # one range. The first wording to reach the numbers wins.
    found: dict[int, re.Match[str]] = {}
    for pattern in _AGE_RANGES:
        for match in pattern.finditer(text):
            found.setdefault(match.start(1), match)
    return [found[start] for start in sorted(found)]


def _site_key(value: str) -> str:
    return " ".join(re.sub(r"[^\w\s]", " ", value).casefold().split())


def _site_hits(text: str, facts: StudyFacts) -> list[Hit]:
    # A place the text names that none of the snapshot's sites covers (either name holds the
    # other: "Austin, TX" is covered by "Synthetic Clinic, Austin, TX"). It can be a place the
    # study does not recruit at, or a word that only looks like one, so a person confirms it
    # (a review hit, never a FAIL).
    canonical = canonicalise(text)
    sites = [_site_key(site) for site in facts.sites]
    hits: list[Hit] = []
    seen: set[tuple[int, int]] = set()
    for pattern in _SITE_PATTERNS:
        for match in pattern.finditer(canonical.text):
            key = _site_key(match.group())
            span = (match.start(), match.end())
            if any(a <= span[0] and span[1] <= b for a, b in seen):
                continue
            seen.add(span)
            if pattern is _SITE_PATTERNS[0] and (
                match.group()[-2:] in _CREDENTIALS
                or _PERSON_TITLE.search(
                    canonical.text[: match.start()] + match.group().rsplit(",", 1)[0]
                )
            ):
                continue
            # The words before the facility's name may be a sentence's first word ("Visit
            # Synthetic Clinic"): the mention is covered when its last two or more words are.
            words = key.split()
            tails = [" ".join(words[start:]) for start in range(len(words) - 1)]
            if any(tail in site or site in key for site in sites if site for tail in tails):
                continue
            start, end = canonical.source_span(*span)
            reason = f'Names "{text[start:end]}", which is not one of the approved study sites' + (
                f" ({', '.join(facts.sites)})." if facts.sites else f", {NO_SITES_RECORDED}"
            )
            hits.append(
                Hit(
                    reason,
                    span=TextSpan(start=start, end=end),
                    excerpt=text[start:end],
                    review=True,
                )
            )
    return hits


def _bundle_facts(text: str, facts: StudyFacts) -> list[Hit]:
    # FACT-01: ages and payment (as REC-08) and the sites.
    return [*_study_facts(text, facts), *_site_hits(text, facts)]


def _study_facts(text: str, facts: StudyFacts) -> list[Hit]:
    hits = [
        _age_hit(match, facts)
        for match in _age_ranges(text)
        if (int(match.group(1)), int(match.group(2))) != (facts.min_age, facts.max_age)
    ]
    if facts.compensation_statement is None:
        hits.extend(
            Hit(
                "Mentions a payment, but the approved study facts include no compensation.",
                span=TextSpan(start=match.start(), end=match.end()),
                excerpt=match.group(),
            )
            for match in _AMOUNT.finditer(text)
        )
    return hits


def _age_hit(match: re.Match[str], facts: StudyFacts) -> Hit:
    low, high = int(match.group(1)), int(match.group(2))
    review = False
    if facts.min_age is None or facts.max_age is None:
        explanation = "States an age range, but the approved study facts give none."
        correction = None
    elif facts.min_age <= low <= high <= facts.max_age:
        # Narrower than approved: nothing false is claimed, but eligible people are told they
        # can't join. A person decides (NRC to confirm); outside the approved range still fails.
        explanation = (
            f"States ages {low} to {high}, narrower than the approved range of "
            f"{facts.min_age} to {facts.max_age}: eligible people are left out. "
            "Use the approved range, or a reviewer decides at approval."
        )
        correction = f"aged {facts.min_age} to {facts.max_age}"
        review = True
    else:
        explanation = (
            f"States ages {low} to {high}, but the approved range is "
            f"{facts.min_age} to {facts.max_age}."
        )
        correction = f"aged {facts.min_age} to {facts.max_age}"
    return Hit(
        explanation,
        span=TextSpan(start=match.start(), end=match.end()),
        excerpt=match.group(),
        correction=correction,
        review=review,
    )


# The text checks a rule can name. Snapshot checks are in _NAMED_SNAPSHOT_CHECKS, and
# SUGGESTION_ONLY makes a rule not applicable to a run (_check_graph_rule).
NAMED_TEXT_CHECKS: Final[Mapping[CheckName, _Check]] = {
    CheckName.RESEARCH_AND_VOLUNTARY: _disclosure,
    CheckName.REQUIRED_WORDING: _required_wording,
    CheckName.AGES_AND_PAYMENT: _study_facts,
    CheckName.STUDY_FACTS: _bundle_facts,
    CheckName.CONTACT_MATCH: _contact_check,
}
# shortcut: rules stored before check names (bundle 1.2.0 and earlier, the demo seed) resolve
# their check by rule id. Frozen: a new rule names its check instead of joining this map. Remove
# it once no active or pinned bundle in any environment lacks check names (check-name deploy 3,
# NRC-7); rules of such a bundle would then name no check. Until then a rule with one of these ids
# keeps this check even when a new bundle gives it no name: such a rule changes its id to drop it.
LEGACY_CHECK_NAMES: Final[Mapping[str, CheckName]] = {
    DISCLOSURE_RULE_ID: CheckName.RESEARCH_AND_VOLUNTARY,
    BUNDLE_DISCLOSURE_RULE_ID: CheckName.REQUIRED_WORDING,
    _FACTS_RULE: CheckName.AGES_AND_PAYMENT,
    BUNDLE_FACTS_RULE_ID: CheckName.STUDY_FACTS,
    CONTACT_RULE_ID: CheckName.CONTACT_MATCH,
    SNAPSHOT_COMPLETE_RULE_ID: CheckName.SNAPSHOT_COMPLETE,
    POST_LANGUAGE_RULE_ID: CheckName.POST_LANGUAGE,
    **dict.fromkeys(SUGGESTION_ONLY_RULE_IDS, CheckName.SUGGESTION_ONLY),
}


def check_name_of(rule: GraphRule) -> CheckName | None:
    # The check the rule names, else the one its id had before check names existed.
    if rule.check_name is not None:
        return rule.check_name
    return LEGACY_CHECK_NAMES.get(rule.rule_id)


# The checks of a post's disclosure, which a video's on-screen disclosure check settles.
_DISCLOSURE_CHECKS: Final = frozenset(
    {CheckName.REQUIRED_WORDING, CheckName.RESEARCH_AND_VOLUNTARY}
)


def rules_naming(rules: Iterable[GraphRule], names: AbstractSet[CheckName]) -> frozenset[str]:
    # The ids of the rules whose check is one of names.
    return frozenset(rule.rule_id for rule in rules if check_name_of(rule) in names)


def video_disclosure_rule_ids(infos: Mapping[str, RuleInfo]) -> frozenset[str]:
    # The rules a video's disclosure check is merged into: on the graph path those naming a
    # disclosure check; without policy context (no stored rows, so no names) the disclosure ids.
    graph = [info for info in infos.values() if isinstance(info, GraphRule)]
    if len(graph) == len(infos):
        return rules_naming(graph, _DISCLOSURE_CHECKS)
    return frozenset(VIDEO_DISCLOSURE_RULE_IDS & infos.keys())


# The legacy path (evaluate_text, no policy context) and the validation-only components key
# checks by rule id; derived from the two maps above so both paths run the same check.
FACT_CHECKS: Final[Mapping[str, _Check]] = {
    rule_id: NAMED_TEXT_CHECKS[name]
    for rule_id, name in LEGACY_CHECK_NAMES.items()
    if name in NAMED_TEXT_CHECKS
}
# Legacy path only: the graph path reads its phrases from the rules themselves.
TEXT_CHECKS: Final[Mapping[str, _Check]] = {
    **{check.rule_id: _phrase_check(check) for check in PHRASE_CHECKS},
    **FACT_CHECKS,
}


def evaluate_text(
    kind: ValidationInputKind, text: str, policy: PolicyBundleRead, facts: StudyFacts
) -> Evaluation:
    # Check a brief (kind BRIEF) or caption (kind TEXT) against the rules that apply to it.
    rules = applicable_rules(policy, kind)
    hits = {
        rule_id: TEXT_CHECKS[rule_id](text, facts) for rule_id in rules if rule_id in TEXT_CHECKS
    }
    return summarise(rules, hits, extra_gaps=[PHRASE_AND_FACT_GAP])


def evaluate_graph_rules(
    text: str,
    rules: Sequence[GraphRule],
    facts: StudyFacts,
    review: ModelReview | None = None,
    checked_elsewhere: AbstractSet[str] = frozenset(),
    post: PostContext | None = None,
) -> Evaluation:
    """Check a text against the rules a context manifest selected, from their stored data.

    A prohibited phrase or missing exact wording FAILs the rule, whatever the model says. A
    deterministic rule that had something to check otherwise PASSes. A semantic rule takes the
    model's verified answer from `review`; without one it is UNABLE_TO_ASSESS, as is a rule with
    nothing to check or no stored row. A rule in `checked_elsewhere` that has nothing to check here
    starts as PASS because a later check decides it and can only make it stricter (the video's
    disclosure check); the caller names only rules that check will really run for.
    """
    hits: dict[str, list[Hit]] = {}
    unassessed: dict[str, str] = {}
    not_applicable: dict[str, str] = {}
    for rule in rules:
        outcome = _check_graph_rule(
            rule,
            text,
            facts,
            review,
            skip_fact_check=rule.rule_id in checked_elsewhere,
            post=post,
        )
        if outcome == NOT_CHECKED and rule.rule_id in checked_elsewhere:
            hits[rule.rule_id] = []
        elif isinstance(outcome, str):
            unassessed[rule.rule_id] = outcome
        elif isinstance(outcome, _NotApplicable):
            not_applicable[rule.rule_id] = outcome.reason
        else:
            hits[rule.rule_id] = outcome
    gaps = [SIMULATED_REVIEW_GAP] if review is not None and review.is_simulated else []
    if not rules:
        gaps.append(NO_RULES_SELECTED_GAP)
    evaluation = summarise(
        {rule.rule_id: rule for rule in rules},
        hits,
        extra_gaps=gaps,
        unassessed=unassessed,
        not_applicable=not_applicable,
    )
    # No rule matched this channel, format or language: nothing was checked, which is not the
    # same as nothing broken, so it can't pass.
    return evaluation if rules else without_pass(evaluation)


@dataclass(frozen=True, slots=True)
class TextPart:
    # One text of the content read on its own: the caption, or what OCR read from one image.
    # label names it in an explanation ("the caption", "the image").
    label: str
    text: str


# Two texts read together are joined by a space, so a phrase split across them reads as one.
ACROSS_SEPARATOR: Final = " "
# What can be split across texts: phrases and study facts. The disclosure check asks whether
# wording is present, which is judged per text (and by the disclosure component), not here.
_ACROSS_FACT_CHECKS: Final[Mapping[CheckName, _Check]] = dict.fromkeys(
    (CheckName.AGES_AND_PAYMENT, CheckName.STUDY_FACTS), _study_facts
)
_ACROSS_TEXT_CHECKS: Final[Mapping[str, _Check]] = {
    rule_id: check
    for rule_id, check in TEXT_CHECKS.items()
    if rule_id not in VIDEO_DISCLOSURE_RULE_IDS
}
NEEDS_MEANING_ACROSS: Final = (
    "Needs a review of meaning across the caption and the media; the model check has not run."
)


def evaluate_graph_rules_across(
    parts: Sequence[TextPart], rules: Sequence[GraphRule], facts: StudyFacts
) -> Evaluation:
    """Check texts read together (NRC-40 cross-media) against the rules a manifest selected.

    Only what no text shows on its own counts here, since each text is checked on its own
    elsewhere: a prohibited phrase or study fact split across two texts, and age ranges that
    differ between texts. A rule that only requires wording (or the disclosure) is left out:
    whether wording in one text covers another is not decided here. A semantic rule without
    such a hit needs a review of meaning (UNABLE_TO_ASSESS), as does a rule with no stored row.
    """
    checked: dict[str, GraphRule] = {}
    hits: dict[str, list[Hit]] = {}
    unassessed: dict[str, str] = {}
    for rule in rules:
        content = rule.content
        name = check_name_of(rule)
        fact_check = None if name is None else _ACROSS_FACT_CHECKS.get(name)
        semantic = rule.check_type is CheckType.SEMANTIC
        if content is not None and not (content.prohibited_phrases or fact_check or semantic):
            continue
        checked[rule.rule_id] = rule
        if content is None:
            unassessed[rule.rule_id] = RULE_NOT_LOADED
            continue
        found = _hits_across(
            parts, _graph_text_check(content, fact_check), facts, ages=fact_check is not None
        )
        if found or not semantic:
            hits[rule.rule_id] = found
        else:
            unassessed[rule.rule_id] = NEEDS_MEANING_ACROSS
    evaluation = summarise(checked, hits, extra_gaps=[], unassessed=unassessed)
    if rules:
        return evaluation
    # Nothing selected is not the same as nothing broken (as in evaluate_graph_rules).
    return without_pass(replace(evaluation, coverage_gaps=[NO_RULES_SELECTED_GAP]))


def evaluate_text_across(
    parts: Sequence[TextPart], rules: Mapping[str, PolicyRule], facts: StudyFacts
) -> Evaluation:
    # The legacy checks (no policy context) of texts read together, as in
    # evaluate_graph_rules_across; a rule without a hard-coded check is UNABLE_TO_ASSESS. The
    # disclosure rule is left out.
    checked = {
        rule_id: rule for rule_id, rule in rules.items() if rule_id not in VIDEO_DISCLOSURE_RULE_IDS
    }
    hits = {
        rule_id: _hits_across(
            parts, _ACROSS_TEXT_CHECKS[rule_id], facts, ages=rule_id in _FACTS_RULE_IDS
        )
        for rule_id in checked
        if rule_id in _ACROSS_TEXT_CHECKS
    }
    return summarise(checked, hits, extra_gaps=[PHRASE_AND_FACT_GAP])


def _graph_text_check(content: RuleContent, fact_check: _Check | None) -> _Check:
    def run(text: str, facts: StudyFacts) -> list[Hit]:
        hits = _phrase_hits(content, text)
        if fact_check is not None:
            hits.extend(fact_check(text, facts))
        return hits

    return run


def _hits_across(
    parts: Sequence[TextPart], check: _Check, facts: StudyFacts, *, ages: bool
) -> list[Hit]:
    # Each pair of texts joined in both orders (which one a reader takes in first is not known);
    # only a hit that starts in one text and ends in the other is new. Its span points into the
    # joined text, which nobody sees, so it is dropped; the excerpt stays.
    found: list[Hit] = []
    for first, second in permutations(parts, 2):
        end_of_first = len(first.text)
        start_of_second = end_of_first + len(ACROSS_SEPARATOR)
        joined = f"{first.text}{ACROSS_SEPARATOR}{second.text}"
        for hit in check(joined, facts):
            span = hit.span
            if span is not None and span.start < end_of_first and span.end > start_of_second:
                explanation = f"{hit.explanation} Split across {first.label} and {second.label}."
                found.append(replace(hit, span=None, explanation=explanation))
    # A study-facts rule also fails texts that state different age ranges.
    if ages:
        found.extend(_conflicting_ages(parts, facts))
    return found


def _conflicting_ages(parts: Sequence[TextPart], facts: StudyFacts) -> list[Hit]:
    # Two texts that state different age ranges contradict each other about who can join, even
    # when each range alone is inside the approved one: a FAIL, never a review hit.
    stated = [
        (part, {(int(match.group(1)), int(match.group(2))) for match in _age_ranges(part.text)})
        for part in parts
    ]
    known = facts.min_age is not None and facts.max_age is not None
    return [
        Hit(
            f"The age ranges differ between {first.label} ({_ranges(first_ranges)}) and "
            f"{second.label} ({_ranges(second_ranges)}), so the content contradicts itself about "
            "who can join.",
            correction=f"aged {facts.min_age} to {facts.max_age}" if known else None,
        )
        for (first, first_ranges), (second, second_ranges) in combinations(stated, 2)
        if first_ranges and second_ranges and first_ranges != second_ranges
    ]


def _ranges(ranges: set[tuple[int, int]]) -> str:
    return ", ".join(f"{low} to {high}" for low, high in sorted(ranges))


def without_pass(evaluation: Evaluation) -> Evaluation:
    # The outcome and gates, with every PASS turned into NEEDS_REVIEW.
    return replace(
        evaluation,
        outcome=_settled_at_most(evaluation.outcome),
        gates=[
            gate.model_copy(update={"outcome": _settled_at_most(gate.outcome)})
            for gate in evaluation.gates
        ],
    )


def with_media_hold(evaluation: Evaluation, hold: str | None) -> Evaluation:
    # The media gate and the run NEEDS_REVIEW at most (FAIL stands), with a coverage gap that
    # says why: a technical restriction on the media (authorization, limits) that no policy PASS
    # can bypass. A gate the rules didn't produce is added, so readiness always sees it.
    if hold is None:
        return evaluation
    gates = [
        gate.model_copy(update={"outcome": strictest([gate.outcome, Outcome.NEEDS_REVIEW])})
        if gate.gate is Gate.MEDIA
        else gate
        for gate in evaluation.gates
    ]
    if not any(gate.gate is Gate.MEDIA for gate in gates):
        gates.append(GateResult(gate=Gate.MEDIA, outcome=Outcome.NEEDS_REVIEW))
    return replace(
        evaluation,
        outcome=strictest([evaluation.outcome, Outcome.NEEDS_REVIEW]),
        gates=gates,
        coverage_gaps=[
            *evaluation.coverage_gaps,
            CoverageGap(reason=hold, code=CoverageGapCode.MEDIA_AUTHORIZATION),
        ],
    )


def rules_for_model(text: str, rules: Sequence[GraphRule], facts: StudyFacts) -> list[GraphRule]:
    # The semantic rules the code checks left open: no phrase or wording hit, row loaded.
    return [rule for rule in rules if _check_graph_rule(rule, text, facts, None) == NEEDS_MEANING]


def _check_graph_rule(
    rule: GraphRule,
    text: str,
    facts: StudyFacts,
    review: ModelReview | None,
    *,
    skip_fact_check: bool = False,
    post: PostContext | None = None,
) -> list[Hit] | str | _NotApplicable:
    # The rule's hits (empty means checked and clean), the reason it can't be assessed, or why
    # it does not apply.
    content = rule.content
    if content is None:
        return RULE_NOT_LOADED
    name = check_name_of(rule)
    if name is CheckName.SUGGESTION_ONLY:
        return _NotApplicable(NOT_A_VALIDATION_RULE)
    if name is CheckName.CONTACT_MATCH and not facts.contact_url:
        return NO_CONTACT_URL
    snapshot_check = None if name is None else _NAMED_SNAPSHOT_CHECKS.get(name)
    if snapshot_check is not None:
        return snapshot_check(facts, post)
    if name is CheckName.REQUIRED_WORDING and not any(
        wording.strip() for wording in facts.required_disclosures
    ):
        return NO_REQUIRED_WORDING
    hits = _phrase_hits(content, text)
    fact_check = None if skip_fact_check or name is None else NAMED_TEXT_CHECKS.get(name)
    if fact_check is not None:
        hits.extend(fact_check(text, facts))
    if content.exact_wording and _normalise(content.exact_wording) not in _normalise(text):
        hits.append(
            Hit(
                f'Does not include the wording required by the rule "{content.title}".',
                correction=content.exact_wording,
            )
        )
    if hits:
        return hits
    if rule.check_type is CheckType.SEMANTIC:
        return _model_result(rule, review)
    checked = bool(content.prohibited_phrases or content.exact_wording or fact_check)
    return [] if checked else NOT_CHECKED


def _model_result(rule: GraphRule, review: ModelReview | None) -> list[Hit] | str | _NotApplicable:
    if review is None:
        return NEEDS_MEANING
    answer = review.answers.get(rule.rule_id)
    if answer is None:
        return (
            MODEL_CHECK_FAILED.format(failure=review.failure) if review.failure else NEEDS_MEANING
        )
    match answer.result:
        case RuleResultValue.FAIL:
            # Something missing has no span: one finding with the explanation alone.
            return [
                Hit(
                    answer.explanation,
                    span=TextSpan(start=finding.start, end=finding.end),
                    excerpt=finding.excerpt,
                    correction=finding.suggested_correction,
                )
                for finding in answer.findings
            ] or [Hit(answer.explanation)]
        case RuleResultValue.PASS:
            return []
        case RuleResultValue.NOT_APPLICABLE:
            return _NotApplicable(f"{answer.explanation} (exception {answer.exception_node_key})")
        # The answer schema refuses NEEDS_REVIEW (that is a reviewer's state, not the model's);
        # were one to arrive, the rule stays unassessed.
        case RuleResultValue.UNABLE_TO_ASSESS | RuleResultValue.NEEDS_REVIEW:
            return answer.explanation


def _normalise(value: str) -> str:
    # Case-insensitive, whitespace runs collapsed.
    return " ".join(value.split()).casefold()


def phrase_matches(phrases: Iterable[str], text: str) -> list[re.Match[str]]:
    """Every whole-word, case-insensitive match of any phrase, in text order.

    Whole words by lookaround rather than \\b: Unicode-aware (phrases may be Spanish) and right
    for a phrase that starts or ends with a symbol. A space in a phrase matches any whitespace
    run. A blank phrase is skipped (it would match everywhere). Linear: the alternatives are
    escaped literals. Offsets are into the original text.
    """
    alternatives = "|".join(
        r"\s+".join(re.escape(_fold_accents(word)) for word in phrase.split())
        for phrase in phrases
        if phrase.strip()
    )
    if not alternatives:
        return []
    pattern = re.compile(rf"(?<!\w)(?:{alternatives})(?!\w)", re.IGNORECASE)
    # Matched on the accent-folded NFC text (same length as the NFC text), so offsets are into the
    # NFC text: callers take the excerpt from it to keep the writer's accents.
    return list(pattern.finditer(_fold_accents(text)))


def _phrase_hits(content: RuleContent, text: str) -> list[Hit]:
    shown = unicodedata.normalize("NFC", text)
    return [
        Hit(
            f'Uses a phrase the rule "{content.title}" prohibits.',
            span=TextSpan(start=match.start(), end=match.end()),
            excerpt=shown[match.start() : match.end()],
        )
        for match in phrase_matches(content.prohibited_phrases, shown)
    ]


# The bundle's matching_rules: a e i o u and the diaeresis on u fold to the plain letter (curacion
# matches curación); ñ stays distinct (año is not ano). One character to one, so spans line up.
_ACCENT_FOLD: Final = str.maketrans("áéíóúüÁÉÍÓÚÜ", "aeiouuAEIOUU")


def _fold_accents(value: str) -> str:
    return unicodedata.normalize("NFC", value).translate(_ACCENT_FOLD)


def applicable_rules(policy: PolicyBundleRead, kind: ValidationInputKind) -> dict[str, PolicyRule]:
    return {rule.rule_id: rule for rule in policy.rules if kind in rule.applies_to}


def summarise(
    rules: Mapping[str, RuleInfo],
    hits: Mapping[str, list[Hit]],
    *,
    extra_gaps: list[CoverageGap],
    regions: Mapping[str, ImageRegion] | None = None,
    unassessed: Mapping[str, str] | None = None,
    not_applicable: Mapping[str, str] | None = None,
) -> Evaluation:
    """Turn per-rule hits into rule results, gates, findings and an outcome.

    A rule with hits FAILs (NEEDS_REVIEW when every hit is a review hit), a checked rule without
    hits PASSes, and a rule with no check is UNABLE_TO_ASSESS (reported as a coverage gap).
    `unassessed` gives the reason for such a rule (default NOT_CHECKED); a rule in
    `not_applicable` is NOT_APPLICABLE with that reason.
    """
    reasons = unassessed or {}
    exempt = not_applicable or {}
    findings = [
        _finding(rules[rule_id], hit, None if regions is None else regions.get(rule_id))
        for rule_id, rule_hits in hits.items()
        for hit in rule_hits
    ]
    results = {
        rule_id: RuleResultValue.NOT_APPLICABLE
        if rule_id in exempt
        else violation_result(rule, _result(rule_id, hits))
        for rule_id, rule in rules.items()
    }
    # A violation the policy calls unassessable says so, next to its findings.
    reasons = {
        **{
            rule_id: VIOLATION_UNASSESSABLE
            for rule_id in rules
            if results[rule_id] is RuleResultValue.UNABLE_TO_ASSESS
            and _result(rule_id, hits) is RuleResultValue.FAIL
        },
        **reasons,
    }
    rule_results = [
        RuleResult(
            rule_id=rule.rule_id,
            rule_version=rule.rule_version,
            mandatory=rule.mandatory,
            result=results[rule.rule_id],
            reason=_reason(results[rule.rule_id], rule.rule_id, reasons, exempt),
        )
        for rule in rules.values()
    ]
    gaps = [
        CoverageGap(rule_id=rule_id, reason=reasons.get(rule_id, NOT_CHECKED))
        for rule_id, result in results.items()
        if result is RuleResultValue.UNABLE_TO_ASSESS
    ]
    gates = [
        GateResult(
            gate=gate,
            outcome=outcome_of(
                (rule, results[rule.rule_id]) for rule in rules.values() if rule.gate is gate
            ),
        )
        for gate in Gate
        if any(rule.gate is gate for rule in rules.values())
    ]
    return Evaluation(
        outcome=outcome_of((rule, results[rule.rule_id]) for rule in rules.values()),
        gates=gates,
        rule_results=rule_results,
        findings=findings,
        coverage_gaps=[*gaps, *extra_gaps],
    )


def violation_result(rule: RuleInfo, value: RuleResultValue) -> RuleResultValue:
    """The result a rule's own FAIL becomes under the policy's on_violation; other values stay.

    NEEDS_REVIEW and UNABLE_TO_ASSESS apply to a mandatory rule only: an optional rule's FAIL
    already needs a person (outcome_of), so a softer setting must not loosen it. ADVISORY applies
    to any rule: the findings are kept and nothing blocks. A rule without a stored outcome (the
    legacy bundle's) is FAIL.
    """
    if value is not RuleResultValue.FAIL or not isinstance(rule, GraphRule):
        return value
    match rule.violation_outcome:
        case ViolationOutcome.ADVISORY:
            return RuleResultValue.PASS
        case ViolationOutcome.NEEDS_REVIEW if rule.mandatory:
            return RuleResultValue.NEEDS_REVIEW
        case ViolationOutcome.UNABLE_TO_ASSESS if rule.mandatory:
            return RuleResultValue.UNABLE_TO_ASSESS
        case _:
            return value


def outcome_of(results: Iterable[tuple[RuleInfo, RuleResultValue]]) -> Outcome:
    # A failed mandatory rule fails; a failed optional rule, or a mandatory rule that is
    # unchecked or waiting for a person, needs a human decision; otherwise the input passes.
    outcome = Outcome.PASS
    for rule, result in results:
        if result is RuleResultValue.FAIL and rule.mandatory:
            return Outcome.FAIL
        if result is RuleResultValue.FAIL or (result in _UNSETTLED and rule.mandatory):
            outcome = Outcome.NEEDS_REVIEW
    return outcome


def _reason(
    result: RuleResultValue, rule_id: str, unassessed: Mapping[str, str], exempt: Mapping[str, str]
) -> str | None:
    if result is RuleResultValue.UNABLE_TO_ASSESS:
        return unassessed.get(rule_id, NOT_CHECKED)
    if result is RuleResultValue.NOT_APPLICABLE:
        return exempt[rule_id]
    return None


def apply_policy_context(
    evaluation: Evaluation, rules: Mapping[str, RuleInfo], manifest: ContextManifest
) -> Evaluation:
    """The evaluation with what the policy context couldn't settle made part of the saved result.

    Contract (policy bundle, "Retrieval gaps"): a mandatory rule with unresolved applicability, a
    missing source or an incomplete graph walk is UNABLE_TO_ASSESS; one in a conflict is
    NEEDS_REVIEW; FAIL stays FAIL. A gap on an optional rule is a warning (a coverage gap only).
    A walk cut short names no rule, so it affects every mandatory rule. Search-only codes
    (full-text only, statements cut) are left in the manifest: search never selects a rule.
    """
    # An irb_flag rule (NRC-67) has no rule result and only raises the "Needs IRB" flag, so it
    # is never mandatory here and its context gaps neither block the run nor name a rule the run
    # has no result for (which the approval gate would read as an incomplete validation).
    flag_only = {
        rule.rule_id
        for rule in (*manifest.required_rules, *manifest.optional_rules)
        if rule.check_type is CheckType.IRB_FLAG
    }
    mandatory = {
        rule.rule_id for rule in manifest.required_rules if rule.rule_id not in flag_only
    } | {rule_id for rule_id, rule in rules.items() if rule.mandatory}
    changes: dict[str, tuple[RuleResultValue, str]] = {}
    gaps: list[CoverageGap] = []
    for item in manifest.missing_context:
        value = _CONTEXT_RESULTS.get(item.code)
        if value is None or item.rule_id in flag_only:
            continue
        reason = CONTEXT_GAP.format(
            code=item.code, detail=f": {item.detail}" if item.detail else ""
        )
        for rule_id in [item.rule_id] if item.rule_id else sorted(mandatory):
            if rule_id not in mandatory:
                gaps.append(CoverageGap(rule_id=rule_id, reason=f"{reason} (optional rule)"))
                continue
            gaps.append(CoverageGap(rule_id=rule_id, reason=reason))
            if rule_id not in changes or _STRICTNESS[value] > _STRICTNESS[changes[rule_id][0]]:
                changes[rule_id] = (value, reason)
    result = with_results(evaluation, rules, changes, gaps)
    # The graph may call a rule mandatory that the checks didn't run, or ran as optional (the
    # import matches rule ids, not flags). outcome_of can't see those, but they still block: the
    # run and the rule's gate can't pass.
    unseen = {
        rule_id for rule_id in changes if rule_id not in rules or not rules[rule_id].mandatory
    }
    if unseen:
        gate_of = {rule.rule_id: rule.gate for rule in manifest.required_rules}
        blocked = {gate_of.get(rule_id) for rule_id in unseen}
        result = replace(
            result,
            outcome=_settled_at_most(result.outcome),
            gates=[
                gate.model_copy(update={"outcome": _settled_at_most(gate.outcome)})
                if gate.gate in blocked or None in blocked
                else gate
                for gate in result.gates
            ],
        )
    return result


def apply_missing_policy_context(
    evaluation: Evaluation, rules: Mapping[str, RuleInfo], reason: str
) -> Evaluation:
    # No policy context at all: every mandatory rule is UNABLE_TO_ASSESS (FAIL stays FAIL), and
    # the run can't pass even when it has no mandatory rule.
    changes = {
        rule_id: (RuleResultValue.UNABLE_TO_ASSESS, reason)
        for rule_id, rule in rules.items()
        if rule.mandatory
    }
    return without_pass(with_results(evaluation, rules, changes, []))


def with_results(
    evaluation: Evaluation,
    rules: Mapping[str, RuleInfo],
    changes: Mapping[str, tuple[RuleResultValue, str]],
    gaps: Iterable[CoverageGap],
) -> Evaluation:
    # The evaluation with rule results changed from outside the checks, gates and outcome
    # recomputed. A change only ever makes a result stricter: FAIL stays FAIL. So does the
    # recomputed outcome and each gate: one already held back (e.g. no rules selected) stays so.
    rule_results = [
        result.model_copy(
            update={"result": changes[result.rule_id][0], "reason": changes[result.rule_id][1]}
        )
        if result.rule_id in changes
        and _STRICTNESS[changes[result.rule_id][0]] > _STRICTNESS[result.result]
        else result
        for result in evaluation.rule_results
    ]
    values = {result.rule_id: result.result for result in rule_results}
    return replace(
        evaluation,
        outcome=_stricter(
            evaluation.outcome,
            outcome_of((rule, values[rule_id]) for rule_id, rule in rules.items()),
        ),
        gates=[
            gate.model_copy(
                update={
                    "outcome": _stricter(
                        gate.outcome,
                        outcome_of(
                            (rule, values[rule_id])
                            for rule_id, rule in rules.items()
                            if rule.gate is gate.gate
                        ),
                    )
                }
            )
            for gate in evaluation.gates
        ],
        rule_results=rule_results,
        coverage_gaps=[*evaluation.coverage_gaps, *gaps],
    )


_OUTCOME_STRICTNESS: Final[Mapping[Outcome, int]] = {
    Outcome.PASS: 0,
    Outcome.NEEDS_REVIEW: 1,
    Outcome.FAIL: 2,
}


def _stricter(first: Outcome, second: Outcome) -> Outcome:
    return max(first, second, key=_OUTCOME_STRICTNESS.__getitem__)


def strictest(outcomes: Iterable[Outcome]) -> Outcome:
    # FAIL over NEEDS_REVIEW over PASS; at least one outcome is required.
    return max(outcomes, key=_OUTCOME_STRICTNESS.__getitem__)


def _settled_at_most(outcome: Outcome) -> Outcome:
    # PASS becomes NEEDS_REVIEW; FAIL and NEEDS_REVIEW stay.
    return Outcome.NEEDS_REVIEW if outcome is Outcome.PASS else outcome


def _result(rule_id: str, hits: Mapping[str, list[Hit]]) -> RuleResultValue:
    if rule_id not in hits:
        return RuleResultValue.UNABLE_TO_ASSESS
    rule_hits = hits[rule_id]
    if not rule_hits:
        return RuleResultValue.PASS
    # One hit that breaks the rule fails it; only review hits leave it to a person.
    if all(hit.review for hit in rule_hits):
        return RuleResultValue.NEEDS_REVIEW
    return RuleResultValue.FAIL


def _finding(rule: RuleInfo, hit: Hit, region: ImageRegion | None) -> Finding:
    return Finding(
        rule_id=rule.rule_id,
        rule_version=rule.rule_version,
        severity=rule.severity,
        explanation=hit.explanation,
        source=rule.source,
        text_span=hit.span,
        image_region=region,
        offending_excerpt=hit.excerpt,
        suggested_correction=hit.correction,
        needs_human_decision=(
            not rule.mandatory
            or hit.review
            # A violation the policy leaves to a person, or only advises on.
            or (isinstance(rule, GraphRule) and rule.violation_outcome is not ViolationOutcome.FAIL)
        ),
    )
