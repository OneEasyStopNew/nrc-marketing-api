# Pinned generation models (F24, Vishnu's 17 Nov review): each enabled model sends only its
# approved settings, the cost cap defaults to $0.09 and a job can only use an enabled model.

import hashlib
import json
from collections.abc import Iterator
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from pydantic import SecretStr, ValidationError
from sqlalchemy.ext.asyncio import AsyncConnection

from app.core.config import Settings, get_settings
from app.core.errors import GenerationRequestError
from app.models.enums import FORMAT_SPECS, Channel, PostFormat
from app.services import jobs as jobs_service
from app.services.jobs import _choose_model
from app.services.providers import higgsfield
from app.services.providers.base import (
    HIGGSFIELD_NAME,
    FetchedImage,
    ImageRequest,
    ProviderRejectedError,
)
from app.services.providers.higgsfield import (
    HiggsfieldEstimateNotPricedError,
    HiggsfieldProvider,
    missing_live_settings,
)
from app.services.providers.pinned_models import PINNED_MODELS, max_brief_chars
from app.services.providers.pinned_video_models import PINNED_VIDEO_MODELS
from app.workers.common import WorkerConfigError
from app.workers.connector import build_providers, close_providers, provider_key
from tests.conftest import (
    JOBS,
    AuthHeaders,
    Sessions,
    World,
    _creative,
    owner_sql,
    store_validations,
)

SOUL = "higgsfield-ai/soul/v2/standard"
STUDIO = "marketing-studio/image"
IDEOGRAM = "ideogram/v4.0"
MODELS = "/v1/marketing/generation-models"
EXAMPLES = Path(__file__).resolve().parents[1] / "contracts" / "examples"
# Fake credentials: every provider call here goes to an httpx.MockTransport.
KEY_ID = "kid-test-123"
KEY_SECRET = "ksecret-test-456"  # noqa: S105


class RecordingFetcher:
    # Output fetching is covered by the adapter tests; these tests never reach it.
    async def __call__(
        self, url: str, *, allowed_hosts: frozenset[str], max_bytes: int
    ) -> FetchedImage:
        return FetchedImage(content=b"img", content_type="image/png", source_host="cdn.example.com")


def settings(**overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "database_url": "postgresql+asyncpg://u:p@localhost/db",
        "cognito_region": "ap-south-1",
        "cognito_user_pool_id": "ap-south-1_TESTPOOL",
        "cognito_client_ids": ("c",),
        "required_scope": "marketing/api",
        "higgsfield_model": SOUL,
        "higgsfield_api_key": f"{KEY_ID}:{KEY_SECRET}",
        "higgsfield_output_hosts": ("cdn.example.com",),
    }
    values.update(overrides)
    return Settings(_env_file=None, **values)


def provider(model: str, seen: list[httpx.Request]) -> HiggsfieldProvider:
    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        if "/estimate/" in str(req.url):
            return httpx.Response(200, json={"usd": "0.020"})
        return httpx.Response(200, json={"request_id": "r-1", "status": "queued"})

    return HiggsfieldProvider(
        client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        base_url="https://api.higgsfield.ai",
        model=model,
        api_key_id=SecretStr(KEY_ID),
        api_key_secret=SecretStr(KEY_SECRET),
        fetcher=RecordingFetcher(),
        allowed_output_hosts=frozenset({"cdn.example.com"}),
        max_output_bytes=1234,
        # A caller-supplied resolution must never override a pinned model's settings.
        resolution="720p",
    )


def image_request(prompt: str = "A calm clinic waiting room", ratio: str = "1:1") -> ImageRequest:
    return ImageRequest(
        prompt=prompt, width_px=1080, height_px=1080, aspect_ratio=ratio, idempotency_key="k-1"
    )


@pytest.mark.parametrize(
    ("model", "pinned"),
    [
        (SOUL, {"resolution": "1080p"}),
        (STUDIO, {"quality": "low", "resolution": "2k"}),
        (IDEOGRAM, {"rendering_speed": "DEFAULT"}),
    ],
)
async def test_each_model_sends_exactly_its_pinned_settings(
    model: str, pinned: dict[str, str]
) -> None:
    seen: list[httpx.Request] = []
    hf = provider(model, seen)

    await hf.estimate_cost_usd(image_request())
    await hf.submit(image_request())

    expected = {"prompt": "A calm clinic waiting room", "aspect_ratio": "1:1", **pinned}
    # The estimate prices the exact body that is then submitted.
    assert [json.loads(req.content) for req in seen] == [expected, expected]


async def test_marketing_studio_never_relies_on_its_high_quality_default() -> None:
    # Its default (high quality, 2k) quotes $0.444; only quality=low is ever sent.
    seen: list[httpx.Request] = []

    await provider(STUDIO, seen).estimate_cost_usd(image_request())

    assert json.loads(seen[0].content)["quality"] == "low"


@pytest.mark.parametrize("model", [SOUL, STUDIO, IDEOGRAM])
async def test_a_prompt_over_the_model_limit_is_refused_before_any_request(model: str) -> None:
    seen: list[httpx.Request] = []
    too_long = "x" * (PINNED_MODELS[model].max_prompt_chars + 1)

    with pytest.raises(ProviderRejectedError, match="prompt is longer than"):
        await provider(model, seen).estimate_cost_usd(image_request(too_long))

    assert seen == []


async def test_a_ratio_outside_the_pinned_set_is_refused_before_any_request() -> None:
    seen: list[httpx.Request] = []

    with pytest.raises(ProviderRejectedError, match="aspect ratio"):
        await provider(SOUL, seen).estimate_cost_usd(image_request(ratio="4:5"))

    assert seen == []


async def test_a_token_priced_quote_without_a_dollar_price_is_never_usable() -> None:
    # GPT Image Flare/Sunburst answer with a pricing description, not a price: the worker then
    # never submits (it needs a price first), so they cannot run under the cap. Asking again
    # gives the same answer, so it is not retryable.
    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, json={"type": "description", "pricing_description": "Per 1M tokens: ..."}
        )

    hf = HiggsfieldProvider(
        client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        base_url="https://api.higgsfield.ai",
        model="marketing-studio/image/flare",
        api_key_id=SecretStr(KEY_ID),
        api_key_secret=SecretStr(KEY_SECRET),
        fetcher=RecordingFetcher(),
        allowed_output_hosts=frozenset(),
        max_output_bytes=1234,
    )

    with pytest.raises(HiggsfieldEstimateNotPricedError, match="no dollar price") as raised:
        await hf.estimate_cost_usd(image_request())

    assert (raised.value.code, raised.value.retryable) == ("ESTIMATE_NOT_PRICED", False)


def test_the_cost_cap_defaults_to_nine_cents() -> None:
    assert Settings.model_fields["generation_max_cost_usd_per_image"].default == Decimal("0.09")


def test_brief_room_leaves_space_for_the_template() -> None:
    for model, pinned in PINNED_MODELS.items():
        room = max_brief_chars(model)
        assert 0 < room < pinned.max_prompt_chars, model
    # Ideogram's provider limit is 2,048 characters (free /estimate probe, 17 Nov 2026).
    assert PINNED_MODELS[IDEOGRAM].max_prompt_chars == 2048
    assert PINNED_MODELS[STUDIO].max_prompt_chars == 5000


def test_live_mode_names_unpinned_models() -> None:
    problems = missing_live_settings(settings(higgsfield_models=(SOUL, "test/unpinned-model")))

    assert any("test/unpinned-model" in text for text in problems), problems


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"higgsfield_models": (SOUL, STUDIO, SOUL)}, "lists a model twice"),
        (
            {"higgsfield_models": (STUDIO,), "higgsfield_model": SOUL},
            "must include HIGGSFIELD_MODEL",
        ),
        ({"higgsfield_models": (SOUL,), "higgsfield_model": None}, "must include HIGGSFIELD_MODEL"),
    ],
    ids=["duplicate", "default-not-listed", "no-default"],
)
def test_the_enabled_model_list_is_checked_in_every_mode(
    overrides: dict[str, Any], message: str
) -> None:
    # Checked when settings load (simulator too), not only when the live worker starts.
    with pytest.raises(ValidationError, match=message) as raised:
        settings(higgsfield_api_key="FAKEID:not-a-real-secret", **overrides)

    # A field check: the error shows the model list, never other settings such as the key.
    assert "not-a-real-secret" not in str(raised.value)


def test_enabled_models_default_to_the_single_configured_model() -> None:
    assert settings().enabled_image_models == (SOUL,)
    assert settings(higgsfield_models=(SOUL, STUDIO)).enabled_image_models == (SOUL, STUDIO)


async def test_live_worker_builds_a_provider_for_every_pinned_model() -> None:
    # Only Soul 2 is enabled, but jobs accepted while other models were enabled still need theirs.
    live = get_settings().model_copy(
        update={
            "generation_mode": "live",
            "higgsfield_api_key": SecretStr("test-id:test-secret"),
            "higgsfield_model": SOUL,
            "higgsfield_models": (SOUL,),
            "higgsfield_output_hosts": ("images.example.test",),
        }
    )

    providers = build_providers(live)
    try:
        # Image and video models alike: a clip accepted before its model was removed from
        # VIDEO_MODELS still needs its provider to poll, fetch and cancel.
        every_model = (*PINNED_MODELS, *PINNED_VIDEO_MODELS)
        assert sorted(providers) == sorted(provider_key(HIGGSFIELD_NAME, m) for m in every_model)
        assert {p.model for p in providers.values()} == set(every_model)
    finally:
        await close_providers(providers)


class _CountedClient(httpx.AsyncClient):
    # A real client that counts how often it is closed; nothing is sent.
    closes = 0

    async def aclose(self) -> None:
        self.closes += 1
        await super().aclose()


async def test_live_worker_shares_one_api_client_and_one_fetcher_across_models(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # One connection pool per host, not one per model; closing every provider closes each once.
    built: list[_CountedClient] = []

    def counted() -> _CountedClient:
        built.append(_CountedClient())
        return built[-1]

    monkeypatch.setattr(higgsfield, "build_api_client", lambda settings: counted())
    monkeypatch.setattr(higgsfield, "build_fetch_client", counted)
    live = get_settings().model_copy(
        update={
            "generation_mode": "live",
            "higgsfield_api_key": SecretStr("test-id:test-secret"),
            "higgsfield_model": SOUL,
            "higgsfield_models": (SOUL, STUDIO),
            "higgsfield_output_hosts": ("images.example.test",),
        }
    )

    providers = build_providers(live)
    await close_providers(providers)

    assert len(providers) == len(PINNED_MODELS) + len(PINNED_VIDEO_MODELS)
    assert len(built) == 3  # one API client, one image fetcher, one video fetcher
    assert [client.closes for client in built] == [1, 1, 1]


def test_live_worker_refuses_an_unpinned_enabled_model() -> None:
    live = get_settings().model_copy(
        update={
            "generation_mode": "live",
            "higgsfield_api_key": SecretStr("test-id:test-secret"),
            "higgsfield_model": SOUL,
            "higgsfield_models": (SOUL, "test/unpinned-model"),
            "higgsfield_output_hosts": ("images.example.test",),
        }
    )

    with pytest.raises(WorkerConfigError, match="test/unpinned-model"):
        build_providers(live)


# --- API: choosing a model when starting a job (simulator mode, so nothing is sent) ---


@pytest.fixture
def three_models() -> Iterator[None]:
    # Cleared again on teardown, so later tests never see these cached settings.
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("HIGGSFIELD_MODEL", SOUL)
        patch.setenv("HIGGSFIELD_MODELS", f"{SOUL},{STUDIO},{IDEOGRAM}")
        get_settings.cache_clear()
        yield
    get_settings.cache_clear()


async def _start(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, creative_id: str, model: str | None
) -> httpx.Response:
    # Fixed length: the header needs at least 8 characters, whatever the model name.
    key = f"job-{hashlib.sha256(str(model).encode()).hexdigest()[:12]}"
    headers = auth("creator-a", world.a.tenant_id, **{"Idempotency-Key": key})
    body = {"creative_id": creative_id, "creative_version": 1, "kind": "image_generation"}
    if model is not None:
        body["model"] = model
    return await client.post(JOBS, headers=headers, json=body)


@pytest.mark.usefixtures("three_models")
@pytest.mark.parametrize("model", [SOUL, None], ids=["chosen", "default"])
@pytest.mark.parametrize(("extra", "status"), [(0, 202), (1, 422)], ids=["at-limit", "one-over"])
async def test_a_brief_may_fill_the_model_room_exactly(
    client: httpx.AsyncClient,
    world: World,
    auth: AuthHeaders,
    sessions: Sessions,
    model: str | None,
    extra: int,
    status: int,
) -> None:
    # A job without a model is held to its default model's room (Soul 2: 3,800), which is less
    # than a draft allows (4,000).
    limit = max_brief_chars(SOUL)
    creative_id = await _creative(client, auth, world.a, sessions, prompt="b" * (limit + extra))

    response = await _start(client, auth, world, creative_id, model)

    assert response.status_code == status, response.text
    if status == 422:
        details = response.json()["details"]
        assert details == {"reason": "BRIEF_TOO_LONG", "max_brief_chars": limit}


@pytest.fixture
def blank_default_model() -> Iterator[None]:
    # As in a fresh copy of .env.example: `HIGGSFIELD_MODEL=` and `HIGGSFIELD_MODELS=`, no values.
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("HIGGSFIELD_MODEL", "")
        patch.setenv("HIGGSFIELD_MODELS", "")
        get_settings.cache_clear()
        yield
    get_settings.cache_clear()


def test_a_blank_default_model_setting_means_unset() -> None:
    assert settings(higgsfield_model="").higgsfield_model is None
    assert settings(higgsfield_model="  ").enabled_image_models == ()


@pytest.mark.usefixtures("blank_default_model")
async def test_a_blank_default_model_still_runs_jobs_in_the_simulator(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders, sessions: Sessions
) -> None:
    creative_id = await _creative(client, auth, world.a, sessions)

    response = await _start(client, auth, world, creative_id, None)

    assert response.status_code == 202, response.text


async def test_the_model_list_needs_a_token(client: httpx.AsyncClient, world: World) -> None:
    response = await client.get(MODELS, headers={"X-Tenant-Id": str(world.a.tenant_id)})

    assert response.status_code == 401


async def test_the_model_list_is_only_for_members_of_the_tenant(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders
) -> None:
    # The handler ignores ctx, so the CreativeReader dependency alone keeps the list private.
    response = await client.get(MODELS, headers=auth("creator-b", world.a.tenant_id))

    assert response.status_code == 403


@pytest.mark.usefixtures("three_models")
async def test_an_enabled_no_text_model_can_be_chosen(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders, sessions: Sessions
) -> None:
    creative_id = await _creative(client, auth, world.a, sessions)

    response = await _start(client, auth, world, creative_id, STUDIO)

    assert response.status_code == 202


@pytest.mark.usefixtures("three_models")
async def test_a_model_that_is_not_enabled_is_refused(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders, sessions: Sessions
) -> None:
    creative_id = await _creative(client, auth, world.a, sessions)

    response = await _start(client, auth, world, creative_id, "higgsfield-ai/soul/standard")

    assert response.status_code == 422
    body = response.json()
    assert (body["code"], body["details"]["reason"]) == (
        "GENERATION_REQUEST_INVALID",
        "MODEL_NOT_ENABLED",
    )


@pytest.mark.usefixtures("three_models")
async def test_an_empty_model_is_refused_not_replaced_by_the_default(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders, sessions: Sessions
) -> None:
    creative_id = await _creative(client, auth, world.a, sessions)

    response = await _start(client, auth, world, creative_id, "")

    assert response.status_code == 422
    body = response.json()
    assert body["code"] == "VALIDATION_FAILED"
    assert [field["loc"] for field in body["details"]["fields"]] == [["body", "model"]]


@pytest.mark.usefixtures("three_models")
async def test_a_blank_model_is_not_an_enabled_model(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders, sessions: Sessions
) -> None:
    # Only exact enabled names pass, so whitespace needs no pattern of its own.
    creative_id = await _creative(client, auth, world.a, sessions)

    response = await _start(client, auth, world, creative_id, " ")

    assert response.status_code == 422
    assert response.json()["details"]["reason"] == "MODEL_NOT_ENABLED"


def test_an_empty_model_name_never_falls_back_to_the_default() -> None:
    # Only a missing model (None) means the default; the schema already refuses "".
    with pytest.raises(GenerationRequestError, match="not available"):
        _choose_model(settings(), "")


@pytest.mark.usefixtures("three_models")
async def test_the_text_model_needs_image_text(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders, sessions: Sessions
) -> None:
    # A draft without image text is in no-text mode: the text-in-image model has nothing to show.
    creative_id = await _creative(client, auth, world.a, sessions)

    response = await _start(client, auth, world, creative_id, IDEOGRAM)

    assert response.status_code == 422
    assert response.json()["details"]["reason"] == "IMAGE_TEXT_REQUIRED"


@pytest.fixture
def three_models_with_templates() -> Iterator[None]:
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("HIGGSFIELD_MODEL", SOUL)
        patch.setenv("HIGGSFIELD_MODELS", f"{SOUL},{STUDIO},{IDEOGRAM}")
        patch.setenv("GENERATION_PROMPT_TEMPLATES_ENABLED", "true")
        get_settings.cache_clear()
        yield
    get_settings.cache_clear()


# Passes the sample bundle's image text rules: no age range that differs from the study's, no claim.
IMAGE_TEXT = "Research study for adults\nwith high blood pressure\nLearn more at nrcstudies.example"


@pytest.mark.usefixtures("three_models_with_templates")
@pytest.mark.parametrize("line_count", [1, 6])
async def test_a_draft_with_image_text_goes_to_the_text_model(
    client: httpx.AsyncClient,
    world: World,
    auth: AuthHeaders,
    sessions: Sessions,
    line_count: int,
) -> None:
    text = "\n".join(f"Line number {number}" for number in range(1, line_count + 1))
    creative_id = await _creative(client, auth, world.a, sessions, image_text=text)

    response = await _start(client, auth, world, creative_id, IDEOGRAM)

    assert response.status_code == 202, response.text


@pytest.mark.usefixtures("three_models_with_templates")
@pytest.mark.parametrize("model", [SOUL, STUDIO, None], ids=["soul", "studio", "default"])
async def test_a_model_that_cannot_render_text_refuses_a_draft_with_image_text(
    client: httpx.AsyncClient,
    world: World,
    auth: AuthHeaders,
    sessions: Sessions,
    model: str | None,
) -> None:
    # Never silently dropped: an image without the text the creator asked for is a wrong image.
    creative_id = await _creative(client, auth, world.a, sessions, image_text=IMAGE_TEXT)

    response = await _start(client, auth, world, creative_id, model)

    assert response.status_code == 422
    assert response.json()["details"]["reason"] == "IMAGE_TEXT_NOT_SUPPORTED"


@pytest.mark.usefixtures("three_models")
async def test_image_text_is_refused_while_the_style_templates_are_off(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders, sessions: Sessions
) -> None:
    # Without the template the text would never reach the model.
    creative_id = await _creative(client, auth, world.a, sessions, image_text=IMAGE_TEXT)

    response = await _start(client, auth, world, creative_id, IDEOGRAM)

    assert response.status_code == 422
    assert response.json()["details"]["reason"] == "IMAGE_TEXT_NOT_SUPPORTED"


@pytest.mark.usefixtures("three_models_with_templates")
async def test_a_quote_mark_in_the_image_text_is_refused_before_the_job(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders, sessions: Sessions
) -> None:
    # TA quotes each line, so a quote mark could end the quote early.
    creative_id = await _creative(client, auth, world.a, sessions, image_text='Say "hello"')

    response = await _start(client, auth, world, creative_id, IDEOGRAM)

    assert response.status_code == 422
    assert response.json()["details"]["reason"] == "IMAGE_TEXT_INVALID"


@pytest.mark.usefixtures("three_models_with_templates")
@pytest.mark.parametrize(("extra", "status"), [(0, 202), (1, 422)], ids=["at-limit", "one-over"])
async def test_the_text_model_keeps_the_room_for_its_template_and_text(
    client: httpx.AsyncClient,
    world: World,
    auth: AuthHeaders,
    sessions: Sessions,
    extra: int,
    status: int,
) -> None:
    limit = max_brief_chars(IDEOGRAM)
    creative_id = await _creative(
        client, auth, world.a, sessions, prompt="b" * (limit + extra), image_text=IMAGE_TEXT
    )

    response = await _start(client, auth, world, creative_id, IDEOGRAM)

    assert response.status_code == status, response.text
    if status == 422:
        assert response.json()["details"] == {"reason": "BRIEF_TOO_LONG", "max_brief_chars": limit}


@pytest.mark.usefixtures("three_models_with_templates")
async def test_image_text_without_its_own_validation_blocks_generation(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders, sessions: Sessions
) -> None:
    # The brief passed; the text rendered into the picture was never validated.
    creative_id = await _creative(
        client, auth, world.a, sessions, image_text=IMAGE_TEXT, validate_image_text=False
    )

    response = await _start(client, auth, world, creative_id, IDEOGRAM)

    assert response.status_code == 409
    details = response.json()["details"]
    assert (details["status"], details["input_kind"]) == ("NOT_VALIDATED", "image_text")
    assert "image text" in response.json()["message"]


@pytest.mark.usefixtures("three_models_with_templates")
async def test_image_text_that_failed_validation_blocks_generation(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders, sessions: Sessions
) -> None:
    # A promise of a result in the picture's text (REC-04 and REC-06 in the sample bundle).
    creative_id = await _creative(
        client, auth, world.a, sessions, image_text="Guaranteed cure, paid $500 to join"
    )

    response = await _start(client, auth, world, creative_id, IDEOGRAM)

    assert response.status_code == 409
    assert response.json()["details"]["status"] == "VALIDATION_FAILED"
    assert response.json()["details"]["input_kind"] == "image_text"


@pytest.mark.usefixtures("three_models_with_templates")
async def test_image_text_validated_under_an_older_policy_blocks_generation(
    client: httpx.AsyncClient,
    world: World,
    auth: AuthHeaders,
    sessions: Sessions,
    connection: AsyncConnection,
) -> None:
    creative_id = await _creative(client, auth, world.a, sessions, image_text=IMAGE_TEXT)
    # The test runs in one transaction, so every run would get the same created_at and the "latest"
    # run of the brief would be picked by its random id: age the first runs, as real time would.
    await owner_sql(
        connection,
        world.a.tenant_id,
        "UPDATE validation_runs SET created_at = created_at - interval '1 hour'"
        " WHERE tenant_id = :t",
        {"t": world.a.tenant_id},
    )
    # A new policy version replaces v1; the brief is validated again under it, the image text not.
    await owner_sql(
        connection,
        world.a.tenant_id,
        "UPDATE policy_bundles SET version = version + 1 WHERE tenant_id = :t"
        " AND lifecycle_state = 'ACTIVE'",
        {"t": world.a.tenant_id},
    )
    again = await client.post(
        "/v1/marketing/validations",
        headers=auth("creator-a", world.a.tenant_id, **{"Idempotency-Key": uuid4().hex}),
        json={"creative_id": creative_id, "creative_version": 1, "input_kind": "brief"},
    )
    assert again.status_code == 202, again.text
    await store_validations(sessions)

    response = await _start(client, auth, world, creative_id, IDEOGRAM)

    assert response.status_code == 409
    details = response.json()["details"]
    assert (details["status"], details["input_kind"]) == ("NOT_VALIDATED", "image_text")


@pytest.mark.usefixtures("three_models_with_templates")
async def test_image_text_that_needs_review_blocks_generation(
    client: httpx.AsyncClient,
    world: World,
    auth: AuthHeaders,
    sessions: Sessions,
    connection: AsyncConnection,
) -> None:
    creative_id = await _creative(client, auth, world.a, sessions, image_text=IMAGE_TEXT)
    # Setup as the owner: the app's role can't change a stored run.
    await owner_sql(
        connection,
        world.a.tenant_id,
        "UPDATE validation_runs SET outcome = 'NEEDS_REVIEW' WHERE tenant_id = :t"
        " AND creative_id = :c AND input_kind = 'image_text'",
        {"t": world.a.tenant_id, "c": UUID(creative_id)},
    )

    response = await _start(client, auth, world, creative_id, IDEOGRAM)

    assert response.status_code == 409
    details = response.json()["details"]
    assert (details["status"], details["input_kind"]) == ("NEEDS_REVIEW", "image_text")
    assert "human decision" in response.json()["message"]


@pytest.mark.usefixtures("three_models_with_templates")
@pytest.mark.parametrize("model", [SOUL, STUDIO])
async def test_a_model_that_cannot_render_text_is_named_before_the_validation_block(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders, sessions: Sessions, model: str
) -> None:
    # Validating the image text can't help: the creator learns first that the model is wrong.
    creative_id = await _creative(
        client, auth, world.a, sessions, image_text=IMAGE_TEXT, validate_image_text=False
    )

    response = await _start(client, auth, world, creative_id, model)

    assert response.status_code == 422
    assert response.json()["details"]["reason"] == "IMAGE_TEXT_NOT_SUPPORTED"


@pytest.mark.usefixtures("three_models_with_templates")
async def test_the_eligibility_answer_names_the_image_text_when_it_blocks(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders, sessions: Sessions
) -> None:
    creative_id = await _creative(
        client, auth, world.a, sessions, image_text=IMAGE_TEXT, validate_image_text=False
    )

    response = await client.get(
        f"/v1/marketing/creatives/{creative_id}/generation-eligibility",
        headers=auth("creator-a", world.a.tenant_id),
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert (body["eligible"], body["reason"]) == (False, "NOT_VALIDATED")
    assert "image text" in body["message"]


@pytest.mark.usefixtures("three_models_with_templates")
async def test_the_real_prompt_length_decides_not_the_assumed_template_room(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders, sessions: Sessions
) -> None:
    # NFC turns each U+0958 into two characters: 300 pass the draft's length check, then grow to
    # 600, which with a brief at its limit is more than the provider takes. The brief is within its
    # room, so it is the image text that is named.
    creative_id = await _creative(
        client,
        auth,
        world.a,
        sessions,
        prompt="b" * max_brief_chars(IDEOGRAM),
        image_text="क़" * 300,
    )

    response = await _start(client, auth, world, creative_id, IDEOGRAM)

    assert response.status_code == 422
    assert response.json()["details"] == {
        "reason": "IMAGE_TEXT_INVALID",
        "max_brief_chars": max_brief_chars(IDEOGRAM),
    }


@pytest.mark.usefixtures("three_models_with_templates")
async def test_a_brief_over_its_room_is_named_when_image_text_is_present_too(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders, sessions: Sessions
) -> None:
    # Over the room by its own length, so the brief is what to shorten (it passes the draft limit).
    creative_id = await _creative(
        client,
        auth,
        world.a,
        sessions,
        prompt="b" * (max_brief_chars(IDEOGRAM) + 1),
        image_text=IMAGE_TEXT,
    )

    response = await _start(client, auth, world, creative_id, IDEOGRAM)

    assert response.status_code == 422
    assert response.json()["details"]["reason"] == "BRIEF_TOO_LONG"


async def test_the_eligibility_message_names_image_text_only_when_there_is_some(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders, sessions: Sessions
) -> None:
    plain = await _creative(client, auth, world.a, sessions)
    with_text = await _creative(client, auth, world.a, sessions, image_text=IMAGE_TEXT)

    messages = []
    for creative_id in (plain, with_text):
        response = await client.get(
            f"/v1/marketing/creatives/{creative_id}/generation-eligibility",
            headers=auth("creator-a", world.a.tenant_id),
        )
        assert response.status_code == 200, response.text
        assert response.json()["eligible"] is True
        messages.append(response.json()["message"])

    assert "image text" not in messages[0]
    assert "image text" in messages[1]


@pytest.mark.usefixtures("three_models_with_templates")
async def test_a_format_the_template_has_no_layout_for_is_refused_at_admission(
    client: httpx.AsyncClient,
    world: World,
    auth: AuthHeaders,
    sessions: Sessions,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # TA words 1:1 and 9:16 only; a format with another ratio (4:5) must not become a queued job
    # that fails later.
    spec = replace(FORMAT_SPECS[(Channel.FACEBOOK, PostFormat.FEED_IMAGE)], aspect_ratio="4:5")
    monkeypatch.setattr(jobs_service, "format_spec", lambda channel, post_format: spec)
    creative_id = await _creative(client, auth, world.a, sessions, image_text=IMAGE_TEXT)

    response = await _start(client, auth, world, creative_id, IDEOGRAM)

    assert response.status_code == 422
    assert response.json()["details"]["reason"] == "IMAGE_TEXT_NOT_SUPPORTED"


RECRAFT = "recraft/v4.1/text-to-image"
RECRAFT_UTILITY = "recraft/v4.1/utility/text-to-image"
GROK = "xai/grok-imagine-image-2.0"


@pytest.fixture
def six_models_with_templates() -> Iterator[None]:
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("HIGGSFIELD_MODEL", STUDIO)
        patch.setenv(
            "HIGGSFIELD_MODELS", f"{STUDIO},{SOUL},{IDEOGRAM},{RECRAFT},{RECRAFT_UTILITY},{GROK}"
        )
        patch.setenv("GENERATION_PROMPT_TEMPLATES_ENABLED", "true")
        get_settings.cache_clear()
        yield
    get_settings.cache_clear()


@pytest.mark.usefixtures("six_models_with_templates")
@pytest.mark.parametrize("image_text", [None, IMAGE_TEXT], ids=["no_text", "text"])
async def test_recraft_takes_a_draft_with_or_without_image_text(
    client: httpx.AsyncClient,
    world: World,
    auth: AuthHeaders,
    sessions: Sessions,
    image_text: str | None,
) -> None:
    creative_id = await _creative(client, auth, world.a, sessions, image_text=image_text)

    response = await _start(client, auth, world, creative_id, RECRAFT)

    assert response.status_code == 202, response.text


@pytest.mark.usefixtures("six_models_with_templates")
@pytest.mark.parametrize("model", [RECRAFT_UTILITY, GROK])
async def test_a_no_text_only_model_refuses_image_text_and_takes_a_plain_draft(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders, sessions: Sessions, model: str
) -> None:
    with_text = await _creative(client, auth, world.a, sessions, image_text=IMAGE_TEXT)
    refused = await _start(client, auth, world, with_text, model)
    plain = await _creative(client, auth, world.a, sessions)
    accepted = await _start(client, auth, world, plain, model)

    assert refused.status_code == 422
    assert refused.json()["details"]["reason"] == "IMAGE_TEXT_NOT_SUPPORTED"
    assert accepted.status_code == 202, accepted.text


@pytest.mark.usefixtures("six_models_with_templates")
async def test_the_model_list_says_which_kinds_each_model_takes_and_which_it_recommends(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders
) -> None:
    response = await client.get(MODELS, headers=auth("creator-a", world.a.tenant_id))

    models = {item["model"]: item for item in response.json()["items"]}
    assert {
        model: (item["text_in_image"], item["without_text"], item["recommended_for"])
        for model, item in models.items()
    } == {
        STUDIO: (False, True, "NO_TEXT"),
        SOUL: (False, True, None),
        IDEOGRAM: (True, False, "TEXT"),
        RECRAFT: (True, True, None),
        RECRAFT_UTILITY: (False, True, None),
        GROK: (False, True, None),
    }
    # A model that does both is not hidden from a draft without text: the text-only flag is off.
    assert models[RECRAFT]["without_text"] is True


def test_only_one_model_is_recommended_for_each_kind() -> None:
    recommended = [pinned.recommended_for for pinned in PINNED_MODELS.values()]
    assert sorted(kind for kind in recommended if kind is not None) == ["NO_TEXT", "TEXT"]
    assert PINNED_MODELS[STUDIO].recommended_for == "NO_TEXT"
    assert PINNED_MODELS[IDEOGRAM].recommended_for == "TEXT"


@pytest.mark.usefixtures("three_models")
async def test_the_model_list_reports_brief_room_and_mode(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders
) -> None:
    response = await client.get(MODELS, headers=auth("creator-a", world.a.tenant_id))

    assert response.status_code == 200
    models = {item["model"]: item for item in response.json()["items"]}
    assert list(models) == [SOUL, STUDIO, IDEOGRAM]
    assert models[SOUL]["is_default"] is True
    assert models[IDEOGRAM]["text_in_image"] is True
    assert models[STUDIO]["text_in_image"] is False
    assert models[IDEOGRAM]["max_brief_chars"] == max_brief_chars(IDEOGRAM)
    assert models[SOUL]["aspect_ratios"] == sorted(PINNED_MODELS[SOUL].aspect_ratios)


@pytest.mark.usefixtures("three_models")
async def test_the_model_list_carries_labels_and_estimated_prices(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders
) -> None:
    # The web app builds its model picker and cost note only from this list (no hard-coded names
    # or prices), so each entry says what to show and how current the estimate is.
    response = await client.get(MODELS, headers=auth("creator-a", world.a.tenant_id))

    models = {item["model"]: item for item in response.json()["items"]}
    for model, item in models.items():
        pinned = PINNED_MODELS[model]
        assert item["label"] == pinned.label
        # Money goes out as a decimal string, never a float.
        assert item["estimated_usd_per_image"] == str(pinned.estimated_usd_per_image)
        assert item["price_checked_at"] == pinned.price_checked_at.isoformat()
        assert item["price_is_fixed"] is pinned.price_is_fixed
    assert models[STUDIO]["price_is_fixed"] is False
    assert models[SOUL]["price_is_fixed"] is True


@pytest.mark.usefixtures("three_models")
async def test_the_published_model_list_example_is_what_the_api_returns(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders
) -> None:
    # The frontend mocks from contracts/examples/f24.json, so it must match the real response,
    # ordering included (aspect ratios sort as strings: "16:9" comes before "1:1").
    example = json.loads((EXAMPLES / "f24.json").read_text(encoding="utf-8"))

    response = await client.get(MODELS, headers=auth("creator-a", world.a.tenant_id))

    assert response.json() == example["generation_models"]["body"]


def test_every_pinned_model_has_a_label_and_a_positive_price_estimate() -> None:
    for model, pinned in PINNED_MODELS.items():
        assert pinned.label.strip(), model
        assert pinned.estimated_usd_per_image > 0, model
