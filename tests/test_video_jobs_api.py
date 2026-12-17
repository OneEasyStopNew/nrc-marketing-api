# Admitting a video generation job (NRC-10): the model, the clip's options, the per-clip cost cap
# and the video limits, which are separate from the image ones.

from collections.abc import Iterator
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncConnection

from app.core.config import get_settings
from app.schemas.jobs import CreativeJobCreate, JobKind
from app.services import idempotency
from app.services.providers.pinned_video_models import (
    PINNED_VIDEO_MODELS,
    max_video_brief_chars,
)
from tests.conftest import (
    JOBS,
    AuthHeaders,
    Sessions,
    World,
    _creative,
    _post_job,
    owner_sql,
)

KLING_3_STD = "kling-video/v3.0/std/text-to-video"
KLING_26 = "kling-video/v2.6/pro/text-to-video"
WAN_26 = "wan/v2.6/text-to-video"
SEEDANCE_25 = "bytedance/seedance-2.5/text-to-video"


@pytest.fixture
def video_models() -> Iterator[None]:
    # Kling 3.0 Std is the default; the others cover fixed lengths, no audio and the cost cap.
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("VIDEO_MODEL", KLING_3_STD)
        patch.setenv("VIDEO_MODELS", f"{KLING_3_STD},{KLING_26},{WAN_26},{SEEDANCE_25}")
        patch.setenv("VIDEO_MAX_ACTIVE_JOBS_PER_TENANT", "5")
        get_settings.cache_clear()
        yield
    get_settings.cache_clear()


def _body(creative_id: str, **fields: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "creative_id": creative_id,
        "creative_version": 1,
        "kind": "video_generation",
        "duration_seconds": 5,
        "aspect_ratio": "16:9",
    }
    body.update(fields)
    return {key: value for key, value in body.items() if value is not None}


async def _post_video(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    body: dict[str, Any],
    *,
    key: str | None = None,
) -> httpx.Response:
    headers = auth("creator-a", world.a.tenant_id, **{"Idempotency-Key": key or uuid4().hex})
    return await client.post(JOBS, headers=headers, json=body)


async def _job_row(connection: AsyncConnection, tenant_id: UUID, job_id: str) -> dict[str, Any]:
    rows = await owner_sql(
        connection,
        tenant_id,
        "SELECT j.kind, j.provider, j.model, j.duration_seconds, j.audio, j.aspect_ratio,"
        " j.max_attempts, j.state, r.units_reserved"
        " FROM jobs j JOIN credit_reservations r ON r.job_id = j.id WHERE j.id = :id",
        {"id": job_id},
    )
    return dict(rows[0]._mapping)


@pytest.mark.usefixtures("video_models")
async def test_a_video_job_is_accepted_with_its_options_and_video_settings(
    client: httpx.AsyncClient,
    world: World,
    auth: AuthHeaders,
    sessions: Sessions,
    connection: AsyncConnection,
) -> None:
    creative_id = await _creative(client, auth, world.a, sessions)

    response = await _post_video(client, auth, world, _body(creative_id, audio=True))

    assert response.status_code == 202, response.text
    row = await _job_row(connection, world.a.tenant_id, response.json()["job_id"])
    settings = get_settings()
    assert row["kind"] == "video_generation"
    # The test settings run the simulator: the job is simulated, whichever model was chosen.
    assert (row["provider"], row["model"]) == ("simulator", "simulated-video-v1")
    assert (row["duration_seconds"], row["audio"], row["aspect_ratio"]) == (5, True, "16:9")
    assert row["max_attempts"] == settings.video_max_attempts
    assert row["units_reserved"] == settings.video_credits_per_clip
    job = await client.get(
        f"{JOBS.rsplit('/', 1)[0]}/jobs/{response.json()['job_id']}",
        headers=auth("creator-a", world.a.tenant_id),
    )
    assert job.json()["kind"] == "video_generation"
    assert (job.json()["duration_seconds"], job.json()["audio"]) == (5, True)
    assert job.json()["aspect_ratio"] == "16:9"


@pytest.mark.usefixtures("video_models")
async def test_a_clip_is_not_blocked_by_image_text_that_was_never_validated(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders, sessions: Sessions
) -> None:
    # The draft has image text with no stored result. A picture needs that text to pass; a clip
    # shows no image text, so only the brief gates it.
    creative_id = await _creative(
        client, auth, world.a, sessions, image_text="Learn more", validate_image_text=False
    )

    clip = await _post_video(client, auth, world, _body(creative_id))
    picture = await _post_job(client, auth, world, creative_id)

    assert clip.status_code == 202, clip.text
    assert picture.status_code == 409
    assert picture.json()["details"]["input_kind"] == "image_text"


@pytest.mark.usefixtures("video_models")
async def test_audio_defaults_to_no_sound(
    client: httpx.AsyncClient,
    world: World,
    auth: AuthHeaders,
    sessions: Sessions,
    connection: AsyncConnection,
) -> None:
    creative_id = await _creative(client, auth, world.a, sessions)

    response = await _post_video(client, auth, world, _body(creative_id))

    assert response.status_code == 202, response.text
    row = await _job_row(connection, world.a.tenant_id, response.json()["job_id"])
    assert row["audio"] is False


@pytest.mark.usefixtures("video_models")
@pytest.mark.parametrize(
    ("fields", "reason", "extra"),
    [
        ({"model": "not/a-model"}, "MODEL_NOT_ENABLED", None),
        ({"model": "pixverse/v6/text-to-video"}, "MODEL_NOT_ENABLED", None),
        ({"duration_seconds": None}, "VIDEO_OPTION_MISSING", {"field": "duration_seconds"}),
        ({"aspect_ratio": None}, "VIDEO_OPTION_MISSING", {"field": "aspect_ratio"}),
        ({"duration_seconds": 2}, "DURATION_NOT_ALLOWED", None),
        ({"duration_seconds": 16}, "DURATION_NOT_ALLOWED", None),
        ({"model": KLING_26, "duration_seconds": 7}, "DURATION_NOT_ALLOWED", None),
        ({"model": WAN_26, "audio": True}, "AUDIO_NOT_SUPPORTED", None),
        ({"aspect_ratio": "4:5"}, "ASPECT_RATIO_NOT_SUPPORTED", None),
        ({"aspect_ratio": "21:9"}, "ASPECT_RATIO_NOT_SUPPORTED", None),
    ],
)
async def test_a_clip_the_model_refuses_is_422_with_a_reason_and_no_job(
    client: httpx.AsyncClient,
    world: World,
    auth: AuthHeaders,
    sessions: Sessions,
    connection: AsyncConnection,
    fields: dict[str, Any],
    reason: str,
    extra: dict[str, Any] | None,
) -> None:
    creative_id = await _creative(client, auth, world.a, sessions)

    response = await _post_video(client, auth, world, _body(creative_id, **fields))

    assert response.status_code == 422, response.text
    body = response.json()
    assert body["code"] == "GENERATION_REQUEST_INVALID"
    assert body["details"]["reason"] == reason
    for name, value in (extra or {}).items():
        assert body["details"][name] == value
    jobs = await owner_sql(
        connection,
        world.a.tenant_id,
        "SELECT count(*) AS n FROM jobs WHERE kind = :k",
        {"k": "video_generation"},
    )
    assert jobs[0].n == 0


@pytest.mark.usefixtures("video_models")
async def test_a_refused_length_lists_the_lengths_the_model_accepts(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders, sessions: Sessions
) -> None:
    creative_id = await _creative(client, auth, world.a, sessions)

    fixed = await _post_video(
        client, auth, world, _body(creative_id, model=KLING_26, duration_seconds=7)
    )
    ranged = await _post_video(client, auth, world, _body(creative_id, duration_seconds=2))

    assert fixed.json()["details"]["allowed_seconds"] == [5, 10]
    assert ranged.json()["details"]["allowed_seconds"] == list(range(3, 16))


@pytest.mark.usefixtures("video_models")
async def test_a_ratio_the_model_refuses_lists_the_ratios_it_accepts(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders, sessions: Sessions
) -> None:
    creative_id = await _creative(client, auth, world.a, sessions)

    response = await _post_video(client, auth, world, _body(creative_id, aspect_ratio="4:5"))

    assert response.json()["details"]["aspect_ratios"] == ["16:9", "1:1", "9:16"]


@pytest.mark.usefixtures("video_models")
@pytest.mark.parametrize(("seconds", "status"), [(9, 202), (10, 422)])
async def test_a_clip_over_the_cost_cap_is_refused_with_the_longest_that_fits(
    client: httpx.AsyncClient,
    world: World,
    auth: AuthHeaders,
    sessions: Sessions,
    seconds: int,
    status: int,
) -> None:
    # Seedance 2.5 at 720p: 9 s is $2.38, 10 s is $2.65, against the $2.50 cap.
    creative_id = await _creative(client, auth, world.a, sessions)

    response = await _post_video(
        client, auth, world, _body(creative_id, model=SEEDANCE_25, duration_seconds=seconds)
    )

    assert response.status_code == status, response.text
    if status == 422:
        assert response.json()["details"] == {"reason": "COST_ABOVE_LIMIT", "max_seconds": 9}


@pytest.mark.usefixtures("video_models")
# 1,950 over is the old 3,000-character limit: a client that listed the model before this change.
@pytest.mark.parametrize(
    ("extra", "status"),
    [(0, 202), (1, 422), (1950, 422)],
    ids=["at-limit", "one-over", "old-limit"],
)
async def test_a_brief_may_fill_the_models_room_exactly(
    client: httpx.AsyncClient,
    world: World,
    auth: AuthHeaders,
    sessions: Sessions,
    connection: AsyncConnection,
    extra: int,
    status: int,
) -> None:
    # Kling 3.0: 2,500 characters for the whole prompt, 1,450 kept for the style template.
    room = max_video_brief_chars(PINNED_VIDEO_MODELS[KLING_3_STD])
    assert room == 1050
    creative_id = await _creative(client, auth, world.a, sessions, prompt="b" * (room + extra))

    response = await _post_video(client, auth, world, _body(creative_id))

    assert response.status_code == status, response.text
    counts = await owner_sql(
        connection,
        world.a.tenant_id,
        "SELECT count(*), count(r.job_id) FROM jobs j"
        " LEFT JOIN credit_reservations r ON r.job_id = j.id WHERE j.kind = 'video_generation'",
    )
    if status == 422:
        body = response.json()
        assert body["details"] == {"reason": "BRIEF_TOO_LONG", "max_brief_chars": room}
        # Refused before anything is stored: no job and no credits held.
        assert tuple(counts[0]) == (0, 0)
    else:
        assert tuple(counts[0]) == (1, 1)


@pytest.mark.usefixtures("video_models")
async def test_a_video_needs_a_model_even_when_none_is_the_default(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders, sessions: Sessions
) -> None:
    creative_id = await _creative(client, auth, world.a, sessions)
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("VIDEO_MODEL", "")
        patch.setenv("VIDEO_MODELS", WAN_26)
        get_settings.cache_clear()

        omitted = await _post_video(client, auth, world, _body(creative_id))
        named = await _post_video(client, auth, world, _body(creative_id, model=WAN_26))

    assert omitted.json()["details"]["reason"] == "MODEL_NOT_ENABLED"
    assert named.status_code == 202, named.text


@pytest.mark.usefixtures("video_models")
async def test_an_image_job_refuses_video_options(
    client: httpx.AsyncClient,
    world: World,
    auth: AuthHeaders,
    sessions: Sessions,
    connection: AsyncConnection,
) -> None:
    creative_id = await _creative(client, auth, world.a, sessions)

    for field in ({"duration_seconds": 5}, {"audio": False}, {"aspect_ratio": "16:9"}):
        response = await client.post(
            JOBS,
            headers=auth("creator-a", world.a.tenant_id, **{"Idempotency-Key": uuid4().hex}),
            json={
                "creative_id": creative_id,
                "creative_version": 1,
                "kind": "image_generation",
                **field,
            },
        )

        assert response.status_code == 422, response.text
        assert response.json()["details"]["reason"] == "VIDEO_OPTION_NOT_FOR_IMAGE"
    jobs = await owner_sql(
        connection,
        world.a.tenant_id,
        "SELECT count(*) AS n FROM jobs WHERE kind IN ('image_generation', 'video_generation')",
    )
    assert jobs[0].n == 0


@pytest.mark.usefixtures("video_models")
async def test_a_video_needs_the_same_passed_brief_as_an_image(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders, sessions: Sessions
) -> None:
    creative_id = await _creative(
        client, auth, world.a, sessions, prompt="Guaranteed results! Try this new drug for free."
    )

    response = await _post_video(client, auth, world, _body(creative_id))

    assert response.status_code == 409
    assert response.json()["code"] == "VALIDATION_NOT_PASSED"


@pytest.mark.usefixtures("video_models")
async def test_another_tenants_draft_is_not_found_for_a_video_job(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders, sessions: Sessions
) -> None:
    creative_id = await _creative(client, auth, world.a, sessions)
    headers = auth("creator-b", world.b.tenant_id, **{"Idempotency-Key": uuid4().hex})

    response = await client.post(JOBS, headers=headers, json=_body(creative_id))

    assert response.status_code == 404


@pytest.mark.usefixtures("video_models")
async def test_a_stale_creative_version_is_412_for_a_video_job(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders, sessions: Sessions
) -> None:
    creative_id = await _creative(client, auth, world.a, sessions)

    response = await _post_video(client, auth, world, _body(creative_id, creative_version=2))

    assert response.status_code == 412


@pytest.mark.usefixtures("video_models")
async def test_a_retry_with_the_same_key_replays_and_another_clip_is_a_key_reuse(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders, sessions: Sessions
) -> None:
    creative_id = await _creative(client, auth, world.a, sessions)
    key = uuid4().hex

    first = await _post_video(client, auth, world, _body(creative_id), key=key)
    again = await _post_video(client, auth, world, _body(creative_id), key=key)
    other = await _post_video(client, auth, world, _body(creative_id, duration_seconds=6), key=key)
    sound = await _post_video(client, auth, world, _body(creative_id, audio=True), key=key)

    assert first.status_code == again.status_code == 202
    assert again.json()["job_id"] == first.json()["job_id"]
    assert again.headers["Idempotent-Replayed"] == "true"
    assert other.status_code == sound.status_code == 409
    assert other.json()["code"] == "IDEMPOTENCY_KEY_REUSED"


@pytest.mark.usefixtures("video_models")
async def test_leaving_audio_out_and_sending_false_are_the_same_request(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders, sessions: Sessions
) -> None:
    creative_id = await _creative(client, auth, world.a, sessions)
    key = uuid4().hex

    first = await _post_video(client, auth, world, _body(creative_id), key=key)
    retry = await _post_video(client, auth, world, _body(creative_id, audio=False), key=key)
    sound = await _post_video(client, auth, world, _body(creative_id, audio=True), key=key)

    # A retry that spells out the default replays the job instead of 409 IDEMPOTENCY_KEY_REUSED.
    assert first.status_code == retry.status_code == 202
    assert retry.json()["job_id"] == first.json()["job_id"]
    assert retry.headers["Idempotent-Replayed"] == "true"
    assert (sound.status_code, sound.json()["code"]) == (409, "IDEMPOTENCY_KEY_REUSED")


@pytest.mark.usefixtures("video_models")
@pytest.mark.parametrize(
    "option", [{"duration_seconds": 5}, {"audio": False}, {"aspect_ratio": "16:9"}]
)
async def test_a_video_option_added_to_an_image_retry_is_refused_not_replayed(
    client: httpx.AsyncClient,
    world: World,
    auth: AuthHeaders,
    sessions: Sessions,
    connection: AsyncConnection,
    option: dict[str, Any],
) -> None:
    creative_id = await _creative(client, auth, world.a, sessions)
    key = uuid4().hex
    image = {"creative_id": creative_id, "creative_version": 1, "kind": "image_generation"}
    headers = auth("creator-a", world.a.tenant_id, **{"Idempotency-Key": key})

    first = await client.post(JOBS, headers=headers, json=image)
    retry = await client.post(JOBS, headers=headers, json={**image, **option})
    again = await client.post(JOBS, headers=headers, json=image)

    # Image fingerprints leave the video fields out (requests sent before they existed still
    # replay), so the shape is checked first: the retry is a 422, never the old job.
    assert first.status_code == 202, first.text
    assert retry.status_code == 422, retry.text
    assert retry.json()["details"]["reason"] == "VIDEO_OPTION_NOT_FOR_IMAGE"
    assert "Idempotent-Replayed" not in retry.headers
    # The original request still replays, exactly as before the video fields existed.
    assert again.status_code == 202
    assert again.json()["job_id"] == first.json()["job_id"]


class _ImageBodyBeforeVideo(BaseModel):
    # CreativeJobCreate as it was before the video fields were added.
    creative_id: UUID
    creative_version: int
    kind: JobKind
    model: str | None = None


def test_an_image_requests_fingerprint_is_unchanged_by_the_video_fields() -> None:
    # A retry sent across the deploy must replay its job, not fail as a key reuse.
    creative_id = uuid4()
    new = CreativeJobCreate(
        creative_id=creative_id, creative_version=1, kind=JobKind.IMAGE_GENERATION
    )
    old = _ImageBodyBeforeVideo(
        creative_id=creative_id, creative_version=1, kind=JobKind.IMAGE_GENERATION
    )

    assert idempotency.request_hash(
        "sub", new, exclude={"duration_seconds", "audio", "aspect_ratio"}
    ) == idempotency.request_hash("sub", old)
    assert idempotency.request_hash("sub", new) != idempotency.request_hash("sub", old)


@pytest.mark.usefixtures("video_models")
async def test_video_credits_and_slots_are_apart_from_the_images(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders, sessions: Sessions
) -> None:
    creative_id = await _creative(client, auth, world.a, sessions)
    with pytest.MonkeyPatch.context() as patch:
        # Room for exactly one clip, whatever credits a clip costs by default.
        patch.setenv("VIDEO_CREDITS_PER_CLIP", "1")
        patch.setenv("VIDEO_DAILY_CREDIT_CEILING_PER_TENANT", "1")
        get_settings.cache_clear()

        first_clip = await _post_video(client, auth, world, _body(creative_id))
        second_clip = await _post_video(client, auth, world, _body(creative_id))
        # The clip used the whole video allowance, not an image credit.
        image = await _post_job(client, auth, world, creative_id)

    assert first_clip.status_code == 202, first_clip.text
    assert second_clip.status_code == 429
    assert second_clip.json()["details"]["reason"] == "CREDIT_CEILING"
    assert "video" in second_clip.json()["message"]
    assert second_clip.json()["retryable"] is True
    assert image.status_code == 202, image.text


@pytest.mark.usefixtures("video_models")
async def test_image_credits_do_not_use_up_the_video_allowance(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders, sessions: Sessions
) -> None:
    creative_id = await _creative(client, auth, world.a, sessions)
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("GENERATION_DAILY_CREDIT_CEILING_PER_TENANT", "1")
        get_settings.cache_clear()

        first_image = await _post_job(client, auth, world, creative_id)
        second_image = await _post_job(client, auth, world, creative_id)
        clip = await _post_video(client, auth, world, _body(creative_id))

    assert first_image.status_code == 202, first_image.text
    assert second_image.status_code == 429
    assert "image" in second_image.json()["message"]
    assert clip.status_code == 202, clip.text


@pytest.mark.usefixtures("video_models")
async def test_the_video_active_job_limit_does_not_count_image_jobs(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders, sessions: Sessions
) -> None:
    creative_id = await _creative(client, auth, world.a, sessions)
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("VIDEO_MAX_ACTIVE_JOBS_PER_TENANT", "1")
        get_settings.cache_clear()

        image = await _post_job(client, auth, world, creative_id)
        first_clip = await _post_video(client, auth, world, _body(creative_id))
        second_clip = await _post_video(client, auth, world, _body(creative_id))

    assert image.status_code == first_clip.status_code == 202
    assert second_clip.status_code == 429
    assert second_clip.json()["details"]["reason"] == "ACTIVE_JOB_LIMIT"


@pytest.mark.usefixtures("video_models")
@pytest.mark.parametrize(
    ("mode", "provider", "model"),
    [("live", "higgsfield", WAN_26), ("simulator", "simulator", "simulated-video-v1")],
)
async def test_the_job_stores_the_provider_and_model_of_its_mode(
    client: httpx.AsyncClient,
    world: World,
    auth: AuthHeaders,
    sessions: Sessions,
    connection: AsyncConnection,
    mode: str,
    provider: str,
    model: str,
) -> None:
    # Live mode runs the chosen model at Higgsfield; the simulator runs its own labelled model
    # whichever model was chosen, and never the other way round.
    creative_id = await _creative(client, auth, world.a, sessions)
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("GENERATION_MODE", mode)
        get_settings.cache_clear()

        response = await _post_video(client, auth, world, _body(creative_id, model=WAN_26))

    assert response.status_code == 202, response.text
    row = await _job_row(connection, world.a.tenant_id, response.json()["job_id"])
    assert (row["provider"], row["model"]) == (provider, model)
