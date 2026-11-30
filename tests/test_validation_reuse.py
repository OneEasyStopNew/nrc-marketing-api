# Reuse of finished and in-flight validation runs (NRC-7, F73 and F74): an equal request reuses a
# definite result, NEEDS_REVIEW included, and never queues a second paid job for the same content.

from collections.abc import Iterator
from typing import Any
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.core.config import get_settings
from app.models import Job
from app.services.validations import VALIDATION_JOB_KINDS
from scripts.import_policy_graph import PolicyGraphImport
from tests.conftest import (
    AuthHeaders,
    Sessions,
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
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, caption: str
) -> dict[str, Any]:
    response = await client.post(
        f"{API}/creatives",
        headers=auth("creator-a", world.a.tenant_id, **{"Idempotency-Key": uuid4().hex}),
        json={
            "study_id": str(world.a.study_id),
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


async def _validate_caption(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, creative: dict[str, Any]
) -> dict[str, Any]:
    response = await client.post(
        f"{API}/validations",
        headers=auth("creator-a", world.a.tenant_id, **{"Idempotency-Key": uuid4().hex}),
        json={
            "creative_id": creative["id"],
            "creative_version": creative["version"],
            "input_kind": "text",
        },
    )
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
    creative = await _creative(client, auth, world, EMPHASISED)
    first = await _validate_caption(client, auth, world, creative)
    await store_validations(sessions)
    stored = await _read(client, auth, world, first["validation_run_id"])
    # Only the optional rule failed: a definite result that needs a person, no gaps.
    assert stored["outcome"] == "NEEDS_REVIEW"
    assert {r["rule_id"] for r in stored["rule_results"] if r["result"] == "FAIL"} == {"REC-06"}
    assert stored["coverage_gaps"] == []

    second = await _validate_caption(client, auth, world, creative)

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
    creative = await _creative(client, auth, world, EMPHASISED)
    first = await _validate_caption(client, auth, world, creative)
    await store_validations(sessions)
    # Runs are insert-only for the app and worker roles; the owner stages the stored result.
    async with as_tenant_owner(connection, world.a.tenant_id):
        await connection.execute(
            text(f"UPDATE validation_runs SET result = {change} WHERE id = :id"),  # noqa: S608  test constant
            {"id": first["validation_run_id"]},
        )

    second = await _validate_caption(client, auth, world, creative)

    assert second["state"] == "QUEUED"
    assert await _jobs(connection, world) == 2
