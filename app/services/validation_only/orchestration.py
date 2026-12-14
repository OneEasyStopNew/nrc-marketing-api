"""Composes the component validators into one combined report (NRC-40).

Which components are mandatory follows from the content: the caption when there is one, image
or video when that media is attached, disclosures always, cross-media when a caption and media
(or several media items) must agree. A mandatory component that is pending keeps the report
RUNNING with no outcome; one that is unavailable, unreadable or without rules blocks readiness
and keeps the outcome from PASS. Content outcome and execution state are separate, and neither
is an approval.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Final

from sqlalchemy.ext.asyncio import AsyncSession

from app.models.enums import ExecutionState, Outcome
from app.models.validation_only import ComponentKind, ComponentStatus, MediaKind
from app.schemas.validation_only import ComponentReport, ReportBlocker, ReportBlockerCode
from app.services.validation_only.disclosures import with_found_disclosures
from app.services.validation_only.ports import (
    ComponentResult,
    ComponentValidator,
    ValidationSubject,
)

# Extractors first: disclosures and cross-media read the text they found.
ORDER: Final = (
    ComponentKind.CAPTION,
    ComponentKind.IMAGE,
    ComponentKind.VIDEO,
    ComponentKind.DISCLOSURES,
    ComponentKind.CROSS_MEDIA,
)
_BLOCKING: Final[Mapping[ComponentStatus, ReportBlockerCode]] = {
    ComponentStatus.PENDING: ReportBlockerCode.COMPONENT_PENDING,
    ComponentStatus.NOT_AVAILABLE: ReportBlockerCode.COMPONENT_NOT_AVAILABLE,
    ComponentStatus.EXTRACTION_FAILED: ReportBlockerCode.EXTRACTION_FAILED,
    ComponentStatus.RULES_MISSING: ReportBlockerCode.RULES_MISSING,
}
_BLOCKER_TEXT: Final[Mapping[ReportBlockerCode, str]] = {
    ReportBlockerCode.COMPONENT_PENDING: "The {component} check is still running.",
    ReportBlockerCode.COMPONENT_NOT_AVAILABLE: "The {component} check is not available yet.",
    ReportBlockerCode.EXTRACTION_FAILED: "The {component} content could not be read.",
    ReportBlockerCode.RULES_MISSING: "No policy rules cover the {component} check.",
}


@dataclass(frozen=True, slots=True)
class Combined:
    state: ExecutionState
    outcome: Outcome | None
    ready_for_approval: bool
    blockers: list[ReportBlocker]


def mandatory(subject: ValidationSubject) -> dict[ComponentKind, bool]:
    has_caption = subject.caption is not None
    return {
        ComponentKind.CAPTION: has_caption,
        ComponentKind.IMAGE: subject.has(MediaKind.IMAGE),
        ComponentKind.VIDEO: subject.has(MediaKind.VIDEO),
        ComponentKind.DISCLOSURES: True,
        ComponentKind.CROSS_MEDIA: bool(subject.media) and (has_caption or len(subject.media) > 1),
    }


async def run_components(
    db: AsyncSession,
    subject: ValidationSubject,
    validators: Mapping[ComponentKind, ComponentValidator],
    previous: Mapping[ComponentKind, ComponentResult] | None = None,
) -> list[ComponentResult]:
    """Run every mandatory component in ORDER.

    On a refresh (previous given) a component that already settled keeps its result; only
    pending ones run again, so a settled result never changes under a stored report.
    """
    required = mandatory(subject)
    done: dict[ComponentKind, ComponentResult] = {}
    for kind in ORDER:
        if not required[kind]:
            done[kind] = ComponentResult(component=kind, status=ComponentStatus.NOT_APPLICABLE)
            continue
        before = None if previous is None else previous.get(kind)
        if before is not None and before.status is not ComponentStatus.PENDING:
            done[kind] = before
            continue
        validator = validators.get(kind)
        if validator is None:
            # A missing port is a wiring error; it still must not pass.
            done[kind] = ComponentResult(
                component=kind,
                status=ComponentStatus.NOT_AVAILABLE,
                detail="No validator is configured for this component.",
            )
            continue
        result = await validator.check(db, subject, dict(done), before)
        if result.component is not kind:
            raise ValueError(f"validator for {kind.value!r} answered for {result.component!r}")
        done[kind] = result
    # A disclosure found anywhere covers the caption's and images' own results, for the rules
    # the NRC-40 decision covers (see disclosures).
    return with_found_disclosures([done[kind] for kind in ORDER], subject.policy)


def combine(subject: ValidationSubject, results: Sequence[ComponentResult]) -> Combined:
    """The report's state, outcome, readiness and blockers from its component results."""
    required = mandatory(subject)
    blockers: list[ReportBlocker] = []
    pending = False
    outcomes: list[Outcome] = []
    for result in results:
        if not required[result.component]:
            continue
        code = _BLOCKING.get(result.status)
        if code is not None:
            pending = pending or result.status is ComponentStatus.PENDING
            blockers.append(
                ReportBlocker(
                    code=code,
                    component=result.component,
                    message=_BLOCKER_TEXT[code].format(component=result.component.value),
                )
            )
        elif result.outcome is not None:
            outcomes.append(result.outcome)
    if subject.study_snapshot_id is None:
        blockers.append(
            ReportBlocker(
                code=ReportBlockerCode.STUDY_CONTEXT_MISSING,
                message="The study has no approved snapshot; study-fact checks need review.",
            )
        )
    blockers.extend(_unpinned(subject))
    if pending:
        return Combined(ExecutionState.RUNNING, None, False, blockers)

    if Outcome.FAIL in outcomes:
        outcome = Outcome.FAIL
    elif blockers or Outcome.NEEDS_REVIEW in outcomes:
        outcome = Outcome.NEEDS_REVIEW
    else:
        outcome = Outcome.PASS
    if outcome is Outcome.FAIL:
        blockers.append(
            ReportBlocker(code=ReportBlockerCode.OUTCOME_FAIL, message="A mandatory check failed.")
        )
    elif outcome is Outcome.NEEDS_REVIEW:
        blockers.append(
            ReportBlocker(
                code=ReportBlockerCode.OUTCOME_NEEDS_REVIEW,
                message="A person must review open or unassessed checks.",
            )
        )
    return Combined(ExecutionState.SUCCEEDED, outcome, outcome is Outcome.PASS, blockers)


def _unpinned(subject: ValidationSubject) -> list[ReportBlocker]:
    # Without a storage version the object under the key could change after the check (NRC-3
    # accepts uploads from an unversioned bucket, with a warning), so a result about it can
    # never make the content ready for approval.
    return [
        ReportBlocker(
            code=ReportBlockerCode.STORAGE_VERSION_MISSING,
            component=ComponentKind.VIDEO if item.kind is MediaKind.VIDEO else ComponentKind.IMAGE,
            message=f"Media item {item.position} has no storage version, so the checked bytes "
            "can't be pinned. Upload it again to versioned storage.",
        )
        for item in subject.media
        if item.s3_version_id is None
    ]


class _StoredComponent(ComponentReport):
    # The report's JSONB entry: the API fields plus the text the component read, kept so a
    # refresh can run the components that read across media. The API never returns the text.
    extracted_text: str | None = None
    provider: str | None = None


def to_stored(
    subject: ValidationSubject, results: Sequence[ComponentResult]
) -> list[dict[str, object]]:
    required = mandatory(subject)
    return [
        _StoredComponent(
            component=result.component,
            mandatory=required[result.component],
            status=result.status,
            outcome=result.outcome,
            detail=result.detail,
            waits_on=result.waits_on,
            rule_results=list(result.rule_results),
            findings=list(result.findings),
            coverage_gaps=list(result.coverage_gaps),
            media_checks=list(result.media_checks),
            job_id=result.job_id,
            validation_run_id=result.validation_run_id,
            overrides=list(result.overrides),
            extracted_text=result.extracted_text,
            provider=result.provider,
        ).model_dump(mode="json")
        for result in results
    ]


def from_stored(stored: Sequence[Mapping[str, object]]) -> dict[ComponentKind, ComponentResult]:
    # The stored entries back to results, for a refresh.
    entries = [_StoredComponent.model_validate(entry) for entry in stored]
    return {
        entry.component: ComponentResult(
            component=entry.component,
            status=entry.status,
            outcome=entry.outcome,
            detail=entry.detail,
            waits_on=entry.waits_on,
            rule_results=tuple(entry.rule_results),
            findings=tuple(entry.findings),
            coverage_gaps=tuple(entry.coverage_gaps),
            extracted_text=entry.extracted_text,
            provider=entry.provider,
            media_checks=tuple(entry.media_checks),
            job_id=entry.job_id,
            validation_run_id=entry.validation_run_id,
            overrides=tuple(entry.overrides),
        )
        for entry in entries
    }


def public_components(stored: Sequence[Mapping[str, object]]) -> list[ComponentReport]:
    return [
        ComponentReport.model_validate(_StoredComponent.model_validate(entry).model_dump())
        for entry in stored
    ]
