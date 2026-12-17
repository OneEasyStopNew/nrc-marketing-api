# The cross-media check of a validation-only creative (NRC-40) as a worker job: queued once the
# texts are read, judged by the worker from the stored runs, its run shown by a refresh. OCR, the
# judges and storage are scripted fakes; nothing here touches the network.

import json
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID

import httpx
import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.core.config import get_settings
from app.models import Job, ValidationRun
from app.models.enums import ExecutionState, Outcome, ValidationInputKind
from app.services.providers.text_judge import JudgeReply, JudgeRequest
from app.services.validation_only.components import (
    CROSS_MEDIA_WAITS_ON,
    WAITING_FOR_SLOT_DETAIL,
)
from app.services.validation_only.cross_media_keys import STATEMENT_PREAMBLE
from app.services.validation_only.media_checks import IMAGE_WAITS_ON
from app.services.validations import CROSS_MEDIA_JOB_KIND
from scripts.import_policy_graph import PolicyGraphImport, load_synthetic_graph
from tests.conftest import (
    AuthHeaders,
    Sessions,
    World,
    as_tenant_owner,
    bind_test_tenant,
)
from tests.validation_only_world import (
    CAPTION,
    CLEAN,
    PassingJudge,
    Rig,
    create_client_creative,
    imagery_judged_rest_by_code,
    make_rig,
    refresh_report,
    report_and_refresh,
    request_report,
    run_validation_jobs,
    upload_image,
)

CAN_PASS = pytest.mark.parametrize("graph", [imagery_judged_rest_by_code()])


@pytest.fixture
def graph() -> PolicyGraphImport:
    # The real synthetic graph: its semantic rules are judged by the (scripted) judges.
    return load_synthetic_graph()


@pytest.fixture(autouse=True)
def models_on() -> Iterator[None]:
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("APP_ENV", "local")
        patch.setenv("VALIDATION_MODEL_MODE", "simulator")
        patch.setenv("IMAGE_VALIDATION_MODE", "simulator")
        get_settings.cache_clear()
        yield
    get_settings.cache_clear()


@dataclass
class CrossMediaFailingJudge(PassingJudge):
    # Answers FAIL for the first rule it is asked about in a cross-media statement and PASS for
    # everything else (the caption job's rules included).
    failed: list[str] = field(default_factory=list)

    async def judge(self, request: JudgeRequest) -> JudgeReply:
        self.requests.append(request)
        across = request.text.startswith(STATEMENT_PREAMBLE)
        results: list[dict[str, Any]] = []
        for rule_id in request.rule_ids:
            fails = across and not self.failed
            if fails:
                self.failed.append(rule_id)
            results.append(
                {
                    "rule_id": rule_id,
                    "result": "FAIL" if fails else "PASS",
                    "explanation": "the texts together say it",
                    "evidence_node_keys": [],
                }
            )
        return JudgeReply(
            raw=json.dumps({"results": results}),
            model_id=self.model_id,
            stop_reason="end_turn",
            input_tokens=None,
            output_tokens=None,
            latency_ms=0,
            is_simulated=False,
        )


def _cross(report: dict[str, Any]) -> dict[str, Any]:
    found: dict[str, Any] = next(c for c in report["components"] if c["component"] == "cross_media")
    return found


def _asked_across(judge: PassingJudge) -> list[JudgeRequest]:
    return [r for r in judge.requests if r.text.startswith(STATEMENT_PREAMBLE)]


async def _jobs(connection: AsyncConnection, world: World) -> list[tuple[UUID, ExecutionState]]:
    await bind_test_tenant(connection, world.a.tenant_id)
    rows = await connection.execute(
        select(Job.id, Job.state).where(Job.kind == CROSS_MEDIA_JOB_KIND).order_by(Job.created_at)
    )
    return [(job_id, state) for job_id, state in rows]


async def _runs(connection: AsyncConnection, world: World) -> list[ValidationRun]:
    # The runs the cross-media jobs stored (a run takes its job's id).
    await bind_test_tenant(connection, world.a.tenant_id)
    result = await connection.execute(
        select(ValidationRun)
        .where(ValidationRun.id.in_(select(Job.id).where(Job.kind == CROSS_MEDIA_JOB_KIND)))
        .order_by(ValidationRun.created_at)
    )
    return [ValidationRun(**row._mapping) for row in result]


async def _read_texts(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    sessions: Sessions,
    rig: Rig,
    creative: str,
) -> dict[str, Any]:
    # A report whose caption and image jobs ran: the next refresh queues the cross-media job.
    running = await request_report(client, auth, world, creative)
    await run_validation_jobs(sessions, rig)
    return await refresh_report(client, auth, world, creative, running["report_id"])


@CAN_PASS
async def test_the_cross_media_check_runs_as_a_worker_job_and_its_run_decides_it(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    sessions: Sessions,
    connection: AsyncConnection,
) -> None:
    rig = make_rig()
    asset = await upload_image(connection, world, rig)
    creative = await create_client_creative(client, auth, world, [asset], caption=CAPTION)

    running = await request_report(client, auth, world, creative)
    # Nothing is read yet: it waits for the image, and nothing is queued or judged.
    assert _cross(running)["waits_on"] == IMAGE_WAITS_ON
    assert await _jobs(connection, world) == []

    await run_validation_jobs(sessions, rig)
    queued = await refresh_report(client, auth, world, creative, running["report_id"])

    # The texts are read: the job is queued with its PENDING state, and the request judged nothing.
    waiting = _cross(queued)
    assert (waiting["status"], waiting["waits_on"]) == ("PENDING", CROSS_MEDIA_WAITS_ON)
    assert waiting["job_id"] is not None
    assert waiting["validation_run_id"] is None
    assert queued["state"] == "RUNNING"
    assert await _jobs(connection, world) == [(UUID(waiting["job_id"]), ExecutionState.QUEUED)]
    assert _asked_across(rig.text_judge) == []

    await run_validation_jobs(sessions, rig)
    done = await refresh_report(client, auth, world, creative, running["report_id"])

    cross = _cross(done)
    assert (cross["status"], cross["outcome"], cross["waits_on"]) == ("COMPLETED", "PASS", None)
    assert cross["job_id"] == waiting["job_id"]
    assert cross["validation_run_id"] == waiting["job_id"]
    assert (done["state"], done["outcome"], done["ready_for_approval"]) == (
        "SUCCEEDED",
        "PASS",
        True,
    )
    # The worker asked the model about the open rules, over both texts under their labels.
    [asked, *_] = _asked_across(rig.text_judge)
    assert f"[the caption]\n{CAPTION}" in asked.text
    assert "[the image]\n" + "\n".join(CLEAN) in asked.text
    # The run is stored for this version under the job's id, and no text reaches the API.
    [run] = await _runs(connection, world)
    assert str(run.id) == waiting["job_id"]
    assert (str(run.client_creative_id), run.client_creative_version) == (creative, 1)
    assert run.input_kind is ValidationInputKind.TEXT
    assert run.reuse_key is not None
    assert run.input_hash is not None
    assert "\n".join(CLEAN) not in json.dumps(done)
    assert "\n".join(CLEAN) not in json.dumps(run.result.get("rule_results"))
    assert await _jobs(connection, world) == [(run.id, ExecutionState.SUCCEEDED)]


async def test_a_rule_the_model_fails_across_the_texts_fails_the_cross_media_check(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    sessions: Sessions,
    connection: AsyncConnection,
) -> None:
    rig = make_rig()
    judge = CrossMediaFailingJudge("text-model")
    rig.text_judge = judge
    asset = await upload_image(connection, world, rig)
    creative = await create_client_creative(client, auth, world, [asset], caption=CAPTION)
    queued = await _read_texts(client, auth, world, sessions, rig, creative)
    [(job_id, _)] = await _jobs(connection, world)

    await run_validation_jobs(sessions, rig)
    report = await refresh_report(client, auth, world, creative, queued["report_id"])

    [rule_id] = judge.failed
    cross = _cross(report)
    assert (cross["status"], cross["outcome"]) == ("COMPLETED", "FAIL")
    assert {r["rule_id"]: r["result"] for r in cross["rule_results"]}[rule_id] == "FAIL"
    assert cross["validation_run_id"] == str(job_id)
    assert (report["outcome"], report["ready_for_approval"]) == ("FAIL", False)
    [run] = await _runs(connection, world)
    assert run.outcome is Outcome.FAIL


@CAN_PASS
async def test_an_equal_post_reuses_the_stored_run_without_a_second_job(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    sessions: Sessions,
    connection: AsyncConnection,
) -> None:
    rig = make_rig()
    asset = await upload_image(connection, world, rig)
    first = await create_client_creative(client, auth, world, [asset], caption=CAPTION)
    await _read_texts(client, auth, world, sessions, rig, first)
    await run_validation_jobs(sessions, rig)
    other = await create_client_creative(client, auth, world, [asset], caption=CAPTION)

    again = await request_report(client, auth, world, other)

    # Image and caption reused too: the whole report settles at once, with no job at all.
    cross = _cross(again)
    assert (cross["status"], cross["outcome"], cross["job_id"]) == ("COMPLETED", "PASS", None)
    assert again["outcome"] == "PASS"
    assert len(await _jobs(connection, world)) == 1
    [original] = await _runs(connection, world)
    assert cross["validation_run_id"] not in (None, str(original.id))


@CAN_PASS
async def test_a_second_report_joins_the_cross_media_job_still_running(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    sessions: Sessions,
    connection: AsyncConnection,
) -> None:
    rig = make_rig()
    asset = await upload_image(connection, world, rig)
    creative = await create_client_creative(client, auth, world, [asset], caption=CAPTION)
    first = await _read_texts(client, auth, world, sessions, rig, creative)

    second = await request_report(client, auth, world, creative)

    assert _cross(second)["job_id"] == _cross(first)["job_id"]
    assert len(await _jobs(connection, world)) == 1


@CAN_PASS
async def test_at_the_validation_limit_the_cross_media_check_waits_and_a_refresh_queues_it(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    sessions: Sessions,
    connection: AsyncConnection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = make_rig()
    asset = await upload_image(connection, world, rig)
    creative = await create_client_creative(client, auth, world, [asset], caption=CAPTION)
    running = await request_report(client, auth, world, creative)
    await run_validation_jobs(sessions, rig)
    # Another version's caption job takes the only slot the tenant has.
    monkeypatch.setenv("VALIDATION_MAX_ACTIVE_JOBS_PER_TENANT", "1")
    get_settings.cache_clear()
    busy = await create_client_creative(client, auth, world, [], caption=f"Free parking. {CAPTION}")
    await request_report(client, auth, world, busy)

    waiting = _cross(await refresh_report(client, auth, world, creative, running["report_id"]))

    assert (waiting["status"], waiting["job_id"], waiting["detail"]) == (
        "PENDING",
        None,
        WAITING_FOR_SLOT_DETAIL,
    )
    assert await _jobs(connection, world) == []
    assert _asked_across(rig.text_judge) == []

    await run_validation_jobs(sessions, rig)
    again = _cross(await refresh_report(client, auth, world, creative, running["report_id"]))

    assert again["job_id"] is not None
    assert len(await _jobs(connection, world)) == 1


@CAN_PASS
async def test_a_cross_media_job_that_stopped_leaves_the_check_needing_review(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    sessions: Sessions,
    connection: AsyncConnection,
) -> None:
    rig = make_rig()
    asset = await upload_image(connection, world, rig)
    creative = await create_client_creative(client, auth, world, [asset], caption=CAPTION)
    queued = await _read_texts(client, auth, world, sessions, rig, creative)
    job_id = _cross(queued)["job_id"]
    async with as_tenant_owner(connection, world.a.tenant_id):
        await connection.execute(
            text(
                "UPDATE jobs SET state = 'FAILED', failure_message = 'synthetic stop'"
                " WHERE id = :id"
            ),
            {"id": job_id},
        )

    done = await refresh_report(client, auth, world, creative, queued["report_id"])

    cross = _cross(done)
    assert (cross["status"], cross["outcome"]) == ("COMPLETED", "NEEDS_REVIEW")
    assert (cross["job_id"], cross["validation_run_id"]) == (job_id, None)
    assert any("synthetic stop" in gap["reason"] for gap in cross["coverage_gaps"])
    assert (done["outcome"], done["ready_for_approval"]) == ("NEEDS_REVIEW", False)


@CAN_PASS
async def test_a_worker_that_finds_no_stored_text_for_the_pin_fails_the_job_and_never_passes(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    sessions: Sessions,
    connection: AsyncConnection,
) -> None:
    rig = make_rig()
    asset = await upload_image(connection, world, rig)
    creative = await create_client_creative(client, auth, world, [asset], caption=CAPTION)
    queued = await _read_texts(client, auth, world, sessions, rig, creative)
    # The worker reads the texts again from the stored runs, by the pinned asset, checksum and
    # storage version, never from the request: with no run left for the image's pin it has
    # nothing to judge.
    async with as_tenant_owner(connection, world.a.tenant_id):
        await connection.execute(
            text(
                "UPDATE validation_runs SET asset_s3_version_id = 'other-version'"
                " WHERE input_kind = 'image'"
            )
        )

    await run_validation_jobs(sessions, rig)
    done = await refresh_report(client, auth, world, creative, queued["report_id"])

    assert await _jobs(connection, world) == [
        (UUID(_cross(queued)["job_id"]), ExecutionState.FAILED)
    ]
    assert await _runs(connection, world) == []
    assert _asked_across(rig.text_judge) == []
    cross = _cross(done)
    assert (cross["status"], cross["outcome"]) == ("COMPLETED", "NEEDS_REVIEW")
    assert (done["outcome"], done["ready_for_approval"]) == ("NEEDS_REVIEW", False)


@CAN_PASS
async def test_another_tenant_cannot_see_the_cross_media_job_or_run(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    sessions: Sessions,
    connection: AsyncConnection,
) -> None:
    rig = make_rig()
    asset = await upload_image(connection, world, rig)
    creative = await create_client_creative(client, auth, world, [asset], caption=CAPTION)
    _, done = await report_and_refresh(client, auth, world, sessions, rig, creative)
    job_id = _cross(done)["job_id"]

    await bind_test_tenant(connection, world.b.tenant_id)
    jobs = await connection.scalar(text("SELECT count(*) FROM jobs WHERE id = :id"), {"id": job_id})
    runs = await connection.scalar(
        text("SELECT count(*) FROM validation_runs WHERE id = :id"), {"id": job_id}
    )
    assert (jobs, runs) == (0, 0)
