# Generation job API (simulated provider mode): admission, idempotency, limits and isolation.

import asyncio
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from asgi_lifespan import LifespanManager
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPrivateKey
from sqlalchemy import insert, text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession, create_async_engine
from sqlalchemy.pool import NullPool

from app.api.deps import get_signing_keys
from app.core.config import get_settings
from app.core.errors import ValidationNotPassedError
from app.main import create_app
from app.models import PolicyBundle
from app.models.enums import BundleLifecycleState
from app.services import generation_checks
from scripts.seed_demo import demo_policy_rules
from tests.conftest import (
    JOBS,
    AuthHeaders,
    IntegrationEnv,
    SeededTenant,
    Sessions,
    StaticKeys,
    World,
    _creative,
    _post_job,
)

# Generation's own rows: validating the brief also leaves a finished validation job and event.
GENERATION_ROWS = {
    "jobs": "kind = 'image_generation'",
    "credit_reservations": "true",
    "outbox_events": "event_type = 'job.run'",
}


async def _count(connection: AsyncConnection, tenant_id: UUID, table: str) -> int:
    await connection.execute(
        text("SELECT set_config('app.tenant_id', :t, true)"), {"t": str(tenant_id)}
    )
    result = await connection.execute(
        text(f"SELECT count(*) FROM {table} WHERE {GENERATION_ROWS[table]}")  # noqa: S608  table and filter are literals from GENERATION_ROWS, never input
    )
    return int(result.scalar_one())


def _error(response: httpx.Response) -> dict[str, Any]:
    body: dict[str, Any] = response.json()
    return body


async def test_simulated_accept_returns_202_and_duplicate_key_replays_same_job(
    sessions: Sessions,
    client: httpx.AsyncClient,
    world: World,
    auth: AuthHeaders,
    connection: AsyncConnection,
) -> None:
    creative_id = await _creative(client, auth, world.a, sessions)

    first = await _post_job(client, auth, world, creative_id, key="job-key-0001")
    again = await _post_job(client, auth, world, creative_id, key="job-key-0001")
    polled = await client.get(
        first.headers["Location"], headers=auth("creator-a", world.a.tenant_id)
    )

    assert first.status_code == 202
    assert first.json()["state"] == "QUEUED"
    job_id = first.json()["job_id"]
    assert first.headers["Location"] == f"/v1/marketing/jobs/{job_id}"
    assert "Idempotent-Replayed" not in first.headers
    assert again.status_code == 202
    assert again.json()["job_id"] == job_id
    assert again.headers["Idempotent-Replayed"] == "true"
    assert polled.status_code == 200
    assert polled.json()["state"] == "QUEUED"
    assert polled.json()["creative_id"] == creative_id
    for table in ("jobs", "credit_reservations", "outbox_events"):
        assert await _count(connection, world.a.tenant_id, table) == 1


async def test_same_key_with_changed_body_is_rejected(
    sessions: Sessions, client: httpx.AsyncClient, world: World, auth: AuthHeaders
) -> None:
    first_creative = await _creative(client, auth, world.a, sessions)
    second_creative = await _creative(client, auth, world.a, sessions)
    await _post_job(client, auth, world, first_creative, key="job-key-0002")

    response = await _post_job(client, auth, world, second_creative, key="job-key-0002")

    assert response.status_code == 409
    assert _error(response)["code"] == "IDEMPOTENCY_KEY_REUSED"


async def test_missing_idempotency_key_is_rejected(
    sessions: Sessions, client: httpx.AsyncClient, world: World, auth: AuthHeaders
) -> None:
    creative_id = await _creative(client, auth, world.a, sessions)

    response = await client.post(
        JOBS,
        headers=auth("creator-a", world.a.tenant_id),
        json={"creative_id": creative_id, "creative_version": 1, "kind": "image_generation"},
    )

    assert response.status_code == 422


async def test_stale_version_returns_412_with_current_version(
    sessions: Sessions, client: httpx.AsyncClient, world: World, auth: AuthHeaders
) -> None:
    creative_id = await _creative(client, auth, world.a, sessions)
    edit = await client.patch(
        f"/v1/marketing/creatives/{creative_id}",
        headers=auth("creator-a", world.a.tenant_id, **{"If-Match": '"1"'}),
        json={"current_prompt": "Revised prompt."},
    )
    assert edit.status_code == 200

    response = await _post_job(client, auth, world, creative_id, version=1)

    assert response.status_code == 412
    assert _error(response)["details"] == {"current_version": 2}


async def test_closed_study_is_not_eligible(
    sessions: Sessions,
    client: httpx.AsyncClient,
    world: World,
    auth: AuthHeaders,
    connection: AsyncConnection,
) -> None:
    creative_id = await _creative(client, auth, world.a, sessions)
    # The study closes after the draft was written: the owner publishes snapshot version 2.
    await connection.execute(text("RESET ROLE"))
    await connection.execute(
        text(
            "INSERT INTO study_snapshots (id, tenant_id, study_id, version, title, title_source,"
            " recruitment_status, language, facts, source_ref, approved_by, approved_at,"
            " is_synthetic)"
            " SELECT gen_random_uuid(), tenant_id, study_id, 2, title, 'source', 'closed',"
            " language, facts, source_ref, approved_by, approved_at, true"
            " FROM study_snapshots WHERE id = :id"
        ),
        {"id": world.a.snapshot_id},
    )
    await connection.execute(text("SET LOCAL ROLE marketing_app"))

    response = await _post_job(client, auth, world, creative_id)

    assert response.status_code == 409
    assert _error(response)["code"] == "GENERATION_NOT_ELIGIBLE"
    assert _error(response)["details"] == {"reason": "STUDY_CLOSED"}


async def test_study_whose_approved_end_passed_is_not_eligible(
    sessions: Sessions,
    client: httpx.AsyncClient,
    world: World,
    auth: AuthHeaders,
    connection: AsyncConnection,
) -> None:
    creative_id = await _creative(client, auth, world.a, sessions)
    # Snapshot version 2 is still "recruiting" but its approved end date passed a minute ago.
    await connection.execute(text("RESET ROLE"))
    await connection.execute(
        text(
            "INSERT INTO study_snapshots (id, tenant_id, study_id, version, title, title_source,"
            " recruitment_status, recruitment_starts_at, recruitment_ends_at, language, facts,"
            " source_ref, approved_by, approved_at, is_synthetic)"
            " SELECT gen_random_uuid(), tenant_id, study_id, 2, title, 'source', 'recruiting',"
            " now() - interval '30 days', now() - interval '1 minute', language, facts,"
            " source_ref, approved_by, approved_at, true FROM study_snapshots WHERE id = :id"
        ),
        {"id": world.a.snapshot_id},
    )
    await connection.execute(text("SET LOCAL ROLE marketing_app"))

    response = await _post_job(client, auth, world, creative_id)

    assert response.status_code == 409
    assert _error(response)["code"] == "GENERATION_NOT_ELIGIBLE"
    assert _error(response)["details"] == {"reason": "STUDY_CLOSED"}


async def _add_snapshot(
    connection: AsyncConnection, snapshot_id: UUID, version: int, facts_patch: str
) -> None:
    # As the owner: the study's next snapshot, a copy of the seeded one with facts_patch merged.
    await connection.execute(text("RESET ROLE"))
    await connection.execute(
        text(
            "INSERT INTO study_snapshots (id, tenant_id, study_id, version, title, title_source,"
            " recruitment_status, language, facts, source_ref, approved_by, approved_at,"
            " is_synthetic)"
            " SELECT gen_random_uuid(), tenant_id, study_id, :version, title, 'source',"
            " recruitment_status, language, facts || CAST(:patch AS jsonb),"
            " source_ref, approved_by, approved_at, true"
            " FROM study_snapshots WHERE id = :id"
        ),
        {"id": snapshot_id, "version": version, "patch": facts_patch},
    )
    await connection.execute(text("SET LOCAL ROLE marketing_app"))


@pytest.mark.parametrize(
    ("facts_patch", "missing"),
    [
        ('{"approved_claims": [], "approved_claim_records": []}', ["approved_claims"]),
        (
            '{"required_disclosures": [], "required_disclosure_records": []}',
            ["required_disclosures"],
        ),
    ],
)
async def test_internal_draft_study_cannot_generate_until_its_wording_is_approved(
    sessions: Sessions,
    client: httpx.AsyncClient,
    world: World,
    auth: AuthHeaders,
    connection: AsyncConnection,
    facts_patch: str,
    missing: list[str],
) -> None:
    # NRC-72 option B: an imported study without approved claims or required disclosures is an
    # internal draft. Its drafts can be written and validated, but never generate.
    creative_id = await _creative(client, auth, world.a, sessions)
    await _add_snapshot(connection, world.a.snapshot_id, 2, facts_patch)

    refused = await _post_job(client, auth, world, creative_id)
    eligibility = await client.get(
        f"/v1/marketing/creatives/{creative_id}/generation-eligibility",
        headers=auth("creator-a", world.a.tenant_id),
    )
    # Snapshot 3 brings the approved wording back (the seeded facts as they were).
    await _add_snapshot(connection, world.a.snapshot_id, 3, "{}")
    allowed = await _post_job(client, auth, world, creative_id)

    assert refused.status_code == 409, refused.text
    assert _error(refused)["code"] == "GENERATION_NOT_ELIGIBLE"
    assert _error(refused)["details"] == {"reason": "STUDY_NOT_READY", "missing": missing}
    assert (eligibility.json()["eligible"], eligibility.json()["reason"]) == (
        False,
        "STUDY_NOT_READY",
    )
    assert allowed.status_code == 202, allowed.text


async def test_brief_that_failed_validation_is_not_eligible(
    sessions: Sessions,
    client: httpx.AsyncClient,
    world: World,
    auth: AuthHeaders,
    connection: AsyncConnection,
) -> None:
    creative_id = await _creative(
        client,
        auth,
        world.a,
        sessions,
        prompt="Guaranteed results! Try this new drug for free treatment.",
    )

    response = await _post_job(client, auth, world, creative_id)

    assert response.status_code == 409
    body = _error(response)
    assert (body["code"], body["retryable"]) == ("VALIDATION_NOT_PASSED", False)
    assert body["details"]["status"] == "VALIDATION_FAILED"
    assert body["details"]["validation_run_id"] is not None
    assert await _count(connection, world.a.tenant_id, "jobs") == 0


async def test_pass_under_an_older_policy_is_not_eligible(
    sessions: Sessions,
    client: httpx.AsyncClient,
    world: World,
    auth: AuthHeaders,
    connection: AsyncConnection,
) -> None:
    creative_id = await _creative(client, auth, world.a, sessions)  # passes against policy v1
    # A new policy version is approved after the brief passed: it must validate again.
    await connection.execute(text("RESET ROLE"))
    # One ACTIVE bundle per tenant: the new version replaces v1, as activation does.
    await connection.execute(
        text("UPDATE policy_bundles SET lifecycle_state = 'RETIRED' WHERE tenant_id = :t"),
        {"t": world.a.tenant_id},
    )
    await connection.execute(
        insert(PolicyBundle).values(
            id=uuid4(),
            tenant_id=world.a.tenant_id,
            version=2,
            name="[SYNTHETIC] Policy v2",
            source_ref="synthetic:test-fixture",
            rules=demo_policy_rules(),
            is_synthetic=True,
            approved_by="synthetic-fixture",
            approved_at=datetime(2026, 11, 2, tzinfo=UTC),
            lifecycle_state=BundleLifecycleState.ACTIVE,
        )
    )
    await connection.execute(text("SET LOCAL ROLE marketing_app"))

    response = await _post_job(client, auth, world, creative_id)

    assert response.status_code == 409
    body = _error(response)
    assert body["code"] == "VALIDATION_NOT_PASSED"
    assert body["details"]["status"] == "NOT_VALIDATED"
    assert await _count(connection, world.a.tenant_id, "jobs") == 0


async def test_reviewer_cannot_start_generation(
    sessions: Sessions, client: httpx.AsyncClient, world: World, auth: AuthHeaders
) -> None:
    creative_id = await _creative(client, auth, world.a, sessions)

    response = await _post_job(client, auth, world, creative_id, sub="reviewer-a")

    assert response.status_code == 403


async def test_other_tenant_cannot_read_the_job(
    sessions: Sessions, client: httpx.AsyncClient, world: World, auth: AuthHeaders
) -> None:
    creative_id = await _creative(client, auth, world.a, sessions)
    accepted = await _post_job(client, auth, world, creative_id)

    response = await client.get(
        accepted.headers["Location"], headers=auth("creator-b", world.b.tenant_id)
    )

    assert response.status_code == 404


async def test_active_job_limit_returns_429(
    sessions: Sessions, client: httpx.AsyncClient, world: World, auth: AuthHeaders
) -> None:
    creative_id = await _creative(client, auth, world.a, sessions)
    for _ in range(get_settings().generation_max_active_jobs_per_tenant):
        assert (await _post_job(client, auth, world, creative_id)).status_code == 202

    response = await _post_job(client, auth, world, creative_id)

    assert response.status_code == 429
    assert _error(response)["code"] == "GENERATION_LIMIT_REACHED"
    assert _error(response)["retryable"] is True
    assert _error(response)["details"] == {"reason": "ACTIVE_JOB_LIMIT"}


@pytest.fixture
def credit_ceiling_of_one() -> Iterator[None]:
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("GENERATION_DAILY_CREDIT_CEILING_PER_TENANT", "1")
        get_settings.cache_clear()
        yield
    get_settings.cache_clear()


@pytest.mark.usefixtures("credit_ceiling_of_one")
async def test_daily_credit_ceiling_returns_429(
    sessions: Sessions, client: httpx.AsyncClient, world: World, auth: AuthHeaders
) -> None:
    creative_id = await _creative(client, auth, world.a, sessions)
    assert (await _post_job(client, auth, world, creative_id)).status_code == 202

    response = await _post_job(client, auth, world, creative_id)

    assert response.status_code == 429
    assert _error(response)["details"] == {"reason": "CREDIT_CEILING"}


async def test_parallel_duplicate_jobs_make_one_job(
    committed_worker_sessions: Sessions,
    committed_tenant: SeededTenant,
    signing_key: RSAPrivateKey,
    test_env: IntegrationEnv,
) -> None:
    app = create_app()
    app.dependency_overrides[get_signing_keys] = lambda: StaticKeys(signing_key)
    auth = AuthHeaders(signing_key)
    headers = auth("creator-a", committed_tenant.tenant_id, **{"Idempotency-Key": "race-job-1"})

    async with (
        LifespanManager(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as http,
    ):
        creative_id = await _creative(http, auth, committed_tenant, committed_worker_sessions)
        body = {"creative_id": creative_id, "creative_version": 1, "kind": "image_generation"}
        responses = await asyncio.gather(
            *(http.post(JOBS, headers=headers, json=body) for _ in range(5))
        )

    assert {r.status_code for r in responses} == {202}
    assert len({r.json()["job_id"] for r in responses}) == 1
    engine = create_async_engine(
        test_env.test_migration_database_url.get_secret_value(), poolclass=NullPool
    )
    async with engine.connect() as conn:
        for table in ("jobs", "credit_reservations", "outbox_events"):
            count = await conn.scalar(
                text(
                    f"SELECT count(*) FROM {table} WHERE tenant_id = :t"  # noqa: S608  table and filter are literals from GENERATION_ROWS
                    f" AND {GENERATION_ROWS[table]}"
                ),
                {"t": committed_tenant.tenant_id},
            )
            assert count == 1
    await engine.dispose()


async def test_validation_gate_refusal_is_a_409_and_queues_nothing(
    sessions: Sessions,
    client: httpx.AsyncClient,
    world: World,
    auth: AuthHeaders,
    connection: AsyncConnection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    creative_id = await _creative(client, auth, world.a, sessions)
    calls: list[tuple[UUID, UUID, int]] = []

    # Stands in for Dinesh's gate (NRC-7), which has the same signature as the stub.
    async def not_passed(
        session: AsyncSession,
        tenant_id: UUID,
        creative: UUID,
        creative_version: int,
        *,
        needs_image_text: bool = True,
    ) -> None:
        calls.append((tenant_id, creative, creative_version))
        raise ValidationNotPassedError(details={"validation_run_id": "run-1", "status": "FAILED"})

    monkeypatch.setattr(generation_checks, "assert_generation_allowed", not_passed)

    response = await _post_job(client, auth, world, creative_id)

    assert response.status_code == 409
    body = _error(response)
    assert (body["code"], body["retryable"]) == ("VALIDATION_NOT_PASSED", False)
    assert body["details"] == {"validation_run_id": "run-1", "status": "FAILED"}
    assert calls == [(world.a.tenant_id, UUID(creative_id), 1)]
    assert await _count(connection, world.a.tenant_id, "jobs") == 0
