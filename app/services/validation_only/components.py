"""Component validators wired from what main has today (NRC-40).

- caption: NRC-5's policy context and NRC-7's checks of the rules it selects, through the same
  helpers a caption validation job uses (validations.gather_context and graph_rules); the model
  check of semantic rules runs on the worker only, so those rules need review here.
- disclosures: the policy's disclosure rules (those citing the study's required_disclosures)
  run over every text the other components read; media that could not be read keeps it open.
- image: NRC-8's image validation job on each uploaded image (validation_only.images).
- video, cross-media: not wired (NotAvailableValidator) until NRC-9 and media text exist.
"""

from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Final

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.models.enums import PolicyContextReason, ValidationInputKind
from app.models.validation_only import ComponentKind, ComponentStatus
from app.schemas.policies import PolicyRule
from app.schemas.tenancy import StudyFacts
from app.schemas.validations import CoverageGap, Gate, RuleResult, RuleResultValue
from app.services import rules, validations
from app.services.policy_context import PolicyContextProvider
from app.services.validation_only.images import UploadedImageValidator
from app.services.validation_only.ports import (
    ComponentResult,
    ComponentValidator,
    NotAvailableValidator,
    ValidationSubject,
)

CAPTION_PROVIDER: Final = "nrc7-rules+nrc5-context"
DISCLOSURE_PROVIDER: Final = "nrc7-rules"
# Policy rules that cite this study-snapshot clause are disclosure rules (REC-07 in the seed).
DISCLOSURE_CLAUSE: Final = "required_disclosures"
STUDY_CONTEXT_GAP: Final = CoverageGap(
    reason="The study has no approved snapshot, so study-fact checks could not run."
)
# Stand-in facts when the study has none: only phrase checks run, never study-fact checks.
_NO_FACTS: Final = StudyFacts(
    condition="",
    eligibility_summary="",
    sites=[],
    approved_claims=[],
    required_disclosures=[],
    approved_claim_records=[],
    required_disclosure_records=[],
)
_EXTRACTORS: Final = (ComponentKind.CAPTION, ComponentKind.IMAGE, ComponentKind.VIDEO)
# Which unread component the disclosure check reports first: a pending one makes it wait.
_UNREAD_RANK: Final[Mapping[ComponentStatus, int]] = {
    ComponentStatus.PENDING: 0,
    ComponentStatus.EXTRACTION_FAILED: 1,
    ComponentStatus.RULES_MISSING: 2,
}


@dataclass(frozen=True, slots=True)
class CaptionRulesValidator:
    """The caption checked the way a caption validation job checks it (NRC-7), in the request.

    The policy context comes from validations.gather_context (NRC-5) and the outcome from the
    rules it selected (rules.evaluate_graph_rules); without context, the legacy rules decide and
    the caption can't pass. The model check runs only on the worker (NRC-7), so a semantic rule
    stays UNABLE_TO_ASSESS here and the caption needs review.
    """

    context_provider: PolicyContextProvider
    context_timeout_seconds: float
    component: ComponentKind = ComponentKind.CAPTION

    async def check(
        self,
        db: AsyncSession,
        subject: ValidationSubject,
        earlier: Mapping[ComponentKind, ComponentResult],
        previous: ComponentResult | None,
    ) -> ComponentResult:
        caption = subject.caption or ""
        policy = subject.policy
        if policy is None:
            return _rules_missing(self.component, "The tenant has no active policy.")
        checked = rules.applicable_rules(policy, ValidationInputKind.TEXT)
        if not checked:
            return _rules_missing(self.component, "No policy rule applies to captions.")

        target = _target(subject, caption)
        detail = "Checked against the active policy with NRC-7 phrase and study-fact rules."
        if target is None:
            # No approved snapshot: no context (it needs one) and phrase checks only; a
            # study-fact rule without facts stays UNABLE_TO_ASSESS.
            hits = {
                rule_id: rules.TEXT_CHECKS[rule_id](caption, _NO_FACTS)
                for rule_id, rule in checked.items()
                if rule_id in rules.TEXT_CHECKS and rule.gate is not Gate.STUDY_FACTS
            }
            evaluation = rules.apply_missing_policy_context(
                rules.summarise(
                    checked, hits, extra_gaps=[rules.PHRASE_AND_FACT_GAP, STUDY_CONTEXT_GAP]
                ),
                checked,
                validations.CONTEXT_UNAVAILABLE_RULE,
            )
            gaps = [_context_gap(PolicyContextReason.SNAPSHOT_NOT_FOUND)]
        else:
            stored, gaps = await validations.gather_context(
                db,
                subject.tenant_id,
                subject.actor,
                self.context_provider,
                self.context_timeout_seconds,
                ValidationInputKind.TEXT,
                caption,
                target,
                policy,
                datetime.now(tz=UTC),
            )
            if stored is None:
                evaluation = rules.apply_missing_policy_context(
                    rules.evaluate_text(ValidationInputKind.TEXT, caption, policy, target.facts),
                    checked,
                    validations.CONTEXT_UNAVAILABLE_RULE,
                )
            else:
                selected = await validations.graph_rules(
                    db, subject.tenant_id, stored.manifest, policy
                )
                evaluation = rules.apply_policy_context(
                    rules.evaluate_graph_rules(caption, selected, target.facts),
                    {rule.rule_id: rule for rule in selected},
                    stored.manifest,
                )
                detail = (
                    "Checked by NRC-7's code checks against the rules the policy context "
                    f"selected (no model check in a request). Policy context manifest {stored.id}."
                )
        return ComponentResult(
            component=self.component,
            status=ComponentStatus.COMPLETED,
            outcome=evaluation.outcome,
            detail=detail,
            rule_results=tuple(evaluation.rule_results),
            findings=tuple(evaluation.findings),
            coverage_gaps=(*evaluation.coverage_gaps, *gaps),
            extracted_text=caption,
            provider=CAPTION_PROVIDER,
        )


def _target(subject: ValidationSubject, caption: str) -> validations.Target | None:
    # What validations.gather_context reads of the content and its study snapshot. None without
    # an approved snapshot: policy context is gathered against one.
    if (
        subject.study_snapshot_id is None
        or subject.study_snapshot_version is None
        or subject.study_facts is None
    ):
        return None
    return validations.Target(
        prompt="",
        caption=caption,
        language=subject.language,
        channel=subject.channel,
        post_format=subject.post_format,
        facts=subject.study_facts,
        snapshot_id=subject.study_snapshot_id,
        snapshot_version=subject.study_snapshot_version,
    )


def _context_gap(reason: str) -> CoverageGap:
    return CoverageGap(reason=validations.CONTEXT_UNAVAILABLE_GAP.format(reason=reason))


@dataclass(frozen=True, slots=True)
class DisclosureCoverageValidator:
    """Required disclosures across the whole content: caption and any text read from media.

    Found in any one text: PASS. Not found and every text was read: FAIL (or needs review for
    an optional rule). Not found while some media could not be read (yet): that component's
    status, so the report waits for or is blocked by it. Never a pass on unread media.
    """

    component: ComponentKind = ComponentKind.DISCLOSURES

    async def check(
        self,
        db: AsyncSession,
        subject: ValidationSubject,
        earlier: Mapping[ComponentKind, ComponentResult],
        previous: ComponentResult | None,
    ) -> ComponentResult:
        if subject.policy is None:
            return _rules_missing(self.component, "The tenant has no active policy.")
        disclosure_rules = [
            rule for rule in subject.policy.rules if rule.source.clause == DISCLOSURE_CLAUSE
        ]
        checkable = [rule for rule in disclosure_rules if rule.rule_id in rules.TEXT_CHECKS]
        if not checkable:
            return _rules_missing(
                self.component, "No policy rule with an automated check requires a disclosure."
            )

        texts: list[str] = []
        unread: list[ComponentResult] = []
        found_in_media = False
        for kind in _EXTRACTORS:
            result = earlier.get(kind)
            if result is None or result.status is ComponentStatus.NOT_APPLICABLE:
                continue
            judged = _disclosure_judged(result, checkable)
            if result.status is ComponentStatus.COMPLETED and result.extracted_text is not None:
                texts.append(result.extracted_text)
            elif judged is not None:
                # NRC-8 keeps no image text, but its run judged the same disclosure rules on it.
                found_in_media = found_in_media or judged
            elif result.status is ComponentStatus.COMPLETED:
                # Completed without reporting its text: treat as unreadable, never as clean.
                unread.append(
                    replace(
                        result,
                        status=ComponentStatus.EXTRACTION_FAILED,
                        outcome=None,
                        detail="It reported no text.",
                    )
                )
            else:
                unread.append(result)

        facts = subject.study_facts or _NO_FACTS
        found = found_in_media or any(
            all(not rules.TEXT_CHECKS[rule.rule_id](text, facts) for rule in checkable)
            for text in texts
        )
        if not found and unread:
            first = min(unread, key=lambda result: _UNREAD_RANK.get(result.status, 3))
            return ComponentResult(
                component=self.component,
                status=first.status,
                detail=f"The required disclosure was not found in the text read so far, and the "
                f"{first.component.value} content could not be read.",
                waits_on=first.waits_on,
            )
        value = RuleResultValue.PASS if found else RuleResultValue.FAIL
        results = _results(disclosure_rules, checkable, value)
        return ComponentResult(
            component=self.component,
            status=ComponentStatus.COMPLETED,
            outcome=rules.outcome_of(
                (rule, result.result)
                for rule, result in zip(disclosure_rules, results, strict=True)
            ),
            detail="Required disclosure found."
            if found
            else "The required disclosure is missing from the caption and the media text.",
            rule_results=tuple(results),
            coverage_gaps=tuple(
                CoverageGap(rule_id=rule.rule_id, reason=rules.NOT_CHECKED)
                for rule in disclosure_rules
                if rule not in checkable
            ),
            provider=DISCLOSURE_PROVIDER,
        )


def _disclosure_judged(result: ComponentResult, checkable: list[PolicyRule]) -> bool | None:
    """Whether a media component that keeps no text found the disclosure, from its own results.

    Each media item is judged on its own (a carousel needs it in one image, like one text).
    True: every checkable disclosure rule passed on some item. False: each item was judged on
    each rule (PASS or FAIL) and none had them all. None: it has text, did not complete, or left
    a rule unjudged (then it counts as unread).
    """
    if result.status is not ComponentStatus.COMPLETED or result.extracted_text is not None:
        return None
    items = [check.rule_results for check in result.media_checks] or [list(result.rule_results)]
    found = False
    for rule_results in items:
        judged = {item.rule_id: item.result for item in rule_results}
        values = [judged.get(rule.rule_id) for rule in checkable]
        if any(value not in {RuleResultValue.PASS, RuleResultValue.FAIL} for value in values):
            return None
        found = found or all(value is RuleResultValue.PASS for value in values)
    return found


def _results(
    disclosure_rules: list[PolicyRule], checkable: list[PolicyRule], value: RuleResultValue
) -> list[RuleResult]:
    # A disclosure rule without an automated check can't be assessed, whatever the others say.
    checked_ids = {rule.rule_id for rule in checkable}
    return [
        RuleResult(
            rule_id=rule.rule_id,
            rule_version=rule.rule_version,
            mandatory=rule.mandatory,
            result=value if rule.rule_id in checked_ids else RuleResultValue.UNABLE_TO_ASSESS,
            reason=None if rule.rule_id in checked_ids else rules.NOT_CHECKED,
        )
        for rule in disclosure_rules
    ]


def _rules_missing(component: ComponentKind, detail: str) -> ComponentResult:
    return ComponentResult(component=component, status=ComponentStatus.RULES_MISSING, detail=detail)


VIDEO_WAITS_ON: Final = "NRC-9 video validation (Firoz)"
CROSS_MEDIA_WAITS_ON: Final = "NRC-8 OCR text (PR #36) and NRC-9 transcripts (Firoz)"


def default_validators(
    context_provider: PolicyContextProvider, context_timeout_seconds: float, settings: Settings
) -> dict[ComponentKind, ComponentValidator]:
    """What main can run today; the rest answers NOT_AVAILABLE, which blocks readiness."""
    return {
        ComponentKind.CAPTION: CaptionRulesValidator(context_provider, context_timeout_seconds),
        ComponentKind.IMAGE: UploadedImageValidator(settings),
        ComponentKind.VIDEO: NotAvailableValidator(
            ComponentKind.VIDEO,
            VIDEO_WAITS_ON,
            "Video audio and scene checks do not exist yet.",
        ),
        ComponentKind.DISCLOSURES: DisclosureCoverageValidator(),
        ComponentKind.CROSS_MEDIA: NotAvailableValidator(
            ComponentKind.CROSS_MEDIA,
            CROSS_MEDIA_WAITS_ON,
            "Contradiction checks between caption and media need the media text.",
        ),
    }
