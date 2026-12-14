# Operator endpoints (NRC-6): POST /jobs/{id}/replay and /settle, behind job:operate.
#
# The service rules (which jobs, ledger effects) are in tests/test_job_operations.py; these cover
# the HTTP layer: who may call, the audit row naming the authenticated caller, request
# validation, the error shapes, stub mode and two operators racing on committed data.

import asyncio
from collections.abc import AsyncIterator, Callable
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from asgi_lifespan import LifespanManager
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPrivateKey
from sqlalchemy import Row, text
from sqlalchemy.ext.asyncio import AsyncConnection, create_async_engine
from sqlalchemy.pool import NullPool

from app.api.deps import get_demo_stubs, get_signing_keys
from app.auth.access import ROLE_CAPABILITIES, Capability, Role
from app.auth.tokens import Principal
from app.core.config import get_settings
from app.core.errors import AuthenticationError
from app.main import create_app
from app.models.enums import ExecutionState
from app.models.jobs import OPERATOR_SUB_MAX_CHARS, REASON_MAX_CHARS, ReservationState
from app.schemas.jobs import MAX_ACTUAL_USD_MICROS
from app.services.demo_stubs import DemoStubs
from app.services.job_operations import OperatorIdentity
from app.services.providers.base import ProviderOutcomeUnknownError
from app.workers.connector import run_once
from tests.conftest import (
    APP_ROLE,
    AuthHeaders,
    FakeSink,
    IntegrationEnv,
    ScriptedProvider,
    SeededTenant,
    Sessions,
    StaticKeys,
    World,
    _creative,
    _load,
    _post_job,
    _spend,
    as_role,
)
from tests.ledger import assert_ledger_consistent

OPERATOR = "operator-a"
REASON = "Checked with the provider: no request under this key."
ACTIONS = ("replay", "settle")


def _url(job_id: UUID, action: str) -> str:
    return f"/v1/marketing/jobs/{job_id}/{action}"


def _body(action: str) -> dict[str, object]:
    return {"reason": REASON} if action == "replay" else {"billed": False, "reason": REASON}


@pytest.fixture
async def job_id(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, sessions: Sessions
) -> UUID:
    creative_id = await _creative(client, auth, world.a, sessions)
    response = await _post_job(client, auth, world, creative_id)
    assert response.status_code == 202
    return UUID(response.json()["job_id"])


async def _worker_gave_up(
    sessions: Sessions, connection: AsyncConnection, world: World, job_id: UUID
) -> None:
    # The submit's answer was lost, then the attempt cap was reached: UNKNOWN, no pending event.
    provider = ScriptedProvider()
    provider.submit_errors = [ProviderOutcomeUnknownError("Simulated lost response.")]
    await run_once(sessions, {"simulator": provider}, FakeSink(), get_settings())
    await connection.execute(
        text(
            "UPDATE outbox_events SET failed_attempts = :n,"
            " available_at = clock_timestamp() - interval '1 second'"
        ),
        {"n": get_settings().generation_max_attempts},
    )
    await run_once(sessions, {"simulator": provider}, FakeSink(), get_settings())
    job, reservation = await _load(sessions, world, job_id)
    assert (job.state, reservation) == (ExecutionState.UNKNOWN, ReservationState.HELD)


async def _audit(connection: AsyncConnection, world: World, job_id: UUID) -> list[Row[Any]]:
    await as_role(connection, APP_ROLE)
    await connection.execute(
        text("SELECT set_config('app.tenant_id', :t, true)"), {"t": str(world.a.tenant_id)}
    )
    rows = await connection.execute(
        text(
            "SELECT id, action, operator, operator_sub, operator_source, reason"
            " FROM job_operator_actions WHERE job_id = :j"
        ),
        {"j": job_id},
    )
    return list(rows.all())


# ---- who may call


def test_only_the_operator_role_holds_job_operate() -> None:
    holders = {role for role, caps in ROLE_CAPABILITIES.items() if Capability.JOB_OPERATE in caps}

    assert holders == {Role.OPERATOR}
    assert ROLE_CAPABILITIES[Role.OPERATOR] == {Capability.CREATIVE_READ, Capability.JOB_OPERATE}


@pytest.mark.parametrize("action", ACTIONS)
async def test_operator_endpoints_need_a_token(
    client: httpx.AsyncClient, world: World, job_id: UUID, action: str
) -> None:
    response = await client.post(
        _url(job_id, action),
        headers={"X-Tenant-Id": str(world.a.tenant_id)},
        json=_body(action),
    )

    assert response.status_code == 401


@pytest.mark.parametrize("sub", ["creator-a", "reviewer-a"])
@pytest.mark.parametrize("action", ACTIONS)
async def test_other_roles_cannot_replay_or_settle(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    job_id: UUID,
    connection: AsyncConnection,
    sub: str,
    action: str,
) -> None:
    response = await client.post(
        _url(job_id, action), headers=auth(sub, world.a.tenant_id), json=_body(action)
    )

    assert response.status_code == 403
    assert response.json()["code"] == "FORBIDDEN"
    assert await _audit(connection, world, job_id) == []


@pytest.mark.parametrize("action", ACTIONS)
async def test_an_unknown_job_is_not_found(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, action: str
) -> None:
    response = await client.post(
        _url(uuid4(), action), headers=auth(OPERATOR, world.a.tenant_id), json=_body(action)
    )

    assert response.status_code == 404


@pytest.mark.parametrize("action", ACTIONS)
async def test_a_validation_job_is_never_replayed_or_settled(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    job_id: UUID,
    connection: AsyncConnection,
    action: str,
) -> None:
    # Validation jobs share the jobs table. Even one that looks like a stopped generation
    # (UNKNOWN, credits HELD) must not get a "job.run" event or settle anything.
    tenant = world.a.tenant_id
    await connection.execute(
        text("SELECT set_config('app.tenant_id', :t, true)"), {"t": str(tenant)}
    )
    validation_job = await connection.scalar(
        text("SELECT id FROM jobs WHERE tenant_id = :t AND kind <> 'image_generation' LIMIT 1"),
        {"t": tenant},
    )
    assert validation_job is not None
    await connection.execute(
        text("UPDATE jobs SET state = 'UNKNOWN' WHERE id = :j"), {"j": validation_job}
    )
    await connection.execute(
        text(
            "INSERT INTO credit_reservations"
            " (id, tenant_id, job_id, units_reserved, units_committed, state)"
            " VALUES (:id, :t, :j, 1, 0, 'HELD')"
        ),
        {"id": uuid4(), "t": tenant, "j": validation_job},
    )

    response = await client.post(
        _url(validation_job, action), headers=auth(OPERATOR, tenant), json=_body(action)
    )

    assert response.status_code == 404
    events = await connection.scalar(
        text("SELECT count(*) FROM outbox_events WHERE job_id = :j AND event_type = 'job.run'"),
        {"j": validation_job},
    )
    state = await connection.scalar(
        text("SELECT state FROM credit_reservations WHERE job_id = :j"), {"j": validation_job}
    )
    assert (events, state) == (0, "HELD")
    assert await _audit(connection, world, validation_job) == []


# ---- what a call records


async def test_replay_records_the_authenticated_caller(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    job_id: UUID,
    sessions: Sessions,
    connection: AsyncConnection,
) -> None:
    spend_before = await _spend(connection)
    await _worker_gave_up(sessions, connection, world, job_id)

    response = await client.post(
        _url(job_id, "replay"), headers=auth(OPERATOR, world.a.tenant_id), json=_body("replay")
    )

    assert response.status_code == 202
    body = response.json()
    [row] = await _audit(connection, world, job_id)
    assert tuple(row) == (
        UUID(body["action_id"]),
        "replay",
        f"{OPERATOR}-name",
        OPERATOR,
        "api",
        REASON,
    )
    assert body["operator"] == f"{OPERATOR}-name"
    assert body["operator_sub"] == OPERATOR
    assert (body["job_state_before"], body["job_state_after"]) == ("UNKNOWN", "UNKNOWN")
    assert body["outbox_event_id"] is not None
    # The reason is free text for the audit trail only: never echoed.
    assert "reason" not in body
    await assert_ledger_consistent(connection, world.a.tenant_id, job_id, spend_before=spend_before)


async def test_settle_records_the_caller_and_ends_the_job(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    job_id: UUID,
    sessions: Sessions,
    connection: AsyncConnection,
) -> None:
    spend_before = await _spend(connection)
    await _worker_gave_up(sessions, connection, world, job_id)

    response = await client.post(
        _url(job_id, "settle"),
        headers=auth(OPERATOR, world.a.tenant_id),
        json={"billed": True, "actual_usd_micros": 81_000, "reason": REASON},
    )

    assert response.status_code == 200
    body = response.json()
    assert (body["action"], body["operator_sub"]) == ("settle_billed", OPERATOR)
    assert (body["job_state_after"], body["reservation_state_after"]) == ("FAILED", "COMMITTED")
    job, reservation = await _load(sessions, world, job_id)
    assert (job.state, job.failure_code) == (ExecutionState.FAILED, "OPERATOR_SETTLED_BILLED")
    assert reservation is ReservationState.COMMITTED
    await assert_ledger_consistent(connection, world.a.tenant_id, job_id, spend_before=spend_before)


async def test_a_refusal_names_the_state_and_reason(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, job_id: UUID
) -> None:
    response = await client.post(
        _url(job_id, "replay"), headers=auth(OPERATOR, world.a.tenant_id), json=_body("replay")
    )

    assert response.status_code == 409
    body = response.json()
    assert body["code"] == "JOB_OPERATION_NOT_ALLOWED"
    assert body["details"] == {"state": "QUEUED", "reason": "NOT_UNKNOWN"}


# ---- request validation


@pytest.mark.parametrize(
    ("action", "body"),
    [
        ("replay", {}),
        ("replay", {"reason": "   "}),
        ("replay", {"reason": "x" * (REASON_MAX_CHARS + 1)}),
        ("replay", {"reason": REASON, "operator": "someone-else"}),
        ("settle", {"reason": REASON}),
        ("settle", {"billed": False, "actual_usd_micros": 0, "reason": REASON}),
        ("settle", {"billed": True, "actual_usd_micros": -1, "reason": REASON}),
        ("settle", {"billed": True, "actual_usd_micros": 1_000_000_001, "reason": REASON}),
        ("settle", {"billed": True, "reason": REASON, "operator_sub": "someone-else"}),
    ],
)
async def test_invalid_requests_are_rejected_before_anything_changes(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    job_id: UUID,
    connection: AsyncConnection,
    action: str,
    body: dict[str, object],
) -> None:
    response = await client.post(
        _url(job_id, action), headers=auth(OPERATOR, world.a.tenant_id), json=body
    )

    assert response.status_code == 422
    assert await _audit(connection, world, job_id) == []


async def test_a_reason_at_the_limit_is_stored_whole(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    job_id: UUID,
    sessions: Sessions,
    connection: AsyncConnection,
) -> None:
    await _worker_gave_up(sessions, connection, world, job_id)
    reason = "x" * REASON_MAX_CHARS

    response = await client.post(
        _url(job_id, "replay"), headers=auth(OPERATOR, world.a.tenant_id), json={"reason": reason}
    )

    assert response.status_code == 202
    [row] = await _audit(connection, world, job_id)
    assert row.reason == reason


# ---- stub mode


class TestStubMode:
    @pytest.fixture
    def app_overrides(self) -> dict[Callable[..., object], Callable[..., object]]:
        stubs = DemoStubs("http://test")
        return {get_demo_stubs: lambda: stubs}

    @pytest.mark.parametrize("action", ACTIONS)
    async def test_operator_endpoints_are_not_available_in_stub_mode(
        self, client: httpx.AsyncClient, auth: AuthHeaders, world: World, action: str
    ) -> None:
        response = await client.post(
            _url(uuid4(), action), headers=auth(OPERATOR, world.a.tenant_id), json=_body(action)
        )

        assert response.status_code == 501


# ---- two operators on committed data


@pytest.fixture
async def http(signing_key: RSAPrivateKey) -> AsyncIterator[httpx.AsyncClient]:
    app = create_app()
    app.dependency_overrides[get_signing_keys] = lambda: StaticKeys(signing_key)
    async with (
        LifespanManager(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client,
    ):
        yield client


async def test_two_operators_settling_one_job_at_once_settle_it_once(
    committed_tenant: SeededTenant,
    http: httpx.AsyncClient,
    signing_key: RSAPrivateKey,
    test_env: IntegrationEnv,
    committed_worker_sessions: Sessions,
) -> None:
    auth = AuthHeaders(signing_key)
    creative_id = await _creative(http, auth, committed_tenant, committed_worker_sessions)
    accepted = await _post_job(http, auth, World(committed_tenant, committed_tenant), creative_id)
    job = UUID(accepted.json()["job_id"])
    owner = create_async_engine(
        test_env.test_migration_database_url.get_secret_value(), poolclass=NullPool
    )
    async with owner.begin() as conn:
        # The worker gave up: UNKNOWN, credits HELD, its run event processed.
        await conn.execute(text("UPDATE jobs SET state = 'UNKNOWN' WHERE id = :j"), {"j": job})
        await conn.execute(
            text("UPDATE credit_reservations SET state = 'HELD' WHERE job_id = :j"), {"j": job}
        )
        await conn.execute(
            text("UPDATE outbox_events SET processed_at = now() WHERE job_id = :j"), {"j": job}
        )

    responses = await asyncio.gather(
        *(
            http.post(
                _url(job, "settle"),
                headers=auth(OPERATOR, committed_tenant.tenant_id),
                json={"billed": billed, "reason": REASON},
            )
            for billed in (True, False)
        )
    )

    async with owner.connect() as conn:
        actions = (
            await conn.scalars(
                text("SELECT action FROM job_operator_actions WHERE job_id = :j"), {"j": job}
            )
        ).all()
        state = await conn.scalar(text("SELECT state FROM jobs WHERE id = :j"), {"j": job})
    await owner.dispose()
    assert sorted(r.status_code for r in responses) == [200, 409]
    [refused] = [r for r in responses if r.status_code == 409]
    assert refused.json()["details"]["reason"] == "JOB_FINISHED"
    assert len(actions) == 1
    assert state == "FAILED"


@pytest.mark.parametrize("action", ACTIONS)
async def test_a_job_row_held_by_another_transaction_answers_a_retryable_503(
    committed_tenant: SeededTenant,
    http: httpx.AsyncClient,
    signing_key: RSAPrivateKey,
    test_env: IntegrationEnv,
    action: str,
    committed_worker_sessions: Sessions,
) -> None:
    auth = AuthHeaders(signing_key)
    creative_id = await _creative(http, auth, committed_tenant, committed_worker_sessions)
    accepted = await _post_job(http, auth, World(committed_tenant, committed_tenant), creative_id)
    job = UUID(accepted.json()["job_id"])
    owner = create_async_engine(
        test_env.test_migration_database_url.get_secret_value(), poolclass=NullPool
    )
    try:
        async with owner.begin() as holder:
            # Another transaction (e.g. a worker step) holds the job row past the timeout.
            await holder.execute(text("SELECT 1 FROM jobs WHERE id = :j FOR UPDATE"), {"j": job})

            response = await asyncio.wait_for(
                http.post(
                    _url(job, action),
                    headers=auth(OPERATOR, committed_tenant.tenant_id),
                    json=_body(action),
                ),
                timeout=get_settings().job_operation_lock_timeout_seconds + 10,
            )
    finally:
        await owner.dispose()

    assert response.status_code == 503
    assert response.json()["retryable"] is True


async def test_settle_accepts_an_actual_cost_at_the_bound(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    job_id: UUID,
    sessions: Sessions,
    connection: AsyncConnection,
) -> None:
    await _worker_gave_up(sessions, connection, world, job_id)

    response = await client.post(
        _url(job_id, "settle"),
        headers=auth(OPERATOR, world.a.tenant_id),
        json={"billed": True, "actual_usd_micros": MAX_ACTUAL_USD_MICROS, "reason": REASON},
    )

    assert response.status_code == 200
    job, _ = await _load(sessions, world, job_id)
    assert job.provider_cost_actual_usd_micros == MAX_ACTUAL_USD_MICROS


def test_a_token_subject_too_long_for_the_audit_row_is_refused() -> None:
    principal = Principal(sub="s" * (OPERATOR_SUB_MAX_CHARS + 1), username="u", scopes=frozenset())

    with pytest.raises(AuthenticationError, match="not a valid user id"):
        OperatorIdentity.from_principal(principal)
    fits = Principal(sub="s" * OPERATOR_SUB_MAX_CHARS, username="u" * 200, scopes=frozenset())
    identity = OperatorIdentity.from_principal(fits)
    assert (len(identity.sub), len(identity.username)) == (OPERATOR_SUB_MAX_CHARS, 128)
