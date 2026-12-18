# Connector worker against the simulated provider: every image here is SIMULATED.

import os
import re
import socket
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import UUID, uuid4

import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy import insert, select, text, update
from sqlalchemy.exc import IntegrityError, StatementError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession

from app.core.config import Settings, get_settings
from app.db.session import bind_tenant
from app.models import Asset, Job, TenantAllocation
from app.models.enums import AllocationPeriod, EstimateBasis, ExecutionState, JobStage
from app.models.jobs import ReservationState, SpendState
from app.services import allocations
from app.services.jobs import (
    JobContent,
    JobContentMissingError,
    awaiting_review_details,
    job_content,
    transition,
)
from app.services.providers.base import (
    HIGGSFIELD_NAME,
    TERMINAL_PROVIDER_STATUSES,
    ImageProvider,
    ImageRequest,
    ProviderConfigError,
    ProviderJobStatus,
    ProviderOutcomeUnknownError,
    ProviderOutputError,
    ProviderOutputExpiredError,
    ProviderOutputHostError,
    ProviderOutputUnavailableError,
    ProviderRateLimitedError,
    ProviderUnavailableError,
    SubmitResult,
)
from app.services.providers.higgsfield import HiggsfieldProvider, higgsfield_credentials
from app.services.providers.pinned_models import PINNED_MODELS
from app.services.providers.pinned_video_models import PINNED_VIDEO_MODELS
from app.services.providers.prompt_templates import PromptTemplate, build_prompt
from app.services.providers.simulator import SimulatedImageProvider, SimulatorScenario
from app.workers import connector, job_classes
from app.workers.common import DEFAULT_OWNER, WorkerConfigError, backoff_seconds, process_owner
from app.workers.connector import (
    EVENT_HANDLERS,
    PROVIDER_STATUS_FAILURE_CODES,
    JobRunHandler,
    LeasedEvent,
    Step,
    build_providers,
    provider_key,
    run_once,
)
from tests.conftest import (
    WORKER_ROLE,
    AuthHeaders,
    FakeSink,
    ScriptedProvider,
    Sessions,
    World,
    _creative,
    _event,
    _load,
    _post_job,
    _requeue,
    _spend,
    app_session,
    as_role,
    as_tenant_owner,
    live_provider_keys,
    owner_sql,
)


@pytest.fixture
async def job_id(
    sessions: Sessions, client: httpx.AsyncClient, auth: AuthHeaders, world: World
) -> UUID:
    creative_id = await _creative(client, auth, world.a, sessions)
    response = await _post_job(client, auth, world, creative_id)
    assert response.status_code == 202
    return UUID(response.json()["job_id"])


async def _expire_leases(connection: AsyncConnection, world: World) -> None:
    await connection.execute(
        text("SELECT set_config('app.tenant_id', :t, true)"), {"t": str(world.a.tenant_id)}
    )
    await connection.execute(
        text("UPDATE outbox_events SET leased_until = clock_timestamp() - interval '1 second'")
    )


# A model with pinned settings, so live-mode checks get past the model.
PROBED_MODEL = next(iter(PINNED_MODELS))
SOUL_MODEL = "higgsfield-ai/soul/v2/standard"


class IdempotencyConflictError(ProviderOutcomeUnknownError):
    code = "PROVIDER_IDEMPOTENCY_CONFLICT"


# Below the $0.09 per-image cap, so the cost-accounting tests reach submit.
def _priced(cost: str = "0.084") -> ScriptedProvider:
    provider = ScriptedProvider()
    provider.cost_usd = Decimal(cost)
    return provider


async def _run(sessions: Sessions, provider: SimulatedImageProvider, sink: FakeSink) -> int:
    return await run_once(sessions, {"simulator": provider}, sink, get_settings())


async def test_simulated_success_stores_image_and_commits_credits(
    sessions: Sessions,
    job_id: UUID,
    world: World,
    client: httpx.AsyncClient,
    auth: AuthHeaders,
) -> None:
    provider, sink = SimulatedImageProvider(), FakeSink()

    assert await _run(sessions, provider, sink) == 1
    assert await _run(sessions, provider, sink) == 0

    job, reservation = await _load(sessions, world, job_id)
    assert job.state is ExecutionState.SUCCEEDED
    assert job.result_asset_id == sink.stored[0]
    assert job.completed_at is not None
    assert reservation is ReservationState.COMMITTED
    polled = await client.get(
        f"/v1/marketing/jobs/{job_id}", headers=auth("creator-a", world.a.tenant_id)
    )
    assert polled.json()["state"] == "SUCCEEDED"
    assert polled.json()["result_asset_id"] == str(sink.stored[0])


async def test_simulated_timeout_after_accept_reconciles_with_same_request(
    sessions: Sessions, job_id: UUID, world: World, connection: AsyncConnection
) -> None:
    provider, sink = SimulatedImageProvider(SimulatorScenario.TIMEOUT_AFTER_ACCEPT), FakeSink()

    await _run(sessions, provider, sink)
    unknown, held = await _load(sessions, world, job_id)
    key = str(unknown.provider_idempotency_key)
    assert unknown.state is ExecutionState.UNKNOWN
    assert held is ReservationState.HELD
    assert provider.submits == {key: 1}

    await _requeue(connection, world)
    await _run(sessions, provider, sink)

    job, reservation = await _load(sessions, world, job_id)
    assert job.state is ExecutionState.SUCCEEDED
    assert job.provider_request_id == provider._request_ids[key]
    assert provider.submits == {key: 2}
    assert reservation is ReservationState.COMMITTED


async def test_provider_idempotency_key_is_derived_from_the_job(
    sessions: Sessions, job_id: UUID, world: World
) -> None:
    provider = SimulatedImageProvider()
    accepted, _ = await _load(sessions, world, job_id)

    await _run(sessions, provider, FakeSink())

    assert accepted.provider_idempotency_key == f"nrc-job-{job_id}"
    assert provider.submits == {f"nrc-job-{job_id}": 1}


async def test_terminal_state_does_not_regress(
    sessions: Sessions, job_id: UUID, world: World, connection: AsyncConnection
) -> None:
    provider, sink = SimulatedImageProvider(), FakeSink()
    await _run(sessions, provider, sink)

    async with sessions() as db:
        await bind_tenant(db, world.a.tenant_id)
        moved = await transition(
            db, job_id, allowed_from=set(ExecutionState), to=ExecutionState.RUNNING
        )
        await db.commit()
    await _requeue(connection, world)
    await _run(sessions, provider, sink)

    job, _ = await _load(sessions, world, job_id)
    assert moved is False
    assert job.state is ExecutionState.SUCCEEDED
    assert len(sink.stored) == 1


async def test_unknown_stage_is_rejected_on_write(
    sessions: Sessions, job_id: UUID, world: World
) -> None:
    async with sessions() as db:
        await bind_tenant(db, world.a.tenant_id)
        with pytest.raises(StatementError, match="submiting"):
            await transition(
                db,
                job_id,
                allowed_from={ExecutionState.QUEUED},
                to=ExecutionState.RUNNING,
                stage="submiting",
            )


async def test_expired_lease_is_processed_once(
    sessions: Sessions, job_id: UUID, world: World, connection: AsyncConnection
) -> None:
    provider, sink = SimulatedImageProvider(), FakeSink()
    # A worker leases the event and dies; then its lease runs out.
    await as_role(connection, WORKER_ROLE)
    crashed = await connection.execute(
        text("SELECT * FROM lease_outbox_events('crashed-worker', 10, 60, ARRAY['job.run'])")
    )
    assert len(crashed.all()) == 1
    assert await _run(sessions, provider, sink) == 0
    await _expire_leases(connection, world)

    assert await _run(sessions, provider, sink) == 1
    assert await _run(sessions, provider, sink) == 0

    job, _ = await _load(sessions, world, job_id)
    event = await _event(connection)
    assert job.state is ExecutionState.SUCCEEDED
    assert len(sink.stored) == 1
    # The crashed lease is the one failure; the run that finished counts none.
    assert (event.attempts, event.failed_attempts) == (2, 1)


async def test_simulated_provider_failure_fails_the_job(
    sessions: Sessions, job_id: UUID, world: World
) -> None:
    await _run(sessions, SimulatedImageProvider(SimulatorScenario.PROVIDER_FAILED), FakeSink())

    job, reservation = await _load(sessions, world, job_id)
    assert job.state is ExecutionState.FAILED
    assert job.failure_code == "SIMULATED_FAILURE"
    # The provider bills completed generations only.
    assert reservation is ReservationState.RELEASED


async def test_simulated_rate_limit_retries_until_the_deadline_then_releases_credits(
    sessions: Sessions, job_id: UUID, world: World, connection: AsyncConnection
) -> None:
    provider = SimulatedImageProvider(SimulatorScenario.RATE_LIMITED)
    retries = get_settings().generation_max_attempts + 2

    for _ in range(retries):
        await _run(sessions, provider, FakeSink())
        await _requeue(connection, world)
    waiting, reserved = await _load(sessions, world, job_id)
    later = datetime.now(UTC) + timedelta(days=2)
    await run_once(sessions, {"simulator": provider}, FakeSink(), get_settings(), now=later)

    job, reservation = await _load(sessions, world, job_id)
    assert (waiting.state, waiting.stage) == (ExecutionState.RUNNING, JobStage.RETRY_WAIT)
    assert reserved is ReservationState.RESERVED
    assert provider.submits == {f"nrc-job-{job_id}": retries}
    assert (job.state, job.failure_code) == (ExecutionState.FAILED, "DEADLINE_EXCEEDED")
    assert reservation is ReservationState.RELEASED


async def test_job_past_deadline_fails_without_submitting(
    sessions: Sessions, job_id: UUID, world: World
) -> None:
    provider = SimulatedImageProvider()
    later = datetime.now(UTC) + timedelta(days=2)

    await run_once(sessions, {"simulator": provider}, FakeSink(), get_settings(), now=later)

    job, reservation = await _load(sessions, world, job_id)
    assert job.state is ExecutionState.FAILED
    assert job.failure_code == "DEADLINE_EXCEEDED"
    assert not provider.submits
    assert reservation is ReservationState.RELEASED


async def _accepted_then_past_deadline(
    sessions: Sessions,
    provider: ScriptedProvider,
    sink: FakeSink,
    connection: AsyncConnection,
    world: World,
    job_id: UUID,
) -> datetime:
    # The provider accepts the job and is still working on it; returns the job's deadline.
    provider.pending_polls = 1
    await _run(sessions, provider, sink)
    await _requeue(connection, world)
    job, _ = await _load(sessions, world, job_id)
    assert job.state is ExecutionState.WAITING_PROVIDER
    return job.deadline_at


def _grace() -> timedelta:
    return timedelta(seconds=get_settings().generation_accepted_grace_seconds)


async def test_accepted_job_past_grace_still_fetches_a_completed_image(
    sessions: Sessions, job_id: UUID, world: World, connection: AsyncConnection
) -> None:
    # Once the provider reports COMPLETED the grace window no longer applies: it billed.
    provider, sink = ScriptedProvider(), FakeSink()
    deadline = await _accepted_then_past_deadline(
        sessions, provider, sink, connection, world, job_id
    )
    later = deadline + _grace() + timedelta(days=1)
    provider.outputs_expire_at = later + timedelta(hours=1)

    await run_once(sessions, {"simulator": provider}, sink, get_settings(), now=later)

    job, reservation = await _load(sessions, world, job_id)
    assert (job.state, job.stage) == (ExecutionState.SUCCEEDED, JobStage.STORED)
    assert job.result_asset_id == sink.stored[0]
    assert reservation is ReservationState.COMMITTED
    assert job.provider_spend_state is SpendState.COMMITTED
    assert sum(provider.submits.values()) == 1


async def test_accepted_job_within_grace_keeps_polling_while_in_progress(
    sessions: Sessions, job_id: UUID, world: World, connection: AsyncConnection
) -> None:
    provider, sink = ScriptedProvider(), FakeSink()
    deadline = await _accepted_then_past_deadline(
        sessions, provider, sink, connection, world, job_id
    )
    later = deadline + _grace() - timedelta(seconds=1)
    provider.pending_polls = 2

    for _ in range(2):
        await run_once(sessions, {"simulator": provider}, sink, get_settings(), now=later)
        job, reservation = await _load(sessions, world, job_id)
        assert (job.state, job.stage) == (
            ExecutionState.WAITING_PROVIDER,
            JobStage.WAITING_PROVIDER,
        )
        assert reservation is ReservationState.RESERVED
        assert (await _event(connection)).processed_at is None
        await _requeue(connection, world)

    await run_once(sessions, {"simulator": provider}, sink, get_settings(), now=later)
    job, _ = await _load(sessions, world, job_id)
    assert job.state is ExecutionState.SUCCEEDED


async def test_accepted_job_still_running_past_grace_is_parked_and_frees_its_slot(
    sessions: Sessions,
    job_id: UUID,
    world: World,
    connection: AsyncConnection,
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    caplog: pytest.LogCaptureFixture,
) -> None:
    provider, sink = ScriptedProvider(), FakeSink()
    deadline = await _accepted_then_past_deadline(
        sessions, provider, sink, connection, world, job_id
    )
    provider.pending_polls = 1

    with caplog.at_level("ERROR", logger="app.workers.connector"):
        await run_once(
            sessions, {"simulator": provider}, sink, get_settings(), now=deadline + _grace()
        )

    job, reservation = await _load(sessions, world, job_id)
    assert (job.state, job.stage) == (ExecutionState.UNKNOWN, JobStage.RECONCILE)
    assert job.failure_code == "PROVIDER_STILL_RUNNING"
    assert reservation is ReservationState.HELD
    assert job.provider_spend_state is SpendState.RESERVED
    assert not sink.stored
    assert (await _event(connection)).processed_at is not None
    errors = [r.getMessage() for r in caplog.records if r.levelname == "ERROR"]
    assert len(errors) == 1
    assert str(job_id) in errors[0]
    assert str(job.provider_request_id) in errors[0]
    # UNKNOWN takes no active slot: the tenant can still start its full allowance of jobs.
    creative_id = await _creative(client, auth, world.a, sessions)
    for _ in range(get_settings().generation_max_active_jobs_per_tenant):
        assert (await _post_job(client, auth, world, creative_id)).status_code == 202


async def test_accepted_job_past_deadline_fails_when_the_provider_fails(
    sessions: Sessions, job_id: UUID, world: World, connection: AsyncConnection
) -> None:
    provider, sink = ScriptedProvider(), FakeSink()
    deadline = await _accepted_then_past_deadline(
        sessions, provider, sink, connection, world, job_id
    )
    provider.scenario = SimulatorScenario.PROVIDER_FAILED

    await run_once(
        sessions, {"simulator": provider}, sink, get_settings(), now=deadline + timedelta(days=2)
    )

    job, reservation = await _load(sessions, world, job_id)
    assert (job.state, job.failure_code) == (ExecutionState.FAILED, "SIMULATED_FAILURE")
    assert reservation is ReservationState.RELEASED
    assert job.provider_spend_state is SpendState.RELEASED


async def test_expired_output_fails_with_credits_committed_and_is_never_fetched(
    sessions: Sessions, job_id: UUID, world: World, connection: AsyncConnection
) -> None:
    provider, sink = ScriptedProvider(), FakeSink()
    deadline = await _accepted_then_past_deadline(
        sessions, provider, sink, connection, world, job_id
    )
    later = deadline + timedelta(days=2)
    provider.outputs_expire_at = later - timedelta(hours=1)
    # A fetch would end the job with a different failure code.
    provider.fetch_error = ProviderOutputError("Must not be fetched.")

    await run_once(sessions, {"simulator": provider}, sink, get_settings(), now=later)

    job, reservation = await _load(sessions, world, job_id)
    assert (job.state, job.failure_code) == (ExecutionState.FAILED, "OUTPUT_EXPIRED")
    assert reservation is ReservationState.COMMITTED
    assert job.provider_spend_state is SpendState.COMMITTED
    assert not sink.stored
    assert (await _event(connection)).processed_at is not None


async def test_output_expiring_during_fetch_fails_with_credits_committed(
    sessions: Sessions, job_id: UUID, world: World
) -> None:
    # The provider's own expiry check at fetch time ends the job the same way.
    provider, sink = ScriptedProvider(), FakeSink()
    provider.fetch_error = ProviderOutputExpiredError("Simulated output expired.")

    await _run(sessions, provider, sink)

    job, reservation = await _load(sessions, world, job_id)
    assert (job.state, job.failure_code) == (ExecutionState.FAILED, "OUTPUT_EXPIRED")
    assert reservation is ReservationState.COMMITTED
    assert job.provider_spend_state is SpendState.COMMITTED
    assert not sink.stored


async def test_accepted_job_past_deadline_is_parked_once_attempts_run_out(
    sessions: Sessions, job_id: UUID, world: World, connection: AsyncConnection
) -> None:
    provider, sink = ScriptedProvider(), FakeSink()
    deadline = await _accepted_then_past_deadline(
        sessions, provider, sink, connection, world, job_id
    )
    provider.pending_polls = 1
    await _fail_attempts(connection, world)

    await run_once(
        sessions, {"simulator": provider}, sink, get_settings(), now=deadline + timedelta(days=2)
    )

    job, reservation = await _load(sessions, world, job_id)
    assert (job.state, job.failure_code) == (ExecutionState.UNKNOWN, "ATTEMPTS_EXHAUSTED")
    assert reservation is ReservationState.HELD
    assert job.provider_spend_state is SpendState.RESERVED


async def test_simulated_cost_above_cap_fails_without_submitting(
    sessions: Sessions, job_id: UUID, world: World
) -> None:
    cap = get_settings().generation_max_cost_usd_per_image
    provider = SimulatedImageProvider(cost_usd=cap + Decimal("0.01"))

    await _run(sessions, provider, FakeSink())

    job, reservation = await _load(sessions, world, job_id)
    assert job.state is ExecutionState.FAILED
    assert job.failure_code == "COST_ABOVE_LIMIT"
    assert job.provider_cost_estimate_usd_micros == int((cap + Decimal("0.01")) * 1_000_000)
    # The basis is saved on this path too, not only when the job is submitted.
    assert job.provider_estimate_basis is EstimateBasis.QUOTE
    assert not provider.submits
    assert reservation is ReservationState.RELEASED


async def test_simulated_cost_estimate_is_stored_on_the_job(
    sessions: Sessions, job_id: UUID, world: World
) -> None:
    await _run(sessions, SimulatedImageProvider(cost_usd=Decimal("0.084")), FakeSink())

    job, _ = await _load(sessions, world, job_id)
    assert job.state is ExecutionState.SUCCEEDED
    assert job.provider_cost_estimate_usd_micros == 84_000
    assert job.provider_estimate_basis is EstimateBasis.QUOTE


async def test_missing_cost_estimate_never_submits(
    sessions: Sessions, job_id: UUID, world: World
) -> None:
    provider = SimulatedImageProvider(cost_usd=None)

    await _run(sessions, provider, FakeSink())

    job, _ = await _load(sessions, world, job_id)
    assert job.state is ExecutionState.FAILED
    assert not provider.submits


async def test_crash_after_submit_commit_reconciles_instead_of_resubmitting(
    sessions: Sessions, job_id: UUID, world: World, connection: AsyncConnection
) -> None:
    provider = ScriptedProvider()
    provider.submit_errors = [RuntimeError("worker died during the call")]
    await _run(sessions, provider, FakeSink())
    crashed, _ = await _load(sessions, world, job_id)
    assert (crashed.state, crashed.stage) == (ExecutionState.RUNNING, JobStage.SUBMITTING)

    await _expire_leases(connection, world)
    await _run(sessions, provider, FakeSink())

    job, _ = await _load(sessions, world, job_id)
    key = str(job.provider_idempotency_key)
    assert job.state is ExecutionState.SUCCEEDED
    assert job.provider_request_id == provider._request_ids[key]
    assert provider.submits == {key: 2}
    assert provider.estimates == 1


async def test_reconcile_retries_transient_errors_until_it_succeeds(
    sessions: Sessions, job_id: UUID, world: World, connection: AsyncConnection
) -> None:
    provider = ScriptedProvider()
    provider.submit_errors = [
        ProviderOutcomeUnknownError("Simulated lost response."),
        ProviderRateLimitedError("Simulated rate limit.", retry_after_seconds=1),
    ]
    await _run(sessions, provider, FakeSink())
    await _requeue(connection, world)

    await _run(sessions, provider, FakeSink())
    waiting, held = await _load(sessions, world, job_id)
    assert (waiting.state, waiting.failure_code) == (
        ExecutionState.UNKNOWN,
        "PROVIDER_RATE_LIMITED",
    )
    assert held is ReservationState.HELD
    assert (await _event(connection)).processed_at is None

    await _requeue(connection, world)
    await _run(sessions, provider, FakeSink())
    job, _ = await _load(sessions, world, job_id)
    assert job.state is ExecutionState.SUCCEEDED
    assert provider.submits == {str(job.provider_idempotency_key): 3}


async def test_reconcile_stops_on_idempotency_conflict(
    sessions: Sessions, job_id: UUID, world: World, connection: AsyncConnection
) -> None:
    provider = ScriptedProvider()
    provider.submit_errors = [
        ProviderOutcomeUnknownError("Simulated lost response."),
        IdempotencyConflictError("Simulated key conflict."),
    ]
    await _run(sessions, provider, FakeSink())
    await _requeue(connection, world)

    await _run(sessions, provider, FakeSink())

    job, reservation = await _load(sessions, world, job_id)
    assert (job.state, job.failure_code) == (
        ExecutionState.UNKNOWN,
        "PROVIDER_IDEMPOTENCY_CONFLICT",
    )
    assert reservation is ReservationState.HELD
    assert (await _event(connection)).processed_at is not None


async def test_reconcile_never_resends_after_a_model_change(
    sessions: Sessions, job_id: UUID, world: World, connection: AsyncConnection
) -> None:
    provider = ScriptedProvider()
    provider.submit_errors = [ProviderOutcomeUnknownError("Simulated lost response.")]
    await _run(sessions, provider, FakeSink())
    provider.model = "simulated-image-v2"
    await _requeue(connection, world)

    await _run(sessions, provider, FakeSink())

    job, _ = await _load(sessions, world, job_id)
    assert (job.state, job.failure_code) == (ExecutionState.UNKNOWN, "MODEL_CHANGED")
    assert sum(provider.submits.values()) == 1


class _HiggsfieldModel(ScriptedProvider):
    # Stands in for one model's live provider; nothing is sent to Higgsfield.
    name = HIGGSFIELD_NAME

    def __init__(self, model: str) -> None:
        super().__init__()
        self.model = model


async def test_a_job_runs_only_on_its_own_models_provider(
    sessions: Sessions, job_id: UUID, world: World, connection: AsyncConnection
) -> None:
    # Registered as build_providers does in live mode: one provider per enabled model.
    chosen, other = "marketing-studio/image", PROBED_MODEL
    await connection.execute(
        text("SELECT set_config('app.tenant_id', :t, true)"), {"t": str(world.a.tenant_id)}
    )
    await connection.execute(
        text("UPDATE jobs SET provider = :p, model = :m WHERE id = :id"),
        {"p": HIGGSFIELD_NAME, "m": chosen, "id": job_id},
    )
    used, unused = _HiggsfieldModel(chosen), _HiggsfieldModel(other)
    providers = {
        provider_key(HIGGSFIELD_NAME, other): unused,
        provider_key(HIGGSFIELD_NAME, chosen): used,
    }
    sink = FakeSink(provider_name=HIGGSFIELD_NAME)

    await run_once(sessions, providers, sink, get_settings())

    job, _ = await _load(sessions, world, job_id)
    assert job.state is ExecutionState.SUCCEEDED
    assert sink.models == [chosen]
    assert (used.estimates, sum(used.submits.values())) == (1, 1)
    assert (unused.estimates, sum(unused.submits.values())) == (0, 0)


async def test_an_accepted_job_finishes_after_its_model_is_turned_off(
    sessions: Sessions, job_id: UUID, world: World, connection: AsyncConnection
) -> None:
    # HIGGSFIELD_MODELS only limits what the API accepts: a job Higgsfield already accepted keeps
    # polling and fetching after its model leaves the list, so its image and credits settle.
    chosen = "marketing-studio/image"
    await connection.execute(
        text("SELECT set_config('app.tenant_id', :t, true)"), {"t": str(world.a.tenant_id)}
    )
    await connection.execute(
        text("UPDATE jobs SET provider = :p, model = :m WHERE id = :id"),
        {"p": HIGGSFIELD_NAME, "m": chosen, "id": job_id},
    )
    fakes = {model: _HiggsfieldModel(model) for model in PINNED_MODELS}
    sink = FakeSink(provider_name=HIGGSFIELD_NAME)
    fakes[chosen].pending_polls = 1
    enabled_then = await live_provider_keys(SOUL_MODEL, chosen)
    await run_once(sessions, _registered(enabled_then, fakes), sink, get_settings())
    job, _ = await _load(sessions, world, job_id)
    assert job.state is ExecutionState.WAITING_PROVIDER

    enabled_now = await live_provider_keys(SOUL_MODEL)
    await _requeue(connection, world)
    await run_once(sessions, _registered(enabled_now, fakes), sink, get_settings())

    job, reservation = await _load(sessions, world, job_id)
    assert job.state is ExecutionState.SUCCEEDED
    assert reservation is ReservationState.COMMITTED
    assert sink.models == [chosen]
    assert sum(fakes[chosen].submits.values()) == 1


async def test_a_queued_job_still_runs_after_its_model_is_turned_off(
    sessions: Sessions, job_id: UUID, world: World, connection: AsyncConnection
) -> None:
    # Admitted while the model was enabled (credits already reserved), so it runs on that model.
    chosen = "marketing-studio/image"
    await connection.execute(
        text("SELECT set_config('app.tenant_id', :t, true)"), {"t": str(world.a.tenant_id)}
    )
    await connection.execute(
        text("UPDATE jobs SET provider = :p, model = :m WHERE id = :id"),
        {"p": HIGGSFIELD_NAME, "m": chosen, "id": job_id},
    )
    fakes = {model: _HiggsfieldModel(model) for model in PINNED_MODELS}
    sink = FakeSink(provider_name=HIGGSFIELD_NAME)

    keys = await live_provider_keys(SOUL_MODEL)
    await run_once(sessions, _registered(keys, fakes), sink, get_settings())

    job, _ = await _load(sessions, world, job_id)
    assert job.state is ExecutionState.SUCCEEDED
    assert sink.models == [chosen]
    assert sum(fakes[SOUL_MODEL].submits.values()) == 0


def _registered(keys: list[str], fakes: dict[str, _HiggsfieldModel]) -> dict[str, ImageProvider]:
    # A fake for each image key the live worker registered (`higgsfield:<model>`), and for no other
    # (its video providers are registered too; these tests only run image jobs).
    return {key: fakes[key.split(":", 1)[1]] for key in keys if key.split(":", 1)[1] in fakes}


BRIEF = "Invite adults with high blood pressure to learn about the study."  # the _creative default
MARKETING_STUDIO = "marketing-studio/image"
IDEOGRAM = "ideogram/v4.0"


class _PromptRecorder(_HiggsfieldModel):
    # Keeps the prompt of every estimate and submit, so a test can compare what the provider got.
    def __init__(self, model: str) -> None:
        super().__init__(model)
        self.estimate_prompts: list[str] = []
        self.submit_prompts: list[str] = []

    async def estimate_cost_usd(self, request: ImageRequest) -> Decimal | None:
        self.estimate_prompts.append(request.prompt)
        return await super().estimate_cost_usd(request)

    async def submit(self, request: ImageRequest) -> SubmitResult:
        self.submit_prompts.append(request.prompt)
        return await super().submit(request)


def _templates(enabled: bool) -> Settings:
    return get_settings().model_copy(update={"generation_prompt_templates_enabled": enabled})


async def _use_model(
    connection: AsyncConnection, world: World, job_id: UUID, model: str, **columns: object
) -> None:
    # What the API stores at accept: the provider and model the job runs on.
    await connection.execute(
        text("SELECT set_config('app.tenant_id', :t, true)"), {"t": str(world.a.tenant_id)}
    )
    sets = ", ".join(["provider = :p", "model = :m", *(f"{name} = :{name}" for name in columns)])
    await connection.execute(
        text(f"UPDATE jobs SET {sets} WHERE id = :id"),  # noqa: S608 (names are the test's own)
        {"p": HIGGSFIELD_NAME, "m": model, "id": job_id, **columns},
    )


async def _run_model(
    sessions: Sessions, provider: _HiggsfieldModel, settings: Settings
) -> FakeSink:
    sink = FakeSink(provider_name=HIGGSFIELD_NAME)
    providers = {provider_key(HIGGSFIELD_NAME, provider.model): provider}
    await run_once(sessions, providers, sink, settings)
    return sink


def test_the_template_switch_is_off_by_default() -> None:
    assert get_settings().generation_prompt_templates_enabled is False


async def test_a_marketing_studio_job_sends_its_template_when_the_switch_is_on(
    sessions: Sessions, job_id: UUID, world: World, connection: AsyncConnection
) -> None:
    await _use_model(connection, world, job_id, MARKETING_STUDIO)
    provider = _PromptRecorder(MARKETING_STUDIO)

    await _run_model(sessions, provider, _templates(True))

    job, _ = await _load(sessions, world, job_id)
    expected = build_prompt(PromptTemplate.NT_A_V1, BRIEF, "1:1")
    assert job.state is ExecutionState.SUCCEEDED
    # The estimate prices the exact prompt that is submitted, which matters for token pricing.
    assert provider.estimate_prompts == [expected]
    assert provider.submit_prompts == [expected]
    assert job.prompt_template_version == PromptTemplate.NT_A_V1


async def test_a_job_sends_the_brief_as_typed_when_the_switch_is_off(
    sessions: Sessions, job_id: UUID, world: World, connection: AsyncConnection
) -> None:
    await _use_model(connection, world, job_id, MARKETING_STUDIO)
    provider = _PromptRecorder(MARKETING_STUDIO)

    await _run_model(sessions, provider, _templates(False))

    job, _ = await _load(sessions, world, job_id)
    assert job.state is ExecutionState.SUCCEEDED
    assert (provider.estimate_prompts, provider.submit_prompts) == ([BRIEF], [BRIEF])
    assert job.prompt_template_version is None


async def test_a_soul_2_job_sends_the_no_text_template_when_the_switch_is_on(
    sessions: Sessions, job_id: UUID, world: World, connection: AsyncConnection
) -> None:
    # Soul 2 sent the brief as typed until 16 Dec 2026; every generation now gets a style prompt.
    await _use_model(connection, world, job_id, SOUL_MODEL)
    provider = _PromptRecorder(SOUL_MODEL)

    await _run_model(sessions, provider, _templates(True))

    job, _ = await _load(sessions, world, job_id)
    expected = build_prompt(PromptTemplate.NT_A_V1, BRIEF, "1:1")
    assert job.state is ExecutionState.SUCCEEDED
    assert (provider.estimate_prompts, provider.submit_prompts) == ([expected], [expected])
    assert job.prompt_template_version == PromptTemplate.NT_A_V1


@pytest.mark.parametrize(
    "model",
    [
        "recraft/v4.1/text-to-image",
        "recraft/v4.1/utility/text-to-image",
        "xai/grok-imagine-image-2.0",
    ],
)
async def test_a_new_no_text_model_sends_the_no_text_template(
    sessions: Sessions, job_id: UUID, world: World, connection: AsyncConnection, model: str
) -> None:
    await _use_model(connection, world, job_id, model)
    provider = _PromptRecorder(model)

    await _run_model(sessions, provider, _templates(True))

    job, _ = await _load(sessions, world, job_id)
    expected = build_prompt(PromptTemplate.NT_A_V1, BRIEF, "1:1")
    assert job.state is ExecutionState.SUCCEEDED
    assert (provider.estimate_prompts, provider.submit_prompts) == ([expected], [expected])
    assert job.prompt_template_version == PromptTemplate.NT_A_V1


async def test_recraft_gets_the_text_template_when_the_draft_has_image_text_and_the_other_without(
    sessions: Sessions, job_id: UUID, world: World, connection: AsyncConnection
) -> None:
    # The template follows the draft, not the model: one model, two kinds.
    model = "recraft/v4.1/text-to-image"
    await _use_model(connection, world, job_id, model)
    await _give_the_draft_image_text(connection, world, job_id, IMAGE_TEXT_LINES)
    provider = _PromptRecorder(model)

    await _run_model(sessions, provider, _templates(True))

    job, _ = await _load(sessions, world, job_id)
    expected = build_prompt(PromptTemplate.TA_V1, BRIEF, "1:1", IMAGE_TEXT_LINES)
    assert job.state is ExecutionState.SUCCEEDED
    assert provider.submit_prompts == [expected]
    assert job.prompt_template_version == PromptTemplate.TA_V1


async def test_a_resend_after_the_switch_is_turned_off_sends_the_identical_request(
    sessions: Sessions, job_id: UUID, world: World, connection: AsyncConnection
) -> None:
    # The first request was priced and may have been accepted with the template: the same-key
    # resend must carry the same body, or Higgsfield answers an idempotency conflict.
    await _use_model(connection, world, job_id, MARKETING_STUDIO)
    provider = _PromptRecorder(MARKETING_STUDIO)
    provider.submit_errors = [ProviderOutcomeUnknownError("Simulated lost response.")]
    await _run_model(sessions, provider, _templates(True))
    unknown, _ = await _load(sessions, world, job_id)
    assert unknown.state is ExecutionState.UNKNOWN
    await _requeue(connection, world)

    await _run_model(sessions, provider, _templates(False))

    job, _ = await _load(sessions, world, job_id)
    expected = build_prompt(PromptTemplate.NT_A_V1, BRIEF, "1:1")
    assert job.state is ExecutionState.SUCCEEDED
    assert provider.submit_prompts == [expected, expected]
    assert provider.estimate_prompts == [expected]
    assert job.prompt_template_version == PromptTemplate.NT_A_V1


async def test_a_job_priced_without_a_template_is_not_given_one_later(
    sessions: Sessions, job_id: UUID, world: World, connection: AsyncConnection
) -> None:
    # Priced before this column existed: its estimate and any resend are for the brief as typed.
    await _use_model(
        connection, world, job_id, MARKETING_STUDIO, provider_cost_estimate_usd_micros=28_000
    )
    provider = _PromptRecorder(MARKETING_STUDIO)

    await _run_model(sessions, provider, _templates(True))

    job, _ = await _load(sessions, world, job_id)
    assert job.state is ExecutionState.SUCCEEDED
    assert provider.estimate_prompts == []
    assert provider.submit_prompts == [BRIEF]
    assert job.prompt_template_version is None


async def test_a_template_that_cannot_be_built_fails_the_job_before_any_provider_call(
    sessions: Sessions, job_id: UUID, world: World, connection: AsyncConnection
) -> None:
    # Ideogram's template quotes image text, and this draft has none, so it has nothing to send.
    await _use_model(connection, world, job_id, IDEOGRAM)
    provider = _PromptRecorder(IDEOGRAM)

    await _run_model(sessions, provider, _templates(True))

    job, reservation = await _load(sessions, world, job_id)
    assert (job.state, job.failure_code) == (ExecutionState.FAILED, "PROMPT_TEMPLATE_UNAVAILABLE")
    assert (provider.estimate_prompts, provider.submit_prompts) == ([], [])
    assert reservation is ReservationState.RELEASED
    assert job.prompt_template_version is None


IMAGE_TEXT_LINES = ("Healthy Hearts Research Study", "Adults aged 45-70", "Learn more")


async def _give_the_draft_image_text(
    connection: AsyncConnection, world: World, job_id: UUID, lines: tuple[str, ...]
) -> None:
    # What the creator typed in the draft's image-text field, on the version the job is for. Setup
    # as the owner: the app's role can't change a stored version (an edit makes a new one).
    await owner_sql(
        connection,
        world.a.tenant_id,
        "UPDATE creative_versions SET image_text = :image_text WHERE (tenant_id, creative_id,"
        " version) IN (SELECT tenant_id, creative_id, creative_version FROM jobs WHERE id = :id)",
        {"image_text": "\n".join(lines), "id": job_id},
    )


async def test_an_ideogram_job_quotes_the_drafts_image_text_when_the_switch_is_on(
    sessions: Sessions, job_id: UUID, world: World, connection: AsyncConnection
) -> None:
    await _use_model(connection, world, job_id, IDEOGRAM)
    await _give_the_draft_image_text(connection, world, job_id, IMAGE_TEXT_LINES)
    provider = _PromptRecorder(IDEOGRAM)

    await _run_model(sessions, provider, _templates(True))

    job, _ = await _load(sessions, world, job_id)
    expected = build_prompt(PromptTemplate.TA_V1, BRIEF, "1:1", IMAGE_TEXT_LINES)
    assert job.state is ExecutionState.SUCCEEDED
    assert provider.estimate_prompts == [expected]
    assert provider.submit_prompts == [expected]
    assert job.prompt_template_version == PromptTemplate.TA_V1


async def test_image_text_never_goes_out_without_its_template(
    sessions: Sessions, job_id: UUID, world: World, connection: AsyncConnection
) -> None:
    # The switch was turned off after the job was accepted: sending the brief alone would make an
    # image without the text the creator asked for, so the job ends unbilled instead.
    await _use_model(connection, world, job_id, IDEOGRAM)
    await _give_the_draft_image_text(connection, world, job_id, IMAGE_TEXT_LINES)
    provider = _PromptRecorder(IDEOGRAM)

    await _run_model(sessions, provider, _templates(False))

    job, reservation = await _load(sessions, world, job_id)
    assert (job.state, job.failure_code) == (ExecutionState.FAILED, "PROMPT_TEMPLATE_UNAVAILABLE")
    assert (provider.estimate_prompts, provider.submit_prompts) == ([], [])
    assert reservation is ReservationState.RELEASED


@pytest.mark.parametrize("model", [SOUL_MODEL, MARKETING_STUDIO])
async def test_a_model_that_cannot_render_text_never_gets_a_draft_with_image_text(
    sessions: Sessions, job_id: UUID, world: World, connection: AsyncConnection, model: str
) -> None:
    # Admission refuses this; the worker is the second line, whatever the switch says.
    await _use_model(connection, world, job_id, model)
    await _give_the_draft_image_text(connection, world, job_id, IMAGE_TEXT_LINES)
    provider = _PromptRecorder(model)

    await _run_model(sessions, provider, _templates(True))

    job, reservation = await _load(sessions, world, job_id)
    assert (job.state, job.failure_code) == (ExecutionState.FAILED, "PROMPT_TEMPLATE_UNAVAILABLE")
    assert (provider.estimate_prompts, provider.submit_prompts) == ([], [])
    assert reservation is ReservationState.RELEASED


async def test_a_job_priced_before_the_image_text_check_is_resent_not_parked(
    sessions: Sessions, job_id: UUID, world: World, connection: AsyncConnection
) -> None:
    # Queued and priced on Soul 2 (brief as typed, switch off) before the check existed; the draft
    # carries image text, which Soul 2 can't render. The same-key resend rebuilds what was priced:
    # parking it would hold the credits for a request the provider may already have.
    await _use_model(connection, world, job_id, SOUL_MODEL)
    provider = _PromptRecorder(SOUL_MODEL)
    provider.submit_errors = [ProviderOutcomeUnknownError("Simulated lost response.")]
    # Priced with the switch off: the brief as typed, version NULL, kept by every resend.
    await _run_model(sessions, provider, _templates(False))
    unknown, _ = await _load(sessions, world, job_id)
    assert unknown.state is ExecutionState.UNKNOWN
    await _give_the_draft_image_text(connection, world, job_id, IMAGE_TEXT_LINES)
    await _requeue(connection, world)

    await _run_model(sessions, provider, _templates(True))

    job, _ = await _load(sessions, world, job_id)
    assert job.state is ExecutionState.SUCCEEDED
    assert provider.submit_prompts == [BRIEF, BRIEF]


async def test_a_stored_template_version_nobody_knows_parks_the_resend(
    sessions: Sessions, job_id: UUID, world: World, connection: AsyncConnection
) -> None:
    await _use_model(connection, world, job_id, MARKETING_STUDIO)
    provider = _PromptRecorder(MARKETING_STUDIO)
    provider.submit_errors = [ProviderOutcomeUnknownError("Simulated lost response.")]
    await _run_model(sessions, provider, _templates(True))
    await _use_model(connection, world, job_id, MARKETING_STUDIO, prompt_template_version="nt-a-v0")
    await _requeue(connection, world)

    await _run_model(sessions, provider, _templates(True))

    job, _ = await _load(sessions, world, job_id)
    assert job.state is ExecutionState.UNKNOWN
    assert len(provider.submit_prompts) == 1


async def test_a_price_above_the_limit_still_records_the_template_it_was_priced_with(
    sessions: Sessions, job_id: UUID, world: World, connection: AsyncConnection
) -> None:
    await _use_model(connection, world, job_id, MARKETING_STUDIO)
    provider = _PromptRecorder(MARKETING_STUDIO)
    provider.cost_usd = get_settings().generation_max_cost_usd_per_image + Decimal("0.01")

    await _run_model(sessions, provider, _templates(True))

    job, _ = await _load(sessions, world, job_id)
    assert (job.state, job.failure_code) == (ExecutionState.FAILED, "COST_ABOVE_LIMIT")
    assert job.prompt_template_version == PromptTemplate.NT_A_V1


async def test_a_job_whose_model_has_no_provider_is_not_configured(
    sessions: Sessions, job_id: UUID, world: World, connection: AsyncConnection
) -> None:
    # A model without pinned settings has no provider: the job fails, never another model.
    await connection.execute(
        text("SELECT set_config('app.tenant_id', :t, true)"), {"t": str(world.a.tenant_id)}
    )
    await connection.execute(
        text("UPDATE jobs SET provider = :p, model = :m WHERE id = :id"),
        {"p": HIGGSFIELD_NAME, "m": "test/unpinned-model", "id": job_id},
    )
    other = _HiggsfieldModel(PROBED_MODEL)

    await run_once(
        sessions, {provider_key(HIGGSFIELD_NAME, PROBED_MODEL): other}, FakeSink(), get_settings()
    )

    job, _ = await _load(sessions, world, job_id)
    assert (job.state, job.failure_code) == (ExecutionState.FAILED, "PROVIDER_NOT_CONFIGURED")
    assert other.estimates == 0


def _content_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    async def missing(*_: object) -> JobContent:
        raise JobContentMissingError("The job's creative version could not be found.")

    monkeypatch.setattr(connector, "job_content", missing)


async def test_job_content_raises_a_domain_error_when_the_version_is_missing(
    sessions: Sessions, job_id: UUID, world: World
) -> None:
    async with sessions() as db:
        await bind_tenant(db, world.a.tenant_id)
        job = await db.get(Job, job_id)
        assert job is not None
        # Detached, so the made-up version is never flushed.
        db.expunge(job)
        job.creative_version = 999

        with pytest.raises(JobContentMissingError, match="creative version"):
            await job_content(db, job)


async def test_missing_job_content_fails_the_job_at_once_without_sending(
    sessions: Sessions,
    job_id: UUID,
    world: World,
    connection: AsyncConnection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = ScriptedProvider()
    _content_missing(monkeypatch)

    await _run(sessions, provider, FakeSink())

    job, reservation = await _load(sessions, world, job_id)
    assert (job.state, job.failure_code) == (ExecutionState.FAILED, "JOB_CONTENT_MISSING")
    assert reservation is ReservationState.RELEASED
    assert provider.estimates == 0
    assert not provider.submits
    # Finished, not left to expire and retry as a crash.
    event = await _event(connection)
    assert event.processed_at is not None
    assert event.failed_attempts == 0


async def test_reconcile_stops_for_review_when_job_content_is_missing(
    sessions: Sessions,
    job_id: UUID,
    world: World,
    connection: AsyncConnection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = ScriptedProvider()
    provider.submit_errors = [ProviderOutcomeUnknownError("Simulated lost response.")]
    await _run(sessions, provider, FakeSink())
    _content_missing(monkeypatch)
    await _requeue(connection, world)

    await _run(sessions, provider, FakeSink())

    job, reservation = await _load(sessions, world, job_id)
    # The provider may have the request, so credits stay held for an operator.
    assert (job.state, job.failure_code) == (ExecutionState.UNKNOWN, "JOB_CONTENT_MISSING")
    assert reservation is ReservationState.HELD
    assert sum(provider.submits.values()) == 1
    assert (await _event(connection)).processed_at is not None


async def test_status_error_after_acceptance_holds_credits(
    sessions: Sessions, job_id: UUID, world: World
) -> None:
    provider = ScriptedProvider()
    provider.status_error = ProviderConfigError("Simulated rejected key.")

    await _run(sessions, provider, FakeSink())

    job, reservation = await _load(sessions, world, job_id)
    assert (job.state, job.failure_code) == (ExecutionState.UNKNOWN, "PROVIDER_CONFIG")
    assert job.provider_request_id is not None
    assert reservation is ReservationState.HELD


async def test_unusable_output_fails_and_keeps_credits_billed(
    sessions: Sessions, job_id: UUID, world: World
) -> None:
    provider = ScriptedProvider()
    provider.fetch_error = ProviderOutputError("Simulated oversize output.")

    await _run(sessions, provider, FakeSink())

    job, reservation = await _load(sessions, world, job_id)
    assert (job.state, job.failure_code) == (ExecutionState.FAILED, "OUTPUT_UNAVAILABLE")
    assert reservation is ReservationState.COMMITTED


async def test_transient_fetch_failure_keeps_the_job_and_retries_the_fetch(
    sessions: Sessions, job_id: UUID, world: World, connection: AsyncConnection
) -> None:
    provider, sink = ScriptedProvider(), FakeSink()
    provider.fetch_error = ProviderOutputUnavailableError("Simulated network blip.")

    await _run(sessions, provider, sink)

    job, reservation = await _load(sessions, world, job_id)
    assert job.state is ExecutionState.WAITING_PROVIDER
    assert reservation is ReservationState.RESERVED
    assert (await _event(connection)).processed_at is None

    provider.fetch_error = None
    await _requeue(connection, world)
    await _run(sessions, provider, sink)

    job, reservation = await _load(sessions, world, job_id)
    assert job.state is ExecutionState.SUCCEEDED
    assert reservation is ReservationState.COMMITTED
    assert len(sink.stored) == 1


async def test_a_retryable_fetch_failure_is_logged_with_ids_and_the_code_only(
    sessions: Sessions,
    job_id: UUID,
    world: World,
    caplog: pytest.LogCaptureFixture,
) -> None:
    provider, sink = ScriptedProvider(), FakeSink()
    provider.fetch_error = ProviderOutputUnavailableError("Simulated blip at https://x.test/sig=1")

    with caplog.at_level("WARNING", logger="app.workers.connector"):
        await _run(sessions, provider, sink)

    [line] = [r.getMessage() for r in caplog.records if "will retry" in r.getMessage()]
    job, _ = await _load(sessions, world, job_id)
    assert f"job={job_id}" in line
    assert f"provider_request={job.provider_request_id}" in line
    assert "step=fetch code=PROVIDER_OUTPUT_UNAVAILABLE" in line
    # The error's message can carry a signed URL: never in the log.
    assert "x.test" not in line
    assert "sig=1" not in line


async def test_a_rate_limited_provider_call_is_logged_with_its_code_and_wait(
    sessions: Sessions, job_id: UUID, caplog: pytest.LogCaptureFixture
) -> None:
    provider = SimulatedImageProvider(SimulatorScenario.RATE_LIMITED)

    with caplog.at_level("WARNING", logger="app.workers.connector"):
        await _run(sessions, provider, FakeSink())

    [line] = _retry_lines(caplog)
    assert f"job={job_id}" in line
    # The simulator raises its rate limit at submit: that is the step an operator reads off.
    assert "step=submit code=PROVIDER_RATE_LIMITED" in line
    assert "error=ProviderRateLimitedError" in line
    assert "retry_after=1" in line
    assert "Simulated rate limit" not in line


def _retry_lines(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if "will retry" in r.getMessage()]


async def test_a_rate_limit_on_the_estimate_is_logged_as_the_estimate_step(
    sessions: Sessions, job_id: UUID, caplog: pytest.LogCaptureFixture
) -> None:
    provider = ScriptedProvider()

    async def refuse() -> None:
        raise ProviderRateLimitedError("Simulated rate limit.", retry_after_seconds=1)

    provider.before_estimate = refuse

    with caplog.at_level("WARNING", logger="app.workers.connector"):
        await _run(sessions, provider, FakeSink())

    [line] = _retry_lines(caplog)
    assert f"job={job_id}" in line
    assert "step=estimate code=PROVIDER_RATE_LIMITED" in line


async def test_an_unknown_submit_outcome_is_logged_as_a_submit_retry(
    sessions: Sessions, job_id: UUID, caplog: pytest.LogCaptureFixture
) -> None:
    provider = ScriptedProvider()
    provider.submit_errors = [ProviderOutcomeUnknownError("Simulated lost response at x.test")]

    with caplog.at_level("WARNING", logger="app.workers.connector"):
        await _run(sessions, provider, FakeSink())

    [line] = _retry_lines(caplog)
    assert f"job={job_id}" in line
    assert "step=submit code=PROVIDER_OUTCOME_UNKNOWN" in line
    assert "x.test" not in line


async def test_a_reconcile_retry_is_logged_as_the_reconcile_step(
    sessions: Sessions,
    job_id: UUID,
    connection: AsyncConnection,
    world: World,
    caplog: pytest.LogCaptureFixture,
) -> None:
    provider = ScriptedProvider()
    provider.submit_errors = [
        ProviderOutcomeUnknownError("Simulated lost response."),
        ProviderRateLimitedError("Simulated rate limit.", retry_after_seconds=1),
    ]

    with caplog.at_level("WARNING", logger="app.workers.connector"):
        await _run(sessions, provider, FakeSink())
        await _requeue(connection, world)
        await _run(sessions, provider, FakeSink())

    first, second = _retry_lines(caplog)
    assert "step=submit code=PROVIDER_OUTCOME_UNKNOWN" in first
    assert f"job={job_id}" in second
    assert "step=reconcile code=PROVIDER_RATE_LIMITED" in second
    assert "retry_after=1" in second


async def test_a_retryable_status_error_is_logged_as_the_status_step(
    sessions: Sessions, job_id: UUID, caplog: pytest.LogCaptureFixture
) -> None:
    provider = ScriptedProvider()
    provider.status_error = ProviderUnavailableError("Simulated 503 at x.test")

    with caplog.at_level("WARNING", logger="app.workers.connector"):
        await _run(sessions, provider, FakeSink())

    [line] = _retry_lines(caplog)
    assert f"job={job_id}" in line
    assert "step=status code=PROVIDER_UNAVAILABLE" in line
    assert "x.test" not in line


async def test_a_refused_output_host_logs_one_error_and_no_retry_warning(
    sessions: Sessions, job_id: UUID, caplog: pytest.LogCaptureFixture
) -> None:
    provider = ScriptedProvider()
    provider.fetch_error = ProviderOutputHostError("cdn.example.test")

    with caplog.at_level("WARNING", logger="app.workers.connector"):
        await _run(sessions, provider, FakeSink())

    messages = [r.getMessage() for r in caplog.records]
    assert len([m for m in messages if "output host not allowed" in m]) == 1
    assert _retry_lines(caplog) == []


async def test_lost_lease_abandons_the_step_without_touching_the_job(
    sessions: Sessions,
    job_id: UUID,
    world: World,
    connection: AsyncConnection,
    caplog: pytest.LogCaptureFixture,
) -> None:
    provider = ScriptedProvider()

    async def another_worker_takes_over() -> None:
        await connection.execute(text("UPDATE outbox_events SET lease_owner = 'other-worker'"))

    provider.before_estimate = another_worker_takes_over

    await _run(sessions, provider, FakeSink())

    # The takeover shares the test's connection, so the abandoned step's rollback also undoes it;
    # the outcome checked here is that the job was left alone and nothing was submitted.
    job, _ = await _load(sessions, world, job_id)
    assert job.state is ExecutionState.QUEUED
    assert not provider.submits
    assert "lease lost, event abandoned" in caplog.text


async def test_second_worker_cannot_lease_an_event_in_progress(
    sessions: Sessions, job_id: UUID, world: World
) -> None:
    # Even a misconfigured zero-second lease is clamped, so worker B finds nothing to do.
    settings = get_settings().model_copy(update={"worker_lease_seconds": 0})
    provider, sink = ScriptedProvider(), FakeSink()
    leased_by_b: list[int] = []

    async def worker_b_runs() -> None:
        leased_by_b.append(
            await run_once(sessions, {"simulator": provider}, sink, settings, owner="worker-b")
        )

    provider.before_submit = worker_b_runs

    await run_once(sessions, {"simulator": provider}, sink, settings, owner="worker-a")

    job, _ = await _load(sessions, world, job_id)
    assert leased_by_b == [0]
    assert sum(provider.submits.values()) == 1
    assert job.state is ExecutionState.SUCCEEDED


async def _fail_attempts(connection: AsyncConnection, world: World) -> None:
    # As if the event had already failed GENERATION_MAX_ATTEMPTS times.
    await connection.execute(
        text("SELECT set_config('app.tenant_id', :t, true)"), {"t": str(world.a.tenant_id)}
    )
    await connection.execute(
        text("UPDATE outbox_events SET failed_attempts = :n"),
        {"n": get_settings().generation_max_attempts},
    )


async def test_event_past_attempt_cap_is_given_up(
    sessions: Sessions, job_id: UUID, world: World, connection: AsyncConnection
) -> None:
    await _fail_attempts(connection, world)

    await _run(sessions, SimulatedImageProvider(), FakeSink())

    job, reservation = await _load(sessions, world, job_id)
    event = await _event(connection)
    assert (job.state, job.failure_code) == (ExecutionState.FAILED, "ATTEMPTS_EXHAUSTED")
    assert reservation is ReservationState.RELEASED
    assert event.processed_at is not None
    assert event.last_error_code == "ATTEMPTS_EXHAUSTED"


async def test_attempt_cap_is_the_jobs_own_after_the_setting_changes(
    sessions: Sessions, job_id: UUID, world: World, connection: AsyncConnection
) -> None:
    # The cap is fixed when the job is accepted; raising the setting later doesn't extend it.
    accepted_cap = get_settings().generation_max_attempts
    await _fail_attempts(connection, world)
    raised = get_settings().model_copy(update={"generation_max_attempts": accepted_cap + 5})

    await run_once(sessions, {"simulator": SimulatedImageProvider()}, FakeSink(), raised)

    job, _ = await _load(sessions, world, job_id)
    assert job.max_attempts == accepted_cap
    assert (job.state, job.failure_code) == (ExecutionState.FAILED, "ATTEMPTS_EXHAUSTED")


async def test_no_handler_cap_is_the_jobs_own_after_the_setting_changes(
    sessions: Sessions, job_id: UUID, world: World, connection: AsyncConnection
) -> None:
    accepted_cap = get_settings().generation_max_attempts
    lowered = get_settings().model_copy(update={"generation_max_attempts": 1})
    no_kinds = {"job.run": JobRunHandler({})}

    await run_once(sessions, {}, FakeSink(), lowered, event_handlers=no_kinds)

    job, _ = await _load(sessions, world, job_id)
    event = await _event(connection)
    assert job.max_attempts == accepted_cap > 1
    assert event.processed_at is None
    assert job.state is ExecutionState.QUEUED


async def test_polls_of_a_long_generation_never_count_as_failures(
    sessions: Sessions, job_id: UUID, world: World, connection: AsyncConnection
) -> None:
    provider = ScriptedProvider()
    polls = get_settings().generation_max_attempts + 3
    provider.pending_polls = polls

    await _run(sessions, provider, FakeSink())
    for _ in range(polls):
        await _requeue(connection, world)
        await _run(sessions, provider, FakeSink())

    job, _ = await _load(sessions, world, job_id)
    event = await _event(connection)
    assert job.state is ExecutionState.SUCCEEDED
    assert event.attempts == polls + 1
    assert event.failed_attempts == 0


async def test_event_without_a_handler_is_given_up_after_the_cap(
    sessions: Sessions, job_id: UUID, world: World, connection: AsyncConnection
) -> None:
    settings = get_settings()

    no_kinds = {"job.run": JobRunHandler({})}
    for _ in range(settings.generation_max_attempts):
        assert await run_once(sessions, {}, FakeSink(), settings, event_handlers=no_kinds) == 1
        await connection.execute(text("UPDATE outbox_events SET available_at = clock_timestamp()"))

    event = await _event(connection)
    job, reservation = await _load(sessions, world, job_id)
    assert (event.last_error_code, event.failed_attempts) == (
        "NO_HANDLER",
        settings.generation_max_attempts,
    )
    assert event.processed_at is not None
    assert await run_once(sessions, {}, FakeSink(), settings, event_handlers=no_kinds) == 0
    # It never started, so it fails without billing and frees its slot.
    assert (job.state, job.failure_code) == (ExecutionState.FAILED, "NO_HANDLER")
    assert reservation is ReservationState.RELEASED


async def test_completed_output_never_stored_commits_the_credits_past_the_cap(
    sessions: Sessions, job_id: UUID, world: World, connection: AsyncConnection
) -> None:
    reserved, committed = await _spend(connection)
    provider = _priced("0.084")
    provider.fetch_error = ProviderUnavailableError("Simulated storage outage.")
    await _run(sessions, provider, FakeSink())
    fetching, _ = await _load(sessions, world, job_id)
    await _fail_attempts(connection, world)
    await _requeue(connection, world)

    await _run(sessions, provider, FakeSink())

    job, reservation = await _load(sessions, world, job_id)
    assert (fetching.state, fetching.stage) == (
        ExecutionState.WAITING_PROVIDER,
        JobStage.FETCHING_OUTPUT,
    )
    assert (job.state, job.failure_code) == (ExecutionState.FAILED, "OUTPUT_UNAVAILABLE")
    assert reservation is ReservationState.COMMITTED
    assert await _spend(connection) == (reserved, committed + 84_000)
    assert await _awaiting_review(connection) == []


async def _awaiting_review(connection: AsyncConnection) -> list[tuple[UUID, UUID]]:
    # Lists across tenants, so it needs a role that reads tenants (the script uses the owner).
    async with app_session(connection) as db:
        return [(item.tenant_id, item.job_id) for item in await awaiting_review_details(db)]


async def test_unbilled_unknown_job_past_the_cap_is_listed_for_review(
    sessions: Sessions,
    job_id: UUID,
    world: World,
    connection: AsyncConnection,
    caplog: pytest.LogCaptureFixture,
) -> None:
    provider = ScriptedProvider()
    provider.submit_errors = [ProviderOutcomeUnknownError("Simulated lost response.")]
    await _run(sessions, provider, FakeSink())
    still_reconciling = await _awaiting_review(connection)
    await _fail_attempts(connection, world)
    await _requeue(connection, world)

    await _run(sessions, provider, FakeSink())

    job, reservation = await _load(sessions, world, job_id)
    event = await _event(connection)
    assert still_reconciling == []
    assert job.state is ExecutionState.UNKNOWN
    assert reservation is ReservationState.HELD
    assert (event.processed_at is not None, event.last_error_code) == (True, "ATTEMPTS_EXHAUSTED")
    assert await _awaiting_review(connection) == [(world.a.tenant_id, job_id)]
    # Given up: no worker leases it again.
    assert await _run(sessions, provider, FakeSink()) == 0
    [stuck] = [r for r in caplog.records if "stuck in UNKNOWN" in r.getMessage()]
    assert stuck.levelname == "ERROR"
    assert f"job={job_id} tenant={world.a.tenant_id}" in stuck.getMessage()
    assert stuck.getMessage().endswith("reason=ATTEMPTS_EXHAUSTED")


async def test_maybe_submitted_job_past_its_deadline_is_parked_unknown_and_logged_as_an_error(
    sessions: Sessions,
    job_id: UUID,
    world: World,
    connection: AsyncConnection,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # The worker died during the submit call: the provider may have the request, but no
    # request id was recorded, so the deadline still applies (an accepted job keeps polling).
    provider = ScriptedProvider()
    provider.submit_errors = [RuntimeError("worker died during the call")]
    await _run(sessions, provider, FakeSink())
    crashed, _ = await _load(sessions, world, job_id)
    await _expire_leases(connection, world)
    later = datetime.now(UTC) + timedelta(days=2)

    await run_once(sessions, {"simulator": provider}, FakeSink(), get_settings(), now=later)

    job, reservation = await _load(sessions, world, job_id)
    assert (crashed.state, crashed.stage) == (ExecutionState.RUNNING, JobStage.SUBMITTING)
    assert (job.state, job.failure_code) == (ExecutionState.UNKNOWN, "DEADLINE_EXCEEDED")
    # The provider may still bill it, so the credits stay held.
    assert reservation is ReservationState.HELD
    assert sum(provider.submits.values()) == 1
    [stuck] = [r for r in caplog.records if "stuck in UNKNOWN" in r.getMessage()]
    assert stuck.levelname == "ERROR"
    assert (
        f"job={job_id} tenant={world.a.tenant_id} provider_request=None"
        f" stage=submitting reason=DEADLINE_EXCEEDED"
    ) in stuck.getMessage()


async def test_model_change_before_submit_fails_without_sending(
    sessions: Sessions, job_id: UUID, world: World
) -> None:
    provider = ScriptedProvider()
    provider.model = "simulated-image-v2"

    await _run(sessions, provider, FakeSink())

    job, reservation = await _load(sessions, world, job_id)
    assert (job.state, job.failure_code) == (ExecutionState.FAILED, "MODEL_CHANGED")
    assert reservation is ReservationState.RELEASED
    assert provider.estimates == 0
    assert not provider.submits


class RecordingHandler:
    # A subscriber such as NRC-7's image check: records what it is given.

    def __init__(self) -> None:
        self.handled: list[LeasedEvent] = []

    async def handle(self, db: AsyncSession, event: LeasedEvent, step: Step) -> float | None:
        await step.heartbeat(db)
        self.handled.append(event)
        return None

    async def give_up(self, db: AsyncSession, event: LeasedEvent, code: str) -> None:
        raise AssertionError("not expected")


async def test_a_handler_and_its_job_class_are_all_it_takes_to_receive_an_event_type(
    sessions: Sessions,
    job_id: UUID,
    world: World,
    connection: AsyncConnection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sink, settings = FakeSink(), get_settings()
    await _run(sessions, SimulatedImageProvider(), sink)
    checker = RecordingHandler()
    subscribed = {**EVENT_HANDLERS, "asset.generated": checker}
    # Without a job class nothing would cap the new type, so the worker refuses it (NRC-6).
    with pytest.raises(WorkerConfigError, match=r"without a job class: asset\.generated"):
        await run_once(sessions, {}, sink, settings, event_handlers=subscribed)
    monkeypatch.setattr(
        job_classes,
        "EVENT_CLASSES",
        {**job_classes.EVENT_CLASSES, "asset.generated": job_classes.JobClass.VALIDATION},
    )

    without = await run_once(sessions, {"simulator": SimulatedImageProvider()}, sink, settings)
    leased = await run_once(
        sessions,
        {"simulator": SimulatedImageProvider()},
        sink,
        settings,
        event_handlers=subscribed,
    )

    assert (without, leased) == (0, 1)
    [event] = checker.handled
    assert (event.event_type, event.job_id, event.tenant_id) == (
        "asset.generated",
        job_id,
        world.a.tenant_id,
    )
    assert event.payload["event_version"] == 1
    assert event.payload["asset_id"] == str(sink.stored[0])
    processed = await connection.scalar(
        text("SELECT processed_at FROM outbox_events WHERE event_type = 'asset.generated'")
    )
    assert processed is not None


async def test_jobs_parked_without_storage_do_not_block_new_jobs(
    sessions: Sessions, client: httpx.AsyncClient, auth: AuthHeaders, world: World
) -> None:
    creative_id = await _creative(client, auth, world.a, sessions)
    for _ in range(get_settings().generation_max_active_jobs_per_tenant):
        assert (await _post_job(client, auth, world, creative_id)).status_code == 202
        # No sink until NRC-3: completed jobs park at the provider result.
        await run_once(sessions, {"simulator": SimulatedImageProvider()}, None, get_settings())

    third = await _post_job(client, auth, world, creative_id)

    assert third.status_code == 202


def test_lease_owner_is_unique_even_with_the_same_host_and_pid(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Two containers can both be "worker" with PID 1.
    monkeypatch.setattr(socket, "gethostname", lambda: "worker")
    monkeypatch.setattr(os, "getpid", lambda: 1)

    first, second = process_owner(), process_owner()

    assert re.fullmatch(r"worker:1:[0-9a-f]{8}", first)
    assert first != second


def test_default_owner_is_this_process_with_a_random_suffix() -> None:
    host, pid, suffix = DEFAULT_OWNER.rsplit(":", 2)

    assert (host, pid) == (socket.gethostname(), str(os.getpid()))
    assert re.fullmatch(r"[0-9a-f]{8}", suffix)


def test_http_timeout_must_be_below_the_lease() -> None:
    settings = get_settings().model_copy(
        update={"worker_lease_seconds": 5, "http_timeout_seconds": 5}
    )

    with pytest.raises(WorkerConfigError, match="HTTP_TIMEOUT_SECONDS"):
        build_providers(settings)


def _live(**overrides: object) -> Settings:
    return get_settings().model_copy(update={"generation_mode": "live", **overrides})


def test_live_mode_without_keys_refuses_to_start() -> None:
    settings = _live(higgsfield_api_key=None, higgsfield_model=None, higgsfield_output_hosts=())

    with pytest.raises(WorkerConfigError, match="HIGGSFIELD_API_KEY") as refused:
        build_providers(settings)

    assert "HIGGSFIELD_MODEL, HIGGSFIELD_OUTPUT_HOSTS" in str(refused.value)


async def test_live_mode_with_complete_settings_starts_now_the_gate_is_real() -> None:
    # NRC-7 replaced the stub gate (VALIDATION_GATE_IS_STUB is False), so complete live settings
    # build the Higgsfield provider instead of being refused. Nothing is sent to Higgsfield.
    settings = _live(
        higgsfield_api_key=SecretStr("test-id:test-secret"),
        higgsfield_model=PROBED_MODEL,
        higgsfield_output_hosts=("images.example.test",),
    )

    providers = build_providers(settings)
    try:
        # Every pinned model gets one, enabled or not (jobs accepted earlier still need theirs).
        assert sorted(providers) == sorted(
            provider_key(HIGGSFIELD_NAME, model) for model in (*PINNED_MODELS, *PINNED_VIDEO_MODELS)
        )
        assert isinstance(
            providers[provider_key(HIGGSFIELD_NAME, PROBED_MODEL)], HiggsfieldProvider
        )
    finally:
        await connector.close_providers(providers)


def test_live_mode_with_a_simulated_judge_refuses_to_start() -> None:
    # Paid generation must never open on a PASS the simulated judge gave.
    settings = _live(
        app_env="local",
        validation_model_mode="simulator",
        higgsfield_api_key=SecretStr("test-id:test-secret"),
        higgsfield_model=PROBED_MODEL,
        higgsfield_output_hosts=("images.example.test",),
    )

    with pytest.raises(WorkerConfigError, match=r"refused: VALIDATION_MODEL_MODE=simulator"):
        build_providers(settings)


def test_live_mode_with_an_unprobed_model_refuses_to_start() -> None:
    # Otherwise every job is estimated and reserved before submit refuses the model.
    settings = _live(
        higgsfield_api_key=SecretStr("test-id:test-secret"),
        higgsfield_model="test/unprobed-model",
        higgsfield_output_hosts=("images.example.test",),
    )

    with pytest.raises(
        WorkerConfigError,
        match=r"refused: not in PINNED_MODELS \(probe them first\): test/unprobed-model",
    ):
        build_providers(settings)


@pytest.mark.parametrize("value", ["no-separator-value", ":only-secret", "only-id:", ""])
def test_malformed_api_key_is_rejected_without_echoing_it(value: str) -> None:
    settings = _live(higgsfield_api_key=SecretStr(value) if value else None)

    with pytest.raises(ValueError, match="HIGGSFIELD_API_KEY") as rejected:
        higgsfield_credentials(settings)

    assert not value or value not in str(rejected.value)


def test_api_key_splits_on_first_colon() -> None:
    key_id, key_secret = higgsfield_credentials(_live(higgsfield_api_key=SecretStr("id-1:se:cret")))

    assert (key_id.get_secret_value(), key_secret.get_secret_value()) == ("id-1", "se:cret")


async def test_spend_past_the_global_budget_fails_before_submitting(
    sessions: Sessions, job_id: UUID, world: World, connection: AsyncConnection
) -> None:
    budget = int(get_settings().generation_global_budget_usd * 1_000_000)
    # Earlier generations have used all but $0.05 of the budget.
    await as_role(connection, WORKER_ROLE)
    await connection.execute(
        text("UPDATE provider_spend SET committed_usd_micros = :c WHERE provider = 'simulator'"),
        {"c": budget - 50_000},
    )
    before = await _spend(connection)
    provider = _priced("0.084")

    await _run(sessions, provider, FakeSink())

    job, reservation = await _load(sessions, world, job_id)
    assert (job.state, job.failure_code) == (ExecutionState.FAILED, "BUDGET_EXHAUSTED")
    assert job.provider_spend_state is None
    assert reservation is ReservationState.RELEASED
    assert not provider.submits
    assert await _spend(connection) == before
    assert (await _event(connection)).processed_at is not None


async def _allocate(connection: AsyncConnection, world: World, usd_micros: int) -> None:
    # Tenant A's administrator caps this month's spend (NRC-43); set after the job was admitted.
    async with as_tenant_owner(connection, world.a.tenant_id):
        await connection.execute(
            insert(TenantAllocation).values(
                tenant_id=world.a.tenant_id,
                provider="simulator",
                period=AllocationPeriod.MONTH,
                amount_usd_micros=usd_micros,
                set_by="admin-a",
            )
        )


async def test_a_job_above_the_tenant_allocation_fails_before_submitting(
    sessions: Sessions, job_id: UUID, world: World, connection: AsyncConnection
) -> None:
    # One micro-dollar short of the $0.084 estimate.
    await _allocate(connection, world, 83_999)
    before = await _spend(connection)
    provider = _priced("0.084")

    await _run(sessions, provider, FakeSink())

    job, reservation = await _load(sessions, world, job_id)
    assert (job.state, job.failure_code) == (ExecutionState.FAILED, "ALLOCATION_EXHAUSTED")
    assert job.provider_spend_state is None
    assert reservation is ReservationState.RELEASED
    assert not provider.submits
    assert await _spend(connection) == before


async def test_a_job_exactly_at_the_tenant_allocation_is_sent(
    sessions: Sessions, job_id: UUID, world: World, connection: AsyncConnection
) -> None:
    await _allocate(connection, world, 84_000)
    provider = _priced("0.084")

    await _run(sessions, provider, FakeSink())

    job, _ = await _load(sessions, world, job_id)
    assert job.state is ExecutionState.SUCCEEDED
    assert len(provider.submits) == 1


async def test_a_job_created_last_month_is_checked_against_last_months_allocation(
    sessions: Sessions, job_id: UUID, world: World, connection: AsyncConnection
) -> None:
    # Created a second before this month began and reserved now: it counts in last month, so
    # last month's use decides. That month already billed $0.000001 of the $0.084 allocation.
    start = allocations.month_start(datetime.now(UTC))
    await _allocate(connection, world, 84_000)
    async with as_tenant_owner(connection, world.a.tenant_id):
        await connection.execute(
            update(Job).where(Job.id == job_id).values(created_at=start - timedelta(seconds=1))
        )
        # A billed job of last month on the same draft.
        source = (await connection.execute(select(Job).where(Job.id == job_id))).one()
        await connection.execute(
            insert(Job).values(
                id=uuid4(),
                tenant_id=world.a.tenant_id,
                kind=source.kind,
                creative_id=source.creative_id,
                creative_version=source.creative_version,
                study_snapshot_id=source.study_snapshot_id,
                study_snapshot_version=source.study_snapshot_version,
                state=ExecutionState.SUCCEEDED,
                attempt_count=0,
                max_attempts=3,
                deadline_at=start,
                provider="simulator",
                model=source.model,
                created_by="creator-a",
                created_at=start - timedelta(days=1),
                updated_at=start - timedelta(days=1),
                provider_spend_state=SpendState.COMMITTED,
                provider_cost_estimate_usd_micros=1,
            )
        )
    provider = _priced("0.084")

    await _run(sessions, provider, FakeSink())

    job, _ = await _load(sessions, world, job_id)
    assert (job.state, job.failure_code) == (ExecutionState.FAILED, "ALLOCATION_EXHAUSTED")
    assert not provider.submits


async def test_a_job_holding_its_reservation_is_not_counted_against_itself(
    sessions: Sessions, job_id: UUID, world: World, connection: AsyncConnection
) -> None:
    # A retry before the provider accepted it: the job already holds its $0.084, which is all
    # of the allocation. Counting it again would refuse its own resend.
    await _allocate(connection, world, 84_000)
    async with sessions() as db:
        await bind_tenant(db, world.a.tenant_id)
        await db.execute(
            update(Job)
            .where(Job.id == job_id)
            .values(
                provider_spend_state=SpendState.RESERVED, provider_cost_estimate_usd_micros=84_000
            )
        )
        await db.commit()

    async with sessions() as db:
        await bind_tenant(db, world.a.tenant_id)
        admitted = await allocations.admits(
            db, world.a.tenant_id, job_id, "simulator", 84_000, datetime.now(UTC)
        )
        another = await allocations.admits(
            db, world.a.tenant_id, uuid4(), "simulator", 1, datetime.now(UTC)
        )

    assert (admitted, another) == (True, False)


async def test_completed_generation_commits_its_estimate_once(
    sessions: Sessions, job_id: UUID, world: World, connection: AsyncConnection
) -> None:
    reserved, committed = await _spend(connection)

    await _run(sessions, _priced("0.084"), FakeSink())
    await _requeue(connection, world)
    await _run(sessions, _priced("0.084"), FakeSink())

    job, _ = await _load(sessions, world, job_id)
    assert job.state is ExecutionState.SUCCEEDED
    assert job.provider_spend_state is SpendState.COMMITTED
    assert job.provider_cost_actual_usd_micros is None
    assert await _spend(connection) == (reserved, committed + 84_000)


async def test_actual_cost_is_stored_and_committed_instead_of_the_estimate(
    sessions: Sessions,
    job_id: UUID,
    world: World,
    connection: AsyncConnection,
    caplog: pytest.LogCaptureFixture,
) -> None:
    reserved, committed = await _spend(connection)
    provider = _priced("0.084")
    provider.actual_cost_usd = Decimal("0.08")

    await _run(sessions, provider, FakeSink())

    job, _ = await _load(sessions, world, job_id)
    assert job.state is ExecutionState.SUCCEEDED
    assert job.provider_cost_actual_usd_micros == 80_000
    assert await _spend(connection) == (reserved, committed + 80_000)
    assert (
        f"provider cost job={job_id} provider_request={job.provider_request_id}"
        f" model=simulated-image-v1 estimate_usd_micros=84000 actual_usd_micros=80000"
    ) in caplog.text


async def test_provider_failure_releases_the_reservation(
    sessions: Sessions, job_id: UUID, world: World, connection: AsyncConnection
) -> None:
    before = await _spend(connection)
    provider = SimulatedImageProvider(SimulatorScenario.PROVIDER_FAILED, cost_usd=Decimal("0.084"))

    await _run(sessions, provider, FakeSink())

    job, _ = await _load(sessions, world, job_id)
    assert job.state is ExecutionState.FAILED
    assert job.provider_spend_state is SpendState.RELEASED
    assert await _spend(connection) == before


async def test_unknown_outcome_keeps_the_reservation_until_reconciled(
    sessions: Sessions, job_id: UUID, world: World, connection: AsyncConnection
) -> None:
    reserved, committed = await _spend(connection)
    provider = SimulatedImageProvider(
        SimulatorScenario.TIMEOUT_AFTER_ACCEPT, cost_usd=Decimal("0.084")
    )

    await _run(sessions, provider, FakeSink())
    unknown, _ = await _load(sessions, world, job_id)
    held = await _spend(connection)
    await _requeue(connection, world)
    await _run(sessions, provider, FakeSink())

    job, _ = await _load(sessions, world, job_id)
    assert (unknown.state, unknown.provider_spend_state) == (
        ExecutionState.UNKNOWN,
        SpendState.RESERVED,
    )
    assert held == (reserved + 84_000, committed)
    assert job.state is ExecutionState.SUCCEEDED
    assert await _spend(connection) == (reserved, committed + 84_000)


async def test_retry_before_acceptance_keeps_one_reservation(
    sessions: Sessions, job_id: UUID, world: World, connection: AsyncConnection
) -> None:
    reserved, committed = await _spend(connection)
    provider = _priced("0.084")
    provider.submit_errors = [ProviderRateLimitedError("Simulated rate limit.")]

    await _run(sessions, provider, FakeSink())
    waiting = await _spend(connection)
    await _requeue(connection, world)
    await _run(sessions, provider, FakeSink())

    job, _ = await _load(sessions, world, job_id)
    assert waiting == (reserved + 84_000, committed)
    assert job.state is ExecutionState.SUCCEEDED
    assert await _spend(connection) == (reserved, committed + 84_000)


async def test_asset_is_rolled_back_when_the_job_is_already_terminal(
    sessions: Sessions, job_id: UUID, world: World, connection: AsyncConnection
) -> None:
    provider, sink = ScriptedProvider(), FakeSink()

    async def finished_elsewhere() -> None:
        # E.g. an operator or a racing webhook finished the job while the image was fetched.
        await connection.execute(text("UPDATE jobs SET state = 'CANCELLED'"))

    provider.before_fetch = finished_elsewhere

    await _run(sessions, provider, sink)

    job, _ = await _load(sessions, world, job_id)
    assets = await connection.scalar(text("SELECT count(*) FROM assets"))
    handoffs = await connection.scalar(
        text("SELECT count(*) FROM outbox_events WHERE event_type = 'asset.generated'")
    )
    assert len(sink.stored) == 1
    assert (job.state, job.result_asset_id) == (ExecutionState.CANCELLED, None)
    assert assets == 0
    assert handoffs == 0
    assert (await _event(connection)).processed_at is not None


@pytest.mark.parametrize("field", ["creative_id", "creative_version"])
async def test_asset_must_record_its_jobs_creative_version(
    sessions: Sessions, job_id: UUID, world: World, field: str
) -> None:
    async with sessions() as db:
        await bind_tenant(db, world.a.tenant_id)
        job = await db.get(Job, job_id)
        # A creative's job (a validation-only job has no creative version).
        assert job is not None
        assert job.creative_version is not None
        lineage: dict[str, object] = {
            "creative_id": job.creative_id,
            "creative_version": job.creative_version,
        }
        lineage[field] = uuid4() if field == "creative_id" else job.creative_version + 1
        db.add(
            Asset(
                tenant_id=job.tenant_id,
                job_id=job.id,
                origin="generated",
                bucket="fake",
                s3_key="fake/lineage.png",
                mime_type="image/png",
                width_px=1,
                height_px=1,
                size_bytes=1,
                checksum_sha256="0" * 64,
                created_by=job.created_by,
                **lineage,
            )
        )
        with pytest.raises(IntegrityError, match="foreign key"):
            await db.flush()


@pytest.mark.parametrize(("attempt", "ceiling"), [(1, 3.0), (2, 6.0), (3, 10.0), (9, 10.0)])
def test_backoff_doubles_from_the_base_up_to_the_configured_max(
    attempt: int, ceiling: float
) -> None:
    settings = get_settings().model_copy(
        update={"worker_backoff_base_seconds": 3.0, "worker_backoff_max_seconds": 10.0}
    )

    delays = [backoff_seconds(attempt, settings) for _ in range(50)]

    assert all(ceiling / 2 <= delay <= ceiling for delay in delays)


def test_every_unsuccessful_provider_status_has_a_failure_code() -> None:
    unsuccessful = TERMINAL_PROVIDER_STATUSES - {ProviderJobStatus.COMPLETED}

    assert PROVIDER_STATUS_FAILURE_CODES.keys() == unsuccessful
    assert PROVIDER_STATUS_FAILURE_CODES[ProviderJobStatus.CANCELED] == "PROVIDER_CANCELED"
