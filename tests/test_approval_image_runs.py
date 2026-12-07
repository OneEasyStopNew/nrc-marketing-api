# NRC-49 with NRC-8 (#36): the approval gate clears an image only with a run that #36's worker
# stored for that exact asset and stored version, not for equal bytes elsewhere. The runs here are
# made through #36's real path (POST /validations, then its ImageValidationHandler in the worker);
# OCR, the judges and storage are scripted and Meta is faked or simulated: no network.

import json
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from io import BytesIO
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from PIL import Image
from pydantic import SecretStr
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession

from app.api.routes.publications import get_approval_guard
from app.core.config import get_settings
from app.db.session import bind_tenant
from app.models import Approval, Asset, OutboxEvent, ValidationRun
from app.models.enums import CheckType, ExecutionState, Outcome
from app.services.providers.meta_publisher_simulator import SimulatedMetaPublisher
from app.services.providers.ocr import OcrResult, OcrWord
from app.services.providers.text_judge import JudgeReply, JudgeRequest
from app.services.publication_approval import build_approval_guard
from app.services.storage import StorageError
from app.services.validations import IMAGE_JOB_KIND, VALIDATION_RUN_EVENT
from app.workers.connector import ImageValidationHandler, JobRunHandler, run_once
from scripts.import_policy_graph import PolicyGraphImport
from scripts.seed_simulated_page import seed_simulated_page
from tests.approval_flow import add_image, create_creative, decide, get_manifest, validate
from tests.conftest import (
    AuthHeaders,
    Sessions,
    World,
    deterministic_synthetic_graph,
    owner_session,
)
from tests.publication_world import KEY, PUBLICATIONS, FakeGuard, FakeMedia, FakeMeta, Scene
from tests.social_world import Api

# add_image stores generated images in this bucket; the worker reads and signs only its own one.
IMAGE_BUCKET = "synthetic-test"
# What the scripted OCR reads in every image: the study's eligibility line and disclosure.
IMAGE_TEXT = (
    "Adults aged 18 to 75 with high blood pressure may be able to join.",
    "This is a research study. Taking part is voluntary.",
)


@pytest.fixture
def graph() -> PolicyGraphImport:
    # Code checks every rule, so the brief and caption pass without a model, except REC-09, the
    # imagery rule: only #36's vision judge can decide it, as in the real graph. An image is then
    # cleared only by a run that judge answered.
    base = deterministic_synthetic_graph()
    return base.model_copy(
        update={
            "rules": [
                rule.model_copy(update={"check_type": CheckType.SEMANTIC})
                if rule.rule_id == "REC-09"
                else rule
                for rule in base.rules
            ]
        }
    )


@pytest.fixture(autouse=True)
def image_validation_on() -> Iterator[None]:
    # #36 admits image validations only when IMAGE_VALIDATION_MODE is not off. The providers are
    # injected below, so the mode only opens the endpoint.
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("APP_ENV", "local")
        patch.setenv("IMAGE_VALIDATION_MODE", "simulator")
        get_settings.cache_clear()
        yield
    get_settings.cache_clear()


@pytest.fixture
def app_overrides() -> dict[Callable[..., object], Callable[..., object]]:
    # The API's guard comes from the production builder: NRC-12's assert_dispatch_allowed.
    return {get_approval_guard: build_approval_guard}


@pytest.fixture
async def scene(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    connection: AsyncConnection,
    world: World,
    sessions: Sessions,
) -> Scene:
    built = Scene(
        client,
        auth,
        connection,
        world,
        sessions,
        FakeGuard(),
        FakeMeta(),
        FakeMedia(bucket=IMAGE_BUCKET),
    )
    await built.build()
    # The reviewer sees the brand's Pages through a view-only group (NRC-31).
    api = Api(client, auth, world.a.tenant_id)
    group = await api.new_group("Brand North reviewers")
    await api.member(group, "reviewer-a")
    await api.grant(group, built.set_id, "view")
    return built


def _png(shade: int = 200) -> bytes:
    out = BytesIO()
    Image.new("RGB", (40, 20), (shade, shade, shade)).save(out, format="PNG")
    return out.getvalue()


@dataclass
class ScriptedOcr:
    # An OCR engine that reads the same two lines from every image; real unless told otherwise.
    is_simulated: bool = False
    engine_version: str = "scripted-ocr-1"

    async def read(self, image: bytes) -> OcrResult:
        lines = tuple(
            tuple(
                OcrWord(word, (0.1 * n, 0.2 * row, 0.1 * n + 0.08, 0.2 * row + 0.1), 99.0)
                for n, word in enumerate(line.split(), start=1)
            )
            for row, line in enumerate(IMAGE_TEXT)
        )
        return OcrResult(
            lines=lines, engine_version=self.engine_version, is_simulated=self.is_simulated
        )


@dataclass
class PassingJudge:
    # A real (not simulated) judge that answers PASS for every rule it is asked about.
    model_id: str
    is_simulated: bool = False
    requests: list[JudgeRequest] = field(default_factory=list)

    async def judge(self, request: JudgeRequest) -> JudgeReply:
        self.requests.append(request)
        results = [
            {"rule_id": rule, "result": "PASS", "explanation": "ok", "evidence_node_keys": []}
            for rule in request.rule_ids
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
class Storage:
    # The image bucket: one object per key and stored version.
    objects: dict[tuple[str, str | None], bytes] = field(default_factory=dict)
    bucket: str = IMAGE_BUCKET

    async def read(self, key: str, *, version_id: str | None = None) -> bytes:
        try:
            return self.objects[(key, version_id)]
        except KeyError:
            raise StorageError from None


@dataclass(frozen=True, slots=True)
class ValidatedImage:
    creative_id: str
    asset_id: UUID
    run_id: UUID


async def _image(scene: Scene, storage: Storage, creative_id: str, content: bytes) -> UUID:
    """A generated image of version 1, stored under its own key and version."""
    async with owner_session(scene.connection, scene.tenant) as db:
        asset_id, _ = await add_image(db, scene.world.a, creative_id, 1, content=content)
        asset = await db.get(Asset, asset_id)
        assert asset is not None
        storage.objects[(asset.s3_key, asset.s3_version_id)] = content
    return asset_id


async def _validate_image(
    scene: Scene,
    storage: Storage,
    creative_id: str,
    asset_id: UUID,
    *,
    ocr: ScriptedOcr | None = None,
) -> UUID:
    """POST an image validation and let #36's worker store its run. Returns the run id."""
    response = await scene.client.post(
        "/v1/marketing/validations",
        headers=scene.auth("creator-a", scene.tenant, **{"Idempotency-Key": uuid4().hex}),
        json={
            "creative_id": creative_id,
            "creative_version": 1,
            "input_kind": "image",
            "asset_id": str(asset_id),
        },
    )
    assert response.status_code == 202, response.text
    handler = ImageValidationHandler(
        ocr=ocr or ScriptedOcr(),
        text_judge=PassingJudge("text-judge"),
        image_judge=PassingJudge("vision-judge"),
        storage=storage,
    )
    await run_once(
        scene.sessions,
        {},
        None,
        get_settings(),
        event_handlers={VALIDATION_RUN_EVENT: JobRunHandler({IMAGE_JOB_KIND: handler})},
    )
    return UUID(response.json()["validation_run_id"])


async def _stored_run(scene: Scene, run_id: UUID) -> ValidationRun:
    async with scene.sessions() as db:
        await bind_tenant(db, scene.tenant)
        run = await db.get(ValidationRun, run_id)
    assert run is not None, "the worker stored no run"
    return run


async def _creative(scene: Scene) -> str:
    """A creative whose brief and caption are validated by NRC-7's worker."""
    creative = await create_creative(scene.client, scene.auth, scene.world.a)
    for kind in ("brief", "text"):
        await validate(
            scene.client, scene.auth, scene.tenant, creative["id"], 1, kind, scene.sessions
        )
    return str(creative["id"])


async def _validated(scene: Scene, storage: Storage) -> ValidatedImage:
    creative_id = await _creative(scene)
    asset_id = await _image(scene, storage, creative_id, _png())
    run_id = await _validate_image(scene, storage, creative_id, asset_id)
    return ValidatedImage(creative_id, asset_id, run_id)


def _codes(view: dict[str, Any]) -> list[str]:
    return [blocker["code"] for blocker in view["blockers"]]


# ---- (1) to (3): the gate on runs #36 stored.


async def test_a_stored_nrc_8_run_clears_the_image_it_checked(scene: Scene) -> None:
    storage = Storage()
    image = await _validated(scene, storage)

    run = await _stored_run(scene, image.run_id)
    view = await get_manifest(
        scene.client, scene.auth, scene.tenant, image.creative_id, account=scene.account
    )
    decided = await decide(scene.client, scene.auth, scene.tenant, view)

    assert (run.state, run.outcome) == (ExecutionState.SUCCEEDED, Outcome.PASS)
    assert (run.asset_id, run.asset_s3_version_id) == (
        image.asset_id,
        view["manifest"]["asset"]["s3_version_id"],
    )
    assert view["blockers"] == [], view["blockers"]
    [image_run] = [r for r in view["manifest"]["validation_runs"] if r["input_kind"] == "image"]
    assert image_run["validation_run_id"] == str(image.run_id)
    assert decided.status_code == 201, decided.text


async def test_another_asset_with_identical_bytes_is_not_cleared(scene: Scene) -> None:
    storage = Storage()
    image = await _validated(scene, storage)
    # The version's image is now another asset whose bytes are exactly the validated ones.
    twin = await _image(scene, storage, image.creative_id, _png())

    view = await get_manifest(
        scene.client, scene.auth, scene.tenant, image.creative_id, account=scene.account
    )
    refused = await decide(scene.client, scene.auth, scene.tenant, view)

    run = await _stored_run(scene, image.run_id)
    assert view["manifest"]["asset"]["asset_id"] == str(twin)
    assert view["manifest"]["asset"]["checksum_sha256"] == run.input_hash
    assert _codes(view) == ["IMAGE_NOT_VALIDATED"]
    assert refused.status_code == 409, refused.text
    assert [b["code"] for b in refused.json()["details"]["blockers"]] == ["IMAGE_NOT_VALIDATED"]


async def test_the_same_asset_under_another_stored_version_is_not_cleared(scene: Scene) -> None:
    storage = Storage()
    image = await _validated(scene, storage)
    new_version = "3HL4kqtJlcpXroDTDmJ.rmSpXd3dIbrHY"

    async def overwritten(db: AsyncSession) -> None:
        # The object was written again with the same bytes: S3 gives it a new version id.
        await db.execute(
            update(Asset).where(Asset.id == image.asset_id).values(s3_version_id=new_version)
        )

    await scene.owner(overwritten)
    view = await get_manifest(
        scene.client, scene.auth, scene.tenant, image.creative_id, account=scene.account
    )

    assert view["manifest"]["asset"]["asset_id"] == str(image.asset_id)
    assert view["manifest"]["asset"]["s3_version_id"] == new_version
    assert _codes(view) == ["IMAGE_NOT_VALIDATED"]


async def test_a_run_read_by_the_simulated_ocr_does_not_clear_the_image(scene: Scene) -> None:
    # Simulator mode keeps the stored-validation requirement: the simulated read is stored for
    # this very asset and version, but it is not evidence, so the image cannot be approved.
    storage = Storage()
    creative_id = await _creative(scene)
    asset_id = await _image(scene, storage, creative_id, _png())
    simulated = ScriptedOcr(is_simulated=True)
    run_id = await _validate_image(scene, storage, creative_id, asset_id, ocr=simulated)

    run = await _stored_run(scene, run_id)
    view = await get_manifest(
        scene.client, scene.auth, scene.tenant, creative_id, account=scene.account
    )

    assert (run.asset_id, run.asset_s3_version_id) == (
        asset_id,
        view["manifest"]["asset"]["s3_version_id"],
    )
    # The run is current for the image (no IMAGE_NOT_VALIDATED); its simulator gap names no rule,
    # and its NEEDS_REVIEW comes from that gap, not a rule: neither can be adjudicated away.
    assert _codes(view) == ["VALIDATION_INCOMPLETE", "VALIDATION_UNRESOLVED"]
    assert view["approvable"] is False


# ---- (4): end to end on the demo build.


async def _post(
    scene: Scene, image: ValidatedImage, approved: dict[str, Any], **schedule: object
) -> httpx.Response:
    body = scene.body(
        UUID(image.creative_id),
        UUID(approved["approval_id"]),
        content_type="image",
        asset_id=image.asset_id,
        account=UUID(approved["manifest"]["placement"]["channel_account_id"]),
        schedule=schedule or None,
    )
    body["approval_manifest_hash"] = approved["manifest_sha256"]
    return await scene.post(body)


async def _approve(scene: Scene, image: ValidatedImage, account: UUID) -> dict[str, Any]:
    view = await get_manifest(
        scene.client, scene.auth, scene.tenant, image.creative_id, account=account
    )
    assert view["blockers"] == [], view["blockers"]
    decided = await decide(scene.client, scene.auth, scene.tenant, view)
    assert decided.status_code == 201, decided.text
    approval: dict[str, Any] = decided.json()
    return approval | {"manifest": view["manifest"], "manifest_sha256": view["manifest_sha256"]}


async def _read(scene: Scene, publication_id: str) -> dict[str, Any]:
    response = await scene.client.get(f"{PUBLICATIONS}/{publication_id}", headers=scene.headers())
    assert response.status_code == 200, response.text
    body: dict[str, Any] = response.json()
    return body


async def test_create_validate_approve_and_publish_to_the_simulated_page(scene: Scene) -> None:
    settings = get_settings().model_copy(
        update={
            "app_env": "demo",
            "publishing_mode": "simulator",
            "token_encryption_key": SecretStr(KEY),
        }
    )
    async with owner_session(scene.connection, scene.tenant) as db:
        page, _ = await seed_simulated_page(db, settings, scene.tenant, by="ops-demo")
    added = await Api(scene.client, scene.auth, scene.tenant).put_account(scene.set_id, page.id)
    assert added.status_code == 200, added.text
    storage = Storage()
    image = await _validated(scene, storage)
    approved = await _approve(scene, image, page.id)

    created = await _post(scene, image, approved)
    assert created.status_code == 202, created.text
    simulator = scene.publishing(guard=build_approval_guard(), publisher=SimulatedMetaPublisher())
    await scene.run(publishing=simulator)

    body = await _read(scene, created.json()["publication_id"])
    assert (body["state"], body["state_code"], body["simulated"]) == (
        "PUBLISHED",
        "SIMULATED",
        True,
    )
    assert scene.media.signed  # the validated image, signed for the post
    assert scene.guard.calls == []  # the real guard ran, never the fake


async def test_an_expired_approval_is_refused_before_anything_is_sent(scene: Scene) -> None:
    storage = Storage()
    image = await _validated(scene, storage)
    approved = await _approve(scene, image, scene.account)
    async with owner_session(scene.connection, scene.tenant) as db:
        expires_at = await db.scalar(
            select(Approval.expires_at).where(Approval.id == UUID(approved["approval_id"]))
        )
    assert expires_at is not None
    # Scheduled while the approval is good, due after it has expired.
    due = expires_at.astimezone(UTC).replace(microsecond=0) + timedelta(minutes=5)
    created = await _post(
        scene,
        image,
        approved,
        publish_now=False,
        scheduled_local_time=due.replace(tzinfo=None).isoformat(),
        timezone="UTC",
    )
    assert created.status_code == 202, created.text

    async def make_due(db: AsyncSession) -> None:
        # The lease reads the database clock; the dispatcher's own clock is passed below.
        await db.execute(
            update(OutboxEvent)
            .where(OutboxEvent.processed_at.is_(None))
            .values(available_at=func.clock_timestamp() - timedelta(seconds=1))
        )

    await scene.owner(make_due)
    real_guard = scene.publishing(guard=build_approval_guard())
    await scene.run(now=due + timedelta(seconds=1), publishing=real_guard)

    body = await _read(scene, created.json()["publication_id"])
    assert (body["state"], body["state_code"]) == ("BLOCKED", "APPROVAL_NOT_FRESH")
    assert '"EXPIRED"' in body["state_message"]
    assert scene.meta.calls == []
    assert scene.media.signed == []
    assert datetime.now(UTC) < expires_at  # only the dispatcher's clock passed the expiry
