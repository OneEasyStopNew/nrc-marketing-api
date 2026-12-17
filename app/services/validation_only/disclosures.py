# Where a required disclosure counts in validation-only content. Product decision by Prabhu on
# Jira NRC-40, 10 Dec (https://24hlogistics.atlassian.net/browse/NRC-40): for an image post the
# disclosure in the caption or in an image is enough. Only the rules it covers are overridden.
# FACT-02 is not one of them: Firoz decided it is checked on captions only (the active bundle),
# so the disclosures component reports the caption's result for it and nothing here applies.

from collections.abc import Iterable, Sequence
from dataclasses import replace
from typing import Final

from app.models.enums import Outcome, ValidationInputKind
from app.models.validation_only import ComponentKind, ComponentStatus
from app.schemas.policies import PolicyBundleRead
from app.schemas.validation_only import MediaCheck, RuleOverride
from app.schemas.validations import Finding, RuleResult, RuleResultValue
from app.services import rules
from app.services.validation_only.media_checks import IMAGE, combined
from app.services.validation_only.ports import ComponentResult

DISCLOSURE_DECISION: Final = (
    "NRC-40 product decision (Prabhu, 10 Dec): for an image post a required disclosure in the "
    "caption or in an image is enough. https://24hlogistics.atlassian.net/browse/NRC-40"
)
COVERED_REASON: Final = (
    "Covered by the NRC-40 product decision (Prabhu, 10 Dec): the required disclosure is "
    "elsewhere in the content (the caption or an image), which is enough for an image post. "
    "This component's own result is kept in overrides."
)
# Policy rules carry no placement of their own, so the rules the decision covers are named here.
# The decision names the study's required research-and-voluntary disclosure (REC-07). Any other
# disclosure rule keeps each component's own result.
CAPTION_OR_IMAGE_RULES: Final = frozenset({"REC-07"})
# And only while the bundle checks the rule on both the caption and the image.
_CAPTION_AND_IMAGE: Final = frozenset({ValidationInputKind.TEXT, ValidationInputKind.IMAGE})
# A disclosure result the rest of the content can cover: a FAIL, or one left to a person.
_COVERABLE: Final = frozenset({RuleResultValue.FAIL, RuleResultValue.NEEDS_REVIEW})
_UNSETTLED: Final = frozenset({RuleResultValue.NEEDS_REVIEW, RuleResultValue.UNABLE_TO_ASSESS})


def with_found_disclosures(
    results: Sequence[ComponentResult], policy: PolicyBundleRead | None
) -> list[ComponentResult]:
    """The component results with each covered disclosure rule the content passes as a whole
    overridden to PASS on the caption and on every image (see the module comment). The rule's
    original result, reason and findings stay in the component's overrides. A rule outside the
    decision, or content where the disclosures component did not pass it, keeps every result."""
    found = _found(results) & covered_rules(policy)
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
            image = combined(IMAGE, checks)
            overrides = tuple(item for check in checks for item in check.overrides)
            adjusted.append(replace(image, provider=result.provider, overrides=overrides))
        else:
            adjusted.append(result)
    return adjusted


def covered_rules(policy: PolicyBundleRead | None) -> frozenset[str]:
    # The policy's rules the decision allows the caption or an image to cover.
    if policy is None:
        return frozenset()
    return frozenset(
        rule.rule_id
        for rule in policy.rules
        if rule.rule_id in CAPTION_OR_IMAGE_RULES and set(rule.applies_to) >= _CAPTION_AND_IMAGE
    )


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
    overrides = _overrides(result.rule_results, result.findings, found)
    if not overrides or result.outcome is None:
        return result
    covered = _covered_results(result.rule_results, found)
    return replace(
        result,
        outcome=_outcome(result.outcome, result.rule_results, covered),
        rule_results=tuple(covered),
        findings=_kept(result.findings, found),
        overrides=(*result.overrides, *overrides),
    )


def _covered_check(check: MediaCheck, found: frozenset[str]) -> MediaCheck:
    overrides = _overrides(check.rule_results, check.findings, found)
    if check.status is not ComponentStatus.COMPLETED or not overrides or check.outcome is None:
        return check
    covered = _covered_results(check.rule_results, found)
    return check.model_copy(
        update={
            "outcome": _outcome(check.outcome, check.rule_results, covered),
            "rule_results": covered,
            "findings": list(_kept(check.findings, found)),
            "overrides": [*check.overrides, *overrides],
        }
    )


def _is_covered(item: RuleResult, found: frozenset[str]) -> bool:
    return item.rule_id in found and item.result in _COVERABLE


def _overrides(
    results: Sequence[RuleResult], findings: Sequence[Finding], found: frozenset[str]
) -> list[RuleOverride]:
    # The original result, reason and findings of each rule the decision overrides here. Empty
    # when nothing here is covered, so the result stays exactly as stored.
    return [
        RuleOverride(
            rule_id=item.rule_id,
            original_result=item.result,
            original_reason=item.reason,
            findings=[finding for finding in findings if finding.rule_id == item.rule_id],
            decision=DISCLOSURE_DECISION,
        )
        for item in results
        if _is_covered(item, found)
    ]


def _covered_results(results: Sequence[RuleResult], found: frozenset[str]) -> list[RuleResult]:
    return [
        item.model_copy(update={"result": RuleResultValue.PASS, "reason": COVERED_REASON})
        if _is_covered(item, found)
        else item
        for item in results
    ]


def _kept(findings: Iterable[Finding], found: frozenset[str]) -> tuple[Finding, ...]:
    # The findings that still count; an overridden rule's findings move to its override.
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
