# Generation jobs: admission, persisted reads and guarded state transitions.

import logging
from collections.abc import Collection
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Final, assert_never
from uuid import UUID, uuid4

from sqlalchemy import and_, exists, func, or_, select, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.access import TenantContext
from app.core.config import Settings
from app.core.errors import (
    DependencyUnavailableError,
    GenerationLimitError,
    GenerationRequestError,
    JobNotCancellableError,
    NotFoundError,
    ValidationNotPassedError,
)
from app.db.session import bind_tenant
from app.models import Creative, CreativeVersion, CreditReservation, Job, OutboxEvent, Tenant
from app.models.enums import (
    Channel,
    ExecutionState,
    FormatSpec,
    GenerationLimitReason,
    GenerationRequestReason,
    JobStage,
    PostFormat,
    format_spec,
)
from app.models.jobs import ReservationState
from app.schemas.jobs import (
    CreativeJobCreate,
    GenerationModel,
    GenerationModelList,
    JobAccepted,
    JobKind,
    JobRead,
)
from app.services import allocations, generation_checks, idempotency, video_jobs
from app.services.providers.base import HIGGSFIELD_NAME
from app.services.providers.pinned_models import PINNED_MODELS, max_brief_chars
from app.services.providers.prompt_templates import (
    PromptTemplateError,
    build_prompt,
    check_image_text,
)
from app.services.providers.simulator import (
    SIMULATOR_MODEL,
    SIMULATOR_NAME,
    SIMULATOR_VIDEO_MODEL,
)

logger = logging.getLogger(__name__)

CREATE_ROUTE: Final = "POST /creative-jobs"
RUN_EVENT: Final = "job.run"
TERMINAL_STATES: Final = frozenset(
    {ExecutionState.SUCCEEDED, ExecutionState.FAILED, ExecutionState.CANCELLED}
)
NON_TERMINAL_STATES: Final = frozenset(ExecutionState) - TERMINAL_STATES
# States a cancel request may move a job out of: every non-terminal one but CANCEL_REQUESTED.
_CANCELLABLE_FROM: Final = NON_TERMINAL_STATES - {ExecutionState.CANCEL_REQUESTED}
# SQLSTATE lock_not_available: a lock_timeout ran out.
_LOCK_NOT_AVAILABLE: Final = "55P03"
# Jobs that take an active-generation slot. Parked and UNKNOWN jobs don't: UNKNOWN credits
# stay HELD, so the daily credit ceiling still bounds them. CANCEL_REQUESTED does: the provider
# may still be running until the worker confirms the cancel, so a request must not free a slot.
_TAKES_SLOT: Final = or_(
    Job.state.in_((ExecutionState.QUEUED, ExecutionState.RUNNING)),
    # A cancel of a parked (output_ready) or UNKNOWN (reconcile) job takes no slot it didn't hold.
    and_(
        Job.state == ExecutionState.CANCEL_REQUESTED,
        or_(
            Job.stage.is_(None),
            Job.stage.not_in((JobStage.OUTPUT_READY, JobStage.RECONCILE)),
        ),
    ),
    and_(
        Job.state == ExecutionState.WAITING_PROVIDER,
        Job.stage.is_distinct_from(JobStage.OUTPUT_READY),
    ),
)
# The "daily" in GENERATION_DAILY_CREDIT_CEILING_PER_TENANT: part of that setting's meaning.
_CREDIT_WINDOW: Final = timedelta(hours=24)
# Fields only a video job carries: left out of an image job's idempotency fingerprint, so the
# fingerprints of image requests sent before these fields existed still match on a retry.
_VIDEO_ONLY_FIELDS: Final = {"duration_seconds", "audio", "aspect_ratio"}


@dataclass(frozen=True, slots=True)
class _Admission:
    # What differs between an image and a video job once the request has been checked.
    provider: str
    model: str
    max_attempts: int
    deadline_seconds: int
    credits: int
    options: video_jobs.VideoOptions | None = None


async def accept_creative_job(
    db: AsyncSession,
    ctx: TenantContext,
    data: CreativeJobCreate,
    idempotency_key: str,
    settings: Settings,
) -> tuple[JobAccepted, bool]:
    """Queue one generation job in a single transaction. Returns the job and whether it's a replay.

    Raises:
        IdempotencyKeyReusedError: the key was used before with a different payload.
        GenerationRequestError: video options on an image job (checked before any replay).
        NotFoundError, VersionConflictError, GenerationNotEligibleError and
            ValidationNotPassedError: see generation_checks.
        GenerationLimitError: too many active jobs, or the daily credit ceiling would be passed.
    """
    is_video = data.kind is JobKind.VIDEO_GENERATION
    # Before the replay lookup: an image fingerprint leaves the video fields out, so a retry that
    # adds one to an image request would otherwise get the old job back instead of this 422.
    if not is_video:
        _refuse_video_options(data)
    # Leaving `audio` out means no sound, so it hashes like an explicit false: a retry that adds
    # the default must not be taken for a different request (IDEMPOTENCY_KEY_REUSED).
    hashed = data.model_copy(update={"audio": bool(data.audio)}) if is_video else data
    fingerprint = idempotency.request_hash(
        ctx.principal.sub, hashed, exclude=None if is_video else _VIDEO_ONLY_FIELDS
    )
    existing_id = await idempotency.claim(
        db, ctx.tenant_id, CREATE_ROUTE, idempotency_key, fingerprint
    )
    if existing_id is not None:
        state = (
            await db.execute(
                select(Job.state).where(Job.tenant_id == ctx.tenant_id, Job.id == existing_id)
            )
        ).scalar_one()
        return JobAccepted(job_id=existing_id, state=state), True

    if data.kind is JobKind.IMAGE_GENERATION:
        eligible, admission = await _admit_image(db, ctx, data, settings)
    elif data.kind is JobKind.VIDEO_GENERATION:
        eligible, admission = await _admit_video(db, ctx, data, settings)
    else:
        assert_never(data.kind)

    job_id = uuid4()
    options = admission.options
    db.add(
        Job(
            id=job_id,
            tenant_id=ctx.tenant_id,
            kind=data.kind.value,
            creative_id=data.creative_id,
            creative_version=data.creative_version,
            study_snapshot_id=eligible.study_snapshot_id,
            study_snapshot_version=eligible.study_snapshot_version,
            state=ExecutionState.QUEUED,
            attempt_count=0,
            max_attempts=admission.max_attempts,
            deadline_at=datetime.now(UTC) + timedelta(seconds=admission.deadline_seconds),
            provider=admission.provider,
            model=admission.model,
            provider_idempotency_key=provider_idempotency_key(job_id),
            duration_seconds=None if options is None else options.duration_seconds,
            audio=None if options is None else options.audio,
            aspect_ratio=None if options is None else options.aspect_ratio,
            created_by=ctx.principal.sub,
        )
    )
    # Flush the parent first: there is no ORM relationship to order the inserts.
    await db.flush()
    db.add_all(
        [
            CreditReservation(
                tenant_id=ctx.tenant_id,
                job_id=job_id,
                units_reserved=admission.credits,
                units_committed=0,
                state=ReservationState.RESERVED,
            ),
            OutboxEvent(
                tenant_id=ctx.tenant_id,
                job_id=job_id,
                event_type=RUN_EVENT,
                payload={"job_id": str(job_id)},
                attempts=0,
            ),
        ]
    )
    await idempotency.complete(db, ctx.tenant_id, CREATE_ROUTE, idempotency_key, job_id)
    await db.commit()
    logger.info("job accepted job=%s tenant=%s", job_id, ctx.tenant_id)
    return JobAccepted(job_id=job_id, state=ExecutionState.QUEUED), False


def _refuse_video_options(data: CreativeJobCreate) -> None:
    if any(getattr(data, name) is not None for name in sorted(_VIDEO_ONLY_FIELDS)):
        raise GenerationRequestError(
            "Clip length, sound and aspect ratio are only for video jobs.",
            details={"reason": GenerationRequestReason.VIDEO_OPTION_NOT_FOR_IMAGE},
        )


async def _admit_image(
    db: AsyncSession, ctx: TenantContext, data: CreativeJobCreate, settings: Settings
) -> tuple[generation_checks.EligibleCreative, _Admission]:
    chosen = _choose_model(settings, data.model)
    provider, model = _provider_for(settings, chosen)
    try:
        eligible = await generation_checks.assert_generation_eligible(
            db, ctx, data.creative_id, data.creative_version
        )
    except ValidationNotPassedError as error:
        # Validating the image text can't help a model that cannot render it: say that first.
        if chosen is not None and (error.details or {}).get("input_kind") == "image_text":
            await _check_request_fits(db, ctx.tenant_id, data, chosen, settings)
        raise
    if chosen is not None:
        await _check_request_fits(db, ctx.tenant_id, data, chosen, settings)
    await _serialise_and_check_limits(
        db, ctx.tenant_id, JobKind.IMAGE_GENERATION, _image_limits(settings)
    )
    await allocations.check_admission(
        db, ctx.tenant_id, provider, model, settings, datetime.now(UTC)
    )
    return eligible, _Admission(
        provider=provider,
        model=model,
        max_attempts=settings.generation_max_attempts,
        deadline_seconds=settings.generation_deadline_seconds,
        credits=settings.generation_credits_per_image,
    )


async def _admit_video(
    db: AsyncSession, ctx: TenantContext, data: CreativeJobCreate, settings: Settings
) -> tuple[generation_checks.EligibleCreative, _Admission]:
    chosen = video_jobs.choose_model(settings, data.model)
    # A clip shows no image text, so a draft's text result never blocks it.
    eligible = await generation_checks.assert_generation_eligible(
        db, ctx, data.creative_id, data.creative_version, needs_image_text=False
    )
    options = video_jobs.check_options(
        settings, data, chosen, await video_jobs.brief_chars(db, ctx.tenant_id, data)
    )
    await _serialise_and_check_limits(
        db, ctx.tenant_id, JobKind.VIDEO_GENERATION, _video_limits(settings)
    )
    # Live mode never falls back to the simulator; the simulator runs whichever model was chosen.
    simulated = settings.generation_mode == "simulator"
    provider = SIMULATOR_NAME if simulated else HIGGSFIELD_NAME
    model = SIMULATOR_VIDEO_MODEL if simulated else chosen
    await allocations.check_admission(
        db, ctx.tenant_id, provider, model, settings, datetime.now(UTC)
    )
    return eligible, _Admission(
        provider=provider,
        model=model,
        max_attempts=settings.video_max_attempts,
        deadline_seconds=settings.video_deadline_seconds,
        credits=settings.video_credits_per_clip,
        options=options,
    )


@dataclass(frozen=True, slots=True)
class JobContent:
    # What a generation job was accepted for: its creative version's prompt and format.
    prompt: str
    spec: FormatSpec
    # One entry per line of the version's image text; empty when it has none. Versions are
    # immutable, so a resend reads the same lines the job was priced with.
    image_text: tuple[str, ...]


class JobContentMissingError(Exception):
    # The job's creative version is gone or not visible: no retry can fix it, so the worker
    # ends the job at once instead of treating it as a crash and retrying to the attempt cap.
    pass


async def job_content(db: AsyncSession, job: Job) -> JobContent:
    # Runs under the job's tenant (RLS); the version is fixed on the job when it is accepted.
    row = (
        await db.execute(
            select(
                CreativeVersion.prompt,
                CreativeVersion.channel,
                CreativeVersion.post_format,
                CreativeVersion.image_text,
            ).where(
                CreativeVersion.tenant_id == job.tenant_id,
                CreativeVersion.creative_id == job.creative_id,
                CreativeVersion.version == job.creative_version,
            )
        )
    ).one_or_none()
    if row is None:
        raise JobContentMissingError("The job's creative version could not be found.")
    spec = format_spec(row.channel, row.post_format)
    if spec is None:
        raise JobContentMissingError("The job's channel does not offer its post format.")
    return JobContent(
        prompt=row.prompt,
        spec=spec,
        image_text=() if row.image_text is None else tuple(row.image_text.split("\n")),
    )


def provider_idempotency_key(job_id: UUID) -> str:
    # Derived from the job, so Higgsfield support can trace a request back to it.
    return f"nrc-job-{job_id}"


async def get_job(db: AsyncSession, ctx: TenantContext, job_id: UUID) -> JobRead:
    # Persisted state only; reading a job never calls a provider.
    row = (
        await db.execute(
            select(
                Job.id.label("job_id"),
                Job.kind,
                Job.creative_id,
                Job.creative_version,
                Job.state,
                Job.stage,
                Job.provider_request_id,
                Job.failure_code,
                Job.failure_message,
                Job.result_asset_id,
                Job.duration_seconds,
                Job.audio,
                Job.aspect_ratio,
                Job.created_at,
                Job.updated_at,
                Job.completed_at,
            )
            .join(
                Creative, (Creative.tenant_id == Job.tenant_id) & (Creative.id == Job.creative_id)
            )
            .where(
                Job.tenant_id == ctx.tenant_id,
                Job.id == job_id,
                # Validation jobs (NRC-7) are read through GET /validations/{id}. Publication
                # carrier jobs (NRC-14) are internal: their state is the publication's, and
                # cancelling one here must not be possible.
                Job.kind.in_([kind.value for kind in JobKind]),
                Creative.study_id.in_(ctx.study_ids),
            )
        )
    ).one_or_none()
    if row is None:
        raise NotFoundError("Job not found.")
    return JobRead.model_validate(row)


async def request_cancel(
    db: AsyncSession, ctx: TenantContext, job_id: UUID, settings: Settings
) -> JobRead:
    """Record a durable cancel request; the worker acts on it (stops, settles credits).

    State-idempotent: a job already CANCEL_REQUESTED or CANCELLED is returned unchanged. This
    never touches the credit reservation or the provider.

    Raises:
        NotFoundError: no such job, or not visible to the caller.
        JobNotCancellableError: the job already SUCCEEDED or FAILED.
        DependencyUnavailableError: the job row stayed locked past
            JOB_CANCEL_LOCK_TIMEOUT_SECONDS (retryable).
    """
    job = await get_job(db, ctx, job_id)
    if job.state not in TERMINAL_STATES:
        try:
            moved = await _record_cancel(db, ctx.tenant_id, job_id, settings)
        except DBAPIError as error:
            sqlstate = getattr(getattr(error, "orig", None), "sqlstate", None)
            if sqlstate != _LOCK_NOT_AVAILABLE:
                raise
            await db.rollback()
            logger.exception(
                "job cancel lock timeout job=%s tenant=%s sqlstate=%s",
                job_id,
                ctx.tenant_id,
                sqlstate,
            )
            raise DependencyUnavailableError("The job is busy. Try again in a moment.") from None
        if moved:
            await db.commit()
            logger.info(
                "job cancel requested job=%s tenant=%s by=%s",
                job_id,
                ctx.tenant_id,
                ctx.principal.sub,
            )
            return await get_job(db, ctx, job_id)
    # Not moved: every other non-terminal state is accepted, so the job is already
    # CANCEL_REQUESTED or terminal (possibly since it was read).
    job = await get_job(db, ctx, job_id)
    if job.state in (ExecutionState.CANCEL_REQUESTED, ExecutionState.CANCELLED):
        return job
    raise JobNotCancellableError(
        "This job has already finished.", details={"state": job.state.value}
    )


async def _record_cancel(
    db: AsyncSession, tenant_id: UUID, job_id: UUID, settings: Settings
) -> bool:
    """Move the job to CANCEL_REQUESTED and make sure a run event will finish the cancel.

    Locks in the worker's order, the run event first and the job second, or a cancel landing
    while a worker is inside a provider call deadlocks with it (the worker holds its event lock
    through the call, then updates the job). An event a worker holds is skipped, never waited on.

    Whether a run event is still pending is decided after the job update, not before: the
    worker's post-step check reads the job with FOR SHARE (JobRunHandler.handle), so either it
    sees this cancel and keeps its event, or it has committed (event processed) before this
    update can go through, and the check below adds a new event. Returns whether the job moved.
    """
    timeout_ms = round(settings.job_cancel_lock_timeout_seconds * 1000)
    await db.execute(select(func.set_config("lock_timeout", f"{timeout_ms}ms", True)))
    pending = select(OutboxEvent.id).where(
        OutboxEvent.tenant_id == tenant_id,
        OutboxEvent.job_id == job_id,
        OutboxEvent.event_type == RUN_EVENT,
        OutboxEvent.processed_at.is_(None),
    )
    claimed = await db.scalar(pending.limit(1).with_for_update(skip_locked=True))
    if not await transition(
        db, job_id, allowed_from=_CANCELLABLE_FROM, to=ExecutionState.CANCEL_REQUESTED
    ):
        return False
    if claimed is not None:
        # Due now; the lease columns are not ours to touch.
        await db.execute(
            update(OutboxEvent)
            .where(OutboxEvent.id == claimed)
            .values(available_at=func.now())
            .execution_options(synchronize_session=False)
        )
    elif not await db.scalar(select(pending.exists())):
        # None pending (e.g. an UNKNOWN job the worker gave up on, or a worker that closed its
        # event just before this update): add one to finish the cancel. A pending one a worker
        # holds is kept by that worker.
        db.add(
            OutboxEvent(
                tenant_id=tenant_id,
                job_id=job_id,
                event_type=RUN_EVENT,
                payload={"job_id": str(job_id)},
                attempts=0,
            )
        )
    return True


async def transition(
    db: AsyncSession,
    job_id: UUID,
    *,
    allowed_from: Collection[ExecutionState],
    to: ExecutionState,
    **values: object,
) -> bool:
    """Move a job to `to` only if it is still in one of `allowed_from`. Returns whether it moved.

    Terminal states are never accepted as a source, so a finished job cannot regress and a late
    or duplicate event changes nothing.
    """
    sources = set(allowed_from) - TERMINAL_STATES
    if not sources:
        return False
    if to in TERMINAL_STATES:
        values["completed_at"] = func.now()
    moved = await db.scalar(
        update(Job)
        .where(Job.id == job_id, Job.state.in_(sources))
        .values(state=to, updated_at=func.now(), **values)
        .returning(Job.id)
        .execution_options(synchronize_session=False)
    )
    if moved is not None:
        logger.info("job state changed job=%s state=%s", job_id, to.value)
    return moved is not None


async def settle_reservation(db: AsyncSession, job_id: UUID, to: ReservationState) -> None:
    # HELD only from RESERVED; COMMITTED and RELEASED are final and never change again.
    sources = (
        {ReservationState.RESERVED}
        if to is ReservationState.HELD
        else {ReservationState.RESERVED, ReservationState.HELD}
    )
    values: dict[str, object] = {"state": to, "updated_at": func.now()}
    if to is ReservationState.COMMITTED:
        values["units_committed"] = CreditReservation.units_reserved
    await db.execute(
        update(CreditReservation)
        .where(CreditReservation.job_id == job_id, CreditReservation.state.in_(sources))
        .values(**values)
        .execution_options(synchronize_session=False)
    )


@dataclass(frozen=True, slots=True)
class AwaitingReview:
    # A job whose credits wait for an operator. failure_code says why (e.g. ATTEMPTS_EXHAUSTED,
    # DEADLINE_EXCEEDED, CANCELLED_OUTCOME_UNKNOWN); ids and codes only, never provider text.
    tenant_id: UUID
    job_id: UUID
    state: ExecutionState
    failure_code: str | None


async def awaiting_review_details(db: AsyncSession) -> list[AwaitingReview]:
    """Jobs whose credits wait for an operator, across tenants, with the reason they stopped.

    UNKNOWN jobs the worker has stopped working on (no unprocessed outbox event is left), and
    CANCELLED jobs whose outcome was unknown at cancel time (credits HELD): the provider may have
    billed either, so their credits stay HELD until an operator settles each one
    (app.services.job_operations). Binds each tenant in turn, so it works under row-level
    security with any role that can read tenants, jobs and credit reservations.
    """
    pending = (
        select(OutboxEvent.id)
        .where(
            OutboxEvent.tenant_id == Job.tenant_id,
            OutboxEvent.job_id == Job.id,
            OutboxEvent.processed_at.is_(None),
        )
        .correlate(Job)
    )
    held = (
        select(CreditReservation.id)
        .where(
            CreditReservation.tenant_id == Job.tenant_id,
            CreditReservation.job_id == Job.id,
            CreditReservation.state == ReservationState.HELD,
        )
        .correlate(Job)
    )
    found: list[AwaitingReview] = []
    for tenant_id in (await db.scalars(select(Tenant.id).order_by(Tenant.id))).all():
        await bind_tenant(db, tenant_id)
        rows = await db.execute(
            select(Job.id, Job.state, Job.failure_code)
            .where(
                Job.tenant_id == tenant_id,
                or_(
                    and_(Job.state == ExecutionState.UNKNOWN, ~exists(pending)),
                    and_(Job.state == ExecutionState.CANCELLED, exists(held)),
                ),
            )
            .order_by(Job.updated_at)
        )
        found.extend(AwaitingReview(tenant_id, row.id, row.state, row.failure_code) for row in rows)
    return found


def list_generation_models(settings: Settings) -> GenerationModelList:
    # The enabled models with their approved settings, in the configured order (is_default marks
    # the default).
    return GenerationModelList(
        items=[
            GenerationModel(
                model=model,
                is_default=model == settings.higgsfield_model,
                text_in_image=PINNED_MODELS[model].text_in_image,
                without_text=PINNED_MODELS[model].no_text,
                recommended_for=PINNED_MODELS[model].recommended_for,
                aspect_ratios=sorted(PINNED_MODELS[model].aspect_ratios),
                max_brief_chars=max_brief_chars(model),
                label=PINNED_MODELS[model].label,
                estimated_usd_per_image=PINNED_MODELS[model].estimated_usd_per_image,
                price_checked_at=PINNED_MODELS[model].price_checked_at,
                price_is_fixed=PINNED_MODELS[model].price_is_fixed,
            )
            for model in settings.enabled_image_models
            if model in PINNED_MODELS
        ]
    )


def _choose_model(settings: Settings, requested: str | None) -> str | None:
    # The requested model, or the default; only enabled, pinned models. Never another model.
    # Only a missing model means the default; "" is refused, never replaced.
    model = settings.higgsfield_model if requested is None else requested
    if model is None:
        return None
    if model not in settings.enabled_image_models or model not in PINNED_MODELS:
        raise GenerationRequestError(
            "This image model is not available.",
            details={"reason": GenerationRequestReason.MODEL_NOT_ENABLED},
        )
    return model


def _provider_for(settings: Settings, model: str | None) -> tuple[str, str]:
    # Live mode never falls back to the simulator; the simulator runs whichever model was chosen.
    if settings.generation_mode == "simulator":
        return SIMULATOR_NAME, SIMULATOR_MODEL
    if model is None:
        raise DependencyUnavailableError("Image generation is not configured.")
    return HIGGSFIELD_NAME, model


async def _check_request_fits(
    db: AsyncSession, tenant_id: UUID, data: CreativeJobCreate, model: str, settings: Settings
) -> None:
    # A draft with image text goes only to a model that renders text, through its style template;
    # a text model without image text has nothing to render.
    row = (
        await db.execute(
            select(
                CreativeVersion.prompt,
                CreativeVersion.channel,
                CreativeVersion.post_format,
                CreativeVersion.image_text,
            ).where(
                CreativeVersion.tenant_id == tenant_id,
                CreativeVersion.creative_id == data.creative_id,
                CreativeVersion.version == data.creative_version,
            )
        )
    ).one_or_none()
    prompt = None if row is None else row.prompt
    pinned = PINNED_MODELS[model]
    if row is None or row.image_text is None:
        if not pinned.no_text:
            raise GenerationRequestError(
                "This model is only for images with text; add the text to show in the image first.",
                details={"reason": GenerationRequestReason.IMAGE_TEXT_REQUIRED},
            )
    else:
        _check_image_text_fits(
            model, settings, prompt, row.channel, row.post_format, row.image_text
        )
    limit = max_brief_chars(model)
    if prompt is not None and len(prompt) > limit:
        raise GenerationRequestError(
            f"The brief is longer than this model's {limit} characters.",
            details={"reason": GenerationRequestReason.BRIEF_TOO_LONG, "max_brief_chars": limit},
        )


def _check_image_text_fits(
    model: str,
    settings: Settings,
    prompt: str | None,
    channel: Channel | None,
    post_format: PostFormat | None,
    image_text: str,
) -> None:
    pinned = PINNED_MODELS[model]
    template = pinned.text_template
    if template is None or not settings.generation_prompt_templates_enabled:
        raise GenerationRequestError(
            "This model cannot put the image text in the image; choose a model that can.",
            details={"reason": GenerationRequestReason.IMAGE_TEXT_NOT_SUPPORTED},
        )
    lines = image_text.split("\n")
    try:
        check_image_text(lines)
    except PromptTemplateError as error:
        raise GenerationRequestError(
            "The image text has a line this model cannot show exactly; edit it first.",
            details={"reason": GenerationRequestReason.IMAGE_TEXT_INVALID},
        ) from error
    spec = None if channel is None or post_format is None else format_spec(channel, post_format)
    if prompt is None or spec is None:
        return
    # The real prompt, not an assumed template room: it also needs wording for the draft's
    # aspect ratio, and the text may have grown when it was normalised.
    try:
        built = build_prompt(template, prompt, spec.aspect_ratio, lines)
    except PromptTemplateError as error:
        raise GenerationRequestError(
            "This model's style template has no layout for this post format.",
            details={"reason": GenerationRequestReason.IMAGE_TEXT_NOT_SUPPORTED},
        ) from error
    if len(built) <= pinned.max_prompt_chars:
        return
    limit = max_brief_chars(model)
    # A brief within its room means the image text is what no longer fits (it grew when it was
    # normalised): name that, not the brief.
    reason = (
        GenerationRequestReason.IMAGE_TEXT_INVALID
        if len(prompt) <= limit
        else GenerationRequestReason.BRIEF_TOO_LONG
    )
    raise GenerationRequestError(
        "The brief and image text together are longer than this model allows.",
        details={"reason": reason, "max_brief_chars": limit},
    )


@dataclass(frozen=True, slots=True)
class _Limits:
    # One kind's slots and credits: images and video have separate settings (NRC-10).
    max_active: int
    daily_credit_ceiling: int
    credits_per_job: int
    too_many_active: str
    allowance_used_up: str


def _image_limits(settings: Settings) -> _Limits:
    return _Limits(
        max_active=settings.generation_max_active_jobs_per_tenant,
        daily_credit_ceiling=settings.generation_daily_credit_ceiling_per_tenant,
        credits_per_job=settings.generation_credits_per_image,
        too_many_active="Too many image generations are running. Try again when one finishes.",
        allowance_used_up="The daily image generation allowance is used up.",
    )


def _video_limits(settings: Settings) -> _Limits:
    return _Limits(
        max_active=settings.video_max_active_jobs_per_tenant,
        daily_credit_ceiling=settings.video_daily_credit_ceiling_per_tenant,
        credits_per_job=settings.video_credits_per_clip,
        too_many_active="Too many video clips are being made. Try again when one finishes.",
        allowance_used_up="The daily video allowance is used up.",
    )


async def _serialise_and_check_limits(
    db: AsyncSession, tenant_id: UUID, kind: JobKind, limits: _Limits
) -> None:
    # Serialise admission per tenant, so two requests cannot both take the last slot.
    await db.execute(
        select(func.pg_advisory_xact_lock(func.hashtextextended(f"generation:{tenant_id}", 0)))
    )
    active = await db.scalar(
        select(func.count())
        .select_from(Job)
        .where(Job.tenant_id == tenant_id, Job.kind == kind.value, _TAKES_SLOT)
    )
    if (active or 0) >= limits.max_active:
        raise GenerationLimitError(
            limits.too_many_active, details={"reason": GenerationLimitReason.ACTIVE_JOB_LIMIT}
        )
    # Credits are counted per kind, so images never use up the video allowance, or the reverse.
    used = await db.scalar(
        select(func.coalesce(func.sum(CreditReservation.units_reserved), 0))
        .join(
            Job,
            (Job.tenant_id == CreditReservation.tenant_id) & (Job.id == CreditReservation.job_id),
        )
        .where(
            CreditReservation.tenant_id == tenant_id,
            Job.kind == kind.value,
            CreditReservation.state != ReservationState.RELEASED,
            CreditReservation.created_at >= func.now() - _CREDIT_WINDOW,
        )
    )
    if (used or 0) + limits.credits_per_job > limits.daily_credit_ceiling:
        raise GenerationLimitError(
            limits.allowance_used_up, details={"reason": GenerationLimitReason.CREDIT_CEILING}
        )
