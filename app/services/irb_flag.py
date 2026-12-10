"""The IRB flag (NRC-67): "Needs IRB" when a post names a medication, a laboratory or a sponsor.

Pure functions: no database, no network, no model. NRC's regulatory team sends the post to the
IRB itself, so this only flags, with the words found; it never fails or blocks anything and
never changes a run's outcome. Names come from three places:

- the active bundle's IRB rules (a phrase list, optionally scoped to studies),
- the study snapshot's sponsor and its own irb_terms (product or laboratory),
- the snapshot's irb_review_every_post setting, which flags a post with no name at all.

The checks are phrase matches, not a reading of meaning: a drug name on no list is not found.
"""

from collections.abc import Iterable, Sequence
from dataclasses import dataclass

from app.schemas.tenancy import StudyFacts
from app.schemas.validations import IrbFlag, IrbReason, IrbTerm, IrbTermSource, TextSpan
from app.services.rules import phrase_matches


@dataclass(frozen=True, slots=True)
class IrbRule:
    # An approved bundle rule that raises the flag, already narrowed to this study and input.
    rule_id: str
    rule_version: int
    phrases: tuple[str, ...]


def detect(text: str, facts: StudyFacts, rules: Sequence[IrbRule]) -> IrbFlag:
    terms: list[IrbTerm] = []
    for rule in rules:
        terms.extend(
            _terms(rule.phrases, text, IrbTermSource.BUNDLE_RULE, rule.rule_id, rule.rule_version)
        )
    if facts.sponsor:
        terms.extend(_terms([facts.sponsor], text, IrbTermSource.STUDY_SPONSOR))
    terms.extend(_terms(facts.irb_terms, text, IrbTermSource.STUDY_TERM))
    terms.sort(key=lambda term: (term.span.start, term.span.end))
    reasons: list[IrbReason] = []
    if facts.irb_review_every_post:
        reasons.append(IrbReason.STUDY_SETTING)
    if terms:
        reasons.append(IrbReason.TERM_FOUND)
    return IrbFlag(needed=bool(reasons), reasons=reasons, terms=terms)


def any_needed(flags: Iterable[IrbFlag | None]) -> bool | None:
    """True when any flag is needed; False when every one was checked and none is; None when
    none was checked (a run that is not finished, or was stored before the flag existed)."""
    checked = [flag for flag in flags if flag is not None]
    if not checked:
        return None
    return any(flag.needed for flag in checked)


def _terms(
    phrases: Iterable[str],
    text: str,
    source: IrbTermSource,
    rule_id: str | None = None,
    rule_version: int | None = None,
) -> list[IrbTerm]:
    return [
        IrbTerm(
            text=match.group(),
            span=TextSpan(start=match.start(), end=match.end()),
            source=source,
            rule_id=rule_id,
            rule_version=rule_version,
        )
        for match in phrase_matches(phrases, text)
    ]
