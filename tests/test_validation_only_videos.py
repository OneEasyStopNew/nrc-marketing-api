# Uploaded videos of validation-only creatives (NRC-40) checked by NRC-9's video validation: the
# report queues the same video validation job a generated creative's video gets, the worker reads
# the pinned stored version and stores the run for the client creative version, and a refresh puts
# its result in the combined report. The frame sampler, OCR, transcriber, video model and storage
# are the scripted fakes of tests.video_rig; nothing here touches the network or needs ffmpeg.

import json
from collections.abc import Iterator
from typing import Any

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncConnection

from app.core.config import get_settings
from app.models import Job, ValidationRun
from app.models.enums import ExecutionState, ValidationInputKind
from app.services.providers.base import ProviderRejectedError
from app.services.validation_only.media_checks import VIDEO_WAITS_ON
from app.services.validations import (
    CROSS_MEDIA_JOB_KIND,
    JOB_KIND_BY_INPUT,
    VALIDATION_RUN_EVENT,
    VIDEO_JOB_KIND,
)
from app.workers.connector import JobHandler, JobRunHandler, ValidationJobHandler, run_once
from scripts.import_policy_graph import PolicyGraphImport, load_synthetic_graph
from scripts.seed_demo import SYNTHETIC_FACTS
from tests.conftest import AuthHeaders, Sessions, World, bind_test_tenant, owner_sql
from tests.validation_only_world import (
    CAPTION,
    PassingJudge,
    create_client_creative,
    imagery_judged_rest_by_code,
    refresh_report,
    request_report,
)
from tests.video_rig import (
    CLEAN_SCREEN,
    DISCLOSURE,
    ELIGIBILITY,
    Rig,
    make_rig,
    make_transcript,
    stored_video,
)

VIDEO_BYTES = b"synthetic client video bytes, not a real clip"
# The caption and the video's text agree, and REC-09 (the video model's) is the only semantic
# rule: a clean caption and a clean video can pass across media.
CAPTION_CAN_PASS = pytest.mark.parametrize("graph", [imagery_judged_rest_by_code()])


@pytest.fixture
def graph() -> PolicyGraphImport:
    return load_synthetic_graph()


@pytest.fixture(autouse=True)
def video_mode_on() -> Iterator[None]:
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("APP_ENV", "local")
        patch.setenv("VALIDATION_MODEL_MODE", "simulator")
        patch.setenv("VIDEO_VALIDATION_MODE", "simulator")
        get_settings.cache_clear()
        yield
    get_settings.cache_clear()


@pytest.fixture
def rig(monkeypatch: pytest.MonkeyPatch) -> Rig:
    return make_rig(monkeypatch)


async def _upload(
    connection: AsyncConnection, world: World, rig: Rig, data: bytes = VIDEO_BYTES
) -> str:
    # A READY video upload whose stored bytes the fake storage serves.
    asset = await stored_video(connection, world.a, data)
    [[key]] = await owner_sql(
        connection, world.a.tenant_id, "SELECT s3_key FROM assets WHERE id = :id", {"id": asset}
    )
    rig.storage.objects[str(key)] = data
    return asset


async def _run_jobs(sessions: Sessions, rig: Rig) -> int:
    # The video jobs, the caption job every captioned version gets and the cross-media job of a
    # version with two texts.
    handlers: dict[str, JobHandler] = {
        VIDEO_JOB_KIND: rig.handler(),
        JOB_KIND_BY_INPUT[ValidationInputKind.TEXT]: ValidationJobHandler(
            judge=PassingJudge("text-model")
        ),
        CROSS_MEDIA_JOB_KIND: ValidationJobHandler(judge=PassingJudge("text-model")),
    }
    return await run_once(
        sessions,
        {},
        None,
        get_settings(),
        event_handlers={VALIDATION_RUN_EVENT: JobRunHandler(handlers)},
    )


async def _report_and_refresh(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    sessions: Sessions,
    rig: Rig,
    creative: str,
) -> tuple[dict[str, Any], dict[str, Any]]:
    running = await request_report(client, auth, world, creative)
    done = running
    # The cross-media job is queued once the texts are read, so it takes a second round.
    for _ in range(3):
        await _run_jobs(sessions, rig)
        done = await refresh_report(client, auth, world, creative, running["report_id"])
        if done["state"] != "RUNNING":
            break
    return running, done


def _component(report: dict[str, Any], name: str) -> dict[str, Any]:
    found: dict[str, Any] = next(c for c in report["components"] if c["component"] == name)
    return found


def _blockers(report: dict[str, Any]) -> set[tuple[str, str | None]]:
    return {(b["code"], b.get("component")) for b in report["blockers"]}


async def _video_runs(connection: AsyncConnection, world: World) -> list[ValidationRun]:
    await bind_test_tenant(connection, world.a.tenant_id)
    result = await connection.execute(
        select(ValidationRun)
        .where(ValidationRun.input_kind == ValidationInputKind.VIDEO)
        .order_by(ValidationRun.created_at)
    )
    return [ValidationRun(**row._mapping) for row in result]


async def _video_jobs(connection: AsyncConnection, world: World) -> list[ExecutionState]:
    await bind_test_tenant(connection, world.a.tenant_id)
    rows = await connection.execute(
        select(Job.state).where(Job.kind == VIDEO_JOB_KIND).order_by(Job.created_at)
    )
    return list(rows.scalars())


# ---- Waiting, pass and fail.


async def test_a_queued_video_keeps_the_report_waiting_on_its_nrc9_job(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    connection: AsyncConnection,
    rig: Rig,
) -> None:
    asset = await _upload(connection, world, rig)
    creative = await create_client_creative(client, auth, world, [asset], caption=CAPTION)

    running = await request_report(client, auth, world, creative)

    assert (running["state"], running["outcome"], running["ready_for_approval"]) == (
        "RUNNING",
        None,
        False,
    )
    video = _component(running, "video")
    assert (video["status"], video["outcome"], video["waits_on"]) == (
        "PENDING",
        None,
        VIDEO_WAITS_ON,
    )
    [check] = video["media_checks"]
    assert (check["asset_id"], check["status"], check["storage_version_id"]) == (
        asset,
        "PENDING",
        "v1",
    )
    assert check["job_id"] is not None
    # The caption can't be read with the video's text until the video is read.
    cross = _component(running, "cross_media")
    assert (cross["status"], cross["waits_on"]) == ("PENDING", VIDEO_WAITS_ON)
    assert ("COMPONENT_PENDING", "video") in _blockers(running)
    assert await _video_jobs(connection, world) == [ExecutionState.QUEUED]
    # Nothing was read or judged before the worker ran.
    assert (rig.ocr.calls, rig.transcriber.calls, rig.judge.prompts) == ([], 0, [])


async def test_a_clean_video_is_checked_by_nrc9_and_its_stored_run_makes_the_report_pass(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    sessions: Sessions,
    connection: AsyncConnection,
    rig: Rig,
) -> None:
    asset = await _upload(connection, world, rig)
    # No caption: the video alone must carry the disclosure, and nothing is read across media.
    creative = await create_client_creative(client, auth, world, [asset])

    running, done = await _report_and_refresh(client, auth, world, sessions, rig, creative)

    [waiting] = _component(running, "video")["media_checks"]
    assert (done["state"], done["outcome"], done["ready_for_approval"]) == (
        "SUCCEEDED",
        "PASS",
        True,
    )
    video = _component(done, "video")
    assert (video["status"], video["outcome"], video["waits_on"]) == ("COMPLETED", "PASS", None)
    [check] = video["media_checks"]
    assert (check["status"], check["outcome"], check["ocr_engine_version"]) == (
        "COMPLETED",
        "PASS",
        "test-ocr",
    )
    assert check["validation_run_id"] == waiting["job_id"]
    assert {r["result"] for r in check["rule_results"]} == {"PASS"}
    assert "NRC-9 video validation" in check["detail"]
    # The disclosure read on screen and in the speech counts for the whole content.
    disclosures = _component(done, "disclosures")
    assert (disclosures["status"], disclosures["outcome"]) == ("COMPLETED", "PASS")
    # The worker read exactly the pinned stored version, and the model was asked once.
    assert [version for _, version in rig.storage.downloads] == ["v1"]
    assert len(rig.judge.prompts) == 1
    [run] = await _video_runs(connection, world)
    assert str(run.id) == waiting["job_id"]
    assert (run.creative_id, run.creative_version) == (None, None)
    assert (str(run.client_creative_id), run.client_creative_version) == (creative, 1)
    assert (str(run.asset_id), run.asset_s3_version_id) == (asset, "v1")
    # Checked against the tenant's active policy version, pinned on the job.
    assert run.policy_bundle_version == done["policy_bundle_version"]
    # The run keeps what it read (screen and speech, no time labels) for cross-media checks, and
    # the Needs IRB flag the approval review reads; the API never returns the text.
    ocr = run.result["ocr"]
    assert isinstance(ocr, dict)
    read = str(ocr["text"])
    assert read.splitlines()[0] == CLEAN_SCREEN[0]
    assert "Talk with a nurse today." in read
    assert " ms]" not in read
    assert "complete" not in ocr
    assert run.result["irb_flag"] is not None
    assert "Talk with a nurse today." not in json.dumps(done)
    assert await _video_jobs(connection, world) == [ExecutionState.SUCCEEDED]


async def test_the_same_video_again_reuses_the_stored_run_without_a_new_job(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    sessions: Sessions,
    connection: AsyncConnection,
    rig: Rig,
) -> None:
    asset = await _upload(connection, world, rig)
    first = await create_client_creative(client, auth, world, [asset])
    await _report_and_refresh(client, auth, world, sessions, rig, first)
    other = await create_client_creative(client, auth, world, [asset])

    again = await request_report(client, auth, world, other)

    video = _component(again, "video")
    assert (video["status"], video["outcome"]) == ("COMPLETED", "PASS")
    [check] = video["media_checks"]
    assert check["job_id"] is None
    runs = await _video_runs(connection, world)
    assert len(runs) == 2
    assert {str(run.client_creative_id) for run in runs} == {first, other}
    assert await _video_jobs(connection, world) == [ExecutionState.SUCCEEDED]
    assert len(rig.judge.prompts) == 1


async def test_a_video_the_model_fails_fails_the_report_with_its_findings(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    sessions: Sessions,
    connection: AsyncConnection,
    rig: Rig,
) -> None:
    rig.judge.fail = {"REC-02": {"explanation": "Compares the treatment favourably."}}
    asset = await _upload(connection, world, rig)
    creative = await create_client_creative(client, auth, world, [asset])

    _, done = await _report_and_refresh(client, auth, world, sessions, rig, creative)

    assert (done["state"], done["outcome"], done["ready_for_approval"]) == (
        "SUCCEEDED",
        "FAIL",
        False,
    )
    video = _component(done, "video")
    assert (video["status"], video["outcome"]) == ("COMPLETED", "FAIL")
    assert {r["rule_id"]: r["result"] for r in video["rule_results"]}["REC-02"] == "FAIL"
    assert "REC-02" in {f["rule_id"] for f in video["findings"]}
    assert ("OUTCOME_FAIL", None) in _blockers(done)


@pytest.fixture
def irb_every_post(monkeypatch: pytest.MonkeyPatch) -> None:
    # The seeded study asks for IRB review of every post; set before the world is seeded.
    monkeypatch.setitem(SYNTHETIC_FACTS, "irb_review_every_post", True)


@pytest.mark.usefixtures("irb_every_post")
async def test_the_video_run_carries_the_irb_flag_into_the_report_it_backs(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    sessions: Sessions,
    connection: AsyncConnection,
    rig: Rig,
) -> None:
    asset = await _upload(connection, world, rig)
    creative = await create_client_creative(client, auth, world, [asset])

    _, done = await _report_and_refresh(client, auth, world, sessions, rig, creative)

    # A notice beside the outcome (NRC-67): the video still passes.
    assert (done["outcome"], done["ready_for_approval"]) == ("PASS", True)
    [run] = await _video_runs(connection, world)
    flag = run.result["irb_flag"]
    assert isinstance(flag, dict)
    assert (flag["needed"], flag["reasons"]) == (True, ["STUDY_SETTING"])
    # The approval review lists the flags of the runs the report names (report_irb_flags).
    [check] = _component(done, "video")["media_checks"]
    assert check["validation_run_id"] == str(run.id)


# ---- A video that can't be checked, or not in full: never a pass.


async def test_bytes_that_no_longer_match_the_pin_are_an_extraction_failure(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    sessions: Sessions,
    connection: AsyncConnection,
    rig: Rig,
) -> None:
    asset = await _upload(connection, world, rig)
    creative = await create_client_creative(client, auth, world, [asset])
    # The object under the key now holds other bytes than the checksum the upload recorded.
    key = next(iter(rig.storage.objects))
    rig.storage.objects[key] = b"other bytes of the same video key"

    _, done = await _report_and_refresh(client, auth, world, sessions, rig, creative)

    video = _component(done, "video")
    assert (video["status"], video["outcome"]) == ("EXTRACTION_FAILED", None)
    [check] = video["media_checks"]
    assert check["status"] == "EXTRACTION_FAILED"
    assert check["validation_run_id"] is None
    assert "could not be checked" in check["detail"]
    assert (done["outcome"], done["ready_for_approval"]) == ("NEEDS_REVIEW", False)
    assert ("EXTRACTION_FAILED", "video") in _blockers(done)
    assert (rig.ocr.calls, rig.judge.prompts) == ([], [])
    assert await _video_runs(connection, world) == []
    assert await _video_jobs(connection, world) == [ExecutionState.FAILED]


@CAPTION_CAN_PASS
async def test_speech_that_was_not_transcribed_needs_review_and_is_never_clean_across_media(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    sessions: Sessions,
    connection: AsyncConnection,
    rig: Rig,
) -> None:
    rig.transcriber.errors = [ProviderRejectedError("could not process")]
    asset = await _upload(connection, world, rig)
    creative = await create_client_creative(client, auth, world, [asset], caption=CAPTION)

    _, done = await _report_and_refresh(client, auth, world, sessions, rig, creative)

    video = _component(done, "video")
    assert (video["status"], video["outcome"]) == ("COMPLETED", "NEEDS_REVIEW")
    # The screen was read, the speech was not: what was read is checked, and can't pass.
    cross = _component(done, "cross_media")
    assert (cross["status"], cross["outcome"]) == ("COMPLETED", "NEEDS_REVIEW")
    assert any("incomplete" in gap["reason"] for gap in cross["coverage_gaps"])
    assert (done["outcome"], done["ready_for_approval"]) == ("NEEDS_REVIEW", False)
    [run] = await _video_runs(connection, world)
    ocr = run.result["ocr"]
    assert isinstance(ocr, dict)
    assert ocr["complete"] is False


# ---- The caption and the video's text read together.


@CAPTION_CAN_PASS
async def test_a_disclosure_spoken_in_the_video_covers_a_caption_without_it(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    sessions: Sessions,
    connection: AsyncConnection,
    rig: Rig,
) -> None:
    # Neither the caption nor the screen shows the disclosure; the speech says it.
    rig.ocr.lines = lambda ms: (ELIGIBILITY,)
    rig.transcriber.transcript = make_transcript(DISCLOSURE)
    asset = await _upload(connection, world, rig)
    creative = await create_client_creative(client, auth, world, [asset], caption=ELIGIBILITY)

    _, done = await _report_and_refresh(client, auth, world, sessions, rig, creative)

    disclosures = _component(done, "disclosures")
    assert (disclosures["status"], disclosures["outcome"]) == ("COMPLETED", "PASS")
    assert disclosures["detail"] == "Required disclosure found."
    assert {r["result"] for r in disclosures["rule_results"]} == {"PASS"}


@CAPTION_CAN_PASS
async def test_age_ranges_that_differ_between_caption_and_video_fail_the_report(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    sessions: Sessions,
    connection: AsyncConnection,
    rig: Rig,
) -> None:
    asset = await _upload(connection, world, rig)
    # Ages 30 to 75 in the caption, 18 to 75 on screen: together the content contradicts itself.
    caption = f"Adults aged 30 to 75 with high blood pressure may be able to join. {DISCLOSURE}"
    creative = await create_client_creative(client, auth, world, [asset], caption=caption)

    _, done = await _report_and_refresh(client, auth, world, sessions, rig, creative)

    cross = _component(done, "cross_media")
    assert (cross["status"], cross["outcome"]) == ("COMPLETED", "FAIL")
    [finding] = cross["findings"]
    assert finding["rule_id"] == "REC-08"
    assert "the caption (30 to 75)" in finding["explanation"]
    assert "the video (18 to 75)" in finding["explanation"]
    assert (done["outcome"], done["ready_for_approval"]) == ("FAIL", False)
