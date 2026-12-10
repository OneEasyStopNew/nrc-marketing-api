"""Component validators wired from what main has today (NRC-40).

- caption: NRC-5's policy context and NRC-7's checks of the rules it selects, through the same
  helpers a caption validation job uses (validations.gather_context and graph_rules); the model
  check of semantic rules runs on the worker only, so those rules need review here.
- disclosures: the policy's disclosure rules (those citing the study's required_disclosures)
  run over every text the other components read; media that could not be read keeps it open.
- image: NRC-8's image validation job on each uploaded image (validation_only.images).
- cross-media: the caption and each image's OCR text read together (CrossMediaValidator);
  content with a video is NOT_AVAILABLE until NRC-9 transcripts exist.
- video: not wired (NotAvailableValidator) until NRC-9.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Final
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.models import ValidationRun
from app.models.enums import Outcome, PolicyContextReason, ValidationInputKind
from app.models.validation_only import ComponentKind, ComponentStatus, MediaKind
from app.schemas.policies import PolicyBundleRead, PolicyRule
from app.schemas.tenancy import StudyFacts
from app.schemas.validation_only import MediaCheck
from app.schemas.validations import CoverageGap, Gate, RuleResult, RuleResultValue
from app.services import rules, validations
from app.services.policy_context import PolicyContextProvider
from app.services.policy_context.manifest import MAX_STATEMENT_CHARS
from app.services.validation_only.images import (
    IMAGE_WAITS_ON,
    NO_SNAPSHOT_DETAIL,
    UploadedImageValidator,
    snapshot_target,
)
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
                # An image reports no text here; its NRC-8 run judged the same disclosure rules.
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


CROSS_MEDIA_PROVIDER: Final = "nrc7-rules-across+nrc5-context"
VIDEO_WAITS_ON: Final = "NRC-9 video validation (Firoz)"
CROSS_MEDIA_WAITS_ON: Final = "NRC-9 transcripts (Firoz)"
CROSS_MEDIA_VIDEO_DETAIL: Final = (
    "Checks across a video need its transcript, which does not exist yet (NRC-9)."
)
CROSS_MEDIA_NO_TEXT_DETAIL: Final = (
    "Fewer than two texts have words in them, so nothing could be split or contradicted across "
    "the caption and the media."
)
TEXT_NOT_KEPT_DETAIL: Final = (
    "The text of {label} could not be read, so it was not checked with the other texts."
)
TEXT_UNSURE_GAP: Final = (
    "The text read from {label} may be wrong (words read with low confidence, or by the "
    "SIMULATED OCR engine), so the check across texts can't pass."
)


@dataclass(frozen=True, slots=True)
class _MediaTexts:
    # What the image component's runs kept: the texts read, the items that were not (each as a
    # result saying why), and the labels of texts that may be wrong.
    parts: list[rules.TextPart]
    unread: list[ComponentResult]
    unsure: list[str]


@dataclass(frozen=True, slots=True)
class CrossMediaValidator:
    """The caption and each image's text read together (NRC-40 cross-media).

    Each text is checked on its own by its component; this reads them together, with the text
    each image's NRC-8 run kept (result.ocr), and reports only what no text shows alone
    (rules.evaluate_graph_rules_across): a prohibited phrase or study fact split across two
    texts, and age ranges that differ between texts. Rules come from the policy context gathered
    for the texts together (NRC-5), as for the caption; without it the legacy rules decide and
    it can't pass. Disclosure rules are left out: whether a disclosure in the caption covers the
    image is not decided here. A semantic rule needs a model check, which does not run in the
    request, so then it needs review.

    Never a pass on text not read: an image still being checked keeps it PENDING, one whose text
    was not read makes it EXTRACTION_FAILED (or that image's status) unless a FAIL was found,
    and text read with low confidence or by the simulated OCR can't pass. Content with a video
    is NOT_AVAILABLE until NRC-9 transcripts exist.
    """

    context_provider: PolicyContextProvider
    context_timeout_seconds: float
    component: ComponentKind = ComponentKind.CROSS_MEDIA

    async def check(
        self,
        db: AsyncSession,
        subject: ValidationSubject,
        earlier: Mapping[ComponentKind, ComponentResult],
        previous: ComponentResult | None,
    ) -> ComponentResult:
        if subject.has(MediaKind.VIDEO):
            return ComponentResult(
                component=self.component,
                status=ComponentStatus.NOT_AVAILABLE,
                detail=CROSS_MEDIA_VIDEO_DETAIL,
                waits_on=CROSS_MEDIA_WAITS_ON,
            )
        policy = subject.policy
        if policy is None:
            return _rules_missing(self.component, "The tenant has no active policy.")
        media = await _media_texts(db, subject, earlier.get(ComponentKind.IMAGE))
        caption = (
            [] if subject.caption is None else [rules.TextPart("the caption", subject.caption)]
        )
        texts = [part for part in (*caption, *media.parts) if part.text.strip()]
        if len(texts) < 2:
            if media.unread:
                return self._unread(media.unread)
            return ComponentResult(
                component=self.component,
                status=ComponentStatus.COMPLETED,
                outcome=Outcome.PASS,
                detail=CROSS_MEDIA_NO_TEXT_DETAIL,
                provider=CROSS_MEDIA_PROVIDER,
            )
        target = snapshot_target(subject)
        if target is None:
            # Unreachable while images need a snapshot to be read; never a pass without one.
            return ComponentResult(
                component=self.component,
                status=ComponentStatus.NOT_AVAILABLE,
                detail=NO_SNAPSHOT_DETAIL,
            )
        evaluation, gaps, detail = await self._evaluate(db, subject, policy, target, texts)
        if media.unread and evaluation.outcome is not Outcome.FAIL:
            return self._unread(media.unread)
        if media.unsure:
            evaluation = rules.without_pass(evaluation)
            gaps.extend(
                CoverageGap(reason=TEXT_UNSURE_GAP.format(label=label)) for label in media.unsure
            )
        gaps.extend(
            CoverageGap(reason=item.detail or TEXT_NOT_KEPT_DETAIL.format(label="an image"))
            for item in media.unread
        )
        return ComponentResult(
            component=self.component,
            status=ComponentStatus.COMPLETED,
            outcome=evaluation.outcome,
            detail=detail,
            rule_results=tuple(evaluation.rule_results),
            findings=tuple(evaluation.findings),
            coverage_gaps=(*evaluation.coverage_gaps, *gaps),
            provider=CROSS_MEDIA_PROVIDER,
        )

    async def _evaluate(
        self,
        db: AsyncSession,
        subject: ValidationSubject,
        policy: PolicyBundleRead,
        target: validations.Target,
        texts: list[rules.TextPart],
    ) -> tuple[rules.Evaluation, list[CoverageGap], str]:
        # The rules the policy context selects for the texts together (the caption's path), or the
        # legacy rules without context; disclosure rules left out either way.
        disclosure_ids = {
            rule.rule_id for rule in policy.rules if rule.source.clause == DISCLOSURE_CLAUSE
        }
        # The statement only adds evidence (rules are selected by scope, not by it), so long
        # media text is cut to its limit rather than losing the policy context.
        statement = rules.ACROSS_SEPARATOR.join(part.text for part in texts)[:MAX_STATEMENT_CHARS]
        stored, gaps = await validations.gather_context(
            db,
            subject.tenant_id,
            subject.actor,
            self.context_provider,
            self.context_timeout_seconds,
            ValidationInputKind.TEXT,
            statement,
            target,
            policy,
            datetime.now(tz=UTC),
        )
        if stored is None:
            legacy = {
                rule_id: rule
                for rule_id, rule in rules.applicable_rules(
                    policy, ValidationInputKind.TEXT
                ).items()
                if rule_id not in disclosure_ids
            }
            across = rules.evaluate_text_across(texts, legacy, target.facts)
            evaluation = rules.apply_missing_policy_context(
                across, _judged(legacy, across), validations.CONTEXT_UNAVAILABLE_RULE
            )
            detail = "Caption and media text read together with the legacy phrase checks."
            return evaluation, gaps, detail
        selected = [
            rule
            for rule in await validations.graph_rules(
                db, subject.tenant_id, stored.manifest, policy
            )
            if rule.rule_id not in disclosure_ids
        ]
        across = rules.evaluate_graph_rules_across(texts, selected, target.facts)
        evaluation = rules.apply_policy_context(
            across, _judged({rule.rule_id: rule for rule in selected}, across), stored.manifest
        )
        detail = (
            "Caption and media text read together by NRC-7's code checks: phrases and study facts "
            "split across them, and age ranges that differ (no model check in a request). "
            f"Policy context manifest {stored.id}."
        )
        return evaluation, gaps, detail

    def _unread(self, unread: list[ComponentResult]) -> ComponentResult:
        # The worst unread item decides: a pending one makes the report wait.
        first = min(unread, key=lambda result: _UNREAD_RANK.get(result.status, 3))
        return ComponentResult(
            component=self.component,
            status=first.status,
            detail=first.detail,
            waits_on=first.waits_on,
        )


def _judged[Rule](checked: Mapping[str, Rule], evaluation: rules.Evaluation) -> dict[str, Rule]:
    # The rules the evaluation has a result for: one with nothing to check across is left out.
    ids = {result.rule_id for result in evaluation.rule_results}
    return {rule_id: rule for rule_id, rule in checked.items() if rule_id in ids}


async def _media_texts(
    db: AsyncSession, subject: ValidationSubject, image: ComponentResult | None
) -> _MediaTexts:
    # The text each image's stored NRC-8 run kept, read in one query, and what was not read.
    if image is None or image.status is ComponentStatus.NOT_APPLICABLE:
        return _MediaTexts([], [], [])
    if not image.media_checks:
        # Not checked at all (switched off, no rules, no snapshot): the component's own status.
        return _MediaTexts([], [] if image.status is ComponentStatus.COMPLETED else [image], [])
    runs = await _runs(db, subject, image.media_checks)
    several = len(image.media_checks) > 1
    texts = _MediaTexts([], [], [])
    for check in image.media_checks:
        label = f"image {check.position}" if several else "the image"
        run = None if check.validation_run_id is None else runs.get(check.validation_run_id)
        ocr = None if run is None else validations.StoredResult.model_validate(run.result).ocr
        if check.status is ComponentStatus.COMPLETED and ocr is not None:
            texts.parts.append(rules.TextPart(label, ocr.text))
            if ocr.low_confidence_words or ocr.is_simulated:
                texts.unsure.append(label)
        elif check.status is ComponentStatus.COMPLETED:
            # Checked, but its run kept no text (it could not be read, or ran before text was
            # kept): never read, so never a pass.
            texts.unread.append(
                ComponentResult(
                    component=ComponentKind.IMAGE,
                    status=ComponentStatus.EXTRACTION_FAILED,
                    detail=TEXT_NOT_KEPT_DETAIL.format(label=label),
                )
            )
        else:
            texts.unread.append(
                ComponentResult(
                    component=ComponentKind.IMAGE,
                    status=check.status,
                    detail=check.detail,
                    waits_on=IMAGE_WAITS_ON if check.status is ComponentStatus.PENDING else None,
                )
            )
    return texts


async def _runs(
    db: AsyncSession, subject: ValidationSubject, checks: Sequence[MediaCheck]
) -> dict[UUID, ValidationRun]:
    # The stored runs of this creative's completed image checks, by id.
    run_ids = [
        check.validation_run_id
        for check in checks
        if check.status is ComponentStatus.COMPLETED and check.validation_run_id is not None
    ]
    if not run_ids:
        return {}
    found = await db.scalars(
        select(ValidationRun).where(
            ValidationRun.tenant_id == subject.tenant_id,
            ValidationRun.client_creative_id == subject.creative_id,
            ValidationRun.id.in_(run_ids),
        )
    )
    return {run.id: run for run in found}


def default_validators(
    context_provider: PolicyContextProvider, context_timeout_seconds: float, settings: Settings
) -> dict[ComponentKind, ComponentValidator]:
    """What main can run today; the rest (video, and cross-media with a video) answers
    NOT_AVAILABLE, which blocks readiness."""
    return {
        ComponentKind.CAPTION: CaptionRulesValidator(context_provider, context_timeout_seconds),
        ComponentKind.IMAGE: UploadedImageValidator(settings),
        ComponentKind.VIDEO: NotAvailableValidator(
            ComponentKind.VIDEO,
            VIDEO_WAITS_ON,
            "Video audio and scene checks do not exist yet.",
        ),
        ComponentKind.DISCLOSURES: DisclosureCoverageValidator(),
        ComponentKind.CROSS_MEDIA: CrossMediaValidator(context_provider, context_timeout_seconds),
    }
