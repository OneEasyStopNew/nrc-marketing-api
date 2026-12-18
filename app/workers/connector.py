"""Connector worker: leases outbox events one at a time and runs the matching job handler.

Run with `uv run python -m app.workers.connector`. Each event is processed in its own session
bound to the event's tenant, so row-level security applies to everything except the lease call.

Only one worker acts on a job at a time:
- each lease covers one event, and a fencing heartbeat renews it before every externally visible
  step (provider calls, storage, finishing the event). If the lease was lost (it expired and
  another worker took the event), the step is abandoned without touching the job;
- a session-level advisory lock per job spans the whole processing, including the commits a
  handler makes mid-way.
A crashed worker's lease expires and the event is leased again; handlers are written so a
repeated step is harmless (guarded transitions, the stored provider idempotency key).
"""

import asyncio
import logging
import shutil
import time
from collections.abc import Awaitable, Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import MappingProxyType
from typing import Final, Protocol, runtime_checkable
from uuid import UUID

import httpx
from opentelemetry import trace
from opentelemetry.instrumentation.utils import suppress_instrumentation
from opentelemetry.trace import SpanKind, Tracer
from pydantic import SecretStr
from sqlalchemy import ARRAY, Row, Text, Update, bindparam, func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm.attributes import set_committed_value

from app.core.config import Settings, get_settings
from app.core.errors import ValidationJobError
from app.core.logging import configure_logging
from app.core.trace_context import parent_context
from app.core.tracing import (
    WORKER_SERVICE_NAME,
    configure_tracing,
    instrument_engine,
    tracing_enabled,
)
from app.db.session import bind_tenant, create_engine, create_sessionmaker
from app.models import Job, OutboxEvent
from app.models.enums import EstimateBasis, ExecutionState, GenerationLimitReason, JobStage
from app.models.jobs import FAILURE_MESSAGE_MAX_CHARS, ReservationState
from app.schemas.jobs import JobKind
from app.services import (
    ad_runs,
    allocations,
    generation_checks,
    image_validation_jobs,
    spend,
    text_suggestions,
    validation_jobs,
    video_validation_jobs,
)
from app.services.alert_emails import ALERT_EMAIL_EVENT
from app.services.analytics.exports import EXPORT_EVENT
from app.services.assets import StoredImageSink, StoredVideoSink, emit_asset_generated
from app.services.jobs import (
    NON_TERMINAL_STATES,
    RUN_EVENT,
    TERMINAL_STATES,
    JobContentMissingError,
    job_content,
    provider_idempotency_key,
    settle_reservation,
    transition,
)
from app.services.media import configure_pillow
from app.services.policy_context import AuroraPolicyContextProvider, PolicyContextProvider
from app.services.providers.base import (
    HIGGSFIELD_NAME,
    TERMINAL_PROVIDER_STATUSES,
    AnyProvider,
    FetchedImage,
    FetchedVideo,
    GenerationProvider,
    ImageRequest,
    ProviderConfigError,
    ProviderError,
    ProviderJobStatus,
    ProviderOutcomeUnknownError,
    ProviderOutputExpiredError,
    ProviderOutputHostError,
    StatusResult,
    SubmitResult,
    VideoRequest,
)
from app.services.providers.embeddings import embedding_provider_from_settings
from app.services.providers.higgsfield import (
    HiggsfieldEstimateNotPricedError,
    ProviderSecretError,
    build_shared_clients,
    create_providers,
    missing_live_settings,
    with_higgsfield_key,
)
from app.services.providers.higgsfield_video import create_video_providers
from app.services.providers.ocr import OcrProvider, ocr_from_settings
from app.services.providers.pinned_models import PINNED_MODELS
from app.services.providers.pinned_video_models import (
    PINNED_VIDEO_MODELS,
    unpinned_video_models,
)
from app.services.providers.prompt_templates import (
    PromptTemplate,
    PromptTemplateError,
    build_prompt,
    stored_template,
    video_template,
)
from app.services.providers.ses_email import SesEmailSender
from app.services.providers.simulator import (
    SIMULATOR_NAME,
    SIMULATOR_VIDEO_MODEL,
    SimulatedImageProvider,
    SimulatedVideoProvider,
)
from app.services.providers.text_judge import (
    TextJudge,
    image_judge_from_settings,
    judge_call_budget_seconds,
    missing_live_image_settings,
    missing_live_judge_settings,
    suggestion_judge_from_settings,
    text_judge_from_settings,
)
from app.services.providers.validation_cost import capped_judge, capped_ocr
from app.services.providers.video import (
    SIMULATED_BUCKET_OWNER,
    Transcriber,
    VideoJudge,
    missing_live_video_settings,
    transcriber_from_settings,
    video_judge_from_settings,
)
from app.services.providers.video_aws import caller_account_id
from app.services.publications import PUBLICATION_EVENT
from app.services.spend import usd_micros as _usd_micros
from app.services.storage import ObjectStorage
from app.services.validation_spend import JobSpendLedger
from app.services.validations import (
    IMAGE_JOB_KIND,
    TEXT_SUGGESTION_JOB_KIND,
    VALIDATION_JOB_KINDS,
    VALIDATION_RUN_EVENT,
    VIDEO_JOB_KIND,
)
from app.workers.alert_emails import AlertEmailHandler
from app.workers.analytics_exports import AnalyticsExportHandler
from app.workers.cancellation import finish_cancel, give_up_cancel
from app.workers.common import (
    DEFAULT_OWNER,
    WorkerConfigError,
    backoff_seconds,
    lease_seconds,
    stop_on_signals,
    worker_database_url,
)
from app.workers.job_classes import ClassTurns, JobClass, class_cap, classes_for
from app.workers.limits import accepted_grace_seconds, guard_providers, submit_slot_free
from app.workers.publications import (
    PublicationDispatchHandler,
    build_publishing,
    check_publishing_settings,
    repair_schedules,
)

logger = logging.getLogger(__name__)

# Failure codes the worker stores on jobs and events. The values are shown to the UI: keep them.
# The provider saw this key with a different body: resending can never reconcile it.
IDEMPOTENCY_CONFLICT: Final = "PROVIDER_IDEMPOTENCY_CONFLICT"
BUDGET_EXHAUSTED: Final = "BUDGET_EXHAUSTED"
# The tenant's monthly allocation can't cover this job's exact estimate (NRC-43); unbilled.
ALLOCATION_EXHAUSTED: Final = GenerationLimitReason.ALLOCATION_EXHAUSTED.value
MODEL_CHANGED: Final = "MODEL_CHANGED"
# The job's creative version could not be read, so its request can't be built.
JOB_CONTENT_MISSING: Final = "JOB_CONTENT_MISSING"
PROMPT_TEMPLATE_UNAVAILABLE: Final = "PROMPT_TEMPLATE_UNAVAILABLE"
ATTEMPTS_EXHAUSTED: Final = "ATTEMPTS_EXHAUSTED"
NO_HANDLER: Final = "NO_HANDLER"
# The provider billed a completed generation that could not be stored.
OUTPUT_UNAVAILABLE: Final = "OUTPUT_UNAVAILABLE"
# The provider billed a completed generation whose files expired before they were stored.
OUTPUT_EXPIRED: Final = ProviderOutputExpiredError.code
# Accepted, but still queued or in progress at the provider when the grace window ended.
PROVIDER_STILL_RUNNING: Final = "PROVIDER_STILL_RUNNING"
DEADLINE_EXCEEDED: Final = "DEADLINE_EXCEEDED"
PROVIDER_NOT_CONFIGURED: Final = "PROVIDER_NOT_CONFIGURED"
COST_ABOVE_LIMIT: Final = "COST_ABOVE_LIMIT"
# Used when a failed, rejected or canceled provider status carries no reason of its own.
PROVIDER_STATUS_FAILURE_CODES: Final[Mapping[ProviderJobStatus, str]] = MappingProxyType(
    {
        ProviderJobStatus.FAILED: "PROVIDER_FAILED",
        ProviderJobStatus.REJECTED: "PROVIDER_REJECTED",
        ProviderJobStatus.CANCELED: "PROVIDER_CANCELED",
    }
)
# One due event of a job class, only while the class is below its cap (NRC-6).
_LEASE = text(
    "SELECT event_id, tenant_id, job_id, event_type"
    " FROM lease_outbox_event_capped(:owner, :lease, :event_types, :cap, :class_key)"
).bindparams(bindparam("event_types", type_=ARRAY(Text)))


@runtime_checkable
class _Closable(Protocol):
    # Providers that hold network clients (Higgsfield) close them on shutdown.
    async def aclose(self) -> None: ...


class LeaseLostError(Exception):
    # Another worker owns the event now. The current step is rolled back and the job left alone.
    pass


class NoHandlerError(Exception):
    # Raised by an event handler that cannot run this event (e.g. no handler for the job's kind).
    # Counts as a failed attempt; the event is retried after WORKER_NO_HANDLER_RETRY_SECONDS.
    pass


class GeneratedImageSink(Protocol):
    """Stores a generated image and its asset row (implementation: app.services.assets).

    Called inside the job's transaction with the tenant bound; returns the new asset id, which
    the worker records as the job's result_asset_id in the same transaction. Raise a
    ProviderError subclass (e.g. ProviderOutputError) when the image is unusable.
    """

    async def store(
        self, db: AsyncSession, job: Job, image: FetchedImage, provider_name: str, model: str
    ) -> UUID: ...


class GeneratedVideoSink(Protocol):
    """Stores a generated clip and its asset row (implementation: app.services.assets).

    Same contract as GeneratedImageSink: called inside the job's transaction with the tenant
    bound, returns the new asset id, raises a ProviderError subclass when the clip is unusable.
    """

    async def store(
        self,
        db: AsyncSession,
        job: Job,
        video: FetchedVideo,
        provider_name: str,
        model: str,
        *,
        heartbeat: Callable[[], Awaitable[None]],
    ) -> UUID: ...


@dataclass(frozen=True, slots=True)
class Step:
    # Everything a handler may use besides its session and job.

    providers: Mapping[str, AnyProvider]
    sink: GeneratedImageSink | None
    settings: Settings
    now: datetime
    # How many times this event has been leased, including now (for backoff).
    event_attempts: int
    # Renews this worker's lease; raises LeaseLostError if another worker owns the event.
    heartbeat: Callable[[AsyncSession], Awaitable[None]]
    # Sessions for writes that must outlive the step's transaction: the validation spend
    # ledger reserves and settles each paid call in its own (app.services.validation_spend).
    sessions: async_sessionmaker[AsyncSession]
    # Where finished clips go; None parks them at the provider result, like the image sink.
    video_sink: GeneratedVideoSink | None = None


@dataclass(frozen=True, slots=True)
class LeasedEvent:
    # One outbox event, read under its tenant after this worker leased it.

    id: UUID
    tenant_id: UUID
    # None for events that belong to no job (analytics exports, NRC-45).
    job_id: UUID | None
    event_type: str
    # Ids only (never prompts or URLs); its shape is the event type's contract.
    payload: Mapping[str, object]
    # Leases so far, including this one; failed_attempts counts only the failed ones.
    attempts: int
    failed_attempts: int
    # The job's max_attempts, fixed from GENERATION_MAX_ATTEMPTS when it was accepted, or
    # WORKER_EVENT_MAX_ATTEMPTS for an event with no job.
    max_failed_attempts: int


class EventHandler(Protocol):
    """Handles every outbox event of one type. Subscribe by registering it in EVENT_HANDLERS.

    The worker leases exactly the event types registered there, so subscribing is one line, e.g.
    `ASSET_GENERATED_EVENT: ImageCheckHandler(),`, plus the type's job class in
    app.workers.job_classes.EVENT_CLASSES (its concurrency cap); the worker refuses to start
    without one. Nothing else in the worker changes.

    Delivery is at least once: after a crash, a hang or a lost lease the same event runs again,
    possibly on another worker, so handle() must be idempotent (guarded transitions, unique
    keys, idempotency keys on external calls). Events of one job never run concurrently (an
    advisory lock per job_id).

    handle(): the session is bound to the event's tenant, so RLS applies. Call
    `await step.heartbeat(db)` before every external call or slow step; it raises LeaseLostError
    when another worker took the event over. The worker commits after handle returns. Return
    None when the event is done, or the seconds after which it should run again (backoff via
    available_at, never sleeping). Raise NoHandlerError when this event cannot be handled here.
    An exception leaves the lease to expire, which counts as a failed attempt.

    give_up(): called once, in the event's transaction, when the event has failed
    event.max_failed_attempts times (code ATTEMPTS_EXHAUSTED or NO_HANDLER). Leave the related
    records in a state an operator can see; the event is then closed and never leased again.
    """

    async def handle(self, db: AsyncSession, event: LeasedEvent, step: Step) -> float | None: ...

    async def give_up(self, db: AsyncSession, event: LeasedEvent, code: str) -> None: ...


class JobHandler(Protocol):
    """Runs the next step of one kind of job. Register one per JobKind in JOB_HANDLERS.

    To add a kind (e.g. validation, NRC-7):
    1. Add the JobKind value. Create the job row with that kind plus one outbox_events row
       (event_type "job.run") in the same transaction, as app.services.jobs.accept_creative_job
       does.
    2. Implement handle(). The session is bound to the job's tenant, so RLS applies. Change state
       only through app.services.jobs.transition and check job.deadline_at. Call
       `await step.heartbeat(db)` before every external call or slow step, and commit before an
       external call when the step must survive a crash. The worker commits after handle returns.
    3. Return None when the job needs no further events, or the seconds after which the same event
       should run again (backoff via available_at instead of sleeping).
    An exception is logged and the event runs again once its lease expires. Each expired lease
    counts as a failure; after the job's max_attempts failures it is given up (_give_up).
    "job.run" events reach these handlers through JobRunHandler, the EVENT_HANDLERS entry.
    """

    async def handle(self, db: AsyncSession, job: Job, step: Step) -> float | None: ...


@dataclass(frozen=True, slots=True)
class GenerationKind[RequestT, OutputT, SinkT]:
    """What differs between generating an image and a clip; the steps themselves are the same.

    Everything money- or provider-related that is the same for both (estimate once, reserve under
    the budget, commit before the call, reconcile with the same key, fetch until expiry) stays in
    GenerationHandler, so a fix lands once.
    """

    job_kind: JobKind
    noun: str
    # Settings, not literals: each kind has its own cost cap, concurrency cap and grace window.
    max_cost_usd: Callable[[Settings], Decimal]
    template_version: Callable[[AsyncSession, Job, Settings], Awaitable[PromptTemplate | None]]
    build_request: Callable[[AsyncSession, Job, PromptTemplate | None, bool], Awaitable[RequestT]]
    # The price and what it rests on (a quote, or the reserve ceiling when none was given).
    estimate: Callable[
        [GenerationProvider[RequestT, OutputT], RequestT, Settings],
        Awaitable[tuple[int, EstimateBasis]],
    ]
    sink: Callable[[Step], SinkT | None]
    # Hands the fetched output to that sink. A clip's check and upload together can outlast the
    # lease, so the video one renews it between its steps.
    store: Callable[
        [SinkT, AsyncSession, Job, OutputT, GenerationProvider[RequestT, OutputT], Step],
        Awaitable[UUID],
    ]
    # Frees what a fetched output holds once the sink is done with it, whether it stored it or
    # failed (a clip is a temp file); nothing for an image held in memory.
    release: Callable[[OutputT], Awaitable[None]]


class GenerationHandler[RequestT, OutputT, SinkT]:
    def __init__(self, kind: GenerationKind[RequestT, OutputT, SinkT]) -> None:
        self._kind = kind

    async def handle(self, db: AsyncSession, job: Job, step: Step) -> float | None:
        if job.state in TERMINAL_STATES:
            return None
        accepted = (
            job.state is ExecutionState.WAITING_PROVIDER and job.provider_request_id is not None
        )
        # An accepted job is billed when it completes, so the deadline alone never stops its
        # polling: _poll parks it as UNKNOWN once it is still unfinished past the grace window,
        # and a completed one is fetched (stage fetching_output) until its output expires.
        if job.deadline_at <= step.now and not accepted:
            await _give_up(db, job, DEADLINE_EXCEEDED, "The job did not finish in time.")
            return None
        provider = _provider_for_job(step.providers, job)
        if provider is None:
            # Live mode never falls back to the simulator, and the simulator never runs live jobs.
            await _give_up(db, job, PROVIDER_NOT_CONFIGURED, "No provider for this job.")
            return None
        if job.state is ExecutionState.QUEUED or (
            job.state is ExecutionState.RUNNING and job.stage != JobStage.SUBMITTING
        ):
            return await self._submit(db, job, provider, step)
        if job.state in (ExecutionState.RUNNING, ExecutionState.UNKNOWN):
            # RUNNING/submitting means a worker died after recording the submit: the provider may
            # have the request, so only the same-key resend is safe.
            return await self._reconcile(db, job, provider, step)
        if job.state is ExecutionState.WAITING_PROVIDER and job.provider_request_id is not None:
            return await self._poll(db, job, provider, job.provider_request_id, step)
        return None

    async def _submit(
        self,
        db: AsyncSession,
        job: Job,
        provider: GenerationProvider[RequestT, OutputT],
        step: Step,
    ) -> float | None:
        if provider.model != job.model:
            # Never sent (QUEUED or a retry before acceptance), so nothing was billed.
            await _fail_with(
                db,
                job.id,
                MODEL_CHANGED,
                "The configured model changed after the job was accepted.",
                billed=False,
            )
            return None
        try:
            version = await self._kind.template_version(db, job, step.settings)
            request = await self._kind.build_request(db, job, version, False)
        except JobContentMissingError as error:
            # Before any provider call, so nothing was billed.
            await _fail_with(db, job.id, JOB_CONTENT_MISSING, str(error), billed=False)
            return None
        except PromptTemplateError as error:
            # Nothing is sent without its template, and asking again builds the same prompt.
            await _fail_with(db, job.id, PROMPT_TEMPLATE_UNAVAILABLE, str(error), billed=False)
            return None
        values: dict[str, object] = {}
        # Priced once, before the first submit; retries and reconcile reuse the estimate.
        if job.provider_cost_estimate_usd_micros is None:
            await step.heartbeat(db)
            try:
                micros, basis = await self._kind.estimate(provider, request, step.settings)
            except ProviderError as error:
                return await _retry_or_fail(db, job, error, step.settings, "estimate")
            _log_call("estimate", job, provider, None, micros)
            if micros > _usd_micros(self._kind.max_cost_usd(step.settings)):
                await _fail_with(
                    db,
                    job.id,
                    COST_ABOVE_LIMIT,
                    f"The provider's price is above the per-{self._kind.noun} limit.",
                    billed=False,
                    provider_cost_estimate_usd_micros=micros,
                    provider_estimate_basis=basis,
                    prompt_template_version=version,
                )
                return None
            values["provider_cost_estimate_usd_micros"] = micros
            set_committed_value(job, "provider_cost_estimate_usd_micros", micros)
            values["provider_estimate_basis"] = basis
            set_committed_value(job, "provider_estimate_basis", basis)
            if version is not None:
                # Saved with the estimate, so every resend carries the body that was priced.
                values["prompt_template_version"] = version
                set_committed_value(job, "prompt_template_version", version)
        await step.heartbeat(db)
        if not await submit_slot_free(db, str(job.provider), self._kind.job_kind, step.settings):
            # The provider is at its concurrency cap: wait without counting a failure. A fresh
            # estimate is kept (guarded, same state), so the job is never priced twice.
            if values:
                await transition(
                    db,
                    job.id,
                    allowed_from={ExecutionState.QUEUED, ExecutionState.RUNNING},
                    to=job.state,
                    **values,
                )
            return backoff_seconds(step.event_attempts, step.settings)
        moved = await transition(
            db,
            job.id,
            allowed_from={ExecutionState.QUEUED, ExecutionState.RUNNING},
            to=ExecutionState.RUNNING,
            stage=JobStage.SUBMITTING,
            **values,
        )
        if not moved:
            return None
        # Same transaction as the move to submitting: past the tenant's allocation or the global
        # budget, nothing is sent.
        estimate = job.provider_cost_estimate_usd_micros
        if estimate is not None and not await allocations.admits(
            db, job.tenant_id, job.id, str(job.provider), estimate, job.created_at
        ):
            await _fail_with(
                db,
                job.id,
                ALLOCATION_EXHAUSTED,
                "This month's generation allocation is used up.",
                billed=False,
            )
            return None
        budget = _usd_micros(step.settings.generation_global_budget_usd)
        if estimate is None or not await spend.reserve(
            db, job.id, str(job.provider), estimate, budget
        ):
            await _fail_with(
                db,
                job.id,
                BUDGET_EXHAUSTED,
                "The global provider budget is used up.",
                billed=False,
            )
            return None
        # Committed before the call, so after a crash the job is reconciled, never resubmitted.
        await db.commit()
        await step.heartbeat(db)
        try:
            submitted = await provider.submit(request)
        except ProviderOutcomeUnknownError as error:
            # Timeout after sending, 5xx or an unreadable answer: the provider may have the
            # request, so only the same-key resend (reconcile) is safe from here on.
            await _park_unknown(db, job.id, error.code)
            if error.code == IDEMPOTENCY_CONFLICT:
                _log_review_stop(job, error.code)
                return None
            _log_provider_retry(job, "submit", error)
            return max(error.retry_after_seconds or 0.0, backoff_seconds(1, step.settings))
        except ProviderError as error:
            return await _retry_or_fail(db, job, error, step.settings, "submit")
        return await self._accepted(db, job, provider, submitted, step)

    async def _reconcile(
        self,
        db: AsyncSession,
        job: Job,
        provider: GenerationProvider[RequestT, OutputT],
        step: Step,
    ) -> float | None:
        # Resend the identical request with the same key: the provider returns the original
        # request id instead of starting (and billing) a second generation. Never re-estimated.
        if provider.model != job.model:
            # A different model changes the request body, so the key could never match it.
            await _park_unknown(db, job.id, MODEL_CHANGED)
            _log_review_stop(job, MODEL_CHANGED)
            return None
        try:
            # Never re-estimated, so the version is the one the job was priced with.
            request = await self._kind.build_request(db, job, _stored_version(job), True)
        except (JobContentMissingError, PromptTemplateError) as error:
            # Without the identical request no same-key resend is possible; credits stay held.
            code = (
                JOB_CONTENT_MISSING
                if isinstance(error, JobContentMissingError)
                else PROMPT_TEMPLATE_UNAVAILABLE
            )
            await _park_unknown(db, job.id, code)
            _log_review_stop(job, code)
            return None
        await step.heartbeat(db)
        if job.state is ExecutionState.UNKNOWN:
            # If the provider never got the original, the resend starts a new billed generation,
            # so it takes a provider slot like a first submit: it waits as UNKNOWN past the cap,
            # else it is counted in flight (submitting) from before the call, committed.
            # A RUNNING/submitting job already holds its slot.
            if not await submit_slot_free(
                db, str(job.provider), self._kind.job_kind, step.settings
            ):
                return backoff_seconds(step.event_attempts, step.settings)
            if not await transition(
                db,
                job.id,
                allowed_from={ExecutionState.UNKNOWN},
                to=ExecutionState.RUNNING,
                stage=JobStage.SUBMITTING,
            ):
                return None
            await db.commit()
            await step.heartbeat(db)
        try:
            submitted = await provider.submit(request)
        except ProviderError as error:
            await _park_unknown(db, job.id, error.code)
            transient = error.retryable or isinstance(error, ProviderOutcomeUnknownError)
            if transient and error.code != IDEMPOTENCY_CONFLICT:
                _log_provider_retry(job, "reconcile", error)
                return max(
                    error.retry_after_seconds or 0.0,
                    backoff_seconds(step.event_attempts, step.settings),
                )
            _log_review_stop(job, error.code)
            return None
        return await self._accepted(db, job, provider, submitted, step)

    async def _accepted(
        self,
        db: AsyncSession,
        job: Job,
        provider: GenerationProvider[RequestT, OutputT],
        submitted: SubmitResult,
        step: Step,
    ) -> float | None:
        _log_call(
            "submit",
            job,
            provider,
            submitted.provider_request_id,
            job.provider_cost_estimate_usd_micros,
        )
        moved = await transition(
            db,
            job.id,
            allowed_from={ExecutionState.RUNNING, ExecutionState.UNKNOWN},
            to=ExecutionState.WAITING_PROVIDER,
            stage=JobStage.WAITING_PROVIDER,
            provider_request_id=submitted.provider_request_id,
            failure_code=None,
        )
        if not moved:
            # A cancel arrived during the submit: keep the request id, so the cancel polls the
            # outcome instead of holding the credits as unknown.
            await transition(
                db,
                job.id,
                allowed_from={ExecutionState.CANCEL_REQUESTED},
                to=ExecutionState.CANCEL_REQUESTED,
                stage=JobStage.WAITING_PROVIDER,
                provider_request_id=submitted.provider_request_id,
            )
            return None
        # The sink records it on the asset; the job was loaded before the id was known.
        set_committed_value(job, "provider_request_id", submitted.provider_request_id)
        await db.commit()
        return await self._poll(db, job, provider, submitted.provider_request_id, step)

    async def _poll(
        self,
        db: AsyncSession,
        job: Job,
        provider: GenerationProvider[RequestT, OutputT],
        provider_request_id: str,
        step: Step,
    ) -> float | None:
        await step.heartbeat(db)
        _log_call(
            "status", job, provider, provider_request_id, job.provider_cost_estimate_usd_micros
        )
        try:
            status = await provider.get_status(provider_request_id)
        except ProviderError as error:
            if error.retryable or isinstance(error, ProviderOutcomeUnknownError):
                _log_provider_retry(job, "status", error)
                return max(
                    error.retry_after_seconds or 0.0,
                    backoff_seconds(step.event_attempts, step.settings),
                )
            # Accepted, but no longer visible (e.g. 401 after a key rotation): hold the credits
            # and reconcile later, which stops for review if the cause persists.
            await _park_unknown(db, job.id, error.code)
            return backoff_seconds(step.event_attempts, step.settings)
        if status.status not in TERMINAL_PROVIDER_STATUSES:
            grace = timedelta(seconds=accepted_grace_seconds(step.settings, self._kind.job_kind))
            if step.now >= job.deadline_at + grace:
                # Still running long after the deadline: stop polling and hold the credits and
                # the spend reservation, since the provider may yet complete (and bill) it.
                await _park_unknown(db, job.id, PROVIDER_STILL_RUNNING)
                _log_stuck_unknown(job, PROVIDER_STILL_RUNNING)
                return None
            return backoff_seconds(step.event_attempts, step.settings)
        if status.status is not ProviderJobStatus.COMPLETED:
            code = status.failure_code or PROVIDER_STATUS_FAILURE_CODES[status.status]
            # The provider bills completed generations only.
            await _fail_with(
                db, job.id, code, f"The provider did not produce a {self._kind.noun}.", billed=False
            )
            return None
        actual = None if status.actual_cost_usd is None else _usd_micros(status.actual_cost_usd)
        logger.info(
            "provider cost job=%s provider_request=%s model=%s estimate_usd_micros=%s "
            "actual_usd_micros=%s",
            job.id,
            provider_request_id,
            provider.model,
            job.provider_cost_estimate_usd_micros,
            actual,
        )
        # From here on the grace window no longer applies: the provider billed, so the output is
        # fetched until it expires. An expired output is never fetched.
        if _output_expires_at(job, status, step) <= step.now:
            # Billed for a completed generation that can no longer be kept.
            await _fail_with(
                db,
                job.id,
                OUTPUT_EXPIRED,
                "The provider's output expired.",
                billed=True,
                actual_usd_micros=actual,
            )
            return None
        sink = self._kind.sink(step)
        if sink is None:
            await transition(
                db,
                job.id,
                allowed_from={ExecutionState.WAITING_PROVIDER},
                to=ExecutionState.WAITING_PROVIDER,
                stage=JobStage.OUTPUT_READY,
            )
            return None
        if job.stage != JobStage.FETCHING_OUTPUT:
            moved = await transition(
                db,
                job.id,
                allowed_from={ExecutionState.WAITING_PROVIDER},
                to=ExecutionState.WAITING_PROVIDER,
                stage=JobStage.FETCHING_OUTPUT,
            )
            if not moved:
                return None
            set_committed_value(job, "stage", JobStage.FETCHING_OUTPUT)
            # Committed before the download: if it never succeeds, the job is known to be billed.
            await db.commit()
        await step.heartbeat(db)
        _log_call(
            "fetch", job, provider, provider_request_id, job.provider_cost_estimate_usd_micros
        )
        output: OutputT | None = None
        try:
            output = await provider.fetch_output(status)
            await step.heartbeat(db)
            # The asset row is kept only together with the job's SUCCEEDED transition.
            stored = await db.begin_nested()
            try:
                asset_id = await self._kind.store(sink, db, job, output, provider, step)
            except BaseException:
                await stored.rollback()
                raise
        except ProviderError as error:
            if isinstance(error, ProviderOutputHostError):
                _log_output_host_refused(job, provider_request_id, error.host)
            if error.retryable:
                # Never counted as a failed attempt: the output's expiry (checked on every poll
                # above) is what ends these retries.
                if not isinstance(error, ProviderOutputHostError):
                    # That one already logged an error line above.
                    _log_provider_retry(job, "fetch", error)
                return backoff_seconds(step.event_attempts, step.settings)
            # The provider's own expiry check at fetch time ends the job like the check above.
            expired = isinstance(error, ProviderOutputExpiredError)
            # Billed for a completed generation that can't be kept.
            await _fail_with(
                db,
                job.id,
                OUTPUT_EXPIRED if expired else OUTPUT_UNAVAILABLE,
                error.message,
                billed=True,
                actual_usd_micros=actual,
            )
            return None
        finally:
            if output is not None:
                await self._kind.release(output)
        moved = await transition(
            db,
            job.id,
            allowed_from={ExecutionState.WAITING_PROVIDER},
            to=ExecutionState.SUCCEEDED,
            stage=JobStage.STORED,
            result_asset_id=asset_id,
            provider_cost_actual_usd_micros=actual,
        )
        if not moved:
            # Already finished elsewhere: drop this asset row (its object becomes an orphan).
            await stored.rollback()
            logger.warning(
                "job already terminal, asset discarded job=%s tenant=%s", job.id, job.tenant_id
            )
            return None
        await stored.commit()
        await settle_reservation(db, job.id, ReservationState.COMMITTED)
        await spend.settle(db, job.id, billed=True, actual_usd_micros=actual)
        # Hand-off to image validation (NRC-7), in the same commit as SUCCEEDED.
        await emit_asset_generated(db, asset_id)
        return None


class ValidationJobHandler:
    """Runs a brief or caption validation job (app.services.validation_jobs), or the
    suggestion job of a text set (app.services.text_suggestions).

    The judge and the context provider come from the settings unless a test passes its own. The
    worker builds them at start (prepare, in a thread: creating a boto3 client blocks), so a
    config error stops start-up instead of the first job.
    """

    def __init__(
        self,
        judge: TextJudge | None = None,
        context_provider: PolicyContextProvider | None = None,
        suggestion_judge: TextJudge | None = None,
    ) -> None:
        self._judge = judge
        # A test's judge stands in for both steps unless it names one for suggestions.
        self._suggestion_judge = suggestion_judge if suggestion_judge is not None else judge
        self._context_provider = context_provider
        self._built: (
            tuple[Settings, TextJudge | None, TextJudge | None, PolicyContextProvider] | None
        ) = None

    async def handle(self, db: AsyncSession, job: Job, step: Step) -> float | None:
        judge, suggestion_judge, provider = self._dependencies(step.settings)
        if step.settings.validation_model_mode == "live":
            cap, ledger = _spend_guard(step, job)
            judge = capped_judge(judge, cap, ledger)
            suggestion_judge = capped_judge(suggestion_judge, cap, ledger)
        try:
            if job.kind == TEXT_SUGGESTION_JOB_KIND:
                return await text_suggestions.run(
                    db,
                    job,
                    judge=suggestion_judge,
                    settings=step.settings,
                    now=step.now,
                    heartbeat=step.heartbeat,
                    retry_delay=lambda attempt: backoff_seconds(attempt, step.settings),
                )
            return await validation_jobs.run(
                db,
                job,
                judge=judge,
                context_provider=provider,
                settings=step.settings,
                now=step.now,
                heartbeat=step.heartbeat,
                retry_delay=lambda attempt: backoff_seconds(attempt, step.settings),
            )
        except ValidationJobError as error:
            await _fail_with(db, job.id, error.code, error.message, billed=False)
            return None

    def prepare(self, settings: Settings) -> None:
        self._dependencies(settings)

    def _dependencies(
        self, settings: Settings
    ) -> tuple[TextJudge | None, TextJudge | None, PolicyContextProvider]:
        # Built here only when prepare wasn't called with these settings (tests calling run_once).
        if self._built is None or self._built[0] is not settings:
            judge = self._judge if self._judge is not None else text_judge_from_settings(settings)
            suggestion_judge = (
                self._suggestion_judge
                if self._suggestion_judge is not None
                else suggestion_judge_from_settings(settings)
            )
            # With an embedder (EMBEDDING_MODE simulator or live) statements are also searched by
            # vector; the API never has one.
            provider = self._context_provider or AuroraPolicyContextProvider(
                settings, embedding_provider_from_settings(settings)
            )
            self._built = (settings, judge, suggestion_judge, provider)
        return self._built[1], self._built[2], self._built[3]


class ImageValidationHandler:
    """Runs an image validation job (app.services.image_validation_jobs): OCR, the text rules on
    its text, the vision judge, and the stored run.

    OCR, the judges and storage come from the settings unless a test passes its own. The worker
    builds them at start (prepare, in a thread: creating a boto3 client blocks), so a config error
    stops start-up instead of the first job.
    """

    def __init__(
        self,
        ocr: OcrProvider | None = None,
        text_judge: TextJudge | None = None,
        image_judge: TextJudge | None = None,
        storage: image_validation_jobs.AssetReader | None = None,
        context_provider: PolicyContextProvider | None = None,
    ) -> None:
        self._injected = (ocr, text_judge, image_judge, storage, context_provider)
        self._built: tuple[Settings, ImageValidationDependencies] | None = None

    async def handle(self, db: AsyncSession, job: Job, step: Step) -> float | None:
        deps = self._dependencies(step.settings)
        ocr, text_judge, image_judge = deps.ocr, deps.text_judge, deps.image_judge
        if step.settings.image_validation_mode == "live":
            cap, ledger = _spend_guard(step, job)
            ocr = capped_ocr(ocr, cap, ledger)
            text_judge = capped_judge(text_judge, cap, ledger)
            image_judge = capped_judge(image_judge, cap, ledger)
        try:
            return await image_validation_jobs.run(
                db,
                job,
                ocr=ocr,
                text_judge=text_judge,
                image_judge=image_judge,
                storage=deps.storage,
                context_provider=deps.context_provider,
                settings=step.settings,
                now=step.now,
                heartbeat=step.heartbeat,
                retry_delay=lambda attempt: backoff_seconds(attempt, step.settings),
            )
        except ValidationJobError as error:
            await _fail_with(db, job.id, error.code, error.message, billed=False)
            return None

    def prepare(self, settings: Settings) -> None:
        self._dependencies(settings)

    def _dependencies(self, settings: Settings) -> ImageValidationDependencies:
        if self._built is None or self._built[0] is not settings:
            ocr, text_judge, image_judge, storage, provider = self._injected
            if storage is None:
                if not settings.aws_s3_bucket:
                    raise ProviderConfigError("Image validation needs AWS_S3_BUCKET to read images")
                storage = ObjectStorage(settings)
            self._built = (
                settings,
                ImageValidationDependencies(
                    ocr=ocr if ocr is not None else ocr_from_settings(settings),
                    text_judge=text_judge
                    if text_judge is not None
                    else text_judge_from_settings(settings),
                    image_judge=image_judge
                    if image_judge is not None
                    else image_judge_from_settings(settings),
                    storage=storage,
                    context_provider=provider
                    or AuroraPolicyContextProvider(
                        settings, embedding_provider_from_settings(settings)
                    ),
                ),
            )
        return self._built[1]


def _spend_guard(step: Step, job: Job) -> tuple[int, JobSpendLedger]:
    # Live validation only: the per-check cap, and the ledger that reserves each of this job's
    # paid calls against that cap and the tenant's daily budget before it is made.
    cap = _usd_micros(step.settings.validation_max_cost_usd_per_check)
    return cap, JobSpendLedger(
        step.sessions,
        job.tenant_id,
        job.id,
        cap_usd_micros=cap,
        budget_usd_micros=_usd_micros(step.settings.validation_daily_budget_usd_per_tenant),
    )


@dataclass(frozen=True, slots=True)
class ImageValidationDependencies:
    ocr: OcrProvider | None
    text_judge: TextJudge | None
    image_judge: TextJudge | None
    storage: image_validation_jobs.AssetReader
    context_provider: PolicyContextProvider


class VideoValidationHandler:
    """Runs a video validation job (app.services.video_validation_jobs): frames and OCR, the
    transcript, the one video model call, the code checks and the stored run.

    The OCR engine, transcriber, video judge and storage come from the settings unless a test
    passes its own; VIDEO_VALIDATION_MODE picks them (simulator: the labelled simulators; live:
    Textract, Transcribe and the Bedrock video model, never a fallback to a simulator). The worker
    builds them at start (prepare, in a thread: creating a boto3 client and asking STS for the
    bucket's owning account block), so a config error stops start-up instead of the first job.
    """

    def __init__(
        self,
        ocr: OcrProvider | None = None,
        transcriber: Transcriber | None = None,
        video_judge: VideoJudge | None = None,
        storage: video_validation_jobs.VideoReader | None = None,
        context_provider: PolicyContextProvider | None = None,
        bucket_owner: str | None = None,
    ) -> None:
        self._injected = (ocr, transcriber, video_judge, storage, context_provider, bucket_owner)
        self._built: tuple[Settings, VideoValidationDependencies | None] | None = None

    async def handle(self, db: AsyncSession, job: Job, step: Step) -> float | None:
        deps = self._dependencies(step.settings)
        try:
            if deps is None:
                # Switched off after the job was admitted: nothing may call a provider for it.
                raise ValidationJobError("Video validation is switched off.")
            return await video_validation_jobs.run(
                db,
                job,
                ocr=deps.ocr,
                transcriber=deps.transcriber,
                video_judge=deps.video_judge,
                storage=deps.storage,
                context_provider=deps.context_provider,
                settings=step.settings,
                bucket_owner=deps.bucket_owner,
                now=step.now,
                heartbeat=step.heartbeat,
                retry_delay=lambda attempt: backoff_seconds(attempt, step.settings),
            )
        except ValidationJobError as error:
            await _fail_with(db, job.id, error.code, error.message, billed=False)
            return None

    def prepare(self, settings: Settings) -> None:
        self._dependencies(settings)

    def _dependencies(self, settings: Settings) -> VideoValidationDependencies | None:
        if self._built is None or self._built[0] is not settings:
            self._built = (settings, self._build(settings))
        return self._built[1]

    def _build(self, settings: Settings) -> VideoValidationDependencies | None:
        ocr, transcriber, judge, storage, provider, owner = self._injected
        mode = settings.video_validation_mode
        if mode == "off" and None in (ocr, transcriber, judge):
            return None
        if storage is None:
            if not settings.aws_s3_bucket:
                raise ProviderConfigError("Video validation needs AWS_S3_BUCKET to read videos")
            storage = ObjectStorage(settings)
        ocr = ocr if ocr is not None else ocr_from_settings(settings, mode=mode)
        transcriber = (
            transcriber if transcriber is not None else transcriber_from_settings(settings)
        )
        judge = judge if judge is not None else video_judge_from_settings(settings)
        if ocr is None or transcriber is None or judge is None:
            return None
        return VideoValidationDependencies(
            ocr=ocr,
            transcriber=transcriber,
            video_judge=judge,
            storage=storage,
            context_provider=provider
            or AuroraPolicyContextProvider(settings, embedding_provider_from_settings(settings)),
            bucket_owner=owner if owner is not None else _bucket_owner(settings),
        )


def _bucket_owner(settings: Settings) -> str:
    # The account that owns the media bucket, asked once at start (STS GetCallerIdentity). A
    # simulator run calls no AWS service, so it has no account.
    if settings.video_validation_mode == "simulator":
        return SIMULATED_BUCKET_OWNER
    try:
        return caller_account_id(settings)
    except ProviderError:
        # The service only: the account id and AWS's own message stay out of the log.
        raise ProviderConfigError(
            "The AWS identity service did not give the account of the media bucket"
        ) from None


@dataclass(frozen=True, slots=True)
class VideoValidationDependencies:
    ocr: OcrProvider
    transcriber: Transcriber
    video_judge: VideoJudge
    storage: video_validation_jobs.VideoReader
    context_provider: PolicyContextProvider
    bucket_owner: str


# Keyed by jobs.kind. Each event type has its own map, so a "job.run" event can't run a
# validation and a "validation.run" event can't run (or pay for) a generation.
def _stored_version(job: Job) -> PromptTemplate | None:
    # NULL: priced with the brief as typed.
    if job.prompt_template_version is None:
        return None
    return stored_template(job.prompt_template_version)


async def _template_version(
    db: AsyncSession, job: Job, settings: Settings
) -> PromptTemplate | None:
    # A job that is already priced keeps the version it was priced with, so a resend never changes
    # the request. Only a job still to be priced reads the switch, and the draft decides which of
    # the model's two templates it gets: the one for image text, or the one without.
    if job.provider_cost_estimate_usd_micros is not None:
        return _stored_version(job)
    pinned = PINNED_MODELS.get(job.model or "")
    if not settings.generation_prompt_templates_enabled or pinned is None:
        return None
    content = await job_content(db, job)
    template = pinned.template_for(image_text=bool(content.image_text))
    if template is None:
        # Admission refuses this too; a job that got past it is never sent as a bare brief.
        raise PromptTemplateError("The model has no style template for this kind of draft")
    return template


async def _image_request(
    db: AsyncSession,
    job: Job,
    template_version: PromptTemplate | None,
    *,
    priced: bool = False,
) -> ImageRequest:
    content = await job_content(db, job)
    spec = content.spec
    prompt = content.prompt
    pinned = PINNED_MODELS.get(job.model or "")
    if (
        not priced
        and content.image_text
        and pinned is not None
        and not (pinned.text_in_image and template_version)
    ):
        # Admission refuses this, and so does a job still to be priced: sending it without the
        # text would make an image that silently lacks what the creator asked for. A priced job
        # (resend after an unknown outcome) is rebuilt exactly as priced, so the provider finds
        # the same request: a job queued before this check existed must not park for it.
        raise PromptTemplateError("The model or template cannot render the draft's image text")
    if content.image_text and pinned is None:
        # The simulator runs under its own model name, so it has no template to quote the text
        # with: say so, because live mode would build this image differently. Ids only.
        logger.warning("image text not rendered by the simulator job=%s", job.id)
    if template_version is not None:
        prompt = build_prompt(template_version, prompt, spec.aspect_ratio, content.image_text)
    return ImageRequest(
        prompt=prompt,
        width_px=spec.width_px,
        height_px=spec.height_px,
        aspect_ratio=spec.aspect_ratio,
        idempotency_key=job.provider_idempotency_key or provider_idempotency_key(job.id),
    )


async def _video_template_version(
    db: AsyncSession, job: Job, settings: Settings
) -> PromptTemplate | None:
    # Like _template_version: a priced job keeps the version it was priced with; only a job still
    # to be priced reads the switch. The audio flag picks the template (sound or silent).
    if job.provider_cost_estimate_usd_micros is not None:
        return _stored_version(job)
    if not settings.video_prompt_templates_enabled or job.model not in PINNED_VIDEO_MODELS:
        return None
    return video_template(audio=bool(job.audio))


async def _video_request(
    db: AsyncSession,
    job: Job,
    template_version: PromptTemplate | None,
    priced: bool,
) -> VideoRequest:
    # What admission stored: the length, sound and ratio never change, so a resend builds the
    # identical request. `priced` is unused: no check here runs only before pricing.
    if job.duration_seconds is None or job.aspect_ratio is None or job.audio is None:
        raise JobContentMissingError("The video job has no length, sound or aspect ratio.")
    content = await job_content(db, job)
    prompt = content.prompt
    if template_version is not None:
        prompt = build_prompt(template_version, prompt, job.aspect_ratio, ())
    return VideoRequest(
        prompt=prompt,
        aspect_ratio=job.aspect_ratio,
        duration_seconds=job.duration_seconds,
        audio=job.audio,
        idempotency_key=job.provider_idempotency_key or provider_idempotency_key(job.id),
    )


async def _image_request_for_kind(
    db: AsyncSession, job: Job, template_version: PromptTemplate | None, priced: bool
) -> ImageRequest:
    return await _image_request(db, job, template_version, priced=priced)


async def _estimate_video_usd_micros(
    provider: GenerationProvider[VideoRequest, FetchedVideo],
    request: VideoRequest,
    settings: Settings,
) -> tuple[int, EstimateBasis]:
    # The adapter prices a clip as the pinned rate times its seconds after checking Higgsfield's
    # quote still states that rate; no quote or a changed one is a non-retryable error there.
    usd = await provider.estimate_cost_usd(request)
    if usd is None:
        raise ProviderError("The provider returned no cost estimate.")
    return _usd_micros(usd), EstimateBasis.QUOTE


async def _estimate_usd_micros(
    provider: GenerationProvider[ImageRequest, FetchedImage],
    request: ImageRequest,
    settings: Settings,
) -> tuple[int, EstimateBasis]:
    try:
        usd = await provider.estimate_cost_usd(request)
    except HiggsfieldEstimateNotPricedError:
        pinned = PINNED_MODELS.get(provider.model)
        if pinned is None or pinned.price_is_fixed:
            raise
        # Token-priced: Higgsfield reconciles the real charge on completion, so the job is
        # priced at the configured worst case (still checked against the per-image cap).
        return (
            _usd_micros(settings.generation_unpriced_reserve_usd_per_image),
            EstimateBasis.RESERVE_CEILING,
        )
    if usd is None:
        # Never submit without a price: a missing estimate is a non-retryable provider error.
        raise ProviderError("The provider returned no cost estimate.")
    return _usd_micros(usd), EstimateBasis.QUOTE


async def _store_image(
    sink: GeneratedImageSink,
    db: AsyncSession,
    job: Job,
    image: FetchedImage,
    provider: GenerationProvider[ImageRequest, FetchedImage],
    step: Step,
) -> UUID:
    return await sink.store(db, job, image, provider.name, provider.model)


async def _store_video(
    sink: GeneratedVideoSink,
    db: AsyncSession,
    job: Job,
    video: FetchedVideo,
    provider: GenerationProvider[VideoRequest, FetchedVideo],
    step: Step,
) -> UUID:
    return await sink.store(
        db, job, video, provider.name, provider.model, heartbeat=lambda: step.heartbeat(db)
    )


async def _keep_image(image: FetchedImage) -> None:
    # Held in memory: nothing to free.
    return None


async def _discard_clip(video: FetchedVideo) -> None:
    await asyncio.to_thread(video.discard)


IMAGE_KIND: Final = GenerationKind[ImageRequest, FetchedImage, GeneratedImageSink](
    job_kind=JobKind.IMAGE_GENERATION,
    noun="image",
    max_cost_usd=lambda settings: settings.generation_max_cost_usd_per_image,
    template_version=_template_version,
    build_request=_image_request_for_kind,
    estimate=_estimate_usd_micros,
    sink=lambda step: step.sink,
    store=_store_image,
    release=_keep_image,
)
VIDEO_KIND: Final = GenerationKind[VideoRequest, FetchedVideo, GeneratedVideoSink](
    job_kind=JobKind.VIDEO_GENERATION,
    noun="clip",
    max_cost_usd=lambda settings: settings.video_max_cost_usd_per_clip,
    template_version=_video_template_version,
    build_request=_video_request,
    estimate=_estimate_video_usd_micros,
    sink=lambda step: step.video_sink,
    store=_store_video,
    release=_discard_clip,
)


JOB_HANDLERS: Final[Mapping[str, JobHandler]] = MappingProxyType(
    {
        JobKind.IMAGE_GENERATION: GenerationHandler(IMAGE_KIND),
        JobKind.VIDEO_GENERATION: GenerationHandler(VIDEO_KIND),
    }
)
VALIDATION_JOB_HANDLER: Final = ValidationJobHandler()
IMAGE_VALIDATION_HANDLER: Final = ImageValidationHandler()
VIDEO_VALIDATION_HANDLER: Final = VideoValidationHandler()
VALIDATION_JOB_HANDLERS: Final[Mapping[str, JobHandler]] = MappingProxyType(
    {
        **dict.fromkeys(VALIDATION_JOB_KINDS, VALIDATION_JOB_HANDLER),
        IMAGE_JOB_KIND: IMAGE_VALIDATION_HANDLER,
        VIDEO_JOB_KIND: VIDEO_VALIDATION_HANDLER,
    }
)


class JobRunHandler:
    # "job.run" or "validation.run": runs the next step of the event's job with the handler for
    # its kind.

    def __init__(self, job_handlers: Mapping[str, JobHandler]) -> None:
        self._job_handlers = job_handlers

    async def handle(self, db: AsyncSession, event: LeasedEvent, step: Step) -> float | None:
        job = None if event.job_id is None else await db.get(Job, event.job_id)
        handler = None if job is None else self._job_handlers.get(job.kind)
        if job is None or handler is None:
            raise NoHandlerError
        if job.state is ExecutionState.CANCEL_REQUESTED:
            # The job's own model's provider, as for any other step: never another model's.
            return await finish_cancel(
                db,
                job,
                _provider_for_job(step.providers, job),
                settings=step.settings,
                now=step.now,
                event_attempts=step.event_attempts,
                heartbeat=step.heartbeat,
            )
        retry = await handler.handle(db, job, step)
        # FOR SHARE waits for a cancel that is updating the job right now, so this check either
        # sees it or commits first (request_cancel then adds a new event after its update).
        if retry is None and await db.scalar(
            select(Job.state).where(Job.id == job.id).with_for_update(read=True)
        ) is (ExecutionState.CANCEL_REQUESTED):
            # A cancel arrived mid-step and won the step's guarded update: keep the event, so
            # the cancel is finished instead of the job being left behind.
            return backoff_seconds(1, step.settings)
        return retry

    async def give_up(self, db: AsyncSession, event: LeasedEvent, code: str) -> None:
        job = None if event.job_id is None else await db.get(Job, event.job_id)
        if job is not None and job.state is ExecutionState.CANCEL_REQUESTED:
            await give_up_cancel(db, job)
        elif job is not None:
            await _give_up(db, job, code, _GIVE_UP_MESSAGES[code])


_GIVE_UP_MESSAGES: Final = MappingProxyType(
    {
        ATTEMPTS_EXHAUSTED: "The job failed too many times.",
        NO_HANDLER: "No worker can run this kind of job.",
    }
)

# The one subscription registry, keyed by outbox event type. The worker leases exactly these
# types; others (asset.generated until NRC-7 registers its handler) wait untouched.
EVENT_HANDLERS: Final[Mapping[str, EventHandler]] = MappingProxyType(
    {
        RUN_EVENT: JobRunHandler(JOB_HANDLERS),
        VALIDATION_RUN_EVENT: JobRunHandler(VALIDATION_JOB_HANDLERS),
    }
)


@dataclass(frozen=True, slots=True)
class _Run:
    sessions: async_sessionmaker[AsyncSession]
    providers: Mapping[str, AnyProvider]
    sink: GeneratedImageSink | None
    video_sink: GeneratedVideoSink | None
    settings: Settings
    owner: str
    lease_seconds: int
    event_handlers: Mapping[str, EventHandler]
    # The handlers' event types grouped by job class, each class leased under its own cap.
    classes: tuple[tuple[JobClass, tuple[str, ...]], ...]
    now: datetime | None
    tracer: Tracer


async def run_once(
    sessions: async_sessionmaker[AsyncSession],
    providers: Mapping[str, AnyProvider],
    sink: GeneratedImageSink | None,
    settings: Settings,
    *,
    video_sink: GeneratedVideoSink | None = None,
    now: datetime | None = None,
    owner: str = DEFAULT_OWNER,
    event_handlers: Mapping[str, EventHandler] = EVENT_HANDLERS,
    max_events: int | None = None,
    tracer: Tracer | None = None,
    turns: ClassTurns | None = None,
) -> int:
    # Lease and run up to max_events (default WORKER_MAX_EVENTS_PER_RUN) due events, one lease
    # per event. Returns how many ran. tracer: the global one (a no-op while tracing is off)
    # unless a test passes its own. turns: the worker loop's, so the class rotation carries on
    # from the last call; a fresh one starts at the first class.
    if max_events is None:
        max_events = settings.worker_max_events_per_run
    if turns is None:
        turns = ClassTurns()
    run = _Run(
        sessions,
        providers,
        sink,
        video_sink,
        settings,
        owner,
        lease_seconds(settings),
        event_handlers,
        classes_for(event_handlers),
        now,
        tracer or trace.get_tracer(__name__),
    )
    leased = 0
    # The classes take turns, so one class's backlog never holds up another; a class that is
    # at its cap or has nothing due is skipped. Stops once every class came back empty in a row.
    empty_in_a_row = 0
    while leased < max_events and empty_in_a_row < len(run.classes):
        job_class, event_types = run.classes[turns.next % len(run.classes)]
        turns.next = (turns.next + 1) % len(run.classes)
        # An idle worker polls every WORKER_POLL_INTERVAL_SECONDS; a trace per poll would bury
        # the real ones, so the lease statement is not traced.
        with suppress_instrumentation():
            event = await _lease(run, job_class, event_types)
        if event is None:
            empty_in_a_row += 1
            continue
        empty_in_a_row = 0
        leased += 1
        try:
            await _process(run, event)
        except LeaseLostError:
            logger.warning(
                "lease lost, event abandoned job=%s tenant=%s event=%s",
                event.job_id,
                event.tenant_id,
                event.event_id,
            )
        except Exception:
            # The lease expires unfinished, which the next lease counts as a failed attempt.
            logger.exception(
                "job event failed job=%s tenant=%s event=%s",
                event.job_id,
                event.tenant_id,
                event.event_id,
            )
    return leased


async def _lease(
    run: _Run, job_class: JobClass, event_types: tuple[str, ...]
) -> Row[tuple[UUID, UUID, UUID | None, str]] | None:
    async with run.sessions() as db:
        event = (
            await db.execute(
                _LEASE,
                {
                    "owner": run.owner,
                    "lease": run.lease_seconds,
                    "event_types": list(event_types),
                    "cap": class_cap(run.settings, job_class),
                    "class_key": job_class.value,
                },
            )
        ).one_or_none()
        await db.commit()
    return event


async def _process(run: _Run, event: Row[tuple[UUID, UUID, UUID | None, str]]) -> None:
    # Per job, so a job's events never run at once; an event with no job is its own unit.
    unit = f"job:{event.job_id}" if event.job_id is not None else f"event:{event.event_id}"
    lock_key = func.hashtextextended(unit, 0)
    # Session-level lock on its own connection, so it spans the handler's mid-step commits.
    async with run.sessions() as lock_db:
        with suppress_instrumentation():
            # Bookkeeping outside the event's span (its trace context is read only below).
            locked = await lock_db.scalar(select(func.pg_try_advisory_lock(lock_key)))
        if not locked:
            # Another worker is still on this job: hand the event back for a later try.
            async with run.sessions() as db:
                await bind_tenant(db, event.tenant_id)
                await _finish_event(db, run, event.event_id, backoff_seconds(1, run.settings))
                await db.commit()
            return
        try:
            await _run_handler(run, event)
        finally:
            with suppress_instrumentation():
                await lock_db.scalar(select(func.pg_advisory_unlock(lock_key)))
                await lock_db.commit()


async def _run_handler(run: _Run, event: Row[tuple[UUID, UUID, UUID | None, str]]) -> None:
    async with run.sessions() as db:
        await bind_tenant(db, event.tenant_id)

        async def heartbeat(session: AsyncSession) -> None:
            renewed = await session.scalar(
                _fenced(event.event_id, run.owner)
                .values(leased_until=func.clock_timestamp() + timedelta(seconds=run.lease_seconds))
                .returning(OutboxEvent.id)
            )
            if renewed is None:
                raise LeaseLostError

        await heartbeat(db)
        row = (
            await db.execute(
                select(
                    OutboxEvent.payload,
                    OutboxEvent.attempts,
                    OutboxEvent.failed_attempts,
                    Job.max_attempts,
                )
                .outerjoin(
                    Job, (Job.tenant_id == OutboxEvent.tenant_id) & (Job.id == OutboxEvent.job_id)
                )
                .where(OutboxEvent.id == event.event_id)
            )
        ).one()
        max_attempts = (
            row.max_attempts
            if row.max_attempts is not None
            else run.settings.worker_event_max_attempts
        )
        leased = LeasedEvent(
            event.event_id,
            event.tenant_id,
            event.job_id,
            event.event_type,
            MappingProxyType(row.payload),
            row.attempts,
            row.failed_attempts,
            max_attempts,
        )
        # Continues the trace of whoever queued the event (the API request, or the worker step
        # that emitted it); a new trace when the payload carries none. Ids and counts only.
        with run.tracer.start_as_current_span(
            f"process {leased.event_type}",
            context=parent_context(leased.payload),
            kind=SpanKind.CONSUMER,
            attributes={
                "messaging.operation.type": "process",
                "messaging.destination.name": leased.event_type,
                "messaging.message.id": str(leased.id),
                "nrc.tenant.id": str(leased.tenant_id),
                "nrc.job.id": str(leased.job_id or ""),
                "nrc.outbox.attempts": leased.attempts,
                "nrc.outbox.failed_attempts": leased.failed_attempts,
            },
        ):
            await _handle_event(db, run, leased, heartbeat)
            await db.commit()


async def _handle_event(
    db: AsyncSession,
    run: _Run,
    leased: LeasedEvent,
    heartbeat: Callable[[AsyncSession], Awaitable[None]],
) -> None:
    handler = run.event_handlers.get(leased.event_type)
    if handler is not None and leased.failed_attempts >= leased.max_failed_attempts:
        await handler.give_up(db, leased, ATTEMPTS_EXHAUSTED)
        await _finish_event(db, run, leased.id, None, error_code=ATTEMPTS_EXHAUSTED)
        return
    step = Step(
        run.providers,
        run.sink,
        run.settings,
        run.now or datetime.now(UTC),
        leased.attempts,
        heartbeat,
        run.sessions,
        run.video_sink,
    )
    try:
        if handler is None:
            raise NoHandlerError
        retry = await handler.handle(db, leased, step)
    except NoHandlerError:
        await _no_handler(db, run, leased, handler)
    else:
        await _finish_event(db, run, leased.id, retry)


async def _no_handler(
    db: AsyncSession, run: _Run, event: LeasedEvent, handler: EventHandler | None
) -> None:
    # Counts as a failure, so an event nobody can run is not retried forever.
    failures = event.failed_attempts + 1
    logger.error(
        "no handler for event=%s type=%s job=%s tenant=%s failures=%s",
        event.id,
        event.event_type,
        event.job_id,
        event.tenant_id,
        failures,
    )
    if failures < event.max_failed_attempts:
        retry: float | None = run.settings.worker_no_handler_retry_seconds
    else:
        retry = None
        if handler is not None:
            await handler.give_up(db, event, NO_HANDLER)
    await _finish_event(db, run, event.id, retry, error_code=NO_HANDLER, failed=True)


def _fenced(event_id: UUID, owner: str) -> Update:
    # Only the worker whose lease is still valid may change the event.
    return (
        update(OutboxEvent)
        .where(
            OutboxEvent.id == event_id,
            OutboxEvent.lease_owner == owner,
            OutboxEvent.leased_until > func.clock_timestamp(),
        )
        .execution_options(synchronize_session=False)
    )


async def _finish_event(
    db: AsyncSession,
    run: _Run,
    event_id: UUID,
    retry_after: float | None,
    *,
    error_code: str | None = None,
    failed: bool = False,
) -> None:
    # Clearing leased_until marks the lease as finished, so the next lease counts no failure.
    values: dict[str, object] = {
        "leased_until": None,
        "lease_owner": None,
        "last_error_code": error_code,
    }
    if failed:
        values["failed_attempts"] = OutboxEvent.failed_attempts + 1
    if retry_after is None:
        values["processed_at"] = func.now()
    else:
        values["available_at"] = func.clock_timestamp() + timedelta(seconds=retry_after)
    finished = await db.scalar(
        _fenced(event_id, run.owner).values(**values).returning(OutboxEvent.id)
    )
    if finished is None:
        raise LeaseLostError


def _log_call(
    call: str,
    job: Job,
    provider: AnyProvider,
    provider_request_id: str | None,
    cost_usd_micros: int | None,
) -> None:
    # Ids and numbers only: never the key, the prompt or output URLs.
    logger.info(
        "provider call=%s job=%s tenant=%s provider_request=%s model=%s cost_usd_micros=%s",
        call,
        job.id,
        job.tenant_id,
        provider_request_id,
        provider.model,
        cost_usd_micros,
    )


async def _retry_or_fail(
    db: AsyncSession, job: Job, error: ProviderError, settings: Settings, step: str
) -> float | None:
    """For errors where the provider certainly did not accept the request.

    Retryable ones (429, 423, 5xx on estimate or status, connect failures) back off and try
    again with the same key until the job's deadline, which the handler checks first. Anything
    else (400, 401, 402, 403, 404, 422) fails at once without billing.
    """
    attempts = job.attempt_count + 1
    if error.retryable:
        await transition(
            db,
            job.id,
            allowed_from={ExecutionState.QUEUED, ExecutionState.RUNNING},
            to=ExecutionState.RUNNING,
            stage=JobStage.RETRY_WAIT,
            attempt_count=attempts,
        )
        _log_provider_retry(job, step, error, attempt=attempts)
        return max(error.retry_after_seconds or 0.0, backoff_seconds(attempts, settings))
    logger.warning(
        "provider refused job=%s tenant=%s code=%s reason=%s",
        job.id,
        job.tenant_id,
        error.code,
        error.message,
    )
    await _fail_with(db, job.id, error.code, error.message, billed=False, attempt_count=attempts)
    return None


def _log_provider_retry(
    job: Job, step: str, error: ProviderError, *, attempt: int | None = None
) -> None:
    # A retryable error backs off with no state change, so without this line a job can retry for
    # days and the logs say nothing (a 429 from the provider's concurrency cap looks the same as a
    # storage outage). Ids, the step, the error's code and class, and the wait only: the message
    # can carry a provider URL.
    logger.warning(
        "provider call will retry job=%s tenant=%s provider_request=%s step=%s code=%s error=%s "
        "retry_after=%s attempt=%s",
        job.id,
        job.tenant_id,
        job.provider_request_id,
        step,
        error.code,
        type(error).__name__,
        error.retry_after_seconds,
        attempt,
    )


def _log_stuck_unknown(job: Job, reason: str) -> None:
    # Given up while the provider may have the request: no worker touches it again and its
    # credits stay HELD, so alerting needs to see it. Ids only.
    logger.error(
        "job stuck in UNKNOWN job=%s tenant=%s provider_request=%s stage=%s reason=%s",
        job.id,
        job.tenant_id,
        job.provider_request_id,
        job.stage,
        reason,
    )


def _output_expires_at(job: Job, status: StatusResult, step: Step) -> datetime:
    """When a completed output stops being downloadable.

    The provider's expiry if it gave one; otherwise PROVIDER_OUTPUT_RETENTION_FALLBACK_SECONDS
    after the worker first saw the output completed. That moment is the job's updated_at once it
    is in stage fetching_output: the transition into that stage is committed before the first
    download, and nothing updates the job again until it leaves the stage, so it survives worker
    restarts without a new column. Before that transition, it is now.
    """
    if status.outputs_expire_at is not None:
        return status.outputs_expire_at
    logger.warning(
        "provider output has no expires_at, assuming the retention fallback job=%s tenant=%s "
        "provider_request=%s",
        job.id,
        job.tenant_id,
        status.provider_request_id,
    )
    seen_completed = job.updated_at if job.stage == JobStage.FETCHING_OUTPUT else step.now
    fallback = timedelta(seconds=step.settings.provider_output_retention_fallback_seconds)
    return seen_completed + fallback


def _log_output_host_refused(job: Job, provider_request_id: str, host: str) -> None:
    # Ops: add the host to HIGGSFIELD_OUTPUT_HOSTS and restart the worker; the job keeps
    # retrying until the output expires. The host only, never the signed URL's path or query.
    logger.error(
        "provider output host not allowed job=%s tenant=%s provider_request=%s host=%s",
        job.id,
        job.tenant_id,
        provider_request_id,
        host,
    )


def _log_review_stop(job: Job, code: str) -> None:
    # The job stays UNKNOWN with its credits HELD; scripts/list_unknown_jobs.py lists it.
    logger.warning(
        "job stopped for operator review job=%s tenant=%s code=%s", job.id, job.tenant_id, code
    )


async def _fail_with(
    db: AsyncSession,
    job_id: UUID,
    code: str,
    message: str,
    *,
    billed: bool,
    actual_usd_micros: int | None = None,
    **values: object,
) -> None:
    # Credits and provider spend are committed only when the provider billed the request.
    if actual_usd_micros is not None:
        values["provider_cost_actual_usd_micros"] = actual_usd_micros
    moved = await transition(
        db,
        job_id,
        allowed_from=NON_TERMINAL_STATES,
        to=ExecutionState.FAILED,
        failure_code=code,
        failure_message=message[:FAILURE_MESSAGE_MAX_CHARS],
        **values,
    )
    if moved:
        settled = ReservationState.COMMITTED if billed else ReservationState.RELEASED
        await settle_reservation(db, job_id, settled)
        await spend.settle(db, job_id, billed=billed, actual_usd_micros=actual_usd_micros)


async def _park_unknown(db: AsyncSession, job_id: UUID, code: str) -> None:
    # The provider may have the request: hold the credits until reconcile or an operator settles.
    moved = await transition(
        db,
        job_id,
        allowed_from={
            ExecutionState.RUNNING,
            ExecutionState.WAITING_PROVIDER,
            ExecutionState.UNKNOWN,
        },
        to=ExecutionState.UNKNOWN,
        stage=JobStage.RECONCILE,
        failure_code=code,
    )
    if moved:
        await settle_reservation(db, job_id, ReservationState.HELD)


async def _give_up(db: AsyncSession, job: Job, code: str, message: str) -> None:
    """Stop working on a job past its deadline or attempt cap. The worker never leases it again.

    - The provider completed (billed) the generation but the output was never stored: FAILED
      OUTPUT_UNAVAILABLE with the credits and spend committed.
    - The provider may have the request (submitted, accepted, or already UNKNOWN): UNKNOWN with
      the credits HELD, for an operator (scripts/list_unknown_jobs.py lists these jobs).
    - Otherwise the provider never got it: FAILED with everything released.
    """
    if job.state is ExecutionState.UNKNOWN:
        _log_stuck_unknown(job, code)
        return
    if job.state is ExecutionState.WAITING_PROVIDER and job.stage == JobStage.FETCHING_OUTPUT:
        await _fail_with(
            db,
            job.id,
            OUTPUT_UNAVAILABLE,
            "The provider's image could not be stored in time.",
            billed=True,
        )
        return
    maybe_accepted = job.state is ExecutionState.WAITING_PROVIDER or (
        job.state is ExecutionState.RUNNING and job.stage == JobStage.SUBMITTING
    )
    if maybe_accepted:
        await _park_unknown(db, job.id, code)
        _log_stuck_unknown(job, code)
    else:
        await _fail_with(db, job.id, code, message, billed=False)


def check_worker_settings(settings: Settings) -> None:
    # A provider call must end before the lease that covers it expires.
    if settings.http_timeout_seconds >= lease_seconds(settings):
        raise WorkerConfigError("HTTP_TIMEOUT_SECONDS must be below WORKER_LEASE_SECONDS.")
    # The handler renews the lease before each judge call, and the adapter stops waiting after
    # the call budget (one attempt; the job owns retries), so a call ends inside its lease.
    live_judge = settings.validation_model_mode == "live"
    if live_judge and judge_call_budget_seconds(settings) >= lease_seconds(settings):
        raise WorkerConfigError(
            "VALIDATION_MODEL_TIMEOUT_SECONDS must be below WORKER_LEASE_SECONDS."
        )
    problems = [
        *missing_live_judge_settings(settings),
        *missing_live_image_settings(settings),
        *missing_live_video_settings(settings),
    ]
    if settings.image_validation_mode != "off" and not settings.aws_s3_bucket:
        problems.append("IMAGE_VALIDATION_MODE needs AWS_S3_BUCKET (the worker reads the images)")
    if settings.video_validation_mode == "simulator" and not settings.aws_s3_bucket:
        # Live without a bucket is already named by missing_live_video_settings.
        problems.append("VIDEO_VALIDATION_MODE needs AWS_S3_BUCKET (the worker reads the videos)")
    live_ocr = "live" in (settings.image_validation_mode, settings.video_validation_mode)
    if live_ocr and settings.ocr_timeout_seconds >= lease_seconds(settings):
        # A job renews its lease before each OCR and model call, so a call must end inside it.
        problems.append("OCR_TIMEOUT_SECONDS must be below WORKER_LEASE_SECONDS")
    if (
        settings.video_validation_mode == "live"
        and settings.video_model_timeout_seconds >= lease_seconds(settings)
    ):
        # The one video model call has no renewals inside it. (Transcribe's long wait renews the
        # lease at every poll, and a download or ffmpeg run renews it while it works.)
        problems.append("VIDEO_MODEL_TIMEOUT_SECONDS must be below WORKER_LEASE_SECONDS")
    if settings.image_validation_mode != "off" and (
        settings.image_read_timeout_seconds >= lease_seconds(settings)
    ):
        problems.append("IMAGE_READ_TIMEOUT_SECONDS must be below WORKER_LEASE_SECONDS")
    if unknown := unpinned_video_models(settings.enabled_video_models):
        problems.append(f"VIDEO_MODELS names models that are not pinned: {', '.join(unknown)}")
    if (
        settings.enabled_video_models
        and settings.aws_s3_bucket
        and shutil.which(settings.video_probe_binary) is None
    ):
        # Every finished clip is inspected before it is stored; without the tool each one would
        # retry until its output expires, billed and unusable.
        problems.append("VIDEO_PROBE_BINARY (ffprobe) is not installed, and video is enabled")
    if problems:
        # Refused at start, never per job; live never falls back to the simulator.
        raise WorkerConfigError(f"Live model settings refused: {'; '.join(problems)}")


def check_live_mode(settings: Settings) -> None:
    # Live mode must have real credentials and a real validation gate; it never falls back.
    problems = missing_live_settings(settings)
    if not settings.aws_s3_bucket:
        # Without storage, finished jobs would park forever; production never runs that way.
        problems.append("missing AWS_S3_BUCKET (generated images need storage)")
    if generation_checks.VALIDATION_GATE_IS_STUB:
        problems.append("the validation-PASS gate is still the stub (NRC-7)")
    if settings.validation_model_mode == "simulator":
        # A simulated judge can PASS a brief, and the gate opens on any stored PASS. shortcut: a
        # PASS stored before switching to live still counts; fine while the simulator is local-only.
        problems.append("VALIDATION_MODEL_MODE=simulator (a simulated PASS is not evidence)")
    if problems:
        raise WorkerConfigError(f"GENERATION_MODE=live refused: {'; '.join(problems)}")


def build_providers(settings: Settings) -> dict[str, AnyProvider]:
    check_worker_settings(settings)
    if settings.generation_mode == "simulator":
        # The image simulator keeps its bare name; the video one is registered under its model, so
        # a video job finds it (_provider_for_job tries "<name>:<model>" first).
        return {
            SIMULATOR_NAME: SimulatedImageProvider(),
            provider_key(SIMULATOR_NAME, SIMULATOR_VIDEO_MODEL): SimulatedVideoProvider(),
        }
    check_live_mode(settings)
    # One provider per pinned model, each holding that model's pinned settings. Every pinned
    # model, not only HIGGSFIELD_MODELS or VIDEO_MODELS: those settings limit what the API
    # accepts, and a job accepted before its model was removed must still poll, fetch and cancel.
    # _submit and _reconcile refuse a provider whose model differs from the job's.
    # All of them share one API client and the fetchers, closed once (close_providers).
    shared = build_shared_clients(settings)
    providers: dict[str, AnyProvider] = {
        provider_key(HIGGSFIELD_NAME, model): provider
        for model, provider in create_providers(settings, PINNED_MODELS, shared=shared).items()
    }
    providers.update(
        {
            provider_key(HIGGSFIELD_NAME, model): provider
            for model, provider in create_video_providers(
                settings, PINNED_VIDEO_MODELS, shared=shared
            ).items()
        }
    )
    return providers


def provider_key(name: str, model: str) -> str:
    # Providers are registered per model, so a job runs only on the model it was accepted for.
    return f"{name}:{model}"


def _provider_for_job(providers: Mapping[str, AnyProvider], job: Job) -> AnyProvider | None:
    # A provider registered under its name alone serves one model (the simulator, test fakes);
    # _submit still fails the job MODEL_CHANGED if that model differs. Never another model.
    name, model = job.provider or "", job.model or ""
    return providers.get(provider_key(name, model)) or providers.get(name)


def prepare_validation(settings: Settings) -> None:
    # The judge clients, OCR client and context provider, built once at start with the settings
    # _serve uses.
    try:
        VALIDATION_JOB_HANDLER.prepare(settings)
        if settings.image_validation_mode != "off":
            IMAGE_VALIDATION_HANDLER.prepare(settings)
        if settings.video_validation_mode != "off":
            VIDEO_VALIDATION_HANDLER.prepare(settings)
    except ProviderConfigError as error:
        raise WorkerConfigError(str(error)) from None


def load_provider_secrets(settings: Settings) -> Settings:
    # Staging/production read the Higgsfield key from Secrets Manager; it stays in memory only.
    try:
        return with_higgsfield_key(settings)
    except ProviderSecretError as error:
        raise WorkerConfigError(str(error)) from None


async def run_forever(settings: Settings) -> None:
    database_url = worker_database_url()
    settings = await asyncio.to_thread(load_provider_secrets, settings)
    providers = build_providers(settings)
    check_publishing_settings(settings)
    await asyncio.to_thread(prepare_validation, settings)
    try:
        # The originals are closed below; the guarded ones only add the circuit breaker.
        await _serve(settings, guard_providers(providers, settings), database_url)
    finally:
        await close_providers(providers)
    logger.info("connector worker stopped")


async def _serve(
    settings: Settings, providers: Mapping[str, AnyProvider], database_url: SecretStr
) -> None:
    engine = create_engine(settings, database_url)
    if tracing_enabled(settings):
        # The provider main() set as global; one engine per worker process.
        instrument_engine(engine)
    sessions = create_sessionmaker(engine)
    stop = asyncio.Event()
    stop_on_signals(stop)
    # Simulator mode may run without storage: completed jobs then park at the provider result.
    storage = ObjectStorage(settings) if settings.aws_s3_bucket else None
    sink = StoredImageSink(storage, settings) if storage else None
    video_sink = StoredVideoSink(storage, settings) if storage else None
    logger.info(
        "connector worker started mode=%s publishing=%s",
        settings.generation_mode,
        settings.publishing_mode,
    )
    try:
        async with httpx.AsyncClient(timeout=settings.http_timeout_seconds) as http:
            handlers = build_worker_handlers(settings, http)
            # Refuse to start, not fail each poll, when an event type has no job class (cap).
            classes_for(handlers)
            ads = ad_runs.worker_runtime(settings, http)
            await _loop(sessions, providers, sink, settings, handlers, stop, ads, video_sink)
    finally:
        await engine.dispose()


def build_worker_handlers(settings: Settings, http: httpx.AsyncClient) -> dict[str, EventHandler]:
    # Every event type the running worker leases. One builder, so the test that each type has a
    # job class (tests/test_job_classes.py) checks the same map the worker starts with.
    return {
        **EVENT_HANDLERS,
        PUBLICATION_EVENT: PublicationDispatchHandler(build_publishing(settings, http)),
        # NRC-45: without a bucket an export fails at once (STORAGE_NOT_CONFIGURED).
        EXPORT_EVENT: AnalyticsExportHandler(
            ObjectStorage(settings) if settings.aws_s3_bucket else None
        ),
        # NRC-100: with email off the events are closed unsent, never left waiting.
        ALERT_EMAIL_EVENT: AlertEmailHandler(
            SesEmailSender.from_settings(settings) if settings.alert_email_mode == "live" else None
        ),
    }


async def _loop(
    sessions: async_sessionmaker[AsyncSession],
    providers: Mapping[str, AnyProvider],
    sink: GeneratedImageSink | None,
    settings: Settings,
    handlers: Mapping[str, EventHandler],
    stop: asyncio.Event,
    ads: ad_runs.AdsRuntime | None = None,
    video_sink: GeneratedVideoSink | None = None,
) -> None:
    # The schedule reconciler and the ads sweep run between leases on a monotonic clock (PY-123).
    repaired_at = float("-inf")
    swept_at = float("-inf")
    turns = ClassTurns()
    while not stop.is_set():
        try:
            leased = await run_once(
                sessions,
                providers,
                sink,
                settings,
                video_sink=video_sink,
                event_handlers=handlers,
                turns=turns,
            )
            if time.monotonic() - repaired_at >= settings.publication_reconcile_interval_seconds:
                repaired_at = time.monotonic()
                await repair_schedules(sessions)
            # NRC-52: pause ads of studies that stopped recruiting or of a stopped tenant.
            if (
                ads is not None
                and time.monotonic() - swept_at >= settings.ads_sweep_interval_seconds
            ):
                swept_at = time.monotonic()
                await ad_runs.pause_due_runs(sessions, ads)
        except Exception:
            logger.exception("connector iteration failed")
            leased = 0
        if leased == 0:
            with suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), settings.worker_poll_interval_seconds)


async def close_providers(providers: Mapping[str, AnyProvider]) -> None:
    for provider in providers.values():
        if isinstance(provider, _Closable):
            await provider.aclose()


def main() -> None:
    settings = get_settings()
    configure_logging(settings.log_level)
    configure_pillow(settings)
    # Before the providers create their HTTP clients and the S3/Secrets Manager clients exist.
    tracer_provider = configure_tracing(settings, WORKER_SERVICE_NAME)
    try:
        asyncio.run(run_forever(settings))
    except WorkerConfigError as error:
        logger.error("connector worker refused to start: %s", error)
        raise SystemExit(1) from error
    finally:
        if tracer_provider is not None:
            # Flush the last spans; the event loop has ended, so blocking here is fine.
            tracer_provider.shutdown()


if __name__ == "__main__":
    main()
