# The calls web PR #31 makes for a Facebook text post (NRC-14), in its order and with its exact
# request bodies: compose, validate the text, approve, publish. The worker publishes in
# PUBLISHING_MODE=simulator with the worker's own wiring (build_publishing), so nothing leaves
# the machine, and the publication must end PUBLISHED and labelled as simulated.

from collections.abc import Callable, Iterator
from typing import Any
from uuid import uuid4

import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncConnection

from app.api.routes.publications import get_approval_guard
from app.core.config import Settings, get_settings
from app.services.providers.text_judge import SimulatedJudgeScenario, SimulatedTextJudge
from app.services.publication_approval import build_approval_guard
from app.services.validations import VALIDATION_JOB_KINDS, VALIDATION_RUN_EVENT
from app.workers.connector import JobRunHandler, ValidationJobHandler, run_once
from app.workers.publications import build_publishing
from scripts.seed_simulated_page import seed_simulated_page
from tests.conftest import AuthHeaders, Sessions, World, owner_session
from tests.publication_world import KEY, FakeGuard, FakeMedia, FakeMeta, Scene
from tests.social_world import Api

API = "/v1/marketing"
PROMPT = "Invite adults with high blood pressure to learn about the study."
CAPTION = (
    "Do you have high blood pressure? Learn about our study. "
    "This is a research study. Taking part is voluntary."
)


@pytest.fixture(autouse=True)
def simulator_modes() -> Iterator[None]:
    # The local demo set-up: simulated validation model and publishing. The env is restored
    # before the cache is cleared, so later tests never see these settings.
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("APP_ENV", "local")
        patch.setenv("VALIDATION_MODEL_MODE", "simulator")
        patch.setenv("PUBLISHING_MODE", "simulator")
        get_settings.cache_clear()
        yield
    get_settings.cache_clear()


@pytest.fixture
def app_overrides() -> dict[Callable[..., object], Callable[..., object]]:
    # The production dispatch guard, as the deployed API builds it.
    return {get_approval_guard: build_approval_guard}


class Calls:
    # Sends one request and keeps (method, path, status), so the test can state the sequence.
    def __init__(self, client: httpx.AsyncClient, auth: AuthHeaders, world: World) -> None:
        self.client = client
        self.auth = auth
        self.tenant = world.a.tenant_id
        self.seen: list[tuple[str, str, int]] = []

    async def send(
        self,
        method: str,
        path: str,
        label: str,
        *,
        sub: str,
        json: dict[str, Any] | None = None,
        params: dict[str, str] | None = None,
        keyed: bool = False,
    ) -> dict[str, Any]:
        extra = {"Idempotency-Key": uuid4().hex} if keyed else {}
        response = await self.client.request(
            method,
            f"{API}{path}",
            headers=self.auth(sub, self.tenant, **extra),
            json=json,
            params=params,
        )
        self.seen.append((method, label, response.status_code))
        body: dict[str, Any] = response.json()
        return body


async def _validate(sessions: Sessions, settings: Settings) -> None:
    # One worker pass over the queued validation jobs, judged by the simulated model.
    handler = ValidationJobHandler(judge=SimulatedTextJudge(SimulatedJudgeScenario.PASS_ALL))
    await run_once(
        sessions,
        {},
        None,
        settings,
        event_handlers={
            VALIDATION_RUN_EVENT: JobRunHandler(dict.fromkeys(VALIDATION_JOB_KINDS, handler))
        },
    )


async def test_the_web_text_post_flow_publishes_to_the_simulated_page(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    connection: AsyncConnection,
    world: World,
    sessions: Sessions,
) -> None:
    settings = get_settings().model_copy(update={"token_encryption_key": SecretStr(KEY)})
    scene = Scene(client, auth, connection, world, sessions, FakeGuard(), FakeMeta(), FakeMedia())
    await scene.build()
    async with owner_session(connection, world.a.tenant_id) as db:
        page, _ = await seed_simulated_page(db, settings, world.a.tenant_id, by="ops-demo")
    api = Api(client, auth, world.a.tenant_id)
    assert (await api.put_account(scene.set_id, page.id)).status_code == 200
    reviewers = await api.new_group("Brand North reviewers")
    await api.member(reviewers, "reviewer-a")
    await api.grant(reviewers, scene.set_id, "view")
    calls = Calls(client, auth, world)

    # Compose: the format list says a Facebook text post has no image.
    context = await calls.send("GET", "/context", "/context", sub="creator-a")
    text_format = next(
        f
        for f in context["post_formats"]
        if (f["channel"], f["post_format"]) == ("facebook", "text")
    )
    assert text_format["has_image"] is False
    assert (text_format["mime_type"], text_format["width_px"]) == (None, None)

    # creativesApi.create: caption sent because it is not blank, no image_text.
    creative = await calls.send(
        "POST",
        "/creatives",
        "/creatives",
        sub="creator-a",
        keyed=True,
        json={
            "study_id": str(world.a.study_id),
            "language": "en",
            "channel": "facebook",
            "post_format": "text",
            "prompt": PROMPT,
            "caption": CAPTION,
        },
    )
    creative_id = creative["id"]
    assert (creative["post_format"], creative["version"], creative["asset_id"]) == ("text", 1, None)
    # useDraftChecks reads generation eligibility for every saved draft; a text post has none.
    eligibility = await calls.send(
        "GET",
        f"/creatives/{creative_id}/generation-eligibility",
        "/creatives/{id}/generation-eligibility",
        sub="creator-a",
    )
    assert eligibility["eligible"] is False

    # useChecks.start: one text set; no image request, since a text post has no asset.
    accepted = await calls.send(
        "POST",
        "/validations/text-sets",
        "/validations/text-sets",
        sub="creator-a",
        keyed=True,
        json={"creative_id": creative_id, "creative_version": 1},
    )
    assert [f["input_kind"] for f in accepted["fields"]] == ["brief", "text"]
    await _validate(sessions, settings)
    text_set = await calls.send(
        "GET",
        f"/validations/text-sets/{accepted['text_set_id']}",
        "/validations/text-sets/{id}",
        sub="creator-a",
    )
    assert (text_set["state"], text_set["outcome"]) == ("SUCCEEDED", "PASS")

    # PostReview: the manifest for the chosen Page, then buildDecision's body.
    view = await calls.send(
        "GET",
        f"/creatives/{creative_id}/approval-manifest",
        "/creatives/{id}/approval-manifest",
        sub="reviewer-a",
        params={"channel_account_id": str(page.id)},
    )
    assert view["approvable"], view["blockers"]
    assert view["manifest"]["placement"]["post_format"] == "text"
    assert view["manifest"]["asset"] is None
    assert view["adjudications_required"] == []
    approval = await calls.send(
        "POST",
        "/approvals",
        "/approvals",
        sub="reviewer-a",
        keyed=True,
        json={
            "creative_id": view["creative_id"],
            "creative_version": view["creative_version"],
            "channel_account_id": view["manifest"]["placement"]["channel_account_id"],
            "manifest_sha256": view["manifest_sha256"],
            "decision": "APPROVE",
            "reason": None,
            "adjudications": [],
            "expected_sequence": view["latest_sequence"],
        },
    )
    assert approval["decision"] == "APPROVE"

    # PublishPost: history, the publish check, then buildCreate's body (text, no asset_id).
    history = await calls.send(
        "GET",
        f"/creatives/{creative_id}/approvals",
        "/creatives/{id}/approvals",
        sub="publisher-a",
        params={"limit": "20"},
    )
    latest = history["items"][0]
    assert (latest["approval_id"], latest["fresh"]) == (approval["approval_id"], True)
    check = await calls.send(
        "POST",
        "/publish-checks",
        "/publish-checks",
        sub="publisher-a",
        json={
            "account_id": str(page.id),
            "content_type": "text",
            "study_id": str(world.a.study_id),
        },
    )
    assert check["allowed"] is True, check
    created = await calls.send(
        "POST",
        "/publications",
        "/publications",
        sub="publisher-a",
        keyed=True,
        json={
            "publish_now": True,
            "creative_id": latest["creative_id"],
            "creative_version": latest["creative_version"],
            "approval_id": latest["approval_id"],
            "approval_manifest_hash": latest["manifest_sha256"],
            "channel_account_id": latest["manifest"]["placement"]["channel_account_id"],
            "content_type": "text",
        },
    )
    assert (created["state"], created["content_type"]) == ("QUEUED", "text")

    # The worker as PUBLISHING_MODE=simulator builds it.
    async with httpx.AsyncClient() as http:
        assert await scene.run(settings=settings, publishing=build_publishing(settings, http)) == 1
    published = await calls.send(
        "GET",
        f"/publications/{created['publication_id']}",
        "/publications/{id}",
        sub="publisher-a",
    )
    assert (published["state"], published["state_code"], published["simulated"]) == (
        "PUBLISHED",
        "SIMULATED",
        True,
    )
    assert published["permalink_url"].startswith("https://simulated-facebook.invalid/posts/")

    assert calls.seen == [
        ("GET", "/context", 200),
        ("POST", "/creatives", 201),
        ("GET", "/creatives/{id}/generation-eligibility", 200),
        ("POST", "/validations/text-sets", 202),
        ("GET", "/validations/text-sets/{id}", 200),
        ("GET", "/creatives/{id}/approval-manifest", 200),
        ("POST", "/approvals", 201),
        ("GET", "/creatives/{id}/approvals", 200),
        ("POST", "/publish-checks", 200),
        ("POST", "/publications", 202),
        ("GET", "/publications/{id}", 200),
    ]
