# Admitting a video validation (NRC-9, step 2b): POST /validations with input_kind "video" pins the
# exact stored video, checks it against today's upload limits, queues a job of its own kind under
# its own limits, and joins or reuses an equal request. No worker runs the job yet.

from collections.abc import AsyncIterator, Iterator
from datetime import timedelta
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from pydantic import ValidationError
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.core.config import Settings, get_settings
from app.models import Job, OutboxEvent
from app.models.enums import UploadReasonCode, ValidationInputKind
from app.schemas.policy_admin import Applicability, NodeUpdate
from app.services import validations
from app.services.video_probe import stored_video_refusal
from tests.conftest import (
    AuthHeaders,
    SeededTenant,
    World,
    as_tenant_owner,
    owner_session,
    owner_sql,
    seed_uploaded_asset,
)

API = "/v1/marketing"
PROMPT = "Adults with high blood pressure talk with a nurse in a bright clinic waiting room."
CAPTION = "This is a research study. Taking part is voluntary."
CHECKSUM = "ab" * 32
OTHER_CHECKSUM = "cd" * 32
REQUIRED: dict[str, Any] = {
    "database_url": "postgresql+asyncpg://u:p@localhost/db",
    "cognito_region": "ap-south-1",
    "cognito_user_pool_id": "ap-south-1_TESTPOOL",
    "cognito_client_ids": ("c",),
    "required_scope": "marketing/api",
}


@pytest.fixture(autouse=True)
def video_mode() -> Iterator[None]:
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("APP_ENV", "local")
        patch.setenv("VIDEO_VALIDATION_MODE", "simulator")
        patch.setenv("IMAGE_VALIDATION_MODE", "simulator")
        patch.setenv("VALIDATION_MODEL_MODE", "off")
        get_settings.cache_clear()
        yield
    get_settings.cache_clear()


@pytest.fixture
async def active_limit_of_two() -> AsyncIterator[None]:
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("VIDEO_VALIDATION_MAX_ACTIVE_JOBS_PER_TENANT", "2")
        get_settings.cache_clear()
        yield
    get_settings.cache_clear()


@pytest.fixture
async def daily_limit_of_two() -> AsyncIterator[None]:
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("VIDEO_VALIDATION_MAX_JOBS_PER_TENANT_PER_DAY", "2")
        # Above the daily figure, so the daily limit is the one that answers.
        patch.setenv("VIDEO_VALIDATION_MAX_ACTIVE_JOBS_PER_TENANT", "10")
        get_settings.cache_clear()
        yield
    get_settings.cache_clear()


def _settings(**overrides: Any) -> Settings:
    return Settings(_env_file=None, **{**REQUIRED, **overrides})


async def _creative(client: httpx.AsyncClient, auth: AuthHeaders, tenant: SeededTenant) -> str:
    response = await client.post(
        f"{API}/creatives",
        headers=auth("creator-a", tenant.tenant_id, **{"Idempotency-Key": uuid4().hex}),
        json={
            "study_id": str(tenant.study_id),
            "prompt": PROMPT,
            "caption": CAPTION,
            "language": "en",
            "channel": "facebook",
            "post_format": "feed_image",
        },
    )
    assert response.status_code == 201, response.text
    return str(response.json()["id"])


async def _video_asset(
    connection: AsyncConnection,
    tenant: SeededTenant,
    *,
    study_id: UUID | None = None,
    checksum: str = CHECKSUM,
    version: str | None = "v1",
    duration_ms: int = 15_000,
    container: str = "mp4",
    video_codec: str = "h264",
    audio_codec: str | None = "aac",
) -> str:
    # An uploaded video that passed inspection and its asset row, as the media worker leaves
    # them (synthetic: no bytes exist behind the key).
    asset_id = uuid4()
    study = study_id or tenant.study_id
    params = {
        "id": asset_id,
        "tenant": tenant.tenant_id,
        "study": study,
        "checksum": checksum,
        "key": f"uploads/2026/12/{asset_id}.mp4",
        "version": version,
        "duration": duration_ms,
        "container": container,
        "vcodec": video_codec,
        "acodec": audio_codec,
        "has_audio": audio_codec is not None,
    }
    await owner_sql(
        connection,
        tenant.tenant_id,
        "INSERT INTO media_uploads (id, tenant_id, study_id, purpose, state, name,"
        " declared_mime_type, declared_size_bytes, declared_checksum_sha256, bucket, s3_key,"
        " upload_url_expires_at, identifiable_person, created_by)"
        " VALUES (:id, :tenant, :study, 'creative_media', 'READY', '[SYNTHETIC] clip.mp4',"
        " 'video/mp4', 1024, :checksum, 'synthetic-bucket', :key, now(), 'no', 'creator-a')",
        params,
    )
    await owner_sql(
        connection,
        tenant.tenant_id,
        "INSERT INTO assets (id, tenant_id, origin, upload_id, study_id, name, bucket, s3_key,"
        " s3_version_id, mime_type, width_px, height_px, size_bytes, checksum_sha256, created_by,"
        " duration_ms, frame_rate, container, video_codec, audio_codec, has_audio, inspector,"
        " inspector_version)"
        " VALUES (:id, :tenant, 'uploaded', :id, :study, '[SYNTHETIC] clip.mp4',"
        " 'synthetic-bucket', :key, :version, 'video/mp4', 1080, 1920, 1024, :checksum,"
        " 'creator-a', :duration, 30, :container, :vcodec, :acodec, :has_audio, 'ffprobe',"
        " 'synthetic')",
        params,
    )
    return str(asset_id)


async def _post(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    tenant: SeededTenant,
    creative_id: str,
    asset_id: str,
    *,
    key: str | None = None,
    kind: str = "video",
    sub: str = "creator-a",
) -> httpx.Response:
    return await client.post(
        f"{API}/validations",
        headers=auth(sub, tenant.tenant_id, **{"Idempotency-Key": key or uuid4().hex}),
        json={
            "creative_id": creative_id,
            "creative_version": 1,
            "input_kind": kind,
            "asset_id": asset_id,
        },
    )


async def _jobs(connection: AsyncConnection, tenant: SeededTenant, kind: str) -> list[Any]:
    async with as_tenant_owner(connection, tenant.tenant_id):
        rows = await connection.execute(
            select(
                Job.id,
                Job.state,
                Job.kind,
                Job.model,
                Job.asset_id,
                Job.reuse_key,
                Job.asset_checksum_sha256,
                Job.asset_s3_version_id,
                Job.ocr_engine_version,
                Job.max_attempts,
                Job.created_at,
                Job.deadline_at,
            ).where(Job.tenant_id == tenant.tenant_id, Job.kind == kind)
        )
        return [row for row in rows.all()]


async def _video_jobs(connection: AsyncConnection, tenant: SeededTenant) -> list[Any]:
    return await _jobs(connection, tenant, validations.VIDEO_JOB_KIND)


async def _store_finished_run(
    connection: AsyncConnection, world: World, job: Any, outcome: str
) -> None:
    # What the later worker step will store for the job; the owner stages it.
    async with as_tenant_owner(connection, world.a.tenant_id):
        await connection.execute(
            text(
                "INSERT INTO validation_runs (id, tenant_id, creative_id, creative_version,"
                " input_kind, state, outcome, input_hash, asset_id, asset_checksum_sha256,"
                " asset_s3_version_id, policy_bundle_id, policy_bundle_version,"
                " study_snapshot_version, reuse_key, result, created_by, evaluated_at)"
                " SELECT :id, j.tenant_id, j.creative_id, j.creative_version, 'video',"
                " 'SUCCEEDED', :outcome, j.asset_checksum_sha256, j.asset_id,"
                " j.asset_checksum_sha256, j.asset_s3_version_id,"
                " (SELECT id FROM policy_bundles WHERE tenant_id = j.tenant_id LIMIT 1),"
                " CAST(j.policy_bundle_version AS integer), j.study_snapshot_version, j.reuse_key,"
                ' \'{"gates": [], "rule_results": [], "findings": [], "coverage_gaps": []}\','
                " 'creator-a', now() FROM jobs j WHERE j.id = :job"
            ),
            # The run carries its job's id, as the worker stores it.
            {"id": job.id, "outcome": outcome, "job": job.id},
        )
        await connection.execute(
            text("UPDATE jobs SET state = 'SUCCEEDED' WHERE id = :job"), {"job": job.id}
        )


# ---- switched off, and who may ask


async def test_video_validation_stays_501_while_its_mode_is_off(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, connection: AsyncConnection
) -> None:
    creative = await _creative(client, auth, world.a)
    asset = await _video_asset(connection, world.a)
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("VIDEO_VALIDATION_MODE", "off")
        get_settings.cache_clear()

        response = await _post(client, auth, world.a, creative, asset)

    assert response.status_code == 501
    assert response.json()["message"] == "Video validation is not implemented yet."
    assert await _video_jobs(connection, world.a) == []


async def test_the_off_mode_of_video_does_not_switch_images_off(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, connection: AsyncConnection
) -> None:
    creative = await _creative(client, auth, world.a)
    image = await seed_uploaded_asset(connection, world.a)
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("VIDEO_VALIDATION_MODE", "off")
        get_settings.cache_clear()

        response = await _post(client, auth, world.a, creative, image, kind="image")

    assert response.status_code == 202, response.text


async def test_a_video_validation_needs_a_token(client: httpx.AsyncClient, world: World) -> None:
    response = await client.post(
        f"{API}/validations",
        headers={"Idempotency-Key": uuid4().hex, "X-Tenant-Id": str(world.a.tenant_id)},
        json={
            "creative_id": str(uuid4()),
            "creative_version": 1,
            "input_kind": "video",
            "asset_id": str(uuid4()),
        },
    )

    assert response.status_code == 401


async def test_a_member_without_the_validation_capability_cannot_queue_one(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, connection: AsyncConnection
) -> None:
    creative = await _creative(client, auth, world.a)
    asset = await _video_asset(connection, world.a)
    # A publisher can read creatives but holds no validation:run.
    tenant = world.a.tenant_id
    await owner_sql(
        connection,
        tenant,
        "INSERT INTO memberships (tenant_id, user_sub, roles) VALUES (:t, 'publisher-a',"
        " ARRAY['publisher'])",
        {"t": tenant},
    )
    await owner_sql(
        connection,
        tenant,
        "INSERT INTO membership_studies (tenant_id, user_sub, study_id) VALUES"
        " (:t, 'publisher-a', :s)",
        {"t": tenant, "s": world.a.study_id},
    )

    response = await _post(client, auth, world.a, creative, asset, sub="publisher-a")

    assert response.status_code == 403
    assert response.json()["code"] == "FORBIDDEN"
    assert await _video_jobs(connection, world.a) == []


async def test_a_caller_from_another_tenant_cannot_queue_one(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, connection: AsyncConnection
) -> None:
    creative = await _creative(client, auth, world.a)
    asset = await _video_asset(connection, world.a)

    response = await _post(client, auth, world.a, creative, asset, sub="creator-b")

    assert response.status_code == 403
    assert await _video_jobs(connection, world.a) == []


# ---- the request's shape


async def test_a_video_without_an_asset_id_is_422(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World
) -> None:
    creative = await _creative(client, auth, world.a)

    response = await client.post(
        f"{API}/validations",
        headers=auth("creator-a", world.a.tenant_id, **{"Idempotency-Key": uuid4().hex}),
        json={"creative_id": creative, "creative_version": 1, "input_kind": "video"},
    )

    assert response.status_code == 422
    assert "asset_id is required for image and video input" in response.text


async def test_a_text_validation_with_an_asset_id_is_422(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, connection: AsyncConnection
) -> None:
    creative = await _creative(client, auth, world.a)
    asset = await _video_asset(connection, world.a)

    response = await _post(client, auth, world.a, creative, asset, kind="text")

    assert response.status_code == 422
    assert "not allowed otherwise" in response.text


# ---- what is queued


async def test_an_upload_of_the_creatives_study_is_queued_with_its_exact_version_pinned(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, connection: AsyncConnection
) -> None:
    creative = await _creative(client, auth, world.a)
    asset = await _video_asset(connection, world.a)

    response = await _post(client, auth, world.a, creative, asset)

    assert response.status_code == 202, response.text
    body = response.json()
    assert body["state"] == "QUEUED"
    assert body["job_id"] == body["validation_run_id"]
    [job] = await _video_jobs(connection, world.a)
    settings = get_settings()
    assert str(job.id) == body["job_id"]
    assert (job.kind, job.state) == ("video_validation", "QUEUED")
    # No model or OCR engine is named yet: the pipeline that picks them is a later step.
    assert (job.model, job.ocr_engine_version) == (None, None)
    assert str(job.asset_id) == asset
    assert job.asset_checksum_sha256 == CHECKSUM
    assert job.asset_s3_version_id == "v1"
    assert job.reuse_key is not None
    assert job.max_attempts == settings.validation_job_max_attempts
    assert job.deadline_at - job.created_at == timedelta(
        seconds=settings.validation_job_deadline_seconds
    )
    async with as_tenant_owner(connection, world.a.tenant_id):
        events = (
            await connection.execute(
                select(OutboxEvent.event_type).where(OutboxEvent.job_id == job.id)
            )
        ).all()
        runs = await connection.scalar(
            text("SELECT count(*) FROM validation_runs WHERE tenant_id = :t"),
            {"t": world.a.tenant_id},
        )
    assert [event.event_type for event in events] == [validations.VALIDATION_RUN_EVENT]
    # The worker writes the run row later; admission of a fresh job writes none.
    assert runs == 0


async def test_the_queued_run_reads_back_as_a_video_run_with_its_asset(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, connection: AsyncConnection
) -> None:
    creative = await _creative(client, auth, world.a)
    asset = await _video_asset(connection, world.a)
    accepted = (await _post(client, auth, world.a, creative, asset)).json()

    read = await client.get(
        f"{API}/validations/{accepted['validation_run_id']}",
        headers=auth("creator-a", world.a.tenant_id),
    )

    assert read.status_code == 200, read.text
    body = read.json()
    assert (body["input_kind"], body["state"], body["asset_id"]) == ("video", "QUEUED", asset)
    assert body["input_hash"] == CHECKSUM
    assert body["outcome"] is None
    assert body["findings"] == []


@pytest.mark.parametrize(
    "case", ["closed study", "other tenant", "image asset", "no such asset", "other creative study"]
)
async def test_an_asset_the_creative_cannot_use_as_a_video_is_not_found(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    connection: AsyncConnection,
    case: str,
) -> None:
    creative = await _creative(client, auth, world.a)
    if case in {"closed study", "other creative study"}:
        # The creative belongs to the open study; this video belongs to the tenant's other one.
        asset_id = await _video_asset(connection, world.a, study_id=world.a.closed_study_id)
    elif case == "other tenant":
        asset_id = await _video_asset(connection, world.b)
    elif case == "image asset":
        asset_id = await seed_uploaded_asset(connection, world.a)
    else:
        asset_id = str(uuid4())

    response = await _post(client, auth, world.a, creative, asset_id)

    assert response.status_code == 404
    assert response.json()["code"] == "NOT_FOUND"
    assert await _video_jobs(connection, world.a) == []


async def test_a_video_asset_is_not_found_as_an_image(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, connection: AsyncConnection
) -> None:
    creative = await _creative(client, auth, world.a)
    asset = await _video_asset(connection, world.a)

    response = await _post(client, auth, world.a, creative, asset, kind="image")

    assert response.status_code == 404
    assert response.json()["code"] == "NOT_FOUND"
    assert await _jobs(connection, world.a, validations.IMAGE_JOB_KIND) == []


# ---- today's limits, applied to what an earlier upload recorded


async def test_the_clip_length_is_checked_at_exactly_the_limit_and_one_over(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, connection: AsyncConnection
) -> None:
    creative = await _creative(client, auth, world.a)
    limit_ms = get_settings().upload_video_max_seconds * 1000
    at_limit = await _video_asset(connection, world.a, duration_ms=limit_ms)
    one_over = await _video_asset(
        connection, world.a, duration_ms=limit_ms + 1, checksum=OTHER_CHECKSUM
    )

    accepted = await _post(client, auth, world.a, creative, at_limit)
    refused = await _post(client, auth, world.a, creative, one_over)

    assert accepted.status_code == 202, accepted.text
    assert refused.status_code == 422
    body = refused.json()
    assert body["code"] == "UNSUPPORTED_MEDIA"
    assert body["details"] == {"reason": "VIDEO_TOO_LONG"}
    assert body["retryable"] is False
    assert len(await _video_jobs(connection, world.a)) == 1


async def test_a_limit_lowered_after_the_upload_refuses_the_stored_video(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, connection: AsyncConnection
) -> None:
    creative = await _creative(client, auth, world.a)
    asset = await _video_asset(connection, world.a, duration_ms=30_000)
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("UPLOAD_VIDEO_MAX_SECONDS", "30")
        get_settings.cache_clear()
        at_limit = await _post(client, auth, world.a, creative, asset)
        patch.setenv("UPLOAD_VIDEO_MAX_SECONDS", "29")
        get_settings.cache_clear()
        lowered = await _post(client, auth, world.a, creative, asset)

    assert at_limit.status_code == 202, at_limit.text
    assert lowered.status_code == 422
    assert lowered.json()["code"] == "UNSUPPORTED_MEDIA"
    assert lowered.json()["details"] == {"reason": "VIDEO_TOO_LONG"}


@pytest.mark.parametrize(
    ("fields", "reason"),
    [
        ({"container": "mov"}, "VIDEO_UNSUPPORTED_CONTAINER"),
        ({"video_codec": "hevc"}, "VIDEO_UNSUPPORTED_CODEC"),
        ({"audio_codec": "opus"}, "VIDEO_UNSUPPORTED_CODEC"),
    ],
)
async def test_a_stored_video_with_a_format_that_is_no_longer_accepted_is_422(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    connection: AsyncConnection,
    fields: dict[str, Any],
    reason: str,
) -> None:
    creative = await _creative(client, auth, world.a)
    asset = await _video_asset(connection, world.a, **fields)

    response = await _post(client, auth, world.a, creative, asset)

    assert response.status_code == 422
    assert response.json()["code"] == "UNSUPPORTED_MEDIA"
    assert response.json()["details"] == {"reason": reason}
    assert await _video_jobs(connection, world.a) == []


async def test_a_video_without_sound_is_accepted(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, connection: AsyncConnection
) -> None:
    creative = await _creative(client, auth, world.a)
    asset = await _video_asset(connection, world.a, audio_codec=None)

    response = await _post(client, auth, world.a, creative, asset)

    assert response.status_code == 202, response.text


def test_the_stored_field_check_is_exact_at_the_length_limit_and_refuses_missing_fields() -> None:
    settings = _settings(upload_video_max_seconds=90)

    def refusal(**update: Any) -> UploadReasonCode | None:
        fields: dict[str, Any] = {
            "container": "mp4",
            "video_codec": "h264",
            "audio_codec": "mp3",
            "duration_ms": 90_000,
            **update,
        }
        return stored_video_refusal(settings=settings, **fields)

    assert refusal() is None
    assert refusal(audio_codec=None) is None
    assert refusal(duration_ms=90_001) is UploadReasonCode.VIDEO_TOO_LONG
    assert refusal(duration_ms=None) is UploadReasonCode.VIDEO_TOO_LONG
    assert refusal(container=None) is UploadReasonCode.VIDEO_UNSUPPORTED_CONTAINER
    assert refusal(container="mp4a") is UploadReasonCode.VIDEO_UNSUPPORTED_CONTAINER
    assert refusal(video_codec=None) is UploadReasonCode.VIDEO_UNSUPPORTED_CODEC
    assert refusal(video_codec="h264x") is UploadReasonCode.VIDEO_UNSUPPORTED_CODEC


# ---- an equal request: joined while in flight, reused once finished, never across an edit


async def test_an_equal_request_while_the_first_is_queued_joins_it(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, connection: AsyncConnection
) -> None:
    creative = await _creative(client, auth, world.a)
    asset = await _video_asset(connection, world.a)
    first = (await _post(client, auth, world.a, creative, asset)).json()
    same_bytes = await _video_asset(connection, world.a)

    second = (await _post(client, auth, world.a, creative, same_bytes)).json()

    assert second == first
    assert len(await _video_jobs(connection, world.a)) == 1


async def test_an_edited_video_is_a_new_check(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, connection: AsyncConnection
) -> None:
    creative = await _creative(client, auth, world.a)
    original = await _video_asset(connection, world.a)
    edited = await _video_asset(connection, world.a, checksum=OTHER_CHECKSUM)
    first = (await _post(client, auth, world.a, creative, original)).json()

    second = (await _post(client, auth, world.a, creative, edited)).json()

    assert second["validation_run_id"] != first["validation_run_id"]
    assert len({job.reuse_key for job in await _video_jobs(connection, world.a)}) == 2


async def test_a_finished_pass_is_reused_without_a_new_job_and_names_the_asset_asked_about(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, connection: AsyncConnection
) -> None:
    creative = await _creative(client, auth, world.a)
    asset = await _video_asset(connection, world.a)
    first = (await _post(client, auth, world.a, creative, asset)).json()
    [job] = await _video_jobs(connection, world.a)
    await _store_finished_run(connection, world, job, "PASS")
    again_asset = await _video_asset(connection, world.a)

    response = await _post(client, auth, world.a, creative, again_asset)

    assert response.status_code == 202, response.text
    reused = response.json()
    assert reused["state"] == "SUCCEEDED"
    assert reused["validation_run_id"] != first["validation_run_id"]
    assert len(await _video_jobs(connection, world.a)) == 1
    read = await client.get(
        f"{API}/validations/{reused['validation_run_id']}",
        headers=auth("creator-a", world.a.tenant_id),
    )
    # The same bytes in another asset row: the copy names the asset the caller asked about and
    # records the run it came from.
    assert read.json()["asset_id"] == again_asset
    assert read.json()["input_kind"] == "video"
    assert read.json()["outcome"] == "PASS"
    rows = await owner_sql(
        connection,
        world.a.tenant_id,
        "SELECT source_run_id, asset_id FROM validation_runs WHERE id = :id",
        {"id": UUID(reused["validation_run_id"])},
    )
    assert (str(rows[0].source_run_id), str(rows[0].asset_id)) == (
        first["validation_run_id"],
        again_asset,
    )


async def test_a_finished_pass_is_not_reused_for_another_stored_version_of_the_bytes(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, connection: AsyncConnection
) -> None:
    creative = await _creative(client, auth, world.a)
    asset = await _video_asset(connection, world.a, version="v1")
    await _post(client, auth, world.a, creative, asset)
    [job] = await _video_jobs(connection, world.a)
    await _store_finished_run(connection, world, job, "PASS")
    other_version = await _video_asset(connection, world.a, version="v2")

    response = await _post(client, auth, world.a, creative, other_version)

    assert response.json()["state"] == "QUEUED"
    assert len(await _video_jobs(connection, world.a)) == 2


async def test_the_same_bytes_in_another_tenant_never_match_a_reuse(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, connection: AsyncConnection
) -> None:
    creative = await _creative(client, auth, world.a)
    asset = await _video_asset(connection, world.a)
    await _post(client, auth, world.a, creative, asset)
    [job] = await _video_jobs(connection, world.a)
    await _store_finished_run(connection, world, job, "PASS")

    # The key has no tenant in it, so tenant B's equal request computes the same key; the lookup
    # is by tenant and must find nothing of A's.
    async with owner_session(connection, world.b.tenant_id) as db:
        from_b = await validations.reusable(db, world.b.tenant_id, job.reuse_key)
    async with owner_session(connection, world.a.tenant_id) as db:
        from_a = await validations.reusable(db, world.a.tenant_id, job.reuse_key)
    assert from_b is None
    assert from_a is not None


# ---- retries and the per-tenant limits


async def test_a_retry_with_the_same_key_returns_the_original_and_another_asset_conflicts(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, connection: AsyncConnection
) -> None:
    creative = await _creative(client, auth, world.a)
    asset = await _video_asset(connection, world.a)
    other = await _video_asset(connection, world.a, checksum=OTHER_CHECKSUM)
    key = uuid4().hex
    first = await _post(client, auth, world.a, creative, asset, key=key)

    replay = await _post(client, auth, world.a, creative, asset, key=key)
    changed = await _post(client, auth, world.a, creative, other, key=key)

    assert replay.status_code == 202
    assert replay.json() == first.json()
    assert replay.headers["Idempotent-Replayed"] == "true"
    assert changed.status_code == 409
    assert changed.json()["code"] == "IDEMPOTENCY_KEY_REUSED"
    assert len(await _video_jobs(connection, world.a)) == 1


@pytest.mark.usefixtures("active_limit_of_two")
async def test_video_jobs_have_their_own_limit_exactly_at_it_and_one_over(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, connection: AsyncConnection
) -> None:
    creative = await _creative(client, auth, world.a)
    checksums = ["11" * 32, "22" * 32, "33" * 32]
    assets = [await _video_asset(connection, world.a, checksum=c) for c in checksums]

    responses = [await _post(client, auth, world.a, creative, asset) for asset in assets]

    assert [r.status_code for r in responses] == [202, 202, 429]
    assert responses[2].json()["code"] == "VALIDATION_LIMIT_REACHED"
    assert len(await _video_jobs(connection, world.a)) == 2


@pytest.mark.usefixtures("daily_limit_of_two")
async def test_a_tenant_has_a_daily_quota_of_video_validations_exactly_at_it_and_one_over(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, connection: AsyncConnection
) -> None:
    creative = await _creative(client, auth, world.a)
    checksums = ["11" * 32, "22" * 32, "33" * 32]
    assets = [await _video_asset(connection, world.a, checksum=c) for c in checksums]

    responses = [await _post(client, auth, world.a, creative, asset) for asset in assets]
    # A job that finished (or failed) still counts: it may already have paid.
    await owner_sql(
        connection,
        world.a.tenant_id,
        "UPDATE jobs SET state = 'SUCCEEDED' WHERE kind = 'video_validation'",
    )
    after_finish = await _post(client, auth, world.a, creative, assets[2])

    assert [r.status_code for r in responses] == [202, 202, 429]
    assert responses[2].json()["code"] == "VALIDATION_LIMIT_REACHED"
    assert "video" in responses[2].json()["message"]
    assert after_finish.status_code == 429
    assert len(await _video_jobs(connection, world.a)) == 2


async def test_a_job_older_than_a_day_does_not_count_toward_the_daily_quota(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, connection: AsyncConnection
) -> None:
    creative = await _creative(client, auth, world.a)
    first = await _video_asset(connection, world.a, checksum="11" * 32)
    second = await _video_asset(connection, world.a, checksum="22" * 32)
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("VIDEO_VALIDATION_MAX_JOBS_PER_TENANT_PER_DAY", "1")
        get_settings.cache_clear()
        assert (await _post(client, auth, world.a, creative, first)).status_code == 202
        blocked = await _post(client, auth, world.a, creative, second)
        await owner_sql(
            connection,
            world.a.tenant_id,
            "UPDATE jobs SET created_at = now() - interval '25 hours', state = 'SUCCEEDED'"
            " WHERE kind = 'video_validation'",
        )
        later = await _post(client, auth, world.a, creative, second)

    assert blocked.status_code == 429
    assert later.status_code == 202, later.text


async def test_image_and_video_jobs_do_not_count_toward_each_others_active_limits(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, connection: AsyncConnection
) -> None:
    creative = await _creative(client, auth, world.a)
    video = await _video_asset(connection, world.a, checksum="11" * 32)
    other_video = await _video_asset(connection, world.a, checksum="22" * 32)
    image = await seed_uploaded_asset(connection, world.a, checksum="33" * 32)
    other_image = await seed_uploaded_asset(connection, world.a, checksum="44" * 32)
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("VIDEO_VALIDATION_MAX_ACTIVE_JOBS_PER_TENANT", "1")
        patch.setenv("IMAGE_VALIDATION_MAX_ACTIVE_JOBS_PER_TENANT", "1")
        get_settings.cache_clear()

        first_image = await _post(client, auth, world.a, creative, image, kind="image")
        # The image limit (one) is full, and a video still queues.
        first_video = await _post(client, auth, world.a, creative, video)
        second_image = await _post(client, auth, world.a, creative, other_image, kind="image")
        second_video = await _post(client, auth, world.a, creative, other_video)

    assert [r.status_code for r in (first_image, first_video)] == [202, 202]
    assert [r.status_code for r in (second_image, second_video)] == [429, 429]
    assert len(await _video_jobs(connection, world.a)) == 1
    assert len(await _jobs(connection, world.a, validations.IMAGE_JOB_KIND)) == 1


async def test_image_and_video_jobs_do_not_count_toward_each_others_daily_quotas(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, connection: AsyncConnection
) -> None:
    creative = await _creative(client, auth, world.a)
    video = await _video_asset(connection, world.a, checksum="11" * 32)
    other_video = await _video_asset(connection, world.a, checksum="22" * 32)
    image = await seed_uploaded_asset(connection, world.a, checksum="33" * 32)
    other_image = await seed_uploaded_asset(connection, world.a, checksum="44" * 32)
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("VIDEO_VALIDATION_MAX_JOBS_PER_TENANT_PER_DAY", "1")
        patch.setenv("IMAGE_VALIDATION_MAX_JOBS_PER_TENANT_PER_DAY", "1")
        get_settings.cache_clear()

        first_image = await _post(client, auth, world.a, creative, image, kind="image")
        first_video = await _post(client, auth, world.a, creative, video)
        second_image = await _post(client, auth, world.a, creative, other_image, kind="image")
        second_video = await _post(client, auth, world.a, creative, other_video)

    assert [r.status_code for r in (first_image, first_video)] == [202, 202]
    assert [r.status_code for r in (second_image, second_video)] == [429, 429]
    assert "image" in second_image.json()["message"]
    assert "video" in second_video.json()["message"]


async def test_video_jobs_neither_count_toward_nor_are_blocked_by_the_text_limit(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, connection: AsyncConnection
) -> None:
    creative = await _creative(client, auth, world.a)
    video = await _video_asset(connection, world.a)
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("VALIDATION_MAX_ACTIVE_JOBS_PER_TENANT", "1")
        get_settings.cache_clear()
        queued_video = await _post(client, auth, world.a, creative, video)
        # The text limit is one and a video is queued: a caption still queues, and a second
        # caption would not (the video did not take the text slot).
        first_text = await client.post(
            f"{API}/validations",
            headers=auth("creator-a", world.a.tenant_id, **{"Idempotency-Key": uuid4().hex}),
            json={"creative_id": creative, "creative_version": 1, "input_kind": "text"},
        )
        brief = await client.post(
            f"{API}/validations",
            headers=auth("creator-a", world.a.tenant_id, **{"Idempotency-Key": uuid4().hex}),
            json={"creative_id": creative, "creative_version": 1, "input_kind": "brief"},
        )

    assert queued_video.status_code == 202
    assert first_text.status_code == 202, first_text.text
    assert brief.status_code == 429


# ---- schemas this admission touches


def test_a_policy_rule_may_apply_to_every_input_kind() -> None:
    # A rule or node with no input kinds applies to all of them, which now includes video.
    every = list(ValidationInputKind)

    assert Applicability(input_kinds=every).input_kinds == every
    assert NodeUpdate(input_kinds=every).input_kinds == every
    with pytest.raises(ValidationError, match=f"at most {len(every)} items"):
        Applicability(input_kinds=[*every, ValidationInputKind.VIDEO])
