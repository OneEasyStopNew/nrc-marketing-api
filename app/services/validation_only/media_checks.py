"""The image component of a validation-only report: NRC-8's image validation on each upload.

Each image of the version is checked by the same image validation job a generated creative's
image gets (app.services.image_validation_jobs): the worker reads exactly the pinned stored
object version, checks its sha256, reads its text with OCR, runs the text rules and the judges,
and stores a validation run pinned to the asset, storage version and checksum. The job and the
run belong to the validation-only creative version (client_creative_id); no creative row, no
generation job, no provider other than OCR and the judges, and no social account is involved.

- A finished run with an equal reuse key (same bytes, storage version, authorization state,
  policy version, study snapshot, target and checking setup, same day) is copied to this
  version instead of paying again; a new policy version is another key, so it runs again.
- A job already queued or running for this creative with an equal key is joined.
- While any image's job runs, the component is PENDING and the report RUNNING; a refresh reads
  the jobs again.
- Nothing here turns an unread image into a PASS: a failed job is EXTRACTION_FAILED, an image
  without a storage version is NOT_AVAILABLE, a run that could not read the text needs review
  (the worker stores it so). Image validation switched off (IMAGE_VALIDATION_MODE=off) keeps the
  component NOT_AVAILABLE.
- Several images (a carousel): each is checked on its own and shown in media_checks; a FAIL in
  any one fails the component, otherwise any unsettled image decides its status, otherwise the
  strictest outcome wins.
"""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Final
from uuid import UUID

from sqlalchemy import and_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.errors import ValidationBudgetError, ValidationLimitError
from app.models import Asset, Job, MediaUpload, ValidationRun
from app.models.enums import ExecutionState, Outcome, ValidationInputKind
from app.models.validation_only import ComponentKind, ComponentStatus, MediaKind
from app.schemas.policies import PolicyBundleRead
from app.schemas.validation_only import MediaCheck
from app.schemas.validations import CoverageGap, Finding, RuleResult, RuleResultValue
from app.services import rules, validations
from app.services.jobs import TERMINAL_STATES
from app.services.validation_only.ports import ComponentResult, MediaInput, ValidationSubject

IMAGE_PROVIDER: Final = "nrc8-image"
IMAGE_WAITS_ON: Final = "NRC-8 image validation job (worker)"
MODE_OFF_DETAIL: Final = (
    "Image validation is switched off on this deployment (IMAGE_VALIDATION_MODE=off), so the "
    "image could not be checked."
)
NO_SNAPSHOT_DETAIL: Final = (
    "Image checks run against the study's approved snapshot, and this study has none."
)
NO_VERSION_DETAIL: Final = (
    "The image has no storage version, so the bytes checked could not be pinned. Upload it "
    "again to versioned storage."
)
JOB_FAILED_DETAIL: Final = "The image could not be checked: {reason}"
WAITING_DETAIL: Final = "Waiting for the image check to run."
WAITING_FOR_SLOT_DETAIL: Final = (
    "The tenant's image validation limit or daily budget is reached; refresh the report later "
    "to start it."
)
# Worst first: which unsettled status the component reports when no image failed.
_UNSETTLED_RANK: Final[Mapping[ComponentStatus, int]] = {
    ComponentStatus.EXTRACTION_FAILED: 0,
    ComponentStatus.NOT_AVAILABLE: 1,
    ComponentStatus.RULES_MISSING: 2,
}
# A carousel's rule result is its worst one over the images.
_RESULT_RANK: Final[Mapping[RuleResultValue, int]] = {
    RuleResultValue.FAIL: 0,
    RuleResultValue.NEEDS_REVIEW: 1,
    RuleResultValue.UNABLE_TO_ASSESS: 2,
    RuleResultValue.PASS: 3,
    RuleResultValue.NOT_APPLICABLE: 4,
}


@dataclass(frozen=True, slots=True)
class UploadedImageValidator:
    """The image component, wired to NRC-8's image validation jobs (see the module docstring)."""

    settings: Settings
    component: ComponentKind = ComponentKind.IMAGE

    async def check(
        self,
        db: AsyncSession,
        subject: ValidationSubject,
        earlier: Mapping[ComponentKind, ComponentResult],
        previous: ComponentResult | None,
    ) -> ComponentResult:
        if self.settings.image_validation_mode == "off":
            return _settled(ComponentStatus.NOT_AVAILABLE, MODE_OFF_DETAIL)
        policy = subject.policy
        if policy is None:
            return _settled(ComponentStatus.RULES_MISSING, "The tenant has no active policy.")
        if not rules.applicable_rules(policy, ValidationInputKind.IMAGE):
            return _settled(ComponentStatus.RULES_MISSING, "No policy rule applies to images.")
        target = snapshot_target(subject)
        if target is None:
            return _settled(ComponentStatus.NOT_AVAILABLE, NO_SNAPSHOT_DETAIL)

        before = {} if previous is None else {item.position: item for item in previous.media_checks}
        now = datetime.now(tz=UTC)
        checks = []
        for item in subject.media:
            if item.kind is not MediaKind.IMAGE:
                continue
            earlier_check = before.get(item.position)
            if earlier_check is not None and earlier_check.status is not ComponentStatus.PENDING:
                checks.append(earlier_check)
            else:
                checks.append(
                    await self._check_one(db, subject, target, policy, item, earlier_check, now)
                )
        return combined(checks)

    async def _check_one(
        self,
        db: AsyncSession,
        subject: ValidationSubject,
        target: validations.Target,
        policy: PolicyBundleRead,
        item: MediaInput,
        previous: MediaCheck | None,
        now: datetime,
    ) -> MediaCheck:
        if item.s3_version_id is None:
            return _check(item, ComponentStatus.NOT_AVAILABLE, detail=NO_VERSION_DETAIL)
        if previous is not None and previous.job_id is not None:
            return await _job_check(db, subject, item, previous.job_id)

        pin = await _pin(db, subject, item, target, now)
        key = validations.reuse_key(
            ValidationInputKind.IMAGE, "", target, policy, self.settings, now.date(), pin
        )
        reused = await validations.reusable(db, subject.tenant_id, key)
        if reused is not None:
            run = validations.reuse_run(
                reused,
                subject.tenant_id,
                subject.actor,
                subject.creative_id,
                subject.version,
                pin,
                client=True,
            )
            db.add(run)
            await db.flush()
            return _completed(item, run, job_id=None)
        # Admission is serialised per tenant (the lock is held until the report commits), so
        # two reports can't both miss an equal job and pay twice.
        await validations.admission_lock(db, subject.tenant_id)
        # Any version of this creative: an edit that kept the image joins its running check.
        joined = await validations.joinable(
            db, subject.tenant_id, subject.creative_id, subject.version, key, client=True
        )
        if joined is not None:
            return _waiting(item, joined.id)
        try:
            await validations.check_media_limits(
                db, subject.tenant_id, self.settings, ValidationInputKind.IMAGE, now
            )
            # The same early budget refusal as a generated image's check (#115).
            await validations.check_daily_budget(
                db,
                subject.tenant_id,
                self.settings,
                live=self.settings.image_validation_mode == "live",
            )
        except ValidationLimitError, ValidationBudgetError:
            return _check(item, ComponentStatus.PENDING, detail=WAITING_FOR_SLOT_DETAIL)
        job_id = await validations.queue_job(
            db,
            subject.tenant_id,
            subject.actor,
            job_kind=validations.IMAGE_JOB_KIND,
            creative_id=subject.creative_id,
            creative_version=subject.version,
            target=target,
            policy=policy,
            settings=self.settings,
            now=now,
            reuse_key=key,
            asset=pin,
            client=True,
        )
        return _waiting(item, job_id)


def snapshot_target(subject: ValidationSubject) -> validations.Target | None:
    # What the worker reads back with validations.load_client_target (and what the cross-media
    # check gathers its policy context for); None without a snapshot.
    if (
        subject.study_snapshot_id is None
        or subject.study_snapshot_version is None
        or subject.study_facts is None
    ):
        return None
    return validations.Target(
        prompt="",
        caption=subject.caption,
        language=subject.language,
        channel=subject.channel,
        post_format=subject.post_format,
        facts=subject.study_facts,
        study_id=subject.study_id,
        snapshot_id=subject.study_snapshot_id,
        snapshot_version=subject.study_snapshot_version,
    )


async def _pin(
    db: AsyncSession,
    subject: ValidationSubject,
    item: MediaInput,
    target: validations.Target,
    now: datetime,
) -> validations.AssetPin:
    # The version's pin, and the upload's authorization state now: part of the reuse key, as for
    # a generated creative's upload (a result is never reused once the authorization changed).
    upload = await db.scalar(
        select(MediaUpload)
        .join(
            Asset,
            and_(Asset.tenant_id == MediaUpload.tenant_id, Asset.upload_id == MediaUpload.id),
        )
        .where(Asset.tenant_id == subject.tenant_id, Asset.id == item.asset_id)
    )
    state = validations.media_authorization_state(upload, target.channel, now)
    return validations.AssetPin(
        asset_id=item.asset_id,
        checksum_sha256=item.checksum_sha256,
        s3_version_id=item.s3_version_id,
        authorization=None if state is None else state.key,
    )


async def _job_check(
    db: AsyncSession, subject: ValidationSubject, item: MediaInput, job_id: UUID
) -> MediaCheck:
    # The job's state now; its stored run once it succeeded. A run stored for another version
    # of this creative (a joined job) is copied to this one, so this version has its own run.
    job = await db.scalar(
        select(Job).where(
            Job.tenant_id == subject.tenant_id,
            Job.id == job_id,
            Job.client_creative_id == subject.creative_id,
        )
    )
    if job is None:
        return _check(item, ComponentStatus.EXTRACTION_FAILED, detail="The image check is gone.")
    if job.state not in TERMINAL_STATES:
        return _waiting(item, job.id)
    run = await db.scalar(
        select(ValidationRun).where(
            ValidationRun.tenant_id == subject.tenant_id, ValidationRun.id == job.id
        )
    )
    if job.state is not ExecutionState.SUCCEEDED or run is None:
        reason = job.failure_message or "the check stopped before a result was stored."
        return _check(
            item,
            ComponentStatus.EXTRACTION_FAILED,
            detail=JOB_FAILED_DETAIL.format(reason=reason),
            job_id=job.id,
        )
    if run.client_creative_version != subject.version:
        pin = validations.AssetPin(
            asset_id=item.asset_id,
            checksum_sha256=item.checksum_sha256,
            s3_version_id=item.s3_version_id,
        )
        run = validations.reuse_run(
            run,
            subject.tenant_id,
            subject.actor,
            subject.creative_id,
            subject.version,
            pin,
            client=True,
        )
        db.add(run)
        await db.flush()
    return _completed(item, run, job_id=job.id)


def _completed(item: MediaInput, run: ValidationRun, *, job_id: UUID | None) -> MediaCheck:
    # Only a finished run of exactly this item's bytes and storage version counts.
    if (
        run.asset_checksum_sha256 != item.checksum_sha256
        or run.asset_s3_version_id != item.s3_version_id
    ):
        return _check(
            item,
            ComponentStatus.EXTRACTION_FAILED,
            detail="The stored image check is for other bytes than this image.",
            job_id=job_id,
        )
    if run.outcome is None:
        return _check(
            item,
            ComponentStatus.EXTRACTION_FAILED,
            detail="The stored image check has no result.",
            job_id=job_id,
        )
    result = validations.StoredResult.model_validate(run.result)
    return _check(
        item,
        ComponentStatus.COMPLETED,
        outcome=run.outcome,
        detail="Checked by NRC-8 image validation: OCR text rules and the vision judge.",
        job_id=job_id,
        run_id=run.id,
        ocr_engine_version=run.ocr_engine_version,
        rule_results=result.rule_results,
        findings=result.findings,
        coverage_gaps=result.coverage_gaps,
    )


def _waiting(item: MediaInput, job_id: UUID) -> MediaCheck:
    return _check(item, ComponentStatus.PENDING, detail=WAITING_DETAIL, job_id=job_id)


def _check(
    item: MediaInput,
    status: ComponentStatus,
    *,
    outcome: Outcome | None = None,
    detail: str | None = None,
    job_id: UUID | None = None,
    run_id: UUID | None = None,
    ocr_engine_version: str | None = None,
    rule_results: list[RuleResult] | None = None,
    findings: list[Finding] | None = None,
    coverage_gaps: list[CoverageGap] | None = None,
) -> MediaCheck:
    return MediaCheck(
        position=item.position,
        asset_id=item.asset_id,
        storage_version_id=item.s3_version_id,
        checksum_sha256=item.checksum_sha256,
        status=status,
        outcome=outcome,
        detail=detail,
        job_id=job_id,
        validation_run_id=run_id,
        ocr_engine_version=ocr_engine_version,
        rule_results=rule_results or [],
        findings=findings or [],
        coverage_gaps=coverage_gaps or [],
    )


def _settled(status: ComponentStatus, detail: str) -> ComponentResult:
    return ComponentResult(component=ComponentKind.IMAGE, status=status, detail=detail)


def combined(checks: list[MediaCheck]) -> ComponentResult:
    """One component result from the images' own results (see the module docstring)."""
    several = len(checks) > 1
    pending = [check for check in checks if check.status is ComponentStatus.PENDING]
    completed = [check for check in checks if check.status is ComponentStatus.COMPLETED]
    unsettled = [
        check
        for check in checks
        if check.status not in {ComponentStatus.PENDING, ComponentStatus.COMPLETED}
    ]
    outcomes = [check.outcome for check in completed if check.outcome is not None]
    if pending:
        status, outcome = ComponentStatus.PENDING, None
        detail = _detail(pending[0], several)
    elif Outcome.FAIL in outcomes or not unsettled:
        status, outcome = ComponentStatus.COMPLETED, rules.strictest(outcomes)
        detail = _summary(checks, several)
    else:
        first = min(unsettled, key=lambda check: _UNSETTLED_RANK.get(check.status, 3))
        status, outcome = first.status, None
        detail = _detail(first, several)
    return ComponentResult(
        component=ComponentKind.IMAGE,
        status=status,
        outcome=outcome,
        detail=detail,
        waits_on=IMAGE_WAITS_ON if pending else None,
        rule_results=tuple(_worst_results(completed)),
        findings=tuple(finding for check in completed for finding in check.findings),
        coverage_gaps=tuple(_gaps(checks, several)),
        provider=IMAGE_PROVIDER,
        media_checks=tuple(checks),
    )


def _detail(check: MediaCheck, several: bool) -> str | None:
    if not several or check.detail is None:
        return check.detail
    return f"Image {check.position}: {check.detail}"


def _summary(checks: list[MediaCheck], several: bool) -> str:
    if not several:
        return checks[0].detail or ""
    return f"{len(checks)} images checked by NRC-8 image validation; see media_checks."


def _gaps(checks: Iterable[MediaCheck], several: bool) -> list[CoverageGap]:
    if not several:
        return [gap for check in checks for gap in check.coverage_gaps]
    return [
        gap.model_copy(update={"reason": f"Image {check.position}: {gap.reason}"})
        for check in checks
        for gap in check.coverage_gaps
    ]


def _worst_results(checks: Iterable[MediaCheck]) -> list[RuleResult]:
    # One result per rule, the worst over the images, in first-seen order.
    worst: dict[str, RuleResult] = {}
    for check in checks:
        for result in check.rule_results:
            held = worst.get(result.rule_id)
            if held is None or _RESULT_RANK[result.result] < _RESULT_RANK[held.result]:
                worst[result.rule_id] = result
    return list(worst.values())
