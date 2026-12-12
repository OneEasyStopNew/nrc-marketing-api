# The caption of a validation-only creative (NRC-40): every version's caption goes to the same
# NRC-7 caption validation job a generated creative's caption gets, also when the code checks fail
# it or the model is off. The worker stores the run for the client creative version and a refresh
# puts it in the combined report. The judges are scripted fakes.

import json
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.core.config import get_settings
from app.models import CreditReservation, Job, ValidationRun
from app.models.enums import ExecutionState, Outcome, ValidationInputKind
from app.services.providers.text_judge import (
    JudgeReply,
    JudgeRequest,
    SimulatedJudgeScenario,
    SimulatedTextJudge,
    TextJudge,
)
from app.services.rules import EVALUATION_VERSION
from app.services.validation_only.captions import (
    CAPTION_JOB_KIND,
    CAPTION_JOB_PROVIDER,
    CAPTION_WAITS_ON,
    WAITING_FOR_SLOT_DETAIL,
)
from app.services.validations import JOB_KIND_BY_INPUT, VALIDATION_RUN_EVENT, StoredResult
from app.workers.connector import JobRunHandler, ValidationJobHandler, run_once
from scripts.import_policy_graph import PolicyGraphImport, load_synthetic_graph
from tests.conftest import (
    AuthHeaders,
    Sessions,
    World,
    as_tenant_owner,
    bind_test_tenant,
    count_rows,
)

CLIENT = "/v1/marketing/client-creatives"
DISCLOSURE = "This is a research study. Taking part is voluntary."
CAPTION = f"Adults aged 18 to 75 with high blood pressure may be able to join. {DISCLOSURE}"
RISKY = f"A cure for high blood pressure. {CAPTION}"


@pytest.fixture
def graph() -> PolicyGraphImport:
    # The real synthetic graph: its semantic rules need the model check.
    return load_synthetic_graph()


@pytest.fixture(autouse=True)
def model_check_on() -> Iterator[None]:
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("APP_ENV", "local")
        patch.setenv("VALIDATION_MODEL_MODE", "simulator")
        get_settings.cache_clear()
        yield
    get_settings.cache_clear()


# A non-simulated judge that answers every rule PASS.
@dataclass
class PassingJudge:
    model_id: str = "text-model"
    requests: list[JudgeRequest] = field(default_factory=list)
    is_simulated: bool = False

    async def judge(self, request: JudgeRequest) -> JudgeReply:
        self.requests.append(request)
        results = [
            {"rule_id": rule_id, "result": "PASS", "explanation": "ok", "evidence_node_keys": []}
            for rule_id in request.rule_ids
        ]
        return JudgeReply(
            raw=json.dumps({"results": results}),
            model_id=self.model_id,
            stop_reason="end_turn",
            input_tokens=None,
            output_tokens=None,
            latency_ms=0,
            is_simulated=False,
        )


async def _work(sessions: Sessions, judge: TextJudge | None) -> int:
    # judge None: the worker builds it from the settings (none with VALIDATION_MODEL_MODE=off).
    handler = ValidationJobHandler(judge=judge)
    return await run_once(
        sessions,
        {},
        None,
        get_settings(),
        event_handlers={
            VALIDATION_RUN_EVENT: JobRunHandler(dict.fromkeys(JOB_KIND_BY_INPUT.values(), handler))
        },
    )


async def _create(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, caption: str = CAPTION
) -> str:
    response = await client.post(
        CLIENT,
        headers=auth("creator-a", world.a.tenant_id, **{"Idempotency-Key": uuid4().hex}),
        json={
            "study_id": str(world.a.study_id),
            "language": "en",
            "channel": "facebook",
            "post_format": "feed_image",
            "caption": caption,
        },
    )
    assert response.status_code == 201, response.text
    return str(response.json()["id"])


async def _report(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, creative: str
) -> dict[str, Any]:
    response = await client.post(
        f"{CLIENT}/{creative}/validation-reports",
        headers=auth("creator-a", world.a.tenant_id, **{"Idempotency-Key": uuid4().hex}),
        json={"version": 1},
    )
    assert response.status_code == 201, response.text
    body: dict[str, Any] = response.json()
    return body


async def _refresh(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, creative: str, report: str
) -> dict[str, Any]:
    response = await client.post(
        f"{CLIENT}/{creative}/validation-reports/{report}/refresh",
        headers=auth("creator-a", world.a.tenant_id, **{"Idempotency-Key": uuid4().hex}),
        json={},
    )
    assert response.status_code == 200, response.text
    body: dict[str, Any] = response.json()
    return body


def _caption(report: dict[str, Any]) -> dict[str, Any]:
    found: dict[str, Any] = next(c for c in report["components"] if c["component"] == "caption")
    return found


async def _job(
    connection: AsyncConnection, world: World, job_id: str
) -> tuple[str, ExecutionState, str | None]:
    await bind_test_tenant(connection, world.a.tenant_id)
    row = (
        await connection.execute(
            select(Job.kind, Job.state, Job.model).where(Job.id == UUID(job_id))
        )
    ).one()
    return row.kind, row.state, row.model


async def _jobs(connection: AsyncConnection, world: World) -> list[tuple[str, ExecutionState]]:
    await bind_test_tenant(connection, world.a.tenant_id)
    rows = await connection.execute(select(Job.kind, Job.state).order_by(Job.created_at))
    return [(kind, state) for kind, state in rows]


async def _runs(connection: AsyncConnection, world: World) -> list[ValidationRun]:
    await bind_test_tenant(connection, world.a.tenant_id)
    result = await connection.execute(select(ValidationRun).order_by(ValidationRun.created_at))
    return [ValidationRun(**row._mapping) for row in result]


async def test_the_caption_model_check_runs_as_a_worker_job_and_its_run_decides_the_caption(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    sessions: Sessions,
    connection: AsyncConnection,
) -> None:
    creative = await _create(client, auth, world)

    running = await _report(client, auth, world, creative)

    # The report waits for the worker's caption job.
    assert (running["state"], running["outcome"]) == ("RUNNING", None)
    waiting = _caption(running)
    assert (waiting["status"], waiting["waits_on"]) == ("PENDING", CAPTION_WAITS_ON)
    assert waiting["job_id"] is not None
    assert waiting["validation_run_id"] is None
    assert await _jobs(connection, world) == [(CAPTION_JOB_KIND, ExecutionState.QUEUED)]

    judge = PassingJudge()
    assert await _work(sessions, judge) == 1
    done = await _refresh(client, auth, world, creative, running["report_id"])

    assert judge.requests, "the worker asked the model about the open semantic rules"
    caption = _caption(done)
    assert (caption["status"], caption["outcome"]) == ("COMPLETED", "PASS")
    assert caption["job_id"] == waiting["job_id"]
    assert caption["validation_run_id"] == waiting["job_id"]
    assert {r["result"] for r in caption["rule_results"]} <= {"PASS", "NOT_APPLICABLE"}
    assert (done["state"], done["outcome"], done["ready_for_approval"]) == (
        "SUCCEEDED",
        "PASS",
        True,
    )
    [run] = await _runs(connection, world)
    assert str(run.id) == waiting["job_id"]
    assert run.input_kind is ValidationInputKind.TEXT
    assert (run.creative_id, run.creative_version) == (None, None)
    assert (str(run.client_creative_id), run.client_creative_version) == (creative, 1)
    # The run the worker stores for a generated caption (validation_jobs.run), with its result:
    # what later readers of the run (the NRC-67 IRB flag) look at.
    assert (run.source_run_id, run.evaluation_version) == (None, EVALUATION_VERSION)
    assert StoredResult.model_validate(run.result).rule_results
    # Nothing is generated: no generation job and no credits.
    assert await _jobs(connection, world) == [(CAPTION_JOB_KIND, ExecutionState.SUCCEEDED)]
    assert await count_rows(connection, CreditReservation) == 0
    usage = await connection.execute(
        text("SELECT count(*) FROM usage_events WHERE provider = :provider"),
        {"provider": CAPTION_JOB_PROVIDER},
    )
    assert usage.scalar_one() == 1


async def test_a_semantic_rule_the_model_fails_fails_the_caption_and_the_report(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    sessions: Sessions,
) -> None:
    creative = await _create(client, auth, world)
    running = await _report(client, auth, world, creative)

    await _work(sessions, SimulatedTextJudge(SimulatedJudgeScenario.FAIL_FIRST))
    done = await _refresh(client, auth, world, creative, running["report_id"])

    caption = _caption(done)
    assert (caption["status"], caption["outcome"]) == ("COMPLETED", "FAIL")
    assert caption["findings"], "the model's finding is in the report"
    assert (done["outcome"], done["ready_for_approval"]) == ("FAIL", False)


async def test_a_caption_the_code_checks_fail_still_gets_a_stored_run_from_the_job(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    sessions: Sessions,
    connection: AsyncConnection,
) -> None:
    creative = await _create(client, auth, world, caption=RISKY)

    running = await _report(client, auth, world, creative)

    # No result from the request: the job is queued as for any caption.
    waiting = _caption(running)
    assert (waiting["status"], waiting["outcome"]) == ("PENDING", None)
    assert waiting["job_id"] is not None
    assert running["state"] == "RUNNING"
    assert await _jobs(connection, world) == [(CAPTION_JOB_KIND, ExecutionState.QUEUED)]

    await _work(sessions, PassingJudge())
    done = await _refresh(client, auth, world, creative, running["report_id"])

    caption = _caption(done)
    assert (caption["status"], caption["outcome"]) == ("COMPLETED", "FAIL")
    assert caption["validation_run_id"] == waiting["job_id"]
    assert caption["findings"], "the code checks' finding is in the stored run"
    assert (done["state"], done["outcome"]) == ("SUCCEEDED", "FAIL")
    [run] = await _runs(connection, world)
    assert (str(run.id), run.outcome) == (waiting["job_id"], Outcome.FAIL)
    assert (str(run.client_creative_id), run.client_creative_version) == (creative, 1)


async def test_with_the_model_check_off_the_job_stores_a_run_that_needs_review(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    sessions: Sessions,
    connection: AsyncConnection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("VALIDATION_MODEL_MODE", "off")
    get_settings.cache_clear()
    creative = await _create(client, auth, world)

    running = await _report(client, auth, world, creative)

    waiting = _caption(running)
    assert (waiting["status"], waiting["outcome"]) == ("PENDING", None)
    assert await _job(connection, world, waiting["job_id"]) == (
        CAPTION_JOB_KIND,
        ExecutionState.QUEUED,
        None,
    )

    # The worker's judge comes from the same settings: none, so no model call.
    assert await _work(sessions, None) == 1
    done = await _refresh(client, auth, world, creative, running["report_id"])

    caption = _caption(done)
    assert (caption["status"], caption["outcome"]) == ("COMPLETED", "NEEDS_REVIEW")
    assert caption["validation_run_id"] == waiting["job_id"]
    assert "UNABLE_TO_ASSESS" in {r["result"] for r in caption["rule_results"]}
    assert (done["outcome"], done["ready_for_approval"]) == ("NEEDS_REVIEW", False)
    [run] = await _runs(connection, world)
    assert (str(run.id), run.outcome, run.judge_model_id) == (
        waiting["job_id"],
        Outcome.NEEDS_REVIEW,
        None,
    )


async def test_an_equal_caption_reuses_the_stored_run_without_a_second_job(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    sessions: Sessions,
    connection: AsyncConnection,
) -> None:
    first = await _create(client, auth, world)
    running = await _report(client, auth, world, first)
    await _work(sessions, PassingJudge())
    await _refresh(client, auth, world, first, running["report_id"])

    second = await _create(client, auth, world)
    report = await _report(client, auth, world, second)

    caption = _caption(report)
    assert (caption["status"], caption["outcome"], caption["job_id"]) == (
        "COMPLETED",
        "PASS",
        None,
    )
    assert report["outcome"] == "PASS"
    assert len(await _jobs(connection, world)) == 1
    original, copy = await _runs(connection, world)
    assert str(copy.id) == caption["validation_run_id"]
    assert copy.source_run_id == original.id
    assert str(copy.client_creative_id) == second
    # The copy carries the stored result as it is, so anything the job wrote into it (the
    # NRC-67 IRB flag) holds for this version too.
    assert copy.result == original.result


async def test_a_second_report_joins_the_caption_job_still_running(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    connection: AsyncConnection,
) -> None:
    creative = await _create(client, auth, world)
    first = await _report(client, auth, world, creative)

    second = await _report(client, auth, world, creative)

    assert _caption(second)["job_id"] == _caption(first)["job_id"]
    assert len(await _jobs(connection, world)) == 1


async def test_a_caption_job_that_stopped_leaves_the_caption_needing_review(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    connection: AsyncConnection,
) -> None:
    creative = await _create(client, auth, world)
    running = await _report(client, auth, world, creative)
    job_id = _caption(running)["job_id"]
    async with as_tenant_owner(connection, world.a.tenant_id):
        await connection.execute(
            text(
                "UPDATE jobs SET state = 'FAILED', failure_message = 'synthetic stop'"
                " WHERE id = :id"
            ),
            {"id": job_id},
        )

    done = await _refresh(client, auth, world, creative, running["report_id"])

    caption = _caption(done)
    assert (caption["status"], caption["outcome"]) == ("COMPLETED", "NEEDS_REVIEW")
    assert (caption["job_id"], caption["validation_run_id"]) == (job_id, None)
    assert any("synthetic stop" in gap["reason"] for gap in caption["coverage_gaps"])
    assert (done["outcome"], done["ready_for_approval"]) == ("NEEDS_REVIEW", False)


async def test_at_the_validation_limit_the_caption_waits_and_a_refresh_queues_it(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    sessions: Sessions,
    connection: AsyncConnection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("VALIDATION_MAX_ACTIVE_JOBS_PER_TENANT", "1")
    get_settings.cache_clear()
    busy = await _create(client, auth, world)
    await _report(client, auth, world, busy)
    creative = await _create(client, auth, world, caption=f"Free parking. {CAPTION}")

    running = await _report(client, auth, world, creative)

    waiting = _caption(running)
    assert (waiting["status"], waiting["job_id"], waiting["detail"]) == (
        "PENDING",
        None,
        WAITING_FOR_SLOT_DETAIL,
    )
    assert len(await _jobs(connection, world)) == 1

    await _work(sessions, PassingJudge())
    again = await _refresh(client, auth, world, creative, running["report_id"])

    assert _caption(again)["job_id"] is not None
    assert [state for _, state in await _jobs(connection, world)] == [
        ExecutionState.SUCCEEDED,
        ExecutionState.QUEUED,
    ]


async def test_another_tenant_cannot_see_the_caption_job_or_run(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    sessions: Sessions,
    connection: AsyncConnection,
) -> None:
    creative = await _create(client, auth, world)
    running = await _report(client, auth, world, creative)
    await _work(sessions, PassingJudge())
    job_id = _caption(running)["job_id"]

    await bind_test_tenant(connection, world.b.tenant_id)
    jobs = await connection.scalar(select(func.count()).select_from(Job).where(Job.id == job_id))
    runs = await connection.scalar(
        select(func.count()).select_from(ValidationRun).where(ValidationRun.id == job_id)
    )
    assert (jobs, runs) == (0, 0)
    # The generated-creative endpoints never serve it either.
    response = await client.get(
        f"/v1/marketing/validations/{job_id}", headers=auth("creator-a", world.a.tenant_id)
    )
    assert response.status_code == 404
