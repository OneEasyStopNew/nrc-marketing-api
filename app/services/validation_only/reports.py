"""Combined validation reports of validation-only creatives (NRC-40).

A report pins one version (its content hash and each media item's asset id, storage version and
checksum), the active policy bundle and the study snapshot. It is RUNNING while a mandatory
component is pending and SUCCEEDED once every one has settled; a refresh re-runs only the
pending components, and only while the version still holds exactly the pinned inputs. A newer
version invalidates it. A report counts for the content status only while its pins match.
"""

from datetime import UTC, datetime
from typing import Final
from uuid import UUID, uuid4

from sqlalchemy import Select, and_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.access import TenantContext
from app.core.errors import NotFoundError, VersionConflictError
from app.models import ClientCreative, ValidationReport
from app.models.enums import ExecutionState
from app.models.validation_only import ComponentStatus, UsageCategory
from app.schemas.validation_only import (
    ApprovalStatus,
    ClientMediaRead,
    ContentStatus,
    ReportBlocker,
    ReportCreate,
    ValidationReportRead,
    ValidationReportSummary,
)
from app.services import idempotency
from app.services.validation_only import orchestration, replays, usage, versions
from app.services.validation_only.errors import ReportInputsChangedError
from app.services.validation_only.ports import ComponentResult, ValidationOnlyPorts

CREATE_ROUTE: Final = "POST /client-creatives/{id}/validation-reports"


async def create_report(
    db: AsyncSession,
    ctx: TenantContext,
    creative_id: UUID,
    body: ReportCreate,
    idempotency_key: str,
    ports: ValidationOnlyPorts,
) -> tuple[ValidationReportRead, bool]:
    """Validate the current version. Returns the report and whether this was a replay.

    A replay returns the report as the first request committed it.

    Raises:
        NotFoundError: no such creative visible to the caller.
        VersionConflictError: body.version is not the current version.
        IdempotencyKeyReusedError: the key was used before with a different request.
    """
    fingerprint = idempotency.request_hash(f"{ctx.principal.sub}|{creative_id}", body)
    replay = await replays.claim(
        db, ctx, CREATE_ROUTE, idempotency_key, fingerprint, ValidationReportRead
    )
    if replay is not None:
        return replay, True

    # FOR SHARE: a concurrent change waits, so the report can't be stored for a version that
    # was replaced while it ran.
    creative = await versions.load_creative(db, ctx, creative_id, lock=True)
    if creative.current_version != body.version:
        raise VersionConflictError(details={"current_version": creative.current_version})
    report = await validate_version(db, ctx, creative_id, body.version, ports)
    created = await get_report(db, ctx, creative_id, report.id, ports)
    await replays.complete(db, ctx, CREATE_ROUTE, idempotency_key, report.id, created)
    await db.commit()
    return created, False


async def validate_version(
    db: AsyncSession,
    ctx: TenantContext,
    creative_id: UUID,
    version: int,
    ports: ValidationOnlyPorts,
) -> ValidationReport:
    """Run the components on one version and add the report. Does not commit."""
    loaded = await versions.load_version(db, ctx, creative_id, version)
    policy = await versions.active_policy(db, ctx)
    subject = versions.subject_of(ctx, loaded, policy)
    results = await orchestration.run_components(db, subject, ports.validators)
    combined = orchestration.combine(subject, results)
    report = ValidationReport(
        id=uuid4(),
        tenant_id=ctx.tenant_id,
        creative_id=creative_id,
        creative_version=version,
        content_sha256=subject.content_sha256,
        state=combined.state,
        outcome=combined.outcome,
        ready_for_approval=combined.ready_for_approval,
        policy_bundle_id=None if policy is None else policy.policy_bundle_id,
        policy_bundle_version=None if policy is None else policy.version,
        study_snapshot_version=loaded.snapshot_version,
        media=[item.model_dump(mode="json") for item in versions.media_reads(loaded.media)],
        components=orchestration.to_stored(subject, results),
        blockers=[blocker.model_dump(mode="json") for blocker in combined.blockers],
        created_by=ctx.principal.sub,
        completed_at=_completed_at(combined.state),
    )
    db.add(report)
    await db.flush()
    _log_usage(db, ctx, creative_id, report.id, results)
    return report


async def refresh_report(
    db: AsyncSession,
    ctx: TenantContext,
    creative_id: UUID,
    report_id: UUID,
    ports: ValidationOnlyPorts,
) -> ValidationReportRead:
    """Run a RUNNING report's pending components again; a settled report is returned as is.

    Raises:
        NotFoundError: no such report visible to the caller.
        ReportInputsChangedError: the version no longer holds exactly the pinned inputs (hash
            or a media item's asset, storage version or checksum); nothing is changed.
    """
    report = await db.scalar(
        _visible_report(ctx, creative_id, report_id).with_for_update(of=ValidationReport)
    )
    if report is None:
        raise NotFoundError("Validation report not found.")
    if report.state is not ExecutionState.RUNNING:
        return await get_report(db, ctx, creative_id, report_id, ports)

    loaded = await versions.load_version(db, ctx, creative_id, report.creative_version)
    if not versions.same_inputs(loaded, report.content_sha256, pinned_media(report)):
        raise ReportInputsChangedError()
    policy = await versions.pinned_policy(db, ctx, report.policy_bundle_id)
    subject = versions.subject_of(ctx, loaded, policy)
    previous = orchestration.from_stored(report.components)
    results = await orchestration.run_components(db, subject, ports.validators, previous)
    combined = orchestration.combine(subject, results)
    await db.execute(
        update(ValidationReport)
        .where(ValidationReport.id == report_id, ValidationReport.state == ExecutionState.RUNNING)
        .values(
            state=combined.state,
            outcome=combined.outcome,
            ready_for_approval=combined.ready_for_approval,
            components=orchestration.to_stored(subject, results),
            blockers=[blocker.model_dump(mode="json") for blocker in combined.blockers],
            completed_at=_completed_at(combined.state),
        )
        .execution_options(synchronize_session=False)
    )
    rerun = [
        result
        for result in results
        if (before := previous.get(result.component)) is not None
        and before.status is ComponentStatus.PENDING
    ]
    _log_usage(db, ctx, creative_id, report_id, rerun)
    await db.commit()
    return await get_report(db, ctx, creative_id, report_id, ports)


async def get_report(
    db: AsyncSession,
    ctx: TenantContext,
    creative_id: UUID,
    report_id: UUID,
    ports: ValidationOnlyPorts,
) -> ValidationReportRead:
    """Raises NotFoundError when no such report is visible to the caller."""
    row = (
        await db.execute(
            _visible_report(ctx, creative_id, report_id)
            .add_columns(ClientCreative.current_version)
            .execution_options(populate_existing=True)
        )
    ).one_or_none()
    if row is None:
        raise NotFoundError("Validation report not found.")
    report, current_version = row
    return ValidationReportRead(
        **_summary(report, current_version).model_dump(),
        creative_id=report.creative_id,
        content_sha256=report.content_sha256,
        media=pinned_media(report),
        policy_bundle_version=report.policy_bundle_version,
        study_snapshot_version=report.study_snapshot_version,
        components=orchestration.public_components(report.components),
        blockers=[ReportBlocker.model_validate(blocker) for blocker in report.blockers],
        approval_status=ApprovalStatus.NOT_REQUESTED,
        corrections_available=ports.corrections.available,
        created_by=report.created_by,
        completed_at=report.completed_at,
        invalidated_at=report.invalidated_at,
        invalidation_reason=report.invalidation_reason,
    )


async def latest_report(
    db: AsyncSession, ctx: TenantContext, creative_id: UUID, version: int
) -> ValidationReport | None:
    # Newest valid report of one version. The caller has checked the creative is visible.
    report: ValidationReport | None = await db.scalar(
        select(ValidationReport)
        .where(
            ValidationReport.tenant_id == ctx.tenant_id,
            ValidationReport.creative_id == creative_id,
            ValidationReport.creative_version == version,
            ValidationReport.invalidated_at.is_(None),
        )
        .order_by(ValidationReport.created_at.desc(), ValidationReport.id.desc())
        .limit(1)
    )
    return report


async def matching_report(
    db: AsyncSession, ctx: TenantContext, loaded: versions.LoadedVersion
) -> ValidationReport | None:
    """The newest valid report of a version, only if it checked exactly what the version holds.

    A report whose hash or media pins differ from the stored version (another upload or object
    version, even with identical bytes) is not used: the content counts as not validated.
    """
    report = await latest_report(db, ctx, loaded.row.creative_id, loaded.row.version)
    if report is None or not versions.same_inputs(
        loaded, report.content_sha256, pinned_media(report)
    ):
        return None
    return report


def pinned_media(report: ValidationReport) -> list[ClientMediaRead]:
    return [ClientMediaRead.model_validate(item) for item in report.media]


def summary_of(report: ValidationReport, current_version: int) -> ValidationReportSummary:
    return _summary(report, current_version)


def content_status(report: ValidationReport | None) -> ContentStatus:
    if report is None:
        return ContentStatus.NOT_VALIDATED
    if report.state is ExecutionState.RUNNING:
        return ContentStatus.CHECKING
    if report.ready_for_approval:
        return ContentStatus.READY_FOR_APPROVAL
    return ContentStatus.BLOCKED


def _summary(report: ValidationReport, current_version: int) -> ValidationReportSummary:
    return ValidationReportSummary(
        report_id=report.id,
        creative_version=report.creative_version,
        state=report.state,
        outcome=report.outcome,
        ready_for_approval=report.ready_for_approval,
        is_current=report.creative_version == current_version and report.invalidated_at is None,
        created_at=report.created_at,
    )


def _visible_report(
    ctx: TenantContext, creative_id: UUID, report_id: UUID
) -> Select[ValidationReport]:
    return (
        select(ValidationReport)
        .join(
            ClientCreative,
            and_(
                ClientCreative.tenant_id == ValidationReport.tenant_id,
                ClientCreative.id == ValidationReport.creative_id,
            ),
        )
        .where(
            *versions.visible_to(ctx),
            ValidationReport.creative_id == creative_id,
            ValidationReport.id == report_id,
        )
    )


def _completed_at(state: ExecutionState) -> datetime | None:
    return None if state is ExecutionState.RUNNING else datetime.now(tz=UTC)


def _log_usage(
    db: AsyncSession,
    ctx: TenantContext,
    creative_id: UUID,
    report_id: UUID,
    results: list[ComponentResult],
) -> None:
    # One row per component that did work; a NOT_AVAILABLE stand-in did none.
    for result in results:
        if result.provider is None:
            continue
        usage.record(
            db,
            ctx,
            UsageCategory.VALIDATION,
            provider=result.provider,
            operation=f"validate_{result.component.value}",
            creative_id=creative_id,
            reference_id=report_id,
        )
