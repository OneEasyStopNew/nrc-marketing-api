# Shared helpers for validation-only image tests (NRC-40): a scripted NRC-8 image check (OCR,
# judges and storage are fakes), the NRC-7 caption job and the client creative calls. Test
# modules import these from here, never from each other.

import hashlib
import json
from dataclasses import dataclass, field
from io import BytesIO
from typing import Any
from uuid import uuid4

import httpx
from PIL import Image
from sqlalchemy.ext.asyncio import AsyncConnection

from app.core.config import get_settings
from app.models.enums import CheckType, ValidationInputKind
from app.services.providers.base import ProviderError
from app.services.providers.ocr import OcrResult, OcrWord
from app.services.providers.text_judge import JudgeReply, JudgeRequest
from app.services.storage import StorageError
from app.services.validations import (
    CROSS_MEDIA_JOB_KIND,
    IMAGE_JOB_KIND,
    JOB_KIND_BY_INPUT,
    VALIDATION_RUN_EVENT,
)
from app.workers.connector import (
    ImageValidationHandler,
    JobHandler,
    JobRunHandler,
    ValidationJobHandler,
    run_once,
)
from scripts.import_policy_graph import PolicyGraphImport, load_synthetic_graph
from tests.conftest import AuthHeaders, Sessions, World, seed_uploaded_asset

API = "/v1/marketing"
CLIENT = f"{API}/client-creatives"
BUCKET = "synthetic-bucket"
DISCLOSURE = "This is a research study. Taking part is voluntary."
ELIGIBILITY = "Adults aged 18 to 75 with high blood pressure may be able to join."
CLEAN = (ELIGIBILITY, DISCLOSURE)
RISKY = ("A cure for high blood pressure", *CLEAN)
CAPTION = f"{ELIGIBILITY} {DISCLOSURE}"


def png(color: int = 255) -> bytes:
    out = BytesIO()
    Image.new("RGB", (20, 10), (color, color, color)).save(out, format="PNG")
    return out.getvalue()


def ocr_of(*lines: str) -> OcrResult:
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


def make_rig(ocr: OcrResult | ProviderError | None = None) -> Rig:
    return Rig(ScriptedOcr(ocr if ocr is not None else ocr_of(*CLEAN)))


async def upload_image(
    connection: AsyncConnection,
    world: World,
    rig: Rig,
    content: bytes | None = None,
    **options: Any,
) -> str:
    # A READY upload whose stored bytes the fake storage serves.
    data = content if content is not None else png()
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


async def create_client_creative(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    media: list[str],
    caption: str | None = None,
    sub: str = "creator-a",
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
        headers=auth(sub, world.a.tenant_id, **{"Idempotency-Key": uuid4().hex}),
        json=body,
    )
    assert response.status_code == 201, response.text
    return str(response.json()["id"])


async def request_report(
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


async def refresh_report(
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


async def run_validation_jobs(sessions: Sessions, rig: Rig) -> int:
    # The image jobs, the caption job every captioned version gets and the cross-media job of a
    # version with two texts, with the rig's text judge.
    handlers: dict[str, JobHandler] = {
        IMAGE_JOB_KIND: rig.handler(),
        JOB_KIND_BY_INPUT[ValidationInputKind.TEXT]: ValidationJobHandler(judge=rig.text_judge),
        CROSS_MEDIA_JOB_KIND: ValidationJobHandler(judge=rig.text_judge),
    }
    return await run_once(
        sessions,
        {},
        None,
        get_settings(),
        event_handlers={VALIDATION_RUN_EVENT: JobRunHandler(handlers)},
    )


async def report_and_refresh(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    sessions: Sessions,
    rig: Rig,
    creative: str,
) -> tuple[dict[str, Any], dict[str, Any]]:
    # Report, let the worker run the jobs, refresh: the running and the settled report.
    running = await request_report(client, auth, world, creative)
    return running, await settle_report(
        client, auth, world, sessions, rig, creative, running["report_id"]
    )


async def settle_report(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    sessions: Sessions,
    rig: Rig,
    creative: str,
    report: str,
) -> dict[str, Any]:
    # The cross-media job is queued only once the image and caption texts are read, so a report
    # with a caption and an image takes a second round of jobs before it settles.
    done: dict[str, Any] = {}
    for _ in range(3):
        await run_validation_jobs(sessions, rig)
        done = await refresh_report(client, auth, world, creative, report)
        if done["state"] != "RUNNING":
            break
    return done


def imagery_judged_rest_by_code() -> PolicyGraphImport:
    # Every rule checked by code but the imagery rule (REC-09, images only), which the scripted
    # vision judge decides: a clean caption and a clean image can pass.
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
