# Reuse of finished and in-flight validation runs (NRC-7, F73 and F74): an equal request reuses a
# definite result, NEEDS_REVIEW included, and never queues a second paid job for the same content.

import asyncio
from collections.abc import Iterator
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from asgi_lifespan import LifespanManager
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPrivateKey
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncConnection, create_async_engine
from sqlalchemy.pool import NullPool

from app.api.deps import get_signing_keys
from app.core.config import get_settings
from app.main import create_app
from app.models import Job
from app.services import validations
from app.services.validations import VALIDATION_JOB_KINDS
from scripts.import_policy_graph import PolicyGraphImport
from tests.conftest import (
    AuthHeaders,
    IntegrationEnv,
    SeededTenant,
    Sessions,
    StaticKeys,
    World,
    as_tenant_owner,
    deterministic_synthetic_graph,
    store_validations,
)

API = "/v1/marketing"
PROMPT = "Adults with high blood pressure talk with a nurse in a bright clinic waiting room."
DISCLOSURE = "This is a research study. Taking part is voluntary."
# REC-06 (optional) gets a phrase below, so this caption fails only an optional rule.
EMPHASISED = f"Earn big money! Do you have high blood pressure? Learn more. {DISCLOSURE}"
OPTIONAL_PHRASE = "big money"


@pytest.fixture
def graph() -> PolicyGraphImport:
    # Every rule checked by code; the optional payment rule REC-06 gets a phrase to check.
    base = deterministic_synthetic_graph()
    return base.model_copy(
        update={
            "rules": [
                rule.model_copy(update={"prohibited_phrases": [OPTIONAL_PHRASE]})
                if rule.rule_id == "REC-06"
                else rule
                for rule in base.rules
            ]
        }
    )


@pytest.fixture(autouse=True)
def model_off() -> Iterator[None]:
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("VALIDATION_MODEL_MODE", "off")
        get_settings.cache_clear()
        yield
    get_settings.cache_clear()


async def _creative(
    client: httpx.AsyncClient, auth: AuthHeaders, tenant: SeededTenant, caption: str
) -> dict[str, Any]:
    response = await client.post(
        f"{API}/creatives",
        headers=auth("creator-a", tenant.tenant_id, **{"Idempotency-Key": uuid4().hex}),
        json={
            "study_id": str(tenant.study_id),
            "prompt": PROMPT,
            "caption": caption,
            "language": "en",
            "channel": "facebook",
            "post_format": "feed_image",
        },
    )
    assert response.status_code == 201, response.text
    body: dict[str, Any] = response.json()
    return body


async def _post_caption(
    client: httpx.AsyncClient, auth: AuthHeaders, tenant: SeededTenant, creative: dict[str, Any]
) -> httpx.Response:
    # A new Idempotency-Key each time, as each click sends.
    return await client.post(
        f"{API}/validations",
        headers=auth("creator-a", tenant.tenant_id, **{"Idempotency-Key": uuid4().hex}),
        json={
            "creative_id": creative["id"],
            "creative_version": creative["version"],
            "input_kind": "text",
        },
    )


async def _validate_caption(
    client: httpx.AsyncClient, auth: AuthHeaders, tenant: SeededTenant, creative: dict[str, Any]
) -> dict[str, Any]:
    response = await _post_caption(client, auth, tenant, creative)
    assert response.status_code == 202, response.text
    body: dict[str, Any] = response.json()
    return body


async def _jobs(connection: AsyncConnection, world: World) -> int:
    count = await connection.scalar(
        select(func.count())
        .select_from(Job)
        .where(Job.tenant_id == world.a.tenant_id, Job.kind.in_(VALIDATION_JOB_KINDS))
    )
    return int(count or 0)


async def _read(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, run_id: str
) -> dict[str, Any]:
    response = await client.get(
        f"{API}/validations/{run_id}", headers=auth("creator-a", world.a.tenant_id)
    )
    assert response.status_code == 200, response.text
    body: dict[str, Any] = response.json()
    return body


async def test_a_definite_needs_review_is_reused_without_a_new_job(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    sessions: Sessions,
    connection: AsyncConnection,
) -> None:
    creative = await _creative(client, auth, world.a, EMPHASISED)
    first = await _validate_caption(client, auth, world.a, creative)
    await store_validations(sessions)
    stored = await _read(client, auth, world, first["validation_run_id"])
    # Only the optional rule failed: a definite result that needs a person, no gaps.
    assert stored["outcome"] == "NEEDS_REVIEW"
    assert {r["rule_id"] for r in stored["rule_results"] if r["result"] == "FAIL"} == {"REC-06"}
    assert stored["coverage_gaps"] == []

    second = await _validate_caption(client, auth, world.a, creative)

    assert second["state"] == "SUCCEEDED"
    assert second["validation_run_id"] != first["validation_run_id"]
    assert await _jobs(connection, world) == 1
    copy = await _read(client, auth, world, second["validation_run_id"])
    assert (copy["outcome"], copy["rule_results"]) == (stored["outcome"], stored["rule_results"])


@pytest.mark.parametrize(
    "change",
    [
        # A rule left unassessed, as a failed or skipped model call leaves it.
        "jsonb_set(result, '{rule_results,0,result}', '\"UNABLE_TO_ASSESS\"')",
        # A coverage gap (e.g. part of the policy context missing).
        'jsonb_set(result, \'{coverage_gaps}\', \'[{"rule_id": null, "reason": "gap"}]\')',
    ],
)
async def test_a_needs_review_that_is_not_definite_runs_again(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    sessions: Sessions,
    connection: AsyncConnection,
    change: str,
) -> None:
    creative = await _creative(client, auth, world.a, EMPHASISED)
    first = await _validate_caption(client, auth, world.a, creative)
    await store_validations(sessions)
    # Runs are insert-only for the app and worker roles; the owner stages the stored result.
    async with as_tenant_owner(connection, world.a.tenant_id):
        await connection.execute(
            text(f"UPDATE validation_runs SET result = {change} WHERE id = :id"),  # noqa: S608  test constant
            {"id": first["validation_run_id"]},
        )

    second = await _validate_caption(client, auth, world.a, creative)

    assert second["state"] == "QUEUED"
    assert await _jobs(connection, world) == 2


# ---- F74: an equal request while the first is still queued or running joins it


async def test_a_second_request_while_the_first_is_queued_joins_it(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, connection: AsyncConnection
) -> None:
    creative = await _creative(client, auth, world.a, EMPHASISED)
    first = await _validate_caption(client, auth, world.a, creative)

    second = await _validate_caption(client, auth, world.a, creative)

    assert second == first
    assert second["state"] == "QUEUED"
    assert await _jobs(connection, world) == 1


async def test_a_text_set_joins_a_queued_field_run(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, connection: AsyncConnection
) -> None:
    creative = await _creative(client, auth, world.a, EMPHASISED)
    caption_run = await _validate_caption(client, auth, world.a, creative)

    response = await client.post(
        f"{API}/validations/text-sets",
        headers=auth("creator-a", world.a.tenant_id, **{"Idempotency-Key": uuid4().hex}),
        json={"creative_id": creative["id"], "creative_version": creative["version"]},
    )

    assert response.status_code == 202, response.text
    fields = {f["input_kind"]: f for f in response.json()["fields"]}
    assert fields["text"]["validation_run_id"] == caption_run["validation_run_id"]
    assert fields["text"]["state"] == "QUEUED"
    # The caption job, plus the brief and the suggestion job of the set.
    assert await _jobs(connection, world) == 3


@pytest.mark.parametrize(
    "statement",
    [
        # A worker took it and its lease ran out (crashed or hung): it re-runs as before.
        "UPDATE outbox_events SET lease_owner = 'gone', leased_until = now() - interval '1 second'"
        " WHERE job_id = :id",
        # Past its deadline: it can no longer finish normally.
        "UPDATE jobs SET deadline_at = now() - interval '1 second' WHERE id = :id",
    ],
)
async def test_a_stuck_or_expired_run_is_not_joined(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    sessions: Sessions,
    connection: AsyncConnection,
    statement: str,
) -> None:
    creative = await _creative(client, auth, world.a, EMPHASISED)
    first = await _validate_caption(client, auth, world.a, creative)
    async with sessions() as db:
        await db.execute(text(statement), {"id": first["validation_run_id"]})
        await db.commit()

    second = await _validate_caption(client, auth, world.a, creative)

    assert second["validation_run_id"] != first["validation_run_id"]
    assert await _jobs(connection, world) == 2


async def test_a_slow_run_a_worker_still_holds_is_joined(
    committed_tenant: SeededTenant,
    signing_key: RSAPrivateKey,
    test_env: IntegrationEnv,
) -> None:
    # Committed data and separate connections: row locks only conflict between connections.
    app = create_app()
    app.dependency_overrides[get_signing_keys] = lambda: StaticKeys(signing_key)
    auth = AuthHeaders(signing_key)
    engine = create_async_engine(
        test_env.test_migration_database_url.get_secret_value(), poolclass=NullPool
    )
    try:
        async with (
            LifespanManager(app),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as http,
        ):
            creative = await _creative(http, auth, committed_tenant, EMPHASISED)
            first = await _validate_caption(http, auth, committed_tenant, creative)
            async with engine.begin() as setup:
                await setup.execute(
                    text(
                        "UPDATE outbox_events SET lease_owner = 'worker',"
                        " leased_until = now() - interval '1 second' WHERE job_id = :id"
                    ),
                    {"id": first["validation_run_id"]},
                )

            # A worker in the middle of the step holds the event row in an open transaction. Its
            # lease renewals are invisible here, so leased_until looks expired but the run lives.
            async with engine.connect() as worker:
                held = await worker.execute(
                    text("SELECT id FROM outbox_events WHERE job_id = :id FOR UPDATE"),
                    {"id": first["validation_run_id"]},
                )
                assert held.one_or_none() is not None
                while_held = await _validate_caption(http, auth, committed_tenant, creative)
                await worker.rollback()

            # Same expired lease with nobody holding the row: a crashed worker, not joined.
            after_release = await _validate_caption(http, auth, committed_tenant, creative)
    finally:
        await engine.dispose()

    assert while_held["validation_run_id"] == first["validation_run_id"]
    assert after_release["validation_run_id"] != first["validation_run_id"]


async def test_another_creative_with_the_same_text_is_not_joined(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, connection: AsyncConnection
) -> None:
    # Its run belongs to the other creative (visibility, is_current), so it gets its own.
    first = await _validate_caption(
        client, auth, world.a, await _creative(client, auth, world.a, EMPHASISED)
    )

    second = await _validate_caption(
        client, auth, world.a, await _creative(client, auth, world.a, EMPHASISED)
    )

    assert second["validation_run_id"] != first["validation_run_id"]
    assert await _jobs(connection, world) == 2


async def test_parallel_equal_requests_queue_one_job(
    committed_tenant: SeededTenant,
    signing_key: RSAPrivateKey,
    test_env: IntegrationEnv,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Committed data and a connection per request, so the admission lock is really contended.
    # A pause before the insert makes every request look before any inserts, which is what the
    # lock must prevent.
    queue = validations.queue

    async def slow_queue(*args: Any, **kwargs: Any) -> UUID:
        await asyncio.sleep(0.2)
        return await queue(*args, **kwargs)

    monkeypatch.setattr(validations, "queue", slow_queue)
    app = create_app()
    app.dependency_overrides[get_signing_keys] = lambda: StaticKeys(signing_key)
    auth = AuthHeaders(signing_key)
    async with (
        LifespanManager(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as http,
    ):
        creative = await _creative(http, auth, committed_tenant, EMPHASISED)
        responses = await asyncio.gather(
            *(_post_caption(http, auth, committed_tenant, creative) for _ in range(3))
        )

    assert [r.status_code for r in responses] == [202, 202, 202]
    assert len({r.json()["validation_run_id"] for r in responses}) == 1
    engine = create_async_engine(
        test_env.test_migration_database_url.get_secret_value(), poolclass=NullPool
    )
    try:
        async with engine.connect() as conn:
            queued = await conn.scalar(
                text("SELECT count(*) FROM jobs WHERE tenant_id = :t AND kind = ANY(:kinds)"),
                {"t": committed_tenant.tenant_id, "kinds": list(VALIDATION_JOB_KINDS)},
            )
    finally:
        await engine.dispose()
    assert queued == 1
