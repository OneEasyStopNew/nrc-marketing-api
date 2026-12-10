# Where a required disclosure counts in validation-only content (NRC-40, product decision of
# 10 Dec): in the caption or in an image is enough for an image post, so the caption's and each
# image's own disclosure FAIL is covered. Only neither is flagged (the disclosures component).

from collections.abc import Iterable, Sequence
from dataclasses import replace
from typing import Final

from app.models.enums import Outcome
from app.models.validation_only import ComponentKind, ComponentStatus
from app.schemas.validation_only import MediaCheck
from app.schemas.validations import Finding, RuleResult, RuleResultValue
from app.services import rules
from app.services.validation_only.images import combined
from app.services.validation_only.ports import ComponentResult

COVERED_REASON: Final = (
    "The required disclosure is elsewhere in the content (the caption or an image), which is "
    "enough for an image post."
)
# A disclosure result the rest of the content can cover: a FAIL, or one left to a person.
_COVERABLE: Final = frozenset({RuleResultValue.FAIL, RuleResultValue.NEEDS_REVIEW})
_UNSETTLED: Final = frozenset({RuleResultValue.NEEDS_REVIEW, RuleResultValue.UNABLE_TO_ASSESS})


def with_found_disclosures(results: Sequence[ComponentResult]) -> list[ComponentResult]:
    """The component results with each disclosure rule the content passes as a whole marked
    covered on the caption and on every image (see the module comment). Content where the
    disclosures component did not pass a rule keeps every result as it was."""
    found = _found(results)
    if not found:
        return list(results)
    adjusted: list[ComponentResult] = []
    for result in results:
        if result.status is not ComponentStatus.COMPLETED or result.outcome is None:
            adjusted.append(result)
        elif result.component is ComponentKind.CAPTION:
            adjusted.append(_covered_component(result, found))
        elif result.component is ComponentKind.IMAGE and result.media_checks:
            checks = [_covered_check(check, found) for check in result.media_checks]
            adjusted.append(replace(combined(checks), provider=result.provider))
        else:
            adjusted.append(result)
    return adjusted


def _found(results: Iterable[ComponentResult]) -> frozenset[str]:
    # The disclosure rules the disclosures component passed over the whole content.
    disclosures = next(
        (result for result in results if result.component is ComponentKind.DISCLOSURES), None
    )
    if disclosures is None or disclosures.status is not ComponentStatus.COMPLETED:
        return frozenset()
    return frozenset(
        item.rule_id for item in disclosures.rule_results if item.result is RuleResultValue.PASS
    )


def _covered_component(result: ComponentResult, found: frozenset[str]) -> ComponentResult:
    covered = _covered_results(result.rule_results, found)
    if covered is None or result.outcome is None:
        return result
    return replace(
        result,
        outcome=_outcome(result.outcome, result.rule_results, covered),
        rule_results=tuple(covered),
        findings=_kept(result.findings, found),
    )


def _covered_check(check: MediaCheck, found: frozenset[str]) -> MediaCheck:
    covered = _covered_results(check.rule_results, found)
    if check.status is not ComponentStatus.COMPLETED or covered is None or check.outcome is None:
        return check
    return check.model_copy(
        update={
            "outcome": _outcome(check.outcome, check.rule_results, covered),
            "rule_results": covered,
            "findings": list(_kept(check.findings, found)),
        }
    )


def _covered_results(
    results: Sequence[RuleResult], found: frozenset[str]
) -> list[RuleResult] | None:
    # None when nothing here is covered, so the result stays exactly as stored.
    if not any(item.rule_id in found and item.result in _COVERABLE for item in results):
        return None
    return [
        item.model_copy(update={"result": RuleResultValue.PASS, "reason": COVERED_REASON})
        if item.rule_id in found and item.result in _COVERABLE
        else item
        for item in results
    ]


def _kept(findings: Iterable[Finding], found: frozenset[str]) -> tuple[Finding, ...]:
    return tuple(finding for finding in findings if finding.rule_id not in found)


def _outcome(stored: Outcome, before: Sequence[RuleResult], after: Sequence[RuleResult]) -> Outcome:
    # What the rule results now give. A stored outcome stricter than its own rule results (a
    # media hold, unsure OCR, missing context) still holds: covering a disclosure never lifts it.
    explained = _derived(before)
    held = (
        [stored]
        if stored is not explained and rules.strictest([stored, explained]) is stored
        else []
    )
    return rules.strictest([_derived(after), *held])


def _derived(results: Iterable[RuleResult]) -> Outcome:
    # As rules.outcome_of, from stored rule results.
    outcome = Outcome.PASS
    for item in results:
        if item.result is RuleResultValue.FAIL and item.mandatory:
            return Outcome.FAIL
        if item.result is RuleResultValue.FAIL or (item.result in _UNSETTLED and item.mandatory):
            outcome = Outcome.NEEDS_REVIEW
    return outcome
