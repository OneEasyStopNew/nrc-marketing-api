"""Component validators wired from what main has today (NRC-40).

- caption: NRC-7's caption validation job on the worker, which stores a run for each version
  (validation_only.captions).
- disclosures: the policy's disclosure rules (those citing the study's required_disclosures)
  run over every text the other components read; media that could not be read keeps it open.
- image: NRC-8's image validation job on each uploaded image (validation_only.media_checks).
- video: NRC-9's video validation job on each uploaded video (validation_only.media_checks).
- cross-media: the caption, each image's OCR text and each video's on-screen text and speech read
  together (CrossMediaValidator).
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
from app.models.enums import Outcome, ValidationInputKind
from app.models.validation_only import ComponentKind, ComponentStatus
from app.schemas.policies import PolicyBundleRead, PolicyRule
from app.schemas.validation_only import MediaCheck
from app.schemas.validations import CoverageGap, RuleResult, RuleResultValue
from app.services import rules, validations
from app.services.policy_context import PolicyContextProvider
from app.services.policy_context.manifest import MAX_STATEMENT_CHARS
from app.services.validation_only.captions import (
    NO_FACTS,
    CaptionRulesValidator,
)
from app.services.validation_only.media_checks import (
    IMAGE,
    NO_SNAPSHOT_DETAIL,
    VIDEO,
    MediaSpec,
    UploadedMediaValidator,
    snapshot_target,
)
from app.services.validation_only.ports import (
    ComponentResult,
    ComponentValidator,
    ValidationSubject,
)

DISCLOSURE_PROVIDER: Final = "nrc7-rules"
# Policy rules that cite this study-snapshot clause are disclosure rules (REC-07 in the seed).
DISCLOSURE_CLAUSE: Final = "required_disclosures"
# The caption's text is the content itself, read even while its validation job runs; media is
# read by its own component.
_EXTRACTORS: Final = (ComponentKind.IMAGE, ComponentKind.VIDEO)
# Which unread component the disclosure check reports first: a pending one makes it wait.
_UNREAD_RANK: Final[Mapping[ComponentStatus, int]] = {
    ComponentStatus.PENDING: 0,
    ComponentStatus.EXTRACTION_FAILED: 1,
    ComponentStatus.RULES_MISSING: 2,
}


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

        texts: list[str] = [] if subject.caption is None else [subject.caption]
        unread: list[ComponentResult] = []
        found_in_media = False
        for kind in _EXTRACTORS:
            result = earlier.get(kind)
            if result is None or result.status is ComponentStatus.NOT_APPLICABLE:
                continue
            judged = _disclosure_judged(result, checkable)
            # A video's speech and on-screen text, read in full, count as one more text.
            read = await _video_texts(db, subject, result) if kind is ComponentKind.VIDEO else None
            if result.status is ComponentStatus.COMPLETED and result.extracted_text is not None:
                texts.append(result.extracted_text)
            elif read is not None:
                texts.extend(read)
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

        facts = subject.study_facts or NO_FACTS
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


async def _video_texts(
    db: AsyncSession, subject: ValidationSubject, video: ComponentResult
) -> list[str] | None:
    # Each video's text when every video was read in full and with confidence; None otherwise
    # (its NRC-9 run's own disclosure results decide then, as an image's do).
    if video.status is not ComponentStatus.COMPLETED or not video.media_checks:
        return None
    media = await _media_texts(db, subject, VIDEO, video)
    if media.unread or media.unsure:
        return None
    return [part.text for part in media.parts]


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
CROSS_MEDIA_NO_TEXT_DETAIL: Final = (
    "Fewer than two texts have words in them, so nothing could be split or contradicted across "
    "the caption and the media."
)
TEXT_NOT_KEPT_DETAIL: Final = (
    "The text of {label} could not be read, so it was not checked with the other texts."
)
TEXT_UNSURE_GAP: Final = (
    "The text read from {label} may be wrong (words read with low confidence, or by the "
    "SIMULATED OCR engine) or incomplete (part of a video not read), so the check across texts "
    "can't pass."
)


@dataclass(frozen=True, slots=True)
class _MediaTexts:
    # What the image or video component's runs kept: the texts read, the items that were not
    # (each as a result saying why), and the labels of texts that may be wrong or incomplete.
    parts: list[rules.TextPart]
    unread: list[ComponentResult]
    unsure: list[str]


@dataclass(frozen=True, slots=True)
class CrossMediaValidator:
    """The caption and each media item's text read together (NRC-40 cross-media).

    Each text is checked on its own by its component; this reads them together, with the text
    each image's NRC-8 run and each video's NRC-9 run (on-screen text and speech) kept
    (result.ocr), and reports only what no text shows alone
    (rules.evaluate_graph_rules_across): a prohibited phrase or study fact split across two
    texts, and age ranges that differ between texts. Rules come from the policy context gathered
    for the texts together (NRC-5), as for the caption; without it the legacy rules decide and
    it can't pass. Disclosure rules are left out: the disclosures component judges them over the
    whole content (the caption or an image is enough). A semantic rule needs a model check,
    which does not run in the request, so then it needs review.

    Never a pass on text not read: an item still being checked keeps it PENDING, one whose text
    was not read makes it EXTRACTION_FAILED (or that item's status) unless a FAIL was found, and
    text read with low confidence, by a simulated reader, or from a video not read in full can't
    pass.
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
        policy = subject.policy
        if policy is None:
            return _rules_missing(self.component, "The tenant has no active policy.")
        images = await _media_texts(db, subject, IMAGE, earlier.get(ComponentKind.IMAGE))
        videos = await _media_texts(db, subject, VIDEO, earlier.get(ComponentKind.VIDEO))
        media = _MediaTexts(
            [*images.parts, *videos.parts],
            [*images.unread, *videos.unread],
            [*images.unsure, *videos.unsure],
        )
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
            # Unreachable while media needs a snapshot to be read; never a pass without one.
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
            CoverageGap(reason=item.detail or TEXT_NOT_KEPT_DETAIL.format(label="a media item"))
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
    db: AsyncSession, subject: ValidationSubject, spec: MediaSpec, media: ComponentResult | None
) -> _MediaTexts:
    # The text each item's stored run kept (an image's OCR, a video's on-screen text and speech),
    # read in one query, and what was not read.
    if media is None or media.status is ComponentStatus.NOT_APPLICABLE:
        return _MediaTexts([], [], [])
    if not media.media_checks:
        # Not checked at all (switched off, no rules, no snapshot): the component's own status.
        return _MediaTexts([], [] if media.status is ComponentStatus.COMPLETED else [media], [])
    runs = await _runs(db, subject, media.media_checks)
    several = len(media.media_checks) > 1
    texts = _MediaTexts([], [], [])
    for check in media.media_checks:
        label = f"{spec.noun} {check.position}" if several else f"the {spec.noun}"
        run = None if check.validation_run_id is None else runs.get(check.validation_run_id)
        ocr = None if run is None else validations.StoredResult.model_validate(run.result).ocr
        if check.status is ComponentStatus.COMPLETED and ocr is not None:
            texts.parts.append(rules.TextPart(label, ocr.text))
            if ocr.low_confidence_words or ocr.is_simulated or not ocr.complete:
                texts.unsure.append(label)
        elif check.status is ComponentStatus.COMPLETED:
            # Checked, but its run kept no text (it could not be read, or ran before text was
            # kept): never read, so never a pass.
            texts.unread.append(
                ComponentResult(
                    component=spec.component,
                    status=ComponentStatus.EXTRACTION_FAILED,
                    detail=TEXT_NOT_KEPT_DETAIL.format(label=label),
                )
            )
        else:
            texts.unread.append(
                ComponentResult(
                    component=spec.component,
                    status=check.status,
                    detail=check.detail,
                    waits_on=spec.waits_on if check.status is ComponentStatus.PENDING else None,
                )
            )
    return texts


async def _runs(
    db: AsyncSession, subject: ValidationSubject, checks: Sequence[MediaCheck]
) -> dict[UUID, ValidationRun]:
    # The stored runs of this creative's completed media checks, by id.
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
    return {
        ComponentKind.CAPTION: CaptionRulesValidator(
            context_provider, context_timeout_seconds, settings
        ),
        ComponentKind.IMAGE: UploadedMediaValidator(settings, IMAGE),
        ComponentKind.VIDEO: UploadedMediaValidator(settings, VIDEO),
        ComponentKind.DISCLOSURES: DisclosureCoverageValidator(),
        ComponentKind.CROSS_MEDIA: CrossMediaValidator(context_provider, context_timeout_seconds),
    }
