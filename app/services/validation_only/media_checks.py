"""The image and video components of a validation-only report: NRC-8's image validation on
each uploaded image, NRC-9's video validation on each uploaded video.

Each item of the version is checked by the same job a generated creative's image or video gets
(app.services.image_validation_jobs, app.services.video_validation_jobs): the worker reads exactly
the pinned stored object version, checks its sha256, reads its text (OCR; for a video also the
speech), runs the rules and the judges against the policy version pinned on the job (the tenant's
active one when the report queued it), and stores a validation run pinned to the asset, storage
version and checksum. The job and the run belong to the validation-only creative version
(client_creative_id); no creative row, no generation job, no provider other than the readers and
the judges, and no social account is involved. The worker's own cost caps apply as for a
generated creative's check (the daily budget, the per-check and, for video, per-minute caps).

- A finished run with an equal reuse key (same bytes, storage version, authorization state,
  policy version, study snapshot, target and checking setup, same day) is copied to this
  version instead of paying again; a new policy version is another key, so it runs again.
- A job already queued or running for this creative with an equal key is joined.
- While any item's job runs, the component is PENDING and the report RUNNING; a refresh reads
  the jobs again.
- Nothing here turns an unread item into a PASS: a failed job is EXTRACTION_FAILED, an item
  without a storage version is NOT_AVAILABLE, a run that could not read it needs review (the
  worker stores it so). Validation of the kind switched off (IMAGE_VALIDATION_MODE or
  VIDEO_VALIDATION_MODE off) keeps the component NOT_AVAILABLE.
- Several items (a carousel): each is checked on its own and shown in media_checks; a FAIL in
  any one fails the component, otherwise any unsettled item decides its status, otherwise the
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
VIDEO_PROVIDER: Final = "nrc9-video"
VIDEO_WAITS_ON: Final = "NRC-9 video validation job (worker)"
# Templates filled with the kind's noun ("image", "video") and its mode setting; never input.
MODE_OFF_DETAIL: Final = (
    "{Noun} validation is switched off on this deployment ({setting}=off), so the {noun} could "
    "not be checked."
)
NO_SNAPSHOT_TEMPLATE: Final = (
    "{Noun} checks run against the study's approved snapshot, and this study has none."
)
NO_SNAPSHOT_DETAIL: Final = NO_SNAPSHOT_TEMPLATE.format(Noun="Image")
NO_VERSION_DETAIL: Final = (
    "The {noun} has no storage version, so the bytes checked could not be pinned. Upload it "
    "again to versioned storage."
)
JOB_FAILED_DETAIL: Final = "The {noun} could not be checked: {reason}"
WAITING_DETAIL: Final = "Waiting for the {noun} check to run."
WAITING_FOR_SLOT_DETAIL: Final = (
    "The tenant's {noun} validation limit or daily budget is reached; refresh the report later "
    "to start it."
)
# Worst first: which unsettled status the component reports when no image failed.
_UNSETTLED_RANK: Final[Mapping[ComponentStatus, int]] = {
    ComponentStatus.EXTRACTION_FAILED: 0,
    ComponentStatus.NOT_AVAILABLE: 1,
    ComponentStatus.RULES_MISSING: 2,
}
# A carousel's rule result is its worst one over the items.
_RESULT_RANK: Final[Mapping[RuleResultValue, int]] = {
    RuleResultValue.FAIL: 0,
    RuleResultValue.NEEDS_REVIEW: 1,
    RuleResultValue.UNABLE_TO_ASSESS: 2,
    RuleResultValue.PASS: 3,
    RuleResultValue.NOT_APPLICABLE: 4,
}


@dataclass(frozen=True, slots=True)
class MediaSpec:
    # What differs between the image (NRC-8) and the video (NRC-9) component; the flow is one.
    component: ComponentKind
    media_kind: MediaKind
    input_kind: ValidationInputKind
    job_kind: str
    provider: str
    waits_on: str
    noun: str
    mode_setting: str
    # Which check, and what it looks at: "Checked by <checker>: <looks_at>."
    checker: str
    looks_at: str

    @property
    def checked_detail(self) -> str:
        return f"Checked by {self.checker}: {self.looks_at}."

    def mode(self, settings: Settings) -> str:
        if self.media_kind is MediaKind.VIDEO:
            return settings.video_validation_mode
        return settings.image_validation_mode

    def text(self, template: str, **values: object) -> str:
        return template.format(
            noun=self.noun, Noun=self.noun.capitalize(), setting=self.mode_setting, **values
        )


IMAGE: Final = MediaSpec(
    component=ComponentKind.IMAGE,
    media_kind=MediaKind.IMAGE,
    input_kind=ValidationInputKind.IMAGE,
    job_kind=validations.IMAGE_JOB_KIND,
    provider=IMAGE_PROVIDER,
    waits_on=IMAGE_WAITS_ON,
    noun="image",
    mode_setting="IMAGE_VALIDATION_MODE",
    checker="NRC-8 image validation",
    looks_at="OCR text rules and the vision judge",
)
VIDEO: Final = MediaSpec(
    component=ComponentKind.VIDEO,
    media_kind=MediaKind.VIDEO,
    input_kind=ValidationInputKind.VIDEO,
    job_kind=validations.VIDEO_JOB_KIND,
    provider=VIDEO_PROVIDER,
    waits_on=VIDEO_WAITS_ON,
    noun="video",
    mode_setting="VIDEO_VALIDATION_MODE",
    checker="NRC-9 video validation",
    looks_at="on-screen text and speech, the code checks and the video model",
)


@dataclass(frozen=True, slots=True)
class UploadedMediaValidator:
    # The image or video component, wired to NRC-8's image or NRC-9's video validation jobs (see
    # the module docstring).

    settings: Settings
    spec: MediaSpec

    @property
    def component(self) -> ComponentKind:
        return self.spec.component

    async def check(
        self,
        db: AsyncSession,
        subject: ValidationSubject,
        earlier: Mapping[ComponentKind, ComponentResult],
        previous: ComponentResult | None,
    ) -> ComponentResult:
        spec = self.spec
        if spec.mode(self.settings) == "off":
            return _settled(spec, ComponentStatus.NOT_AVAILABLE, spec.text(MODE_OFF_DETAIL))
        # The tenant's active policy (bundle and rules version), pinned on the job when queued.
        policy = subject.policy
        if policy is None:
            return _settled(spec, ComponentStatus.RULES_MISSING, "The tenant has no active policy.")
        if not rules.applicable_rules(policy, spec.input_kind):
            return _settled(
                spec, ComponentStatus.RULES_MISSING, spec.text("No policy rule applies to {noun}s.")
            )
        target = snapshot_target(subject)
        if target is None:
            return _settled(spec, ComponentStatus.NOT_AVAILABLE, spec.text(NO_SNAPSHOT_TEMPLATE))

        before = {} if previous is None else {item.position: item for item in previous.media_checks}
        now = datetime.now(tz=UTC)
        checks = []
        for item in subject.media:
            if item.kind is not spec.media_kind:
                continue
            earlier_check = before.get(item.position)
            if earlier_check is not None and earlier_check.status is not ComponentStatus.PENDING:
                checks.append(earlier_check)
            else:
                checks.append(
                    await self._check_one(db, subject, target, policy, item, earlier_check, now)
                )
        return combined(spec, checks)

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
        spec = self.spec
        if item.s3_version_id is None:
            return _check(item, ComponentStatus.NOT_AVAILABLE, detail=spec.text(NO_VERSION_DETAIL))
        if previous is not None and previous.job_id is not None:
            return await _job_check(db, spec, subject, item, previous.job_id)

        pin = await _pin(db, subject, item, target, now)
        key = validations.reuse_key(
            spec.input_kind, "", target, policy, self.settings, now.date(), pin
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
            return _completed(spec, item, run, job_id=None)
        # Admission is serialised per tenant (the lock is held until the report commits), so
        # two reports can't both miss an equal job and pay twice.
        await validations.admission_lock(db, subject.tenant_id)
        # Any version of this creative: an edit that kept the image joins its running check.
        joined = await validations.joinable(
            db, subject.tenant_id, subject.creative_id, subject.version, key, client=True
        )
        if joined is not None:
            return _waiting(spec, item, joined.id)
        try:
            await validations.check_media_limits(
                db, subject.tenant_id, self.settings, spec.input_kind, now
            )
            # The same early budget refusal as a generated creative's image or video check (#115).
            await validations.check_daily_budget(
                db,
                subject.tenant_id,
                self.settings,
                live=spec.mode(self.settings) == "live",
            )
        except ValidationLimitError, ValidationBudgetError:
            return _check(item, ComponentStatus.PENDING, detail=spec.text(WAITING_FOR_SLOT_DETAIL))
        job_id = await validations.queue_job(
            db,
            subject.tenant_id,
            subject.actor,
            job_kind=spec.job_kind,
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
        return _waiting(spec, item, job_id)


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
    db: AsyncSession, spec: MediaSpec, subject: ValidationSubject, item: MediaInput, job_id: UUID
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
        return _check(
            item, ComponentStatus.EXTRACTION_FAILED, detail=spec.text("The {noun} check is gone.")
        )
    if job.state not in TERMINAL_STATES:
        return _waiting(spec, item, job.id)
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
            detail=spec.text(JOB_FAILED_DETAIL, reason=reason),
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
    return _completed(spec, item, run, job_id=job.id)


def _completed(
    spec: MediaSpec, item: MediaInput, run: ValidationRun, *, job_id: UUID | None
) -> MediaCheck:
    # Only a finished run of exactly this item's bytes and storage version counts.
    if (
        run.asset_checksum_sha256 != item.checksum_sha256
        or run.asset_s3_version_id != item.s3_version_id
    ):
        return _check(
            item,
            ComponentStatus.EXTRACTION_FAILED,
            detail=spec.text("The stored {noun} check is for other bytes than this {noun}."),
            job_id=job_id,
        )
    if run.outcome is None:
        return _check(
            item,
            ComponentStatus.EXTRACTION_FAILED,
            detail=spec.text("The stored {noun} check has no result."),
            job_id=job_id,
        )
    result = validations.StoredResult.model_validate(run.result)
    return _check(
        item,
        ComponentStatus.COMPLETED,
        outcome=run.outcome,
        detail=spec.checked_detail,
        job_id=job_id,
        run_id=run.id,
        ocr_engine_version=run.ocr_engine_version,
        rule_results=result.rule_results,
        findings=result.findings,
        coverage_gaps=result.coverage_gaps,
    )


def _waiting(spec: MediaSpec, item: MediaInput, job_id: UUID) -> MediaCheck:
    return _check(item, ComponentStatus.PENDING, detail=spec.text(WAITING_DETAIL), job_id=job_id)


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


def _settled(spec: MediaSpec, status: ComponentStatus, detail: str) -> ComponentResult:
    return ComponentResult(component=spec.component, status=status, detail=detail)


def combined(spec: MediaSpec, checks: list[MediaCheck]) -> ComponentResult:
    """One component result from the items' own results (see the module docstring)."""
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
        detail = _detail(spec, pending[0], several)
    elif Outcome.FAIL in outcomes or not unsettled:
        status, outcome = ComponentStatus.COMPLETED, rules.strictest(outcomes)
        detail = _summary(spec, checks, several)
    else:
        first = min(unsettled, key=lambda check: _UNSETTLED_RANK.get(check.status, 3))
        status, outcome = first.status, None
        detail = _detail(spec, first, several)
    return ComponentResult(
        component=spec.component,
        status=status,
        outcome=outcome,
        detail=detail,
        waits_on=spec.waits_on if pending else None,
        rule_results=tuple(_worst_results(completed)),
        findings=tuple(finding for check in completed for finding in check.findings),
        coverage_gaps=tuple(_gaps(spec, checks, several)),
        provider=spec.provider,
        media_checks=tuple(checks),
    )


def _detail(spec: MediaSpec, check: MediaCheck, several: bool) -> str | None:
    if not several or check.detail is None:
        return check.detail
    return f"{spec.noun.capitalize()} {check.position}: {check.detail}"


def _summary(spec: MediaSpec, checks: list[MediaCheck], several: bool) -> str:
    if not several:
        return checks[0].detail or ""
    return f"{len(checks)} {spec.noun}s checked by {spec.checker}; see media_checks."


def _gaps(spec: MediaSpec, checks: Iterable[MediaCheck], several: bool) -> list[CoverageGap]:
    if not several:
        return [gap for check in checks for gap in check.coverage_gaps]
    return [
        gap.model_copy(
            update={"reason": f"{spec.noun.capitalize()} {check.position}: {gap.reason}"}
        )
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
