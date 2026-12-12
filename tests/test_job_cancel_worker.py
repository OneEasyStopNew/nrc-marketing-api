# Job cancellation, worker side (NRC-6): what the connector worker does with CANCEL_REQUESTED.
#
# A job the provider never got ends CANCELLED with everything released. A job the provider
# accepted is only polled for its outcome: a late result is recorded (cost, credits committed if
# billed) but never fetched or stored. A job that may have been sent but has no request id is
# never resent: it ends CANCELLED with its credits held for an operator. Images are SIMULATED.

from datetime import timedelta
from decimal import Decimal
from uuid import UUID

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.core.config import get_settings
from app.models.enums import ExecutionState, JobStage
from app.models.jobs import ReservationState, SpendState
from app.services.jobs import awaiting_review_details
from app.services.providers.base import (
    HIGGSFIELD_NAME,
    ImageProvider,
    ProviderConfigError,
    ProviderJobStatus,
    ProviderOutcomeUnknownError,
    ProviderRejectedError,
    ProviderUnavailableError,
    StatusResult,
)
from app.services.providers.pinned_models import PINNED_MODELS
from app.services.providers.simulator import SimulatorScenario
from app.workers.connector import provider_key, run_once
from tests.conftest import (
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
    live_provider_keys,
)
from tests.ledger import assert_ledger_consistent

# Under the $0.09 per-image cap (NRC-10), so jobs reach submit.
ESTIMATE_MICROS = 84_000
ACTUAL_MICROS = 81_000


@pytest.fixture
async def job_id(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, sessions: Sessions
) -> UUID:
    creative_id = await _creative(client, auth, world.a, sessions)
    response = await _post_job(client, auth, world, creative_id)
    assert response.status_code == 202
    return UUID(response.json()["job_id"])


def _priced() -> ScriptedProvider:
    # A price, so a wrong charge or release would show in provider_spend.
    provider = ScriptedProvider()
    provider.cost_usd = Decimal("0.084")
    return provider


async def _run(sessions: Sessions, provider: ScriptedProvider, sink: FakeSink) -> int:
    return await run_once(sessions, {"simulator": provider}, sink, get_settings())


async def _cancel(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, job_id: UUID
) -> httpx.Response:
    return await client.post(
        f"/v1/marketing/jobs/{job_id}/cancel", headers=auth("creator-a", world.a.tenant_id)
    )


async def _awaiting_review(connection: AsyncConnection) -> list[tuple[UUID, UUID]]:
    # Lists across tenants, so it needs a role that reads tenants (the script uses the owner).
    async with app_session(connection) as db:
        return [(item.tenant_id, item.job_id) for item in await awaiting_review_details(db)]


async def _accepted(
    sessions: Sessions, provider: ScriptedProvider, sink: FakeSink, world: World, job_id: UUID
) -> None:
    # Submitted and accepted; the first status check still reports it in progress.
    provider.pending_polls = 1
    await _run(sessions, provider, sink)
    job, _ = await _load(sessions, world, job_id)
    assert job.state is ExecutionState.WAITING_PROVIDER
    assert job.provider_request_id is not None


class _QueuedProvider(ScriptedProvider):
    # The provider still has the request queued until it is asked to cancel it.

    def __init__(self, *, accepts_cancel: bool = True) -> None:
        super().__init__()
        self.accepts_cancel = accepts_cancel
        self.cancels: list[str] = []
        self.queued = True
        self.canceled = False

    async def get_status(self, provider_request_id: str) -> StatusResult:
        if self.canceled:
            return StatusResult(provider_request_id, ProviderJobStatus.CANCELED)
        if self.queued:
            return StatusResult(provider_request_id, ProviderJobStatus.QUEUED)
        return await super().get_status(provider_request_id)

    async def cancel(self, provider_request_id: str) -> None:
        self.cancels.append(provider_request_id)
        if not self.accepts_cancel:
            # Higgsfield answers 400 once the request has started.
            raise ProviderRejectedError("Higgsfield rejected the request (HTTP 400)")
        self.canceled = True


async def test_a_queued_image_is_cancelled_at_the_provider_and_its_credits_are_released(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    sessions: Sessions,
    connection: AsyncConnection,
    job_id: UUID,
) -> None:
    spend_before = await _spend(connection)
    provider, sink = _QueuedProvider(), FakeSink()
    provider.cost_usd = Decimal("0.084")
    await _accepted_queued(sessions, provider, sink, world, job_id)
    assert (await _cancel(client, auth, world, job_id)).status_code == 202

    await _run(sessions, provider, sink)
    await _requeue(connection, world)
    await _run(sessions, provider, sink)

    job, reservation = await _load(sessions, world, job_id)
    assert provider.cancels == [job.provider_request_id]
    assert (job.state, job.failure_code) == (ExecutionState.CANCELLED, "CANCELLED")
    assert reservation is ReservationState.RELEASED
    assert sink.stored == []
    await assert_ledger_consistent(connection, world.a.tenant_id, job_id, spend_before=spend_before)


async def test_a_refused_provider_cancel_leaves_the_image_job_settling_by_its_status(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    sessions: Sessions,
    connection: AsyncConnection,
    job_id: UUID,
) -> None:
    spend_before = await _spend(connection)
    provider, sink = _QueuedProvider(accepts_cancel=False), FakeSink()
    provider.cost_usd = Decimal("0.084")
    await _accepted_queued(sessions, provider, sink, world, job_id)
    await _cancel(client, auth, world, job_id)

    await _run(sessions, provider, sink)
    job, _ = await _load(sessions, world, job_id)
    # The 400 changes nothing: the job keeps polling, it is not failed or released.
    assert job.state is ExecutionState.CANCEL_REQUESTED
    assert len(provider.cancels) == 1

    provider.queued = False
    await _requeue(connection, world)
    await _run(sessions, provider, sink)

    job, reservation = await _load(sessions, world, job_id)
    assert (job.state, job.failure_code) == (ExecutionState.CANCELLED, "CANCELLED_AFTER_COMPLETION")
    assert reservation is ReservationState.COMMITTED
    assert sink.stored == []
    await assert_ledger_consistent(connection, world.a.tenant_id, job_id, spend_before=spend_before)


async def _accepted_queued(
    sessions: Sessions, provider: _QueuedProvider, sink: FakeSink, world: World, job_id: UUID
) -> None:
    await _run(sessions, provider, sink)
    job, _ = await _load(sessions, world, job_id)
    assert job.state is ExecutionState.WAITING_PROVIDER
    assert job.provider_request_id is not None


async def test_queued_job_is_cancelled_without_any_provider_call(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    sessions: Sessions,
    connection: AsyncConnection,
    job_id: UUID,
) -> None:
    spend_before = await _spend(connection)
    provider, sink = _priced(), FakeSink()

    assert (await _cancel(client, auth, world, job_id)).status_code == 202
    await _run(sessions, provider, sink)

    job, reservation = await _load(sessions, world, job_id)
    assert job.state is ExecutionState.CANCELLED
    assert job.failure_code == "CANCELLED"
    assert job.completed_at is not None
    assert reservation is ReservationState.RELEASED
    assert (provider.estimates, sum(provider.submits.values())) == (0, 0)
    assert (await _event(connection)).processed_at is not None
    await assert_ledger_consistent(connection, world.a.tenant_id, job_id, spend_before=spend_before)


async def test_late_completion_after_cancel_is_billed_but_never_fetched_or_stored(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    sessions: Sessions,
    connection: AsyncConnection,
    job_id: UUID,
) -> None:
    spend_before = await _spend(connection)
    provider, sink = _priced(), FakeSink()
    provider.actual_cost_usd = Decimal("0.081")
    await _accepted(sessions, provider, sink, world, job_id)

    assert (await _cancel(client, auth, world, job_id)).status_code == 202
    await _run(sessions, provider, sink)

    job, reservation = await _load(sessions, world, job_id)
    assert job.state is ExecutionState.CANCELLED
    assert job.failure_code == "CANCELLED_AFTER_COMPLETION"
    assert job.failure_message == (
        "The job was cancelled after the provider produced and billed an image; it was not kept."
    )
    assert job.provider_cost_actual_usd_micros == ACTUAL_MICROS
    assert reservation is ReservationState.COMMITTED
    assert job.provider_spend_state is SpendState.COMMITTED
    assert sink.stored == []
    assert sum(provider.submits.values()) == 1
    await assert_ledger_consistent(connection, world.a.tenant_id, job_id, spend_before=spend_before)


async def test_cancelled_job_keeps_polling_while_the_provider_is_still_running(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    sessions: Sessions,
    connection: AsyncConnection,
    job_id: UUID,
) -> None:
    spend_before = await _spend(connection)
    provider, sink = _priced(), FakeSink()
    await _accepted(sessions, provider, sink, world, job_id)
    await _cancel(client, auth, world, job_id)
    provider.pending_polls = 1

    await _run(sessions, provider, sink)

    job, reservation = await _load(sessions, world, job_id)
    assert job.state is ExecutionState.CANCEL_REQUESTED
    assert reservation is ReservationState.RESERVED
    assert (await _event(connection)).processed_at is None
    await assert_ledger_consistent(connection, world.a.tenant_id, job_id, spend_before=spend_before)

    # The provider then reports a failed generation: nothing was billed.
    provider.scenario = SimulatorScenario.PROVIDER_FAILED
    await _requeue(connection, world)
    await _run(sessions, provider, sink)

    job, reservation = await _load(sessions, world, job_id)
    assert job.state is ExecutionState.CANCELLED
    assert job.failure_code == "CANCELLED"
    assert job.failure_message == "The job was cancelled before the provider produced an image."
    assert reservation is ReservationState.RELEASED
    assert sink.stored == []
    await assert_ledger_consistent(connection, world.a.tenant_id, job_id, spend_before=spend_before)


async def test_cancelled_job_still_running_past_grace_ends_with_credits_held_for_an_operator(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    sessions: Sessions,
    connection: AsyncConnection,
    job_id: UUID,
) -> None:
    spend_before = await _spend(connection)
    provider, sink = _priced(), FakeSink()
    await _accepted(sessions, provider, sink, world, job_id)
    await _cancel(client, auth, world, job_id)
    job, _ = await _load(sessions, world, job_id)
    settings = get_settings()
    later = job.deadline_at + timedelta(seconds=settings.generation_accepted_grace_seconds)
    provider.pending_polls = 1

    await run_once(sessions, {"simulator": provider}, sink, settings, now=later)

    job, reservation = await _load(sessions, world, job_id)
    assert job.state is ExecutionState.CANCELLED
    assert job.failure_code == "CANCELLED_OUTCOME_UNKNOWN"
    assert reservation is ReservationState.HELD
    assert job.provider_spend_state is SpendState.RESERVED
    assert (world.a.tenant_id, job_id) in await _awaiting_review(connection)
    await assert_ledger_consistent(connection, world.a.tenant_id, job_id, spend_before=spend_before)


async def test_unknown_job_is_cancelled_with_credits_held_and_never_resent(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    sessions: Sessions,
    connection: AsyncConnection,
    job_id: UUID,
) -> None:
    spend_before = await _spend(connection)
    provider, sink = _priced(), FakeSink()
    provider.submit_errors = [ProviderOutcomeUnknownError("Simulated lost response.")]
    await _run(sessions, provider, sink)
    job, _ = await _load(sessions, world, job_id)
    assert (job.state, job.provider_request_id) == (ExecutionState.UNKNOWN, None)

    assert (await _cancel(client, auth, world, job_id)).status_code == 202
    await _requeue(connection, world)
    await _run(sessions, provider, sink)

    job, reservation = await _load(sessions, world, job_id)
    assert job.state is ExecutionState.CANCELLED
    assert job.failure_code == "CANCELLED_OUTCOME_UNKNOWN"
    assert reservation is ReservationState.HELD
    assert job.provider_spend_state is SpendState.RESERVED
    # The same-key resend would bill a generation the user cancelled if the provider never got it.
    assert sum(provider.submits.values()) == 1
    assert (world.a.tenant_id, job_id) in await _awaiting_review(connection)
    await assert_ledger_consistent(connection, world.a.tenant_id, job_id, spend_before=spend_before)


# The two mid-step tests below cancel through the real POST /cancel on the shared test
# connection, for the ledger checks; tests/test_job_cancel_races.py runs the same cancels on
# committed data with separate connections, where the row-lock order really applies.


async def test_cancel_landing_during_submit_keeps_the_request_id_and_records_the_outcome(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    sessions: Sessions,
    connection: AsyncConnection,
    job_id: UUID,
) -> None:
    spend_before = await _spend(connection)
    provider, sink = _priced(), FakeSink()

    async def cancel_now() -> None:
        assert (await _cancel(client, auth, world, job_id)).status_code == 202

    provider.before_submit = cancel_now
    await _run(sessions, provider, sink)

    job, _ = await _load(sessions, world, job_id)
    assert job.state is ExecutionState.CANCEL_REQUESTED
    assert job.provider_request_id is not None
    # The event stays due, so the cancel is finished instead of the job being left behind.
    assert (await _event(connection)).processed_at is None

    provider.before_submit = None
    await _requeue(connection, world)
    await _run(sessions, provider, sink)

    job, reservation = await _load(sessions, world, job_id)
    assert job.state is ExecutionState.CANCELLED
    assert job.failure_code == "CANCELLED_AFTER_COMPLETION"
    assert reservation is ReservationState.COMMITTED
    assert sink.stored == []
    assert sum(provider.submits.values()) == 1
    await assert_ledger_consistent(connection, world.a.tenant_id, job_id, spend_before=spend_before)


async def test_cancel_landing_during_fetch_discards_the_image_and_bills_once(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    sessions: Sessions,
    connection: AsyncConnection,
    job_id: UUID,
) -> None:
    spend_before = await _spend(connection)
    provider, sink = _priced(), FakeSink()

    async def cancel_now() -> None:
        assert (await _cancel(client, auth, world, job_id)).status_code == 202

    provider.before_fetch = cancel_now
    await _run(sessions, provider, sink)

    job, _ = await _load(sessions, world, job_id)
    assert job.state is ExecutionState.CANCEL_REQUESTED
    assert job.stage is JobStage.FETCHING_OUTPUT
    assert (await _event(connection)).processed_at is None

    provider.before_fetch = None
    await _requeue(connection, world)
    await _run(sessions, provider, sink)

    job, reservation = await _load(sessions, world, job_id)
    assert job.state is ExecutionState.CANCELLED
    assert job.failure_code == "CANCELLED_AFTER_COMPLETION"
    assert reservation is ReservationState.COMMITTED
    await assert_ledger_consistent(connection, world.a.tenant_id, job_id, spend_before=spend_before)


async def test_cancel_given_up_after_the_attempt_cap_holds_credits_of_an_accepted_job(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    sessions: Sessions,
    connection: AsyncConnection,
    job_id: UUID,
) -> None:
    spend_before = await _spend(connection)
    provider, sink = _priced(), FakeSink()
    await _accepted(sessions, provider, sink, world, job_id)
    await _cancel(client, auth, world, job_id)
    await connection.execute(text("UPDATE outbox_events SET failed_attempts = 99"))

    await _run(sessions, provider, sink)

    job, reservation = await _load(sessions, world, job_id)
    # Accepted, so possibly billed: never released by giving up.
    assert job.state is ExecutionState.CANCELLED
    assert job.failure_code == "CANCELLED_OUTCOME_UNKNOWN"
    assert reservation is ReservationState.HELD
    assert (await _event(connection)).last_error_code == "ATTEMPTS_EXHAUSTED"
    await assert_ledger_consistent(connection, world.a.tenant_id, job_id, spend_before=spend_before)


async def test_cancel_given_up_before_any_submit_releases_everything(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    sessions: Sessions,
    connection: AsyncConnection,
    job_id: UUID,
) -> None:
    spend_before = await _spend(connection)
    await _cancel(client, auth, world, job_id)
    await connection.execute(text("UPDATE outbox_events SET failed_attempts = 99"))

    await _run(sessions, _priced(), FakeSink())

    job, reservation = await _load(sessions, world, job_id)
    assert job.state is ExecutionState.CANCELLED
    assert job.failure_code == "CANCELLED"
    assert reservation is ReservationState.RELEASED
    await assert_ledger_consistent(connection, world.a.tenant_id, job_id, spend_before=spend_before)


async def test_status_outage_on_a_cancelled_job_retries_within_grace(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    sessions: Sessions,
    connection: AsyncConnection,
    job_id: UUID,
) -> None:
    spend_before = await _spend(connection)
    provider, sink = _priced(), FakeSink()
    await _accepted(sessions, provider, sink, world, job_id)
    await _cancel(client, auth, world, job_id)
    provider.status_error = ProviderUnavailableError("Simulated status outage.")

    await _run(sessions, provider, sink)

    job, reservation = await _load(sessions, world, job_id)
    assert job.state is ExecutionState.CANCEL_REQUESTED
    assert reservation is ReservationState.RESERVED
    assert (await _event(connection)).processed_at is None
    await assert_ledger_consistent(connection, world.a.tenant_id, job_id, spend_before=spend_before)


async def test_status_outage_past_grace_ends_the_cancel_with_credits_held(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    sessions: Sessions,
    connection: AsyncConnection,
    job_id: UUID,
) -> None:
    # A returned retry never counts as a failed attempt, so only the grace window ends these.
    spend_before = await _spend(connection)
    provider, sink = _priced(), FakeSink()
    await _accepted(sessions, provider, sink, world, job_id)
    await _cancel(client, auth, world, job_id)
    provider.status_error = ProviderUnavailableError("Simulated status outage.")
    job, _ = await _load(sessions, world, job_id)
    settings = get_settings()
    later = job.deadline_at + timedelta(seconds=settings.generation_accepted_grace_seconds)

    await run_once(sessions, {"simulator": provider}, sink, settings, now=later)

    job, reservation = await _load(sessions, world, job_id)
    assert job.state is ExecutionState.CANCELLED
    assert job.failure_code == "CANCELLED_OUTCOME_UNKNOWN"
    assert reservation is ReservationState.HELD
    assert (await _event(connection)).processed_at is not None
    await assert_ledger_consistent(connection, world.a.tenant_id, job_id, spend_before=spend_before)


async def test_status_refused_on_a_cancelled_job_holds_its_credits(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    sessions: Sessions,
    connection: AsyncConnection,
    job_id: UUID,
) -> None:
    spend_before = await _spend(connection)
    provider, sink = _priced(), FakeSink()
    await _accepted(sessions, provider, sink, world, job_id)
    await _cancel(client, auth, world, job_id)
    provider.status_error = ProviderConfigError("Simulated rejected key.")

    await _run(sessions, provider, sink)

    job, reservation = await _load(sessions, world, job_id)
    # Accepted, so possibly billed: an unreadable outcome is never released.
    assert job.state is ExecutionState.CANCELLED
    assert job.failure_code == "CANCELLED_OUTCOME_UNKNOWN"
    assert reservation is ReservationState.HELD
    await assert_ledger_consistent(connection, world.a.tenant_id, job_id, spend_before=spend_before)


async def test_cancelled_job_whose_provider_is_not_configured_holds_its_credits(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    sessions: Sessions,
    connection: AsyncConnection,
    job_id: UUID,
) -> None:
    spend_before = await _spend(connection)
    provider, sink = _priced(), FakeSink()
    await _accepted(sessions, provider, sink, world, job_id)
    await _cancel(client, auth, world, job_id)

    # The worker now runs without the job's provider (live mode never uses the simulator).
    await run_once(sessions, {}, sink, get_settings())

    job, reservation = await _load(sessions, world, job_id)
    assert job.state is ExecutionState.CANCELLED
    assert job.failure_code == "CANCELLED_OUTCOME_UNKNOWN"
    assert reservation is ReservationState.HELD
    assert sum(provider.submits.values()) == 1
    await assert_ledger_consistent(connection, world.a.tenant_id, job_id, spend_before=spend_before)


class _ModelProvider(ScriptedProvider):
    # One model's live provider, registered under higgsfield:<model> as build_providers does
    # (NRC-10). Nothing is sent to Higgsfield; status checks are counted.

    name = HIGGSFIELD_NAME

    def __init__(self, model: str) -> None:
        super().__init__()
        self.model = model
        # Under the $0.09 per-image cap, so the job reaches submit.
        self.cost_usd = Decimal("0.084")
        self.statuses = 0

    async def get_status(self, provider_request_id: str) -> StatusResult:
        self.statuses += 1
        return await super().get_status(provider_request_id)


@pytest.mark.parametrize(
    ("scenario", "code", "credits"),
    [
        (SimulatorScenario.SUCCESS, "CANCELLED_AFTER_COMPLETION", ReservationState.COMMITTED),
        (SimulatorScenario.PROVIDER_FAILED, "CANCELLED", ReservationState.RELEASED),
    ],
    ids=["completed", "failed"],
)
async def test_cancel_polls_only_the_provider_of_the_jobs_own_model(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    sessions: Sessions,
    connection: AsyncConnection,
    job_id: UUID,
    scenario: SimulatorScenario,
    code: str,
    credits: ReservationState,
) -> None:
    # Providers are registered per model (NRC-10), so a cancel must find the job's own one: a
    # lookup by provider name alone finds none and leaves the job's credits held.
    chosen, other = "marketing-studio/image", next(iter(PINNED_MODELS))
    await connection.execute(
        text("SELECT set_config('app.tenant_id', :t, true)"), {"t": str(world.a.tenant_id)}
    )
    await connection.execute(
        text("UPDATE jobs SET provider = :p, model = :m WHERE id = :id"),
        {"p": HIGGSFIELD_NAME, "m": chosen, "id": job_id},
    )
    spend_before = await _spend(connection)
    used, unused = _ModelProvider(chosen), _ModelProvider(other)
    providers = {
        provider_key(HIGGSFIELD_NAME, other): unused,
        provider_key(HIGGSFIELD_NAME, chosen): used,
    }
    sink = FakeSink(provider_name=HIGGSFIELD_NAME)
    used.pending_polls = 1
    await run_once(sessions, providers, sink, get_settings())
    job, _ = await _load(sessions, world, job_id)
    assert job.state is ExecutionState.WAITING_PROVIDER

    assert (await _cancel(client, auth, world, job_id)).status_code == 202
    used.scenario = scenario
    await run_once(sessions, providers, sink, get_settings())

    job, reservation = await _load(sessions, world, job_id)
    assert (job.state, job.failure_code) == (ExecutionState.CANCELLED, code)
    assert reservation is credits
    # Polled once while running and once for the cancel; never resubmitted, never fetched.
    assert (used.statuses, sum(used.submits.values())) == (2, 1)
    assert (unused.estimates, sum(unused.submits.values()), unused.statuses) == (0, 0, 0)
    assert sink.stored == []
    await assert_ledger_consistent(connection, world.a.tenant_id, job_id, spend_before=spend_before)


async def test_cancel_settles_after_the_jobs_model_is_turned_off(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    sessions: Sessions,
    connection: AsyncConnection,
    job_id: UUID,
) -> None:
    # The worker keeps a provider for every pinned model, so a running job whose model was removed
    # from HIGGSFIELD_MODELS can still be polled for its cancel and settle its credits.
    chosen, kept = "marketing-studio/image", "higgsfield-ai/soul/v2/standard"
    await connection.execute(
        text("SELECT set_config('app.tenant_id', :t, true)"), {"t": str(world.a.tenant_id)}
    )
    await connection.execute(
        text("UPDATE jobs SET provider = :p, model = :m WHERE id = :id"),
        {"p": HIGGSFIELD_NAME, "m": chosen, "id": job_id},
    )
    spend_before = await _spend(connection)
    fakes = {model: _ModelProvider(model) for model in PINNED_MODELS}
    sink = FakeSink(provider_name=HIGGSFIELD_NAME)
    fakes[chosen].pending_polls = 1
    enabled_then = await live_provider_keys(kept, chosen)
    await run_once(sessions, _registered(enabled_then, fakes), sink, get_settings())
    job, _ = await _load(sessions, world, job_id)
    assert job.state is ExecutionState.WAITING_PROVIDER

    assert (await _cancel(client, auth, world, job_id)).status_code == 202
    enabled_now = await live_provider_keys(kept)
    await run_once(sessions, _registered(enabled_now, fakes), sink, get_settings())

    job, reservation = await _load(sessions, world, job_id)
    assert (job.state, job.failure_code) == (ExecutionState.CANCELLED, "CANCELLED_AFTER_COMPLETION")
    assert reservation is ReservationState.COMMITTED
    assert (fakes[chosen].statuses, sum(fakes[chosen].submits.values())) == (2, 1)
    assert sink.stored == []
    await assert_ledger_consistent(connection, world.a.tenant_id, job_id, spend_before=spend_before)


def _registered(keys: list[str], fakes: dict[str, _ModelProvider]) -> dict[str, ImageProvider]:
    # A fake for each image key the live worker registered (`higgsfield:<model>`), and for no other
    # (its video providers are registered too; these tests only run image jobs).
    return {key: fakes[key.split(":", 1)[1]] for key in keys if key.split(":", 1)[1] in fakes}
