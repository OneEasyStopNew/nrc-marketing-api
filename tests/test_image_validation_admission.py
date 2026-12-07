# Admitting an image validation (NRC-8 step 2): POST /validations with an asset pins the exact
# stored image, queues a job of its own kind under its own limit, and joins or reuses an equal
# request. The worker pipeline that runs the job is step 3.

from collections.abc import AsyncIterator, Iterator
from datetime import timedelta
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.core.config import get_settings
from app.models import Asset, Job, OutboxEvent
from app.models.enums import ExecutionState
from app.services import validations
from app.services.providers.ocr import SIMULATED_ENGINE_VERSION
from app.services.providers.text_judge import SIMULATED_IMAGE_JUDGE_MODEL_ID
from tests.conftest import (
    AuthHeaders,
    SeededTenant,
    World,
    as_tenant_owner,
    owner_session,
    seed_uploaded_asset,
)

API = "/v1/marketing"
PROMPT = "Adults with high blood pressure talk with a nurse in a bright clinic waiting room."
CAPTION = "This is a research study. Taking part is voluntary."
CHECKSUM = "ab" * 32
OTHER_CHECKSUM = "cd" * 32


@pytest.fixture(autouse=True)
def image_mode() -> Iterator[None]:
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("APP_ENV", "local")
        patch.setenv("IMAGE_VALIDATION_MODE", "simulator")
        patch.setenv("VALIDATION_MODEL_MODE", "off")
        get_settings.cache_clear()
        yield
    get_settings.cache_clear()


@pytest.fixture
async def limit_of_two() -> AsyncIterator[None]:
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("IMAGE_VALIDATION_MAX_ACTIVE_JOBS_PER_TENANT", "2")
        get_settings.cache_clear()
        yield
    get_settings.cache_clear()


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


async def _generated_asset(
    connection: AsyncConnection, tenant: SeededTenant, creative_id: str
) -> str:
    # A succeeded generation job and its image, as the worker leaves them.
    async with owner_session(connection, tenant.tenant_id) as db:
        job = Job(
            tenant_id=tenant.tenant_id,
            kind="image_generation",
            creative_id=UUID(creative_id),
            creative_version=1,
            study_snapshot_id=tenant.snapshot_id,
            study_snapshot_version=1,
            state=ExecutionState.SUCCEEDED,
            max_attempts=1,
            deadline_at=func.now() + timedelta(minutes=10),
            created_by="creator-a",
        )
        db.add(job)
        await db.flush()
        asset = Asset(
            tenant_id=tenant.tenant_id,
            creative_id=UUID(creative_id),
            creative_version=1,
            job_id=job.id,
            origin="generated",
            bucket="fake",
            s3_key=f"fake/{uuid4()}.png",
            s3_version_id="g1",
            mime_type="image/png",
            width_px=1,
            height_px=1,
            size_bytes=1,
            checksum_sha256="ef" * 32,
            created_by="creator-a",
        )
        db.add(asset)
        await db.flush()
        return str(asset.id)


async def _post(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    tenant: SeededTenant,
    creative_id: str,
    asset_id: str,
    *,
    key: str | None = None,
) -> httpx.Response:
    return await client.post(
        f"{API}/validations",
        headers=auth("creator-a", tenant.tenant_id, **{"Idempotency-Key": key or uuid4().hex}),
        json={
            "creative_id": creative_id,
            "creative_version": 1,
            "input_kind": "image",
            "asset_id": asset_id,
        },
    )


async def _image_jobs(connection: AsyncConnection, tenant: SeededTenant) -> list[Any]:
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
            ).where(Job.tenant_id == tenant.tenant_id, Job.kind == validations.IMAGE_JOB_KIND)
        )
        return [row for row in rows.all()]


# ---- switched off, and who may ask


async def test_image_validation_stays_501_while_its_mode_is_off(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, connection: AsyncConnection
) -> None:
    creative = await _creative(client, auth, world.a)
    asset = await seed_uploaded_asset(connection, world.a)
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("IMAGE_VALIDATION_MODE", "off")
        get_settings.cache_clear()

        response = await _post(client, auth, world.a, creative, asset)

    assert response.status_code == 501
    assert await _image_jobs(connection, world.a) == []


async def test_an_image_validation_needs_a_token(client: httpx.AsyncClient, world: World) -> None:
    response = await client.post(
        f"{API}/validations",
        headers={"Idempotency-Key": uuid4().hex, "X-Tenant-Id": str(world.a.tenant_id)},
        json={
            "creative_id": str(uuid4()),
            "creative_version": 1,
            "input_kind": "image",
            "asset_id": str(uuid4()),
        },
    )

    assert response.status_code == 401


async def test_a_caller_from_another_tenant_cannot_queue_one(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, connection: AsyncConnection
) -> None:
    creative = await _creative(client, auth, world.a)
    asset = await seed_uploaded_asset(connection, world.a)

    response = await client.post(
        f"{API}/validations",
        headers=auth("creator-b", world.a.tenant_id, **{"Idempotency-Key": uuid4().hex}),
        json={
            "creative_id": creative,
            "creative_version": 1,
            "input_kind": "image",
            "asset_id": asset,
        },
    )

    assert response.status_code == 403
    assert await _image_jobs(connection, world.a) == []


# ---- what is queued


async def test_an_upload_of_the_creatives_study_is_queued_with_its_exact_version_pinned(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, connection: AsyncConnection
) -> None:
    creative = await _creative(client, auth, world.a)
    asset = await seed_uploaded_asset(connection, world.a)

    response = await _post(client, auth, world.a, creative, asset)

    assert response.status_code == 202, response.text
    body = response.json()
    assert body["state"] == "QUEUED"
    assert body["job_id"] == body["validation_run_id"]
    [job] = await _image_jobs(connection, world.a)
    assert str(job.id) == body["job_id"]
    assert (job.kind, job.model) == ("image_validation", SIMULATED_IMAGE_JUDGE_MODEL_ID)
    assert str(job.asset_id) == asset
    assert job.asset_checksum_sha256 == CHECKSUM
    assert job.asset_s3_version_id == "v1"
    assert job.ocr_engine_version == SIMULATED_ENGINE_VERSION
    assert job.reuse_key is not None
    async with as_tenant_owner(connection, world.a.tenant_id):
        events = await connection.scalar(
            select(func.count()).select_from(OutboxEvent).where(OutboxEvent.job_id == job.id)
        )
    assert events == 1


async def test_the_queued_run_reads_back_as_an_image_run_with_its_asset(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, connection: AsyncConnection
) -> None:
    creative = await _creative(client, auth, world.a)
    asset = await seed_uploaded_asset(connection, world.a)
    accepted = (await _post(client, auth, world.a, creative, asset)).json()

    read = await client.get(
        f"{API}/validations/{accepted['validation_run_id']}",
        headers=auth("creator-a", world.a.tenant_id),
    )

    assert read.status_code == 200, read.text
    body = read.json()
    assert (body["input_kind"], body["state"], body["asset_id"]) == ("image", "QUEUED", asset)
    assert body["input_hash"] == CHECKSUM
    assert body["findings"] == []


async def test_an_image_generated_for_the_creative_is_accepted(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, connection: AsyncConnection
) -> None:
    creative = await _creative(client, auth, world.a)
    asset = await _generated_asset(connection, world.a, creative)

    response = await _post(client, auth, world.a, creative, asset)

    assert response.status_code == 202, response.text
    [job] = await _image_jobs(connection, world.a)
    assert job.asset_s3_version_id == "g1"


async def test_an_image_generated_for_another_creative_is_not_found(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, connection: AsyncConnection
) -> None:
    mine = await _creative(client, auth, world.a)
    other = await _creative(client, auth, world.a)
    asset = await _generated_asset(connection, world.a, other)

    response = await _post(client, auth, world.a, mine, asset)

    assert response.status_code == 404
    assert await _image_jobs(connection, world.a) == []


@pytest.mark.parametrize("case", ["closed study", "other tenant", "not an image", "no such asset"])
async def test_an_asset_the_creative_cannot_use_is_not_found(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    connection: AsyncConnection,
    case: str,
) -> None:
    creative = await _creative(client, auth, world.a)
    if case == "closed study":
        asset_id = await seed_uploaded_asset(connection, world.a, study_id=world.a.closed_study_id)
    elif case == "other tenant":
        asset_id = await seed_uploaded_asset(connection, world.b)
    elif case == "not an image":
        asset_id = await seed_uploaded_asset(connection, world.a, mime="application/pdf")
    else:
        asset_id = str(uuid4())

    response = await _post(client, auth, world.a, creative, asset_id)

    assert response.status_code == 404
    assert response.json()["code"] == "NOT_FOUND"
    assert await _image_jobs(connection, world.a) == []


async def _instagram_copy(connection: AsyncConnection, tenant: SeededTenant, creative: str) -> str:
    # An upload's Instagram copy for the creative's version 1, as POST /creatives/{id}/media
    # stores it (NRC-15).
    upload = UUID(await seed_uploaded_asset(connection, tenant))
    copy_id = uuid4()
    async with owner_session(connection, tenant.tenant_id) as db:
        db.add(
            Asset(
                id=copy_id,
                tenant_id=tenant.tenant_id,
                creative_id=UUID(creative),
                creative_version=1,
                study_id=tenant.study_id,
                upload_id=upload,
                origin="converted",
                bucket="synthetic-bucket",
                s3_key=f"generated-images/{copy_id}.jpg",
                s3_version_id="v1",
                mime_type="image/jpeg",
                width_px=1080,
                height_px=1350,
                size_bytes=2048,
                checksum_sha256=OTHER_CHECKSUM,
                created_by="creator-a",
            )
        )
    return str(copy_id)


async def test_an_uploads_instagram_copy_is_validated_for_its_own_creative_only(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, connection: AsyncConnection
) -> None:
    creative = await _creative(client, auth, world.a)
    other = await _creative(client, auth, world.a)
    copy_id = await _instagram_copy(connection, world.a, creative)

    elsewhere = await _post(client, auth, world.a, other, copy_id)
    queued = await _post(client, auth, world.a, creative, copy_id)

    assert elsewhere.status_code == 404, elsewhere.text
    assert queued.status_code == 202, queued.text
    [job] = await _image_jobs(connection, world.a)
    assert (str(job.asset_id), job.asset_checksum_sha256) == (copy_id, OTHER_CHECKSUM)


# ---- an equal request: joined while in flight, reused once finished, never across an edit


async def test_an_equal_request_while_the_first_is_queued_joins_it(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, connection: AsyncConnection
) -> None:
    creative = await _creative(client, auth, world.a)
    asset = await seed_uploaded_asset(connection, world.a)
    first = (await _post(client, auth, world.a, creative, asset)).json()

    second = (await _post(client, auth, world.a, creative, asset)).json()

    assert second == first
    assert len(await _image_jobs(connection, world.a)) == 1


async def test_the_same_pixels_in_another_asset_row_join_the_queued_job(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, connection: AsyncConnection
) -> None:
    creative = await _creative(client, auth, world.a)
    first_asset = await seed_uploaded_asset(connection, world.a)
    first = (await _post(client, auth, world.a, creative, first_asset)).json()
    same_bytes = await seed_uploaded_asset(connection, world.a)

    second = (await _post(client, auth, world.a, creative, same_bytes)).json()

    assert second["validation_run_id"] == first["validation_run_id"]


async def test_an_edited_or_overlaid_image_is_a_new_check(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, connection: AsyncConnection
) -> None:
    creative = await _creative(client, auth, world.a)
    original = await seed_uploaded_asset(connection, world.a)
    edited = await seed_uploaded_asset(connection, world.a, checksum=OTHER_CHECKSUM)
    first = (await _post(client, auth, world.a, creative, original)).json()

    second = (await _post(client, auth, world.a, creative, edited)).json()

    assert second["validation_run_id"] != first["validation_run_id"]
    jobs = await _image_jobs(connection, world.a)
    assert len({job.reuse_key for job in jobs}) == 2


async def test_another_stored_version_of_the_same_bytes_is_a_new_check(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, connection: AsyncConnection
) -> None:
    creative = await _creative(client, auth, world.a)
    first_asset = await seed_uploaded_asset(connection, world.a, version="v1")
    second_asset = await seed_uploaded_asset(connection, world.a, version="v2")
    first = (await _post(client, auth, world.a, creative, first_asset)).json()

    second = (await _post(client, auth, world.a, creative, second_asset)).json()

    assert second["validation_run_id"] != first["validation_run_id"]


async def _store_finished_run(
    connection: AsyncConnection, world: World, job: Any, outcome: str
) -> None:
    # What the step 3 worker will store for the job; the owner stages it (the pipeline isn't
    # built yet).
    async with as_tenant_owner(connection, world.a.tenant_id):
        await connection.execute(
            text(
                "INSERT INTO validation_runs (id, tenant_id, creative_id, creative_version,"
                " input_kind, state, outcome, input_hash, asset_id, asset_checksum_sha256,"
                " asset_s3_version_id, ocr_engine_version, policy_bundle_id,"
                " policy_bundle_version, study_snapshot_version, reuse_key, result, created_by,"
                " evaluated_at) SELECT :id, j.tenant_id, j.creative_id, j.creative_version,"
                " 'image', 'SUCCEEDED', :outcome, j.asset_checksum_sha256, j.asset_id,"
                " j.asset_checksum_sha256, j.asset_s3_version_id, j.ocr_engine_version,"
                " (SELECT id FROM policy_bundles WHERE tenant_id = j.tenant_id LIMIT 1),"
                " CAST(j.policy_bundle_version AS integer), j.study_snapshot_version, j.reuse_key,"
                ' \'{"gates": [], "rule_results": [], "findings": [], "coverage_gaps": []}\','
                " 'creator-a', now() FROM jobs j WHERE j.id = :job"
            ),
            {"id": job.id, "outcome": outcome, "job": job.id},
        )
        await connection.execute(
            text("UPDATE jobs SET state = 'SUCCEEDED' WHERE id = :job"), {"job": job.id}
        )


async def test_a_finished_pass_is_reused_without_a_new_job_and_names_the_asset_asked_about(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, connection: AsyncConnection
) -> None:
    creative = await _creative(client, auth, world.a)
    asset = await seed_uploaded_asset(connection, world.a)
    first = (await _post(client, auth, world.a, creative, asset)).json()
    [job] = await _image_jobs(connection, world.a)
    await _store_finished_run(connection, world, job, "PASS")
    again_asset = await seed_uploaded_asset(connection, world.a)

    response = await _post(client, auth, world.a, creative, again_asset)

    assert response.status_code == 202, response.text
    reused = response.json()
    assert reused["state"] == "SUCCEEDED"
    assert reused["validation_run_id"] != first["validation_run_id"]
    assert len(await _image_jobs(connection, world.a)) == 1
    read = await client.get(
        f"{API}/validations/{reused['validation_run_id']}",
        headers=auth("creator-a", world.a.tenant_id),
    )
    # The same bytes in another asset row: the result names the asset the caller asked about, and
    # the copy records the run it came from.
    assert read.json()["asset_id"] == again_asset
    assert read.json()["outcome"] == "PASS"
    async with as_tenant_owner(connection, world.a.tenant_id):
        copy = await connection.execute(
            text("SELECT source_run_id, asset_id FROM validation_runs WHERE id = :id"),
            {"id": reused["validation_run_id"]},
        )
    source_run_id, copied_asset = copy.one()
    assert str(source_run_id) == first["validation_run_id"]
    assert str(copied_asset) == again_asset


async def test_a_finished_pass_is_not_reused_for_an_edited_image(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, connection: AsyncConnection
) -> None:
    creative = await _creative(client, auth, world.a)
    asset = await seed_uploaded_asset(connection, world.a)
    await _post(client, auth, world.a, creative, asset)
    [job] = await _image_jobs(connection, world.a)
    await _store_finished_run(connection, world, job, "PASS")
    edited = await seed_uploaded_asset(connection, world.a, checksum=OTHER_CHECKSUM)

    response = await _post(client, auth, world.a, creative, edited)

    assert response.json()["state"] == "QUEUED"
    assert len(await _image_jobs(connection, world.a)) == 2


# ---- retries and the per-tenant limit


async def test_a_retry_with_the_same_key_returns_the_original_and_another_asset_conflicts(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, connection: AsyncConnection
) -> None:
    creative = await _creative(client, auth, world.a)
    asset = await seed_uploaded_asset(connection, world.a)
    other = await seed_uploaded_asset(connection, world.a, checksum=OTHER_CHECKSUM)
    key = uuid4().hex
    first = await _post(client, auth, world.a, creative, asset, key=key)

    replay = await _post(client, auth, world.a, creative, asset, key=key)
    changed = await _post(client, auth, world.a, creative, other, key=key)

    assert replay.json() == first.json()
    assert replay.headers["Idempotent-Replayed"] == "true"
    assert changed.status_code == 409
    assert len(await _image_jobs(connection, world.a)) == 1


@pytest.mark.usefixtures("limit_of_two")
async def test_image_jobs_have_their_own_limit_exactly_at_it_and_one_over(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, connection: AsyncConnection
) -> None:
    creative = await _creative(client, auth, world.a)
    checksums = ["11" * 32, "22" * 32, "33" * 32]
    assets = [await seed_uploaded_asset(connection, world.a, checksum=c) for c in checksums]

    statuses = [
        (await _post(client, auth, world.a, creative, asset)).status_code for asset in assets
    ]

    assert statuses == [202, 202, 429]
    assert len(await _image_jobs(connection, world.a)) == 2


@pytest.mark.usefixtures("limit_of_two")
async def test_image_jobs_neither_count_toward_nor_are_blocked_by_the_text_limit(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, connection: AsyncConnection
) -> None:
    creative = await _creative(client, auth, world.a)
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("VALIDATION_MAX_ACTIVE_JOBS_PER_TENANT", "1")
        get_settings.cache_clear()
        for checksum in ("11" * 32, "22" * 32):
            asset = await seed_uploaded_asset(connection, world.a, checksum=checksum)
            assert (await _post(client, auth, world.a, creative, asset)).status_code == 202

        # Two image jobs are queued and the text limit is one: a caption still queues.
        text_run = await client.post(
            f"{API}/validations",
            headers=auth("creator-a", world.a.tenant_id, **{"Idempotency-Key": uuid4().hex}),
            json={"creative_id": creative, "creative_version": 1, "input_kind": "text"},
        )

    assert text_run.status_code == 202, text_run.text
    async with as_tenant_owner(connection, world.a.tenant_id):
        pins = (
            await connection.execute(
                text(
                    "SELECT asset_id, asset_checksum_sha256, ocr_engine_version FROM jobs"
                    " WHERE kind = 'text_validation'"
                )
            )
        ).one()
    assert tuple(pins) == (None, None, None)


@pytest.mark.usefixtures("limit_of_two")
async def test_a_full_text_limit_does_not_block_images(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, connection: AsyncConnection
) -> None:
    creative = await _creative(client, auth, world.a)
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("VALIDATION_MAX_ACTIVE_JOBS_PER_TENANT", "1")
        get_settings.cache_clear()
        first_text = await client.post(
            f"{API}/validations",
            headers=auth("creator-a", world.a.tenant_id, **{"Idempotency-Key": uuid4().hex}),
            json={"creative_id": creative, "creative_version": 1, "input_kind": "text"},
        )
        assert first_text.status_code == 202
        asset = await seed_uploaded_asset(connection, world.a)

        response = await _post(client, auth, world.a, creative, asset)

    assert response.status_code == 202, response.text


@pytest.fixture
async def daily_limit_of_two() -> AsyncIterator[None]:
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("IMAGE_VALIDATION_MAX_JOBS_PER_TENANT_PER_DAY", "2")
        get_settings.cache_clear()
        yield
    get_settings.cache_clear()


@pytest.mark.usefixtures("daily_limit_of_two")
async def test_a_tenant_has_a_daily_quota_of_image_validations_exactly_at_it_and_one_over(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, connection: AsyncConnection
) -> None:
    creative = await _creative(client, auth, world.a)
    checksums = ["11" * 32, "22" * 32, "33" * 32]
    assets = [await seed_uploaded_asset(connection, world.a, checksum=c) for c in checksums]

    responses = [await _post(client, auth, world.a, creative, asset) for asset in assets]
    async with as_tenant_owner(connection, world.a.tenant_id):
        # A job that finished (or failed) still counts: it may already have paid.
        await connection.execute(
            text("UPDATE jobs SET state = 'SUCCEEDED' WHERE kind = 'image_validation'")
        )
    after_finish = await _post(client, auth, world.a, creative, assets[2])

    assert [r.status_code for r in responses] == [202, 202, 429]
    assert responses[2].json()["code"] == "VALIDATION_LIMIT_REACHED"
    assert after_finish.status_code == 429
    assert len(await _image_jobs(connection, world.a)) == 2


@pytest.mark.usefixtures("daily_limit_of_two")
async def test_the_daily_quota_is_per_tenant_and_a_reused_result_does_not_use_it(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, connection: AsyncConnection
) -> None:
    creative = await _creative(client, auth, world.a)
    first = await seed_uploaded_asset(connection, world.a, checksum="11" * 32)
    second = await seed_uploaded_asset(connection, world.a, checksum="22" * 32)
    await _post(client, auth, world.a, creative, first)
    [job] = await _image_jobs(connection, world.a)
    await _store_finished_run(connection, world, job, "PASS")
    copy = await seed_uploaded_asset(connection, world.a, checksum="11" * 32)

    # The same bytes again is answered from the stored run: no job, nothing counted.
    reused = await _post(client, auth, world.a, creative, copy)
    queued = await _post(client, auth, world.a, creative, second)

    assert reused.json()["state"] == "SUCCEEDED"
    assert queued.status_code == 202
    assert len(await _image_jobs(connection, world.a)) == 2
