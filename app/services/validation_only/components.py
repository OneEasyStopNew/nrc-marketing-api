"""Component validators wired from what main has today (NRC-40).

- caption: NRC-7's rule checks (app.services.rules) with NRC-5's policy context, the same pair
  POST /validations runs for a caption.
- disclosures: the policy's disclosure rules (those citing the study's required_disclosures)
  run over every text the other components read; media that could not be read keeps it open.
- image, video, cross-media: not wired (NotAvailableValidator) until NRC-8 / NRC-9 give a
  stable interface for an uploaded asset without a creative.
"""

import logging
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Final

from sqlalchemy import text as sql_text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import PolicyContextUnavailableError
from app.models.enums import PolicyContextReason, ValidationInputKind
from app.models.validation_only import ComponentKind, ComponentStatus
from app.schemas.policies import PolicyRule
from app.schemas.tenancy import StudyFacts
from app.schemas.validations import CoverageGap, Gate, RuleResult, RuleResultValue
from app.services import rules, validations
from app.services.policy_context import (
    ContextRequest,
    ContextScope,
    PolicyContextProvider,
    StoredManifest,
)
from app.services.policy_context.manifest import MAX_STATEMENT_CHARS, Statement
from app.services.validation_only.ports import (
    ComponentResult,
    ComponentValidator,
    NotAvailableValidator,
    ValidationSubject,
)

logger = logging.getLogger(__name__)

CAPTION_PROVIDER: Final = "nrc7-rules+nrc5-context"
DISCLOSURE_PROVIDER: Final = "nrc7-rules"
# Policy rules that cite this study-snapshot clause are disclosure rules (REC-07 in the seed).
DISCLOSURE_CLAUSE: Final = "required_disclosures"
STUDY_CONTEXT_GAP: Final = CoverageGap(
    reason="The study has no approved snapshot, so study-fact checks could not run."
)
# Stand-in facts when the study has none: only phrase checks run, never study-fact checks.
_NO_FACTS: Final = StudyFacts(
    condition="", eligibility_summary="", sites=[], approved_claims=[], required_disclosures=[]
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
    """The caption checked by NRC-7's rules against the policy context NRC-5 gathers."""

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
        if subject.policy is None:
            return _rules_missing(self.component, "The tenant has no active policy.")
        checked = rules.applicable_rules(subject.policy, ValidationInputKind.TEXT)
        if not checked:
            return _rules_missing(self.component, "No policy rule applies to captions.")

        gaps: list[CoverageGap] = []
        if subject.study_facts is None:
            # Phrase checks only: a study-fact rule without facts stays UNABLE_TO_ASSESS.
            hits = {
                rule_id: rules.TEXT_CHECKS[rule_id](caption, _NO_FACTS)
                for rule_id, rule in checked.items()
                if rule_id in rules.TEXT_CHECKS and rule.gate is not Gate.STUDY_FACTS
            }
            evaluation = rules.summarise(
                checked, hits, extra_gaps=[rules.PHRASE_AND_FACT_GAP, STUDY_CONTEXT_GAP]
            )
        else:
            evaluation = rules.evaluate_text(
                ValidationInputKind.TEXT, caption, subject.policy, subject.study_facts
            )

        stored, reason = await self._context(db, subject, caption)
        detail = "Checked against the active policy with NRC-7 phrase and study-fact rules."
        if stored is None:
            evaluation = rules.apply_missing_policy_context(
                evaluation, checked, validations.CONTEXT_UNAVAILABLE_RULE
            )
            gaps.append(
                CoverageGap(reason=validations.CONTEXT_UNAVAILABLE_GAP.format(reason=reason))
            )
        else:
            evaluation = rules.apply_policy_context(evaluation, checked, stored.manifest)
            detail = f"{detail} Policy context manifest {stored.id}."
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

    async def _context(
        self, db: AsyncSession, subject: ValidationSubject, caption: str
    ) -> tuple[StoredManifest | None, str]:
        """The stored policy context, or None and a PolicyContextReason (or error code).

        Mirrors the caption run of POST /validations: a savepoint with Postgres's
        statement_timeout as the deadline, so a failure leaves the report's transaction usable.
        """
        policy = subject.policy
        if policy is None or subject.study_snapshot_id is None:
            return None, PolicyContextReason.SNAPSHOT_NOT_FOUND
        language = validations.policy_language(subject.language)
        if language is None:
            return None, PolicyContextReason.LANGUAGE_NOT_SUPPORTED
        if len(caption) > MAX_STATEMENT_CHARS:
            return None, PolicyContextReason.STATEMENT_TOO_LONG
        request = ContextRequest(
            policy_bundle_id=policy.policy_bundle_id,
            study_snapshot_id=subject.study_snapshot_id,
            scope=ContextScope(
                input_kind=ValidationInputKind.TEXT,
                channel=subject.channel,
                post_format=subject.post_format,
                language=language,
                evaluated_at=datetime.now(tz=UTC),
            ),
            statements=(Statement(text=caption),) if caption else (),
        )
        timeout_ms = str(max(1, round(self.context_timeout_seconds * 1000)))
        try:
            async with db.begin_nested():
                await db.execute(
                    sql_text("SELECT set_config('statement_timeout', :ms, true)"),
                    {"ms": timeout_ms},
                )
                stored = await self.context_provider.build(db, request, actor=subject.actor)
                await db.execute(sql_text("SET LOCAL statement_timeout TO DEFAULT"))
        except PolicyContextUnavailableError as error:
            return None, str((error.details or {}).get("reason", error.code))
        except SQLAlchemyError as error:
            sqlstate = getattr(getattr(error, "orig", None), "sqlstate", None)
            if sqlstate == validations.QUERY_CANCELED_SQLSTATE:
                return None, PolicyContextReason.RETRIEVAL_TIMEOUT
            logger.exception(
                "validation-only policy context failed tenant=%s creative=%s sqlstate=%s",
                subject.tenant_id,
                subject.creative_id,
                sqlstate,
            )
            return None, PolicyContextReason.RETRIEVAL_ERROR
        return stored, ""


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
        for kind in _EXTRACTORS:
            result = earlier.get(kind)
            if result is None or result.status is ComponentStatus.NOT_APPLICABLE:
                continue
            if result.status is ComponentStatus.COMPLETED and result.extracted_text is not None:
                texts.append(result.extracted_text)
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
        found = any(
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


IMAGE_WAITS_ON: Final = "NRC-8 image validation, PR #36 (Firoz)"
VIDEO_WAITS_ON: Final = "NRC-9 video validation (Firoz)"
CROSS_MEDIA_WAITS_ON: Final = "NRC-8 OCR text (PR #36) and NRC-9 transcripts (Firoz)"


def default_validators(
    context_provider: PolicyContextProvider, context_timeout_seconds: float
) -> dict[ComponentKind, ComponentValidator]:
    """What main can run today; the rest answers NOT_AVAILABLE, which blocks readiness."""
    return {
        ComponentKind.CAPTION: CaptionRulesValidator(context_provider, context_timeout_seconds),
        ComponentKind.IMAGE: NotAvailableValidator(
            ComponentKind.IMAGE,
            IMAGE_WAITS_ON,
            "Image OCR and visual checks are not wired to validation-only content yet.",
        ),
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
