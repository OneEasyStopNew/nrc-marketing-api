# Uploaded images of validation-only creatives (NRC-40) checked by NRC-8's image validation: the
# report queues the same image validation job a generated creative's image gets, the worker reads
# the pinned stored version and stores the run for the client creative version, and a refresh puts
# its result in the combined report. OCR, the judges and storage are scripted fakes; nothing here
# touches the network, and nothing here generates anything.

import asyncio
import hashlib
import json
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from io import BytesIO
from typing import Any
from uuid import uuid4

import httpx
import pytest
from alembic import command
from alembic.config import Config
from PIL import Image
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncConnection, create_async_engine
from sqlalchemy.pool import NullPool

from app.core.config import get_settings
from app.models import CreditReservation, Job, ValidationRun
from app.models.enums import CheckType, ExecutionState, PostFormat
from app.schemas import validation_only as validation_only_schemas
from app.services.providers.base import ProviderError, ProviderRejectedError
from app.services.providers.higgsfield import HiggsfieldProvider
from app.services.providers.ocr import OcrResult, OcrWord
from app.services.providers.simulator import SimulatedImageProvider
from app.services.providers.text_judge import JudgeReply, JudgeRequest
from app.services.storage import StorageError
from app.services.validation_only.components import CROSS_MEDIA_PROVIDER
from app.services.validation_only.disclosures import COVERED_REASON
from app.services.validation_only.images import IMAGE_WAITS_ON
from app.services.validations import IMAGE_JOB_KIND, VALIDATION_RUN_EVENT
from app.workers.connector import ImageValidationHandler, JobRunHandler, run_once
from scripts.import_policy_graph import PolicyGraphImport, import_policy_graph, load_synthetic_graph
from scripts.seed_demo import demo_policy_rules
from tests.conftest import (
    ROOT,
    AuthHeaders,
    IntegrationEnv,
    Sessions,
    World,
    add_policy_bundle,
    as_tenant_owner,
    bind_test_tenant,
    count_rows,
    owner_session,
    seed_uploaded_asset,
)

API = "/v1/marketing"
CLIENT = f"{API}/client-creatives"
BUCKET = "synthetic-bucket"
DISCLOSURE = "This is a research study. Taking part is voluntary."
ELIGIBILITY = "Adults aged 18 to 75 with high blood pressure may be able to join."
CLEAN = (ELIGIBILITY, DISCLOSURE)
RISKY = ("A cure for high blood pressure", *CLEAN)
# The revision before this ticket's migration (validation-only image runs).
BEFORE_CLIENT_IMAGE_RUNS = "46b9077ad6c3"


@pytest.fixture
def graph() -> PolicyGraphImport:
    # The real synthetic graph: the semantic rules are judged by the (scripted) judges.
    return load_synthetic_graph()


@pytest.fixture(autouse=True)
def image_mode_on() -> Iterator[None]:
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("APP_ENV", "local")
        patch.setenv("VALIDATION_MODEL_MODE", "simulator")
        patch.setenv("IMAGE_VALIDATION_MODE", "simulator")
        get_settings.cache_clear()
        yield
    get_settings.cache_clear()


def _png(color: int = 255) -> bytes:
    out = BytesIO()
    Image.new("RGB", (20, 10), (color, color, color)).save(out, format="PNG")
    return out.getvalue()


def _ocr_of(*lines: str) -> OcrResult:
    # Every word of line i gets a box on row i.
    return OcrResult(
        lines=tuple(
            tuple(
                OcrWord(word, (0.1 * n, 0.1 * row, 0.1 * n + 0.08, 0.1 * row + 0.05), 99.0)
                for n, word in enumerate(line.split(), start=1)
            )
            for row, line in enumerate(lines)
        ),
        engine_version="test-ocr",
        is_simulated=False,
    )


@dataclass
class ScriptedOcr:
    """Reads the text scripted for each image's bytes (the default for any other image)."""

    default: OcrResult | ProviderError
    by_image: dict[bytes, OcrResult] = field(default_factory=dict)
    images: list[bytes] = field(default_factory=list)
    engine_version: str = "test-ocr"
    is_simulated: bool = False

    async def read(self, image: bytes) -> OcrResult:
        self.images.append(image)
        outcome = self.by_image.get(image, self.default)
        if isinstance(outcome, ProviderError):
            raise outcome
        return outcome


@dataclass
class FakeStorage:
    bucket: str = BUCKET
    objects: dict[str, bytes] = field(default_factory=dict)
    reads: list[tuple[str, str | None]] = field(default_factory=list)

    async def read(self, key: str, *, version_id: str | None = None) -> bytes:
        self.reads.append((key, version_id))
        if key not in self.objects:
            raise StorageError
        return self.objects[key]


@dataclass
class PassingJudge:
    """A non-simulated judge that answers every rule PASS."""

    model_id: str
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


@dataclass
class Rig:
    ocr: ScriptedOcr
    storage: FakeStorage = field(default_factory=FakeStorage)
    text_judge: PassingJudge = field(default_factory=lambda: PassingJudge("text-model"))
    image_judge: PassingJudge = field(default_factory=lambda: PassingJudge("image-model"))

    def handler(self) -> ImageValidationHandler:
        return ImageValidationHandler(
            ocr=self.ocr,
            text_judge=self.text_judge,
            image_judge=self.image_judge,
            storage=self.storage,
        )


def _rig(ocr: OcrResult | ProviderError | None = None) -> Rig:
    return Rig(ScriptedOcr(ocr if ocr is not None else _ocr_of(*CLEAN)))


async def _image(
    connection: AsyncConnection,
    world: World,
    rig: Rig,
    content: bytes | None = None,
    **options: Any,
) -> str:
    # A READY upload whose stored bytes the fake storage serves.
    data = content if content is not None else _png()
    key = f"uploads/{uuid4()}.png"
    asset = await seed_uploaded_asset(
        connection,
        world.a,
        checksum=hashlib.sha256(data).hexdigest(),
        size_bytes=len(data),
        key=key,
        **options,
    )
    rig.storage.objects[key] = data
    return asset


async def _create(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    media: list[str],
    caption: str | None = None,
) -> str:
    body: dict[str, Any] = {
        "study_id": str(world.a.study_id),
        "language": "en",
        "channel": "facebook",
        "post_format": "feed_image",
        "media_asset_ids": media,
    }
    if caption is not None:
        body["caption"] = caption
    response = await client.post(
        CLIENT,
        headers=auth("creator-a", world.a.tenant_id, **{"Idempotency-Key": uuid4().hex}),
        json=body,
    )
    assert response.status_code == 201, response.text
    return str(response.json()["id"])


async def _report(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, creative: str, version: int = 1
) -> dict[str, Any]:
    response = await client.post(
        f"{CLIENT}/{creative}/validation-reports",
        headers=auth("creator-a", world.a.tenant_id, **{"Idempotency-Key": uuid4().hex}),
        json={"version": version},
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


async def _work(sessions: Sessions, rig: Rig) -> int:
    return await run_once(
        sessions,
        {},
        None,
        get_settings(),
        event_handlers={VALIDATION_RUN_EVENT: JobRunHandler({IMAGE_JOB_KIND: rig.handler()})},
    )


async def _checked(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    sessions: Sessions,
    rig: Rig,
    creative: str,
) -> tuple[dict[str, Any], dict[str, Any]]:
    # Report, let the worker run the image job(s), refresh: the running and the settled report.
    running = await _report(client, auth, world, creative)
    await _work(sessions, rig)
    return running, await _refresh(client, auth, world, creative, running["report_id"])


def _image_component(report: dict[str, Any]) -> dict[str, Any]:
    image: dict[str, Any] = next(c for c in report["components"] if c["component"] == "image")
    return image


def _blockers(report: dict[str, Any]) -> set[tuple[str, str | None]]:
    return {(b["code"], b.get("component")) for b in report["blockers"]}


async def _runs(connection: AsyncConnection, world: World) -> list[ValidationRun]:
    await bind_test_tenant(connection, world.a.tenant_id)
    result = await connection.execute(select(ValidationRun).order_by(ValidationRun.created_at))
    return [ValidationRun(**row._mapping) for row in result]


async def _jobs(connection: AsyncConnection, world: World) -> list[tuple[str, ExecutionState]]:
    await bind_test_tenant(connection, world.a.tenant_id)
    rows = await connection.execute(select(Job.kind, Job.state).order_by(Job.created_at))
    return [(kind, state) for kind, state in rows]


def _forbid_generation(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    calls: list[str] = []

    def forbid(name: str) -> Callable[..., Any]:
        async def called(*args: object, **kwargs: object) -> None:
            calls.append(name)
            raise AssertionError(f"generation provider called: {name}")

        return called

    for provider in (HiggsfieldProvider, SimulatedImageProvider):
        for method in ("estimate_cost_usd", "submit", "get_status", "fetch_output"):
            monkeypatch.setattr(provider, method, forbid(f"{provider.__name__}.{method}"))
    return calls


# ---- One uploaded image: checked, stored, reported.


async def test_a_clean_upload_is_checked_by_nrc8_and_its_stored_run_makes_the_report_pass(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    sessions: Sessions,
    connection: AsyncConnection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    generation_calls = _forbid_generation(monkeypatch)
    rig = _rig()
    asset = await _image(connection, world, rig)
    creative = await _create(client, auth, world, [asset])

    running, done = await _checked(client, auth, world, sessions, rig, creative)

    # While the job runs, the report waits for it and says which job.
    assert (running["state"], running["outcome"]) == ("RUNNING", None)
    pending = _image_component(running)
    assert pending["status"] == "PENDING"
    [waiting] = pending["media_checks"]
    assert waiting["job_id"] is not None
    assert ("COMPONENT_PENDING", "image") in _blockers(running)
    # Then the stored NRC-8 run decides it.
    assert (done["state"], done["outcome"], done["ready_for_approval"]) == (
        "SUCCEEDED",
        "PASS",
        True,
    )
    image = _image_component(done)
    assert (image["status"], image["outcome"]) == ("COMPLETED", "PASS")
    [check] = image["media_checks"]
    assert check["asset_id"] == asset
    assert check["validation_run_id"] == waiting["job_id"]
    assert (check["status"], check["outcome"], check["ocr_engine_version"]) == (
        "COMPLETED",
        "PASS",
        "test-ocr",
    )
    assert {r["result"] for r in check["rule_results"]} == {"PASS"}
    # The disclosure read from the image counts for the whole content.
    disclosures = next(c for c in done["components"] if c["component"] == "disclosures")
    assert disclosures["outcome"] == "PASS"
    # The worker read exactly the pinned stored version.
    assert [version for _, version in rig.storage.reads] == ["v1"]
    [run] = await _runs(connection, world)
    assert str(run.id) == waiting["job_id"]
    assert (run.creative_id, run.creative_version) == (None, None)
    assert (str(run.client_creative_id), run.client_creative_version) == (creative, 1)
    assert (str(run.asset_id), run.asset_s3_version_id) == (asset, "v1")
    assert run.asset_checksum_sha256 == check["checksum_sha256"]
    # Only the image check ran: no generation job, no credits, no generation provider.
    assert await _jobs(connection, world) == [(IMAGE_JOB_KIND, ExecutionState.SUCCEEDED)]
    assert await count_rows(connection, CreditReservation) == 0
    assert generation_calls == []


async def test_a_prohibited_phrase_in_the_image_fails_the_report_with_ocr_evidence(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    sessions: Sessions,
    connection: AsyncConnection,
) -> None:
    rig = _rig(_ocr_of(*RISKY))
    asset = await _image(connection, world, rig)
    creative = await _create(client, auth, world, [asset])

    _, done = await _checked(client, auth, world, sessions, rig, creative)

    assert (done["state"], done["outcome"], done["ready_for_approval"]) == (
        "SUCCEEDED",
        "FAIL",
        False,
    )
    image = _image_component(done)
    assert (image["status"], image["outcome"]) == ("COMPLETED", "FAIL")
    [finding] = [f for f in image["media_checks"][0]["findings"] if f["rule_id"] == "REC-01"]
    assert finding["offending_excerpt"].lower() == "cure"
    assert finding["region_source"] == "ocr"
    assert finding["image_region"] is not None
    assert ("OUTCOME_FAIL", None) in _blockers(done)


async def test_text_that_could_not_be_read_needs_review_and_never_passes(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    sessions: Sessions,
    connection: AsyncConnection,
) -> None:
    rig = _rig(ProviderRejectedError("the OCR service refused the image"))
    asset = await _image(connection, world, rig)
    creative = await _create(client, auth, world, [asset])

    _, done = await _checked(client, auth, world, sessions, rig, creative)

    assert (done["outcome"], done["ready_for_approval"]) == ("NEEDS_REVIEW", False)
    [check] = _image_component(done)["media_checks"]
    assert (check["status"], check["outcome"]) == ("COMPLETED", "NEEDS_REVIEW")
    assert {r["result"] for r in check["rule_results"]} == {"UNABLE_TO_ASSESS"}
    assert (rig.text_judge.requests, rig.image_judge.requests) == ([], [])


async def test_bytes_that_no_longer_match_the_pin_are_an_extraction_failure(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    sessions: Sessions,
    connection: AsyncConnection,
) -> None:
    rig = _rig()
    asset = await _image(connection, world, rig)
    creative = await _create(client, auth, world, [asset])
    # The object under the key now holds other bytes than the checksum the upload recorded.
    key = next(iter(rig.storage.objects))
    rig.storage.objects[key] = _png(10)

    _, done = await _checked(client, auth, world, sessions, rig, creative)

    image = _image_component(done)
    assert (image["status"], image["outcome"]) == ("EXTRACTION_FAILED", None)
    [check] = image["media_checks"]
    assert check["status"] == "EXTRACTION_FAILED"
    assert check["validation_run_id"] is None
    assert "recorded hash" in check["detail"]
    assert (done["outcome"], done["ready_for_approval"]) == ("NEEDS_REVIEW", False)
    assert ("EXTRACTION_FAILED", "image") in _blockers(done)
    assert rig.ocr.images == []
    assert await _runs(connection, world) == []


async def test_with_image_validation_off_the_image_is_not_available_and_nothing_is_queued(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    connection: AsyncConnection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("IMAGE_VALIDATION_MODE", "off")
    get_settings.cache_clear()
    rig = _rig()
    asset = await _image(connection, world, rig)
    creative = await _create(client, auth, world, [asset])

    report = await _report(client, auth, world, creative)

    image = _image_component(report)
    assert (image["status"], image["outcome"]) == ("NOT_AVAILABLE", None)
    assert "IMAGE_VALIDATION_MODE=off" in image["detail"]
    assert report["outcome"] == "NEEDS_REVIEW"
    assert ("COMPONENT_NOT_AVAILABLE", "image") in _blockers(report)
    assert await _jobs(connection, world) == []


async def test_an_image_without_a_storage_version_is_not_checked_and_never_passes(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    connection: AsyncConnection,
) -> None:
    rig = _rig()
    asset = await _image(connection, world, rig, version=None)
    creative = await _create(client, auth, world, [asset])

    report = await _report(client, auth, world, creative)

    [check] = _image_component(report)["media_checks"]
    assert check["status"] == "NOT_AVAILABLE"
    assert report["outcome"] == "NEEDS_REVIEW"
    assert ("STORAGE_VERSION_MISSING", "image") in _blockers(report)
    assert await _jobs(connection, world) == []


# ---- The same image again: the stored run is reused; a new policy version runs again.


async def test_the_same_image_again_reuses_the_stored_run_without_a_new_job(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    sessions: Sessions,
    connection: AsyncConnection,
) -> None:
    rig = _rig()
    asset = await _image(connection, world, rig)
    creative = await _create(client, auth, world, [asset])
    _, first = await _checked(client, auth, world, sessions, rig, creative)
    other = await _create(client, auth, world, [asset])

    again = await _report(client, auth, world, other)

    # Settled at once from the stored run: no job, no second OCR read.
    assert (again["state"], again["outcome"]) == ("SUCCEEDED", "PASS")
    [check] = _image_component(again)["media_checks"]
    [first_check] = _image_component(first)["media_checks"]
    assert check["job_id"] is None
    assert check["validation_run_id"] != first_check["validation_run_id"]
    assert len(rig.ocr.images) == 1
    assert await _jobs(connection, world) == [(IMAGE_JOB_KIND, ExecutionState.SUCCEEDED)]
    original, copy = await _runs(connection, world)
    assert copy.source_run_id == original.id
    assert (str(copy.client_creative_id), copy.client_creative_version) == (other, 1)
    assert (copy.asset_id, copy.asset_s3_version_id) == (original.asset_id, "v1")


async def test_a_new_policy_version_checks_the_image_again(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    sessions: Sessions,
    connection: AsyncConnection,
) -> None:
    rig = _rig()
    asset = await _image(connection, world, rig)
    creative = await _create(client, auth, world, [asset])
    await _checked(client, auth, world, sessions, rig, creative)
    async with as_tenant_owner(connection, world.a.tenant_id):
        bundle = await add_policy_bundle(
            connection, world.a.tenant_id, 2, rules=demo_policy_rules()
        )
    async with owner_session(connection, world.a.tenant_id) as db:
        await import_policy_graph(db, world.a.tenant_id, bundle, load_synthetic_graph())

    running, done = await _checked(client, auth, world, sessions, rig, creative)

    assert running["state"] == "RUNNING"
    assert done["policy_bundle_version"] == 2
    assert done["outcome"] == "PASS"
    assert len(rig.ocr.images) == 2
    runs = await _runs(connection, world)
    assert [run.policy_bundle_version for run in runs] == [1, 2]
    assert [run.source_run_id for run in runs] == [None, None]


async def test_an_edit_that_keeps_the_image_joins_its_running_check(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    sessions: Sessions,
    connection: AsyncConnection,
) -> None:
    rig = _rig()
    asset = await _image(connection, world, rig)
    creative = await _create(client, auth, world, [asset], caption=DISCLOSURE)
    first = await _report(client, auth, world, creative)
    edited = await client.post(
        f"{CLIENT}/{creative}/versions",
        headers=auth(
            "creator-a",
            world.a.tenant_id,
            **{"Idempotency-Key": uuid4().hex, "If-Match": '"1"'},
        ),
        json={"caption": f"{ELIGIBILITY} {DISCLOSURE}"},
    )
    assert edited.status_code == 201, edited.text
    second = await _report(client, auth, world, creative, version=2)

    [first_check] = _image_component(first)["media_checks"]
    [second_check] = _image_component(second)["media_checks"]
    assert second_check["job_id"] == first_check["job_id"]
    await _work(sessions, rig)
    done = await _refresh(client, auth, world, creative, second["report_id"])

    [check] = _image_component(done)["media_checks"]
    assert check["status"] == "COMPLETED"
    assert len(rig.ocr.images) == 1
    original, copy = await _runs(connection, world)
    assert copy.source_run_id == original.id
    assert (original.client_creative_version, copy.client_creative_version) == (1, 2)
    assert check["validation_run_id"] == str(copy.id)


# ---- Several images: each checked on its own, the strictest wins.


async def test_each_image_of_a_carousel_is_checked_and_the_strictest_outcome_wins(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    sessions: Sessions,
    connection: AsyncConnection,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # No carousel post format exists yet (NRC-32): let feed_image take two items for this test.
    monkeypatch.setitem(validation_only_schemas.MAX_MEDIA_BY_FORMAT, PostFormat.FEED_IMAGE, 2)
    clean_bytes, risky_bytes = _png(255), _png(200)
    rig = _rig()
    rig.ocr.by_image[risky_bytes] = _ocr_of(*RISKY)
    clean = await _image(connection, world, rig, clean_bytes)
    risky = await _image(connection, world, rig, risky_bytes)
    creative = await _create(client, auth, world, [clean, risky])

    running, done = await _checked(client, auth, world, sessions, rig, creative)

    assert len({c["job_id"] for c in _image_component(running)["media_checks"]}) == 2
    image = _image_component(done)
    by_position = {c["position"]: c for c in image["media_checks"]}
    assert (by_position[0]["asset_id"], by_position[0]["outcome"]) == (clean, "PASS")
    assert (by_position[1]["asset_id"], by_position[1]["outcome"]) == (risky, "FAIL")
    assert (image["status"], image["outcome"]) == ("COMPLETED", "FAIL")
    assert done["outcome"] == "FAIL"
    # The component's rule results are the worst per rule over the images.
    assert {r["rule_id"]: r["result"] for r in image["rule_results"]}["REC-01"] == "FAIL"
    assert [f["rule_id"] for f in image["findings"]].count("REC-01") == 1
    runs = await _runs(connection, world)
    assert {str(run.asset_id) for run in runs} == {clean, risky}


# ---- Caption and image text read together (cross-media).


def _imagery_judged_rest_by_code() -> PolicyGraphImport:
    # Every rule checked by code but the imagery rule (REC-09, images only), which the scripted
    # vision judge decides: a clean caption can pass in the request and the image on the worker.
    base = load_synthetic_graph()
    return base.model_copy(
        update={
            "rules": [
                rule
                if rule.rule_id == "REC-09"
                else rule.model_copy(update={"check_type": CheckType.DETERMINISTIC})
                for rule in base.rules
            ]
        }
    )


CAPTION = f"{ELIGIBILITY} {DISCLOSURE}"
CAPTION_CAN_PASS = pytest.mark.parametrize("graph", [_imagery_judged_rest_by_code()])


def _component(report: dict[str, Any], name: str) -> dict[str, Any]:
    found: dict[str, Any] = next(c for c in report["components"] if c["component"] == name)
    return found


@CAPTION_CAN_PASS
async def test_an_image_and_a_clean_caption_read_together_pass_end_to_end(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    sessions: Sessions,
    connection: AsyncConnection,
) -> None:
    rig = _rig()
    asset = await _image(connection, world, rig)
    creative = await _create(client, auth, world, [asset], caption=CAPTION)

    running, done = await _checked(client, auth, world, sessions, rig, creative)

    # It waits for the image's text, then reads it with the caption.
    waiting = _component(running, "cross_media")
    assert (waiting["status"], waiting["waits_on"]) == ("PENDING", IMAGE_WAITS_ON)
    assert (done["state"], done["outcome"], done["ready_for_approval"]) == (
        "SUCCEEDED",
        "PASS",
        True,
    )
    assert done["blockers"] == []
    cross = _component(done, "cross_media")
    assert (cross["status"], cross["outcome"], cross["waits_on"]) == ("COMPLETED", "PASS", None)
    results = {r["rule_id"]: r["result"] for r in cross["rule_results"]}
    assert results["REC-08"] == "PASS"
    # The disclosure is judged per text and by the disclosure component, never across.
    assert "REC-07" not in results
    # The run keeps the text OCR read; the API never returns it.
    [run] = await _runs(connection, world)
    assert run.result["ocr"] == {
        "text": "\n".join(CLEAN),
        "low_confidence_words": 0,
        "is_simulated": False,
    }
    assert "\n".join(CLEAN) not in json.dumps(done)
    usage = await connection.execute(
        text("SELECT provider FROM usage_events WHERE provider = :provider"),
        {"provider": CROSS_MEDIA_PROVIDER},
    )
    assert len(usage.all()) == 1


@CAPTION_CAN_PASS
async def test_age_ranges_that_differ_between_caption_and_image_fail_the_report(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    sessions: Sessions,
    connection: AsyncConnection,
) -> None:
    rig = _rig()
    asset = await _image(connection, world, rig)
    # Ages 30 to 75 in the caption (inside the approved range: a review on its own), 18 to 75 on
    # the image (approved): together the content contradicts itself.
    caption = f"Adults aged 30 to 75 with high blood pressure may be able to join. {DISCLOSURE}"
    creative = await _create(client, auth, world, [asset], caption=caption)

    _, done = await _checked(client, auth, world, sessions, rig, creative)

    assert _component(done, "caption")["outcome"] == "NEEDS_REVIEW"
    assert _component(done, "image")["outcome"] == "PASS"
    cross = _component(done, "cross_media")
    assert (cross["status"], cross["outcome"]) == ("COMPLETED", "FAIL")
    [finding] = cross["findings"]
    assert finding["rule_id"] == "REC-08"
    assert "the caption (30 to 75)" in finding["explanation"]
    assert "the image (18 to 75)" in finding["explanation"]
    assert (done["outcome"], done["ready_for_approval"]) == ("FAIL", False)


@CAPTION_CAN_PASS
async def test_a_claim_split_between_image_and_caption_fails_the_report(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    sessions: Sessions,
    connection: AsyncConnection,
) -> None:
    # "FREE" ends the image, "Treatment" starts the caption: neither breaks a rule alone.
    rig = _rig(_ocr_of(*CLEAN, "Ask about FREE"))
    asset = await _image(connection, world, rig)
    caption = f"Treatment and parking are covered. {CAPTION}"
    creative = await _create(client, auth, world, [asset], caption=caption)

    _, done = await _checked(client, auth, world, sessions, rig, creative)

    assert _component(done, "caption")["outcome"] == "PASS"
    assert _component(done, "image")["outcome"] == "PASS"
    cross = _component(done, "cross_media")
    assert (cross["status"], cross["outcome"]) == ("COMPLETED", "FAIL")
    [finding] = cross["findings"]
    assert (finding["rule_id"], finding["offending_excerpt"]) == ("REC-05", "FREE Treatment")
    assert finding["explanation"].endswith("Split across the image and the caption.")
    assert done["outcome"] == "FAIL"


# ---- Disclosures (product decision, 10 Dec): the caption or the image is enough for an image
# post; only content where neither has it is flagged.


def _disclosure_result(results: list[dict[str, Any]]) -> dict[str, Any]:
    found: dict[str, Any] = next(r for r in results if r["rule_id"] == "REC-07")
    return found


@CAPTION_CAN_PASS
async def test_a_disclosure_in_the_caption_only_passes_the_image_post(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    sessions: Sessions,
    connection: AsyncConnection,
) -> None:
    rig = _rig(_ocr_of(ELIGIBILITY))
    asset = await _image(connection, world, rig)
    creative = await _create(client, auth, world, [asset], caption=CAPTION)

    _, done = await _checked(client, auth, world, sessions, rig, creative)

    # The image's own run fails REC-07; in the report the caption's disclosure covers it.
    [run] = await _runs(connection, world)
    stored = _disclosure_result(run.result["rule_results"])
    assert stored["result"] == "FAIL"
    [check] = _image_component(done)["media_checks"]
    covered = _disclosure_result(check["rule_results"])
    assert (covered["result"], covered["reason"]) == ("PASS", COVERED_REASON)
    assert "REC-07" not in {f["rule_id"] for f in check["findings"]}
    assert (check["outcome"], _image_component(done)["outcome"]) == ("PASS", "PASS")
    assert _component(done, "disclosures")["outcome"] == "PASS"
    assert (done["outcome"], done["ready_for_approval"]) == ("PASS", True)


@CAPTION_CAN_PASS
async def test_a_disclosure_in_the_image_only_passes_the_image_post(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    sessions: Sessions,
    connection: AsyncConnection,
) -> None:
    rig = _rig()
    asset = await _image(connection, world, rig)
    creative = await _create(client, auth, world, [asset], caption=ELIGIBILITY)

    _, done = await _checked(client, auth, world, sessions, rig, creative)

    caption = _component(done, "caption")
    covered = _disclosure_result(caption["rule_results"])
    assert (covered["result"], covered["reason"]) == ("PASS", COVERED_REASON)
    assert "REC-07" not in {f["rule_id"] for f in caption["findings"]}
    assert caption["outcome"] == "PASS"
    assert _disclosure_result(_image_component(done)["rule_results"])["result"] == "PASS"
    assert _component(done, "disclosures")["outcome"] == "PASS"
    assert (done["outcome"], done["ready_for_approval"]) == ("PASS", True)


@CAPTION_CAN_PASS
async def test_a_disclosure_in_neither_the_caption_nor_the_image_is_flagged(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    sessions: Sessions,
    connection: AsyncConnection,
) -> None:
    rig = _rig(_ocr_of(ELIGIBILITY))
    asset = await _image(connection, world, rig)
    creative = await _create(client, auth, world, [asset], caption=ELIGIBILITY)

    _, done = await _checked(client, auth, world, sessions, rig, creative)

    disclosures = _component(done, "disclosures")
    assert (disclosures["outcome"], disclosures["detail"]) == (
        "FAIL",
        "The required disclosure is missing from the caption and the media text.",
    )
    assert _disclosure_result(_component(done, "caption")["rule_results"])["result"] == "FAIL"
    [check] = _image_component(done)["media_checks"]
    assert _disclosure_result(check["rule_results"])["result"] == "FAIL"
    assert (done["outcome"], done["ready_for_approval"]) == ("FAIL", False)
    assert ("OUTCOME_FAIL", None) in _blockers(done)


@CAPTION_CAN_PASS
async def test_an_image_whose_text_could_not_be_read_is_never_a_pass_across_media(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    sessions: Sessions,
    connection: AsyncConnection,
) -> None:
    rig = _rig(ProviderRejectedError("the OCR service refused the image"))
    asset = await _image(connection, world, rig)
    creative = await _create(client, auth, world, [asset], caption=CAPTION)

    _, done = await _checked(client, auth, world, sessions, rig, creative)

    assert _component(done, "caption")["outcome"] == "PASS"
    cross = _component(done, "cross_media")
    assert (cross["status"], cross["outcome"]) == ("EXTRACTION_FAILED", None)
    assert "could not be read" in cross["detail"]
    assert ("EXTRACTION_FAILED", "cross_media") in _blockers(done)
    assert (done["outcome"], done["ready_for_approval"]) == ("NEEDS_REVIEW", False)
    [run] = await _runs(connection, world)
    assert "ocr" not in run.result


@CAPTION_CAN_PASS
async def test_image_text_read_with_low_confidence_cannot_pass_across_media(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    sessions: Sessions,
    connection: AsyncConnection,
) -> None:
    unsure = OcrResult(
        lines=((OcrWord("Join", (0.1, 0.1, 0.2, 0.2), 40.0),),),
        engine_version="test-ocr",
    )
    rig = _rig(unsure)
    asset = await _image(connection, world, rig)
    creative = await _create(client, auth, world, [asset], caption=CAPTION)

    _, done = await _checked(client, auth, world, sessions, rig, creative)

    cross = _component(done, "cross_media")
    assert (cross["status"], cross["outcome"]) == ("COMPLETED", "NEEDS_REVIEW")
    assert any("may be wrong" in gap["reason"] for gap in cross["coverage_gaps"])
    assert done["ready_for_approval"] is False


@CAPTION_CAN_PASS
async def test_an_image_without_words_has_nothing_to_read_with_the_caption(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    sessions: Sessions,
    connection: AsyncConnection,
) -> None:
    rig = _rig(OcrResult(lines=(), engine_version="test-ocr"))
    asset = await _image(connection, world, rig)
    creative = await _create(client, auth, world, [asset], caption=CAPTION)

    _, done = await _checked(client, auth, world, sessions, rig, creative)

    cross = _component(done, "cross_media")
    assert (cross["status"], cross["outcome"]) == ("COMPLETED", "PASS")
    assert cross["detail"].startswith("Fewer than two texts")
    [run] = await _runs(connection, world)
    ocr = run.result["ocr"]
    assert isinstance(ocr, dict)
    assert ocr["text"] == ""


# ---- Tenant isolation.


async def test_another_tenant_cannot_see_the_report_the_job_or_the_run(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    sessions: Sessions,
    connection: AsyncConnection,
) -> None:
    rig = _rig()
    asset = await _image(connection, world, rig)
    creative = await _create(client, auth, world, [asset])
    _, done = await _checked(client, auth, world, sessions, rig, creative)
    [check] = _image_component(done)["media_checks"]

    as_b = auth("creator-b", world.b.tenant_id)
    report = await client.get(
        f"{CLIENT}/{creative}/validation-reports/{done['report_id']}", headers=as_b
    )
    run_read = await client.get(f"{API}/validations/{check['validation_run_id']}", headers=as_b)
    job_read = await client.get(f"{API}/jobs/{check['job_id']}", headers=as_b)

    assert (report.status_code, run_read.status_code, job_read.status_code) == (404, 404, 404)
    await bind_test_tenant(connection, world.b.tenant_id)
    assert await count_rows(connection, ValidationRun) == 0
    assert await count_rows(connection, Job) == 0
    # The generated-creative endpoints don't serve a validation-only run, even to its tenant.
    own = await client.get(
        f"{API}/validations/{check['validation_run_id']}",
        headers=auth("creator-a", world.a.tenant_id),
    )
    assert own.status_code == 404


# ---- The migration.


async def test_jobs_and_runs_are_constrained_to_one_kind_of_creative(
    world: World, connection: AsyncConnection
) -> None:
    # The CHECK refuses both or neither, and a client creative's job or run other than an image.
    checks = await connection.execute(
        text(
            "SELECT conname FROM pg_constraint WHERE conname IN"
            " ('ck_jobs_one_creative', 'ck_validation_runs_one_creative')"
        )
    )
    assert {row.conname for row in checks} == {
        "ck_jobs_one_creative",
        "ck_validation_runs_one_creative",
    }


async def test_the_migration_downgrades_and_upgrades_cleanly(test_env: IntegrationEnv) -> None:
    # Runs on its own connections (no shared test transaction holds these tables).
    config = Config(str(ROOT / "alembic.ini"))
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv(
            "MIGRATION_DATABASE_URL", test_env.test_migration_database_url.get_secret_value()
        )
        # Alembic's env.py starts its own event loop, so it runs in a worker thread.
        await asyncio.to_thread(command.downgrade, config, BEFORE_CLIENT_IMAGE_RUNS)
        after_downgrade = await _client_columns(test_env)
        await asyncio.to_thread(command.upgrade, config, "head")
    after_upgrade = await _client_columns(test_env)

    assert after_downgrade == set()
    assert after_upgrade == {
        ("jobs", "client_creative_id"),
        ("jobs", "client_creative_version"),
        ("validation_runs", "client_creative_id"),
        ("validation_runs", "client_creative_version"),
    }


async def _client_columns(test_env: IntegrationEnv) -> set[tuple[str, str]]:
    engine = create_async_engine(
        test_env.test_migration_database_url.get_secret_value(), poolclass=NullPool
    )
    try:
        async with engine.connect() as conn:
            rows = await conn.execute(
                text(
                    "SELECT table_name, column_name FROM information_schema.columns"
                    " WHERE table_schema = 'public' AND column_name LIKE 'client_creative_%'"
                    " AND table_name IN ('jobs', 'validation_runs')"
                )
            )
            return {(row.table_name, row.column_name) for row in rows}
    finally:
        await engine.dispose()
