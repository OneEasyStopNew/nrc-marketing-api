# The video of a video creative version (NRC-9): the version names one uploaded mp4 of its study
# that fits the channel's short_video rule, keeps it across edits, and the approval manifest
# carries it (with its duration) and the newest video validation run of it.

import asyncio
from collections.abc import Iterator
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, create_async_engine
from sqlalchemy.pool import NullPool

from app.core.config import get_settings
from tests.conftest import (
    ROOT,
    AuthHeaders,
    IntegrationEnv,
    SeededTenant,
    World,
    as_tenant_owner,
    owner_sql,
    seed_uploaded_asset,
)

API = "/v1/marketing"
CREATIVES = f"{API}/creatives"
CHECKSUM = "ef" * 32
REVISION = "c0e63dc86327"
PREVIOUS_REVISION = "0ac5b617e07b"


@pytest.fixture(autouse=True)
def video_mode() -> Iterator[None]:
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("APP_ENV", "local")
        patch.setenv("VIDEO_VALIDATION_MODE", "simulator")
        patch.setenv("VALIDATION_MODEL_MODE", "off")
        get_settings.cache_clear()
        yield
    get_settings.cache_clear()


async def _video(
    connection: AsyncConnection,
    tenant: SeededTenant,
    *,
    study_id: UUID | None = None,
    duration_ms: int = 15_000,
    width_px: int = 1080,
    height_px: int = 1920,
) -> str:
    # An uploaded mp4 that passed inspection, as the media worker leaves it (synthetic: no bytes
    # exist behind the key).
    asset_id = uuid4()
    params = {
        "id": asset_id,
        "tenant": tenant.tenant_id,
        "study": study_id or tenant.study_id,
        "checksum": CHECKSUM,
        "key": f"uploads/2026/12/{asset_id}.mp4",
        "duration": duration_ms,
        "width": width_px,
        "height": height_px,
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
        " 'synthetic-bucket', :key, 'v1', 'video/mp4', :width, :height, 1024, :checksum,"
        " 'creator-a', :duration, 30, 'mp4', 'h264', 'aac', true, 'ffprobe', 'synthetic')",
        params,
    )
    return str(asset_id)


def _draft(world: World, **fields: Any) -> dict[str, Any]:
    return {
        "study_id": str(world.a.study_id),
        "prompt": "A nurse explains in 30 seconds what taking part in the study involves.",
        "caption": "This is a research study. Taking part is voluntary.",
        "language": "en",
        "channel": "instagram",
        "post_format": "short_video",
        **fields,
    }


async def _create(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, **fields: Any
) -> httpx.Response:
    return await client.post(
        CREATIVES,
        headers=auth("creator-a", world.a.tenant_id, **{"Idempotency-Key": uuid4().hex}),
        json=_draft(world, **fields),
    )


async def _patch(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    creative_id: str,
    version: int,
    body: dict[str, Any],
) -> httpx.Response:
    return await client.patch(
        f"{CREATIVES}/{creative_id}",
        headers=auth("creator-a", world.a.tenant_id, **{"If-Match": f'"{version}"'}),
        json=body,
    )


async def _manifest(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, creative_id: str
) -> dict[str, Any]:
    response = await client.get(
        f"{CREATIVES}/{creative_id}/approval-manifest",
        headers=auth("reviewer-a", world.a.tenant_id),
    )
    assert response.status_code == 200, response.text
    manifest: dict[str, Any] = response.json()["manifest"]
    return manifest


def _refused(response: httpx.Response) -> tuple[int, list[tuple[str, str]]]:
    fields = response.json().get("details", {}).get("fields", [])
    return response.status_code, [(item["loc"][-1], item["type"]) for item in fields]


async def test_a_video_version_keeps_its_video_until_another_is_chosen(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, connection: AsyncConnection
) -> None:
    first = await _video(connection, world.a)
    second = await _video(connection, world.a, duration_ms=30_000)
    created = await _create(client, auth, world, video_asset_id=first)
    assert created.status_code == 201, created.text
    creative_id = created.json()["id"]

    await _patch(client, auth, world, creative_id, 1, {"caption": "A research study."})
    swapped = await _patch(client, auth, world, creative_id, 2, {"video_asset_id": second})
    versions = await client.get(
        f"{CREATIVES}/{creative_id}/versions", headers=auth("creator-a", world.a.tenant_id)
    )

    assert created.json()["video_asset_id"] == first
    assert swapped.json()["video_asset_id"] == second
    assert sorted((v["version"], v["video_asset_id"]) for v in versions.json()["items"]) == [
        (1, first),
        (2, first),
        (3, second),
    ]


@pytest.mark.parametrize(
    "case", ["other study", "other tenant", "image", "no such asset", "archived"]
)
async def test_a_file_the_version_cannot_use_as_its_video_is_refused(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    connection: AsyncConnection,
    case: str,
) -> None:
    if case == "other study":
        asset = await _video(connection, world.a, study_id=world.a.closed_study_id)
    elif case == "other tenant":
        asset = await _video(connection, world.b)
    elif case == "image":
        asset = await seed_uploaded_asset(connection, world.a)
    elif case == "no such asset":
        asset = str(uuid4())
    else:
        asset = await _video(connection, world.a)
        await owner_sql(
            connection,
            world.a.tenant_id,
            "INSERT INTO asset_archive_events (id, tenant_id, asset_id, action, actor)"
            " VALUES (:id, :tenant, :asset, 'archived', 'creator-a')",
            {"id": uuid4(), "tenant": world.a.tenant_id, "asset": asset},
        )

    response = await _create(client, auth, world, video_asset_id=asset)

    expected = ("ASSET_ARCHIVED", 409) if case == "archived" else ("NOT_FOUND", 404)
    assert (response.json()["code"], response.status_code) == expected


@pytest.mark.parametrize(
    ("channel", "duration_ms", "size", "accepted"),
    [
        ("facebook", 90_000, (1080, 1920), True),
        ("facebook", 90_001, (1080, 1920), False),
        ("facebook", 2_999, (1080, 1920), False),
        ("facebook", 15_000, (1920, 1080), False),
        ("instagram", 900_000, (1920, 1080), True),
        ("instagram", 900_001, (1080, 1920), False),
    ],
)
async def test_the_video_must_fit_the_channels_short_video_rule(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    connection: AsyncConnection,
    channel: str,
    duration_ms: int,
    size: tuple[int, int],
    accepted: bool,
) -> None:
    width, height = size
    asset = await _video(
        connection, world.a, duration_ms=duration_ms, width_px=width, height_px=height
    )

    response = await _create(client, auth, world, channel=channel, video_asset_id=asset)

    if accepted:
        assert response.status_code == 201, response.text
    else:
        assert _refused(response) == (422, [("video_asset_id", "video_not_accepted")])


async def test_an_image_format_refuses_a_video(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, connection: AsyncConnection
) -> None:
    asset = await _video(connection, world.a)
    created = await _create(client, auth, world, post_format="feed_image", video_asset_id=asset)
    image = await _create(client, auth, world, post_format="feed_image")

    patched = await _patch(client, auth, world, image.json()["id"], 1, {"video_asset_id": asset})

    assert _refused(created) == (422, [("video_asset_id", "not_on_format")])
    assert _refused(patched) == (422, [("video_asset_id", "not_on_format")])


async def test_a_refused_video_leaves_the_version_alone(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, connection: AsyncConnection
) -> None:
    kept = await _video(connection, world.a)
    too_long = await _video(connection, world.a, duration_ms=901_000)
    created = await _create(client, auth, world, video_asset_id=kept)
    creative_id = created.json()["id"]

    refused = await _patch(client, auth, world, creative_id, 1, {"video_asset_id": too_long})
    current = await client.get(
        f"{CREATIVES}/{creative_id}", headers=auth("creator-a", world.a.tenant_id)
    )

    assert refused.status_code == 422
    assert (current.json()["version"], current.json()["video_asset_id"]) == (1, kept)


async def test_the_manifest_carries_the_video_and_its_validation_run(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, connection: AsyncConnection
) -> None:
    asset = await _video(connection, world.a, duration_ms=20_000)
    created = await _create(client, auth, world, video_asset_id=asset)
    creative_id = created.json()["id"]
    before = await _manifest(client, auth, world, creative_id)

    queued = await client.post(
        f"{API}/validations",
        headers=auth("creator-a", world.a.tenant_id, **{"Idempotency-Key": uuid4().hex}),
        json={
            "creative_id": creative_id,
            "creative_version": 1,
            "input_kind": "video",
            "asset_id": asset,
        },
    )
    assert queued.status_code == 202, queued.text
    run_id = queued.json()["validation_run_id"]
    await _finish(connection, world, UUID(run_id), "PASS")
    after = await _manifest(client, auth, world, creative_id)

    assert before["asset"] == {
        "asset_id": asset,
        "checksum_sha256": CHECKSUM,
        "s3_version_id": "v1",
        "mime_type": "video/mp4",
        "size_bytes": 1024,
        "width_px": 1080,
        "height_px": 1920,
        "duration_ms": 20_000,
    }
    [video_run] = [r for r in after["validation_runs"] if r["input_kind"] == "video"]
    assert (video_run["validation_run_id"], video_run["input_hash"]) == (run_id, CHECKSUM)
    assert video_run["outcome"] == "PASS"


async def test_an_image_manifest_asset_has_no_duration(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World
) -> None:
    created = await _create(client, auth, world, video_asset_id=None)
    image = await _create(client, auth, world, post_format="feed_image")

    video_manifest = await _manifest(client, auth, world, created.json()["id"])
    image_manifest = await _manifest(client, auth, world, image.json()["id"])

    assert video_manifest["asset"] is None
    assert image_manifest["asset"] is None or "duration_ms" not in image_manifest["asset"]


async def _finish(connection: AsyncConnection, world: World, job_id: UUID, outcome: str) -> None:
    # What the video worker stores for a finished job; the owner stages it.
    async with as_tenant_owner(connection, world.a.tenant_id):
        await connection.execute(
            text(
                "INSERT INTO validation_runs (id, tenant_id, creative_id, creative_version,"
                " input_kind, state, outcome, input_hash, asset_id, asset_checksum_sha256,"
                " asset_s3_version_id, policy_bundle_id, policy_bundle_version,"
                " study_snapshot_version, reuse_key, result, created_by, evaluated_at)"
                " SELECT j.id, j.tenant_id, j.creative_id, j.creative_version, 'video',"
                " 'SUCCEEDED', :outcome, j.asset_checksum_sha256, j.asset_id,"
                " j.asset_checksum_sha256, j.asset_s3_version_id,"
                " (SELECT id FROM policy_bundles WHERE tenant_id = j.tenant_id LIMIT 1),"
                " CAST(j.policy_bundle_version AS integer), j.study_snapshot_version, j.reuse_key,"
                ' \'{"gates": [], "rule_results": [], "findings": [], "coverage_gaps": []}\','
                " 'creator-a', now() FROM jobs j WHERE j.id = :job"
            ),
            {"outcome": outcome, "job": job_id},
        )
        await connection.execute(
            text("UPDATE jobs SET state = 'SUCCEEDED' WHERE id = :job"), {"job": job_id}
        )


async def _query(url: str, statement: str) -> list[object]:
    engine = create_async_engine(url, poolclass=NullPool)
    try:
        async with engine.connect() as conn:
            return list((await conn.execute(text(statement))).scalars())
    finally:
        await engine.dispose()


async def test_the_revision_downgrades_and_upgrades(
    test_env: IntegrationEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    owner_url = test_env.test_migration_database_url.get_secret_value()
    column = (
        "SELECT count(*) FROM information_schema.columns"
        " WHERE table_name = 'creative_versions' AND column_name = 'video_asset_id'"
    )
    monkeypatch.setenv("MIGRATION_DATABASE_URL", owner_url)
    config = Config(str(ROOT / "alembic.ini"))
    try:
        assert await _query(owner_url, column) == [1]

        # Alembic's env runs its own event loop, so it goes to a thread.
        await asyncio.to_thread(command.downgrade, config, PREVIOUS_REVISION)
        assert await _query(owner_url, column) == [0]

        await asyncio.to_thread(command.upgrade, config, REVISION)
        assert await _query(owner_url, column) == [1]
    finally:
        # Always back to head: the rest of the suite needs the full schema.
        await asyncio.to_thread(command.upgrade, config, "head")
