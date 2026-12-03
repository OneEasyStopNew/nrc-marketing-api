# The video_stage_results table (NRC-9): the reusable checkpoint of one media stage of a video
# validation. Checked in the database as each role, because the unique key, the row level
# security policy and the grants are what the worker relies on.

import asyncio
from uuid import UUID, uuid4

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import insert, select, text
from sqlalchemy.exc import DBAPIError, IntegrityError, StatementError
from sqlalchemy.ext.asyncio import AsyncConnection, create_async_engine
from sqlalchemy.pool import NullPool

from app.models import VideoStageResult
from app.models.enums import VideoStage
from tests.conftest import (
    APP_ROLE,
    ROOT,
    WORKER_ROLE,
    IntegrationEnv,
    SeededTenant,
    World,
    as_role,
    bind_test_tenant,
)

TABLE = "video_stage_results"
CHECKSUM = "a" * 64
TOOL = "ffprobe 7.1"
REVISION = "e9b4d2a68c15"
PREVIOUS_REVISION = "c5a8e3f7b1d2"
INSERT = (
    f"INSERT INTO {TABLE} (id, tenant_id, asset_id, asset_checksum_sha256, stage, tool_version,"  # noqa: S608
    " summary) VALUES (gen_random_uuid(), :tenant, :asset, :checksum, :stage, :tool, '{}'::jsonb)"
)


async def _asset(connection: AsyncConnection, tenant: SeededTenant) -> UUID:
    # A READY upload and its asset (synthetic), inserted as the owner under the tenant's binding.
    asset_id = uuid4()
    params = {
        "id": asset_id,
        "tenant": tenant.tenant_id,
        "study": tenant.study_id,
        "checksum": CHECKSUM,
        "key": f"uploads/2026/12/{asset_id}.mp4",
    }
    await connection.execute(text("RESET ROLE"))
    await bind_test_tenant(connection, tenant.tenant_id)
    await connection.execute(
        text(
            "INSERT INTO media_uploads (id, tenant_id, study_id, purpose, state, name,"
            " declared_mime_type, declared_size_bytes, declared_checksum_sha256, bucket, s3_key,"
            " upload_url_expires_at, identifiable_person, created_by)"
            " VALUES (:id, :tenant, :study, 'creative_media', 'READY', 'synthetic.mp4',"
            " 'video/mp4', 1024, :checksum, 'synthetic-bucket', :key, now(), 'no', 'creator-a')"
        ),
        params,
    )
    await connection.execute(
        text(
            "INSERT INTO assets (id, tenant_id, origin, upload_id, study_id, bucket, s3_key,"
            " mime_type, width_px, height_px, duration_ms, frame_rate, container, video_codec,"
            " has_audio, inspector, inspector_version, size_bytes, checksum_sha256, created_by)"
            " VALUES (:id, :tenant, 'uploaded', :id, :study, 'synthetic-bucket', :key,"
            " 'video/mp4', 1080, 1080, 15000, 30, 'mp4', 'h264', false, 'ffprobe', '7.1', 1024,"
            " :checksum, 'creator-a')"
        ),
        params,
    )
    return asset_id


async def _insert_as(
    connection: AsyncConnection,
    role: str,
    tenant_id: UUID,
    asset_id: UUID,
    *,
    stage: VideoStage = VideoStage.PROBE,
    tool: str = TOOL,
    checksum: str = CHECKSUM,
) -> None:
    await connection.execute(text("RESET ROLE"))
    await as_role(connection, role)
    await bind_test_tenant(connection, tenant_id)
    await connection.execute(
        text(INSERT),
        {
            "tenant": tenant_id,
            "asset": asset_id,
            "checksum": checksum,
            "stage": stage.value,
            "tool": tool,
        },
    )


async def _count(connection: AsyncConnection, role: str, tenant_id: UUID) -> int:
    # Switches role and tenant inside a savepoint, so nothing leaks into the next check.
    savepoint = await connection.begin_nested()
    try:
        await connection.execute(text("RESET ROLE"))
        await as_role(connection, role)
        await bind_test_tenant(connection, tenant_id)
        return int(await connection.scalar(text(f"SELECT count(*) FROM {TABLE}")) or 0)  # noqa: S608
    finally:
        await savepoint.rollback()


async def test_two_jobs_on_the_same_bytes_share_one_checkpoint(
    connection: AsyncConnection, world: World
) -> None:
    asset_id = await _asset(connection, world.a)
    await _insert_as(connection, WORKER_ROLE, world.a.tenant_id, asset_id)

    savepoint = await connection.begin_nested()
    with pytest.raises(IntegrityError, match="uq_video_stage_results_checkpoint"):
        await _insert_as(connection, WORKER_ROLE, world.a.tenant_id, asset_id)
    await savepoint.rollback()


@pytest.mark.parametrize(
    ("stage", "tool", "checksum"),
    [
        (VideoStage.AUDIO, TOOL, CHECKSUM),
        (VideoStage.PROBE, "ffprobe 7.2", CHECKSUM),
        (VideoStage.PROBE, TOOL, "b" * 64),
    ],
    ids=["other stage", "newer tool version", "other bytes"],
)
async def test_a_changed_stage_tool_or_bytes_is_a_new_checkpoint(
    connection: AsyncConnection, world: World, stage: VideoStage, tool: str, checksum: str
) -> None:
    asset_id = await _asset(connection, world.a)
    await _insert_as(connection, WORKER_ROLE, world.a.tenant_id, asset_id)

    await _insert_as(
        connection,
        WORKER_ROLE,
        world.a.tenant_id,
        asset_id,
        stage=stage,
        tool=tool,
        checksum=checksum,
    )

    assert await _count(connection, WORKER_ROLE, world.a.tenant_id) == 2


async def test_another_tenant_may_hold_a_checkpoint_for_equal_bytes(
    connection: AsyncConnection, world: World
) -> None:
    # The key includes the tenant: sharing is per tenant, never across tenants.
    asset_a = await _asset(connection, world.a)
    asset_b = await _asset(connection, world.b)
    await _insert_as(connection, WORKER_ROLE, world.a.tenant_id, asset_a)

    await _insert_as(connection, WORKER_ROLE, world.b.tenant_id, asset_b)

    assert await _count(connection, WORKER_ROLE, world.b.tenant_id) == 1


async def test_the_model_writes_and_reads_a_checkpoint_with_its_output_and_summary(
    connection: AsyncConnection, world: World
) -> None:
    asset_id = await _asset(connection, world.a)
    await connection.execute(text("RESET ROLE"))
    await as_role(connection, WORKER_ROLE)
    await bind_test_tenant(connection, world.a.tenant_id)
    checkpoint_id = uuid4()

    await connection.execute(
        insert(VideoStageResult).values(
            id=checkpoint_id,
            tenant_id=world.a.tenant_id,
            asset_id=asset_id,
            asset_checksum_sha256=CHECKSUM,
            stage=VideoStage.KEYFRAMES,
            tool_version=TOOL,
            output_key="video-stages/keyframes/synthetic.zip",
            summary={"frame_times_ms": [0, 5000, 10000]},
        )
    )
    stored = (
        await connection.execute(
            select(
                VideoStageResult.stage,
                VideoStageResult.output_key,
                VideoStageResult.summary,
                VideoStageResult.created_at,
            ).where(VideoStageResult.id == checkpoint_id)
        )
    ).one()

    assert stored.stage is VideoStage.KEYFRAMES
    assert stored.output_key == "video-stages/keyframes/synthetic.zip"
    assert stored.summary == {"frame_times_ms": [0, 5000, 10000]}
    # The database default, timezone-aware.
    assert stored.created_at.tzinfo is not None


async def test_a_stage_outside_the_enum_is_refused_before_the_insert(
    connection: AsyncConnection, world: World
) -> None:
    asset_id = await _asset(connection, world.a)

    with pytest.raises(StatementError, match="BOGUS"):
        await connection.execute(
            insert(VideoStageResult).values(
                tenant_id=world.a.tenant_id,
                asset_id=asset_id,
                asset_checksum_sha256=CHECKSUM,
                stage="BOGUS",
                tool_version=TOOL,
                summary={},
            )
        )


async def test_a_checkpoint_needs_an_asset_of_the_same_tenant(
    connection: AsyncConnection, world: World
) -> None:
    asset_a = await _asset(connection, world.a)

    with pytest.raises(IntegrityError, match="fk_video_stage_results_tenant_id_assets"):
        await _insert_as(connection, WORKER_ROLE, world.b.tenant_id, asset_a)


async def test_checkpoints_are_invisible_to_another_tenant(
    connection: AsyncConnection, world: World
) -> None:
    asset_id = await _asset(connection, world.a)
    await _insert_as(connection, WORKER_ROLE, world.a.tenant_id, asset_id)

    own = await _count(connection, WORKER_ROLE, world.a.tenant_id)
    other = await _count(connection, WORKER_ROLE, world.b.tenant_id)

    # The control: the row is really there for its own tenant, so the 0 means hidden, not absent.
    assert (own, other) == (1, 0)


async def test_another_tenant_cannot_write_a_checkpoint_for_this_tenant(
    connection: AsyncConnection, world: World
) -> None:
    asset_id = await _asset(connection, world.a)
    await connection.execute(text("RESET ROLE"))
    await as_role(connection, WORKER_ROLE)
    # Bound to tenant B, a row that names tenant A is refused by the policy's WITH CHECK.
    await bind_test_tenant(connection, world.b.tenant_id)

    savepoint = await connection.begin_nested()
    with pytest.raises(DBAPIError, match="row-level security policy"):
        await connection.execute(
            text(INSERT),
            {
                "tenant": world.a.tenant_id,
                "asset": asset_id,
                "checksum": CHECKSUM,
                "stage": VideoStage.PROBE.value,
                "tool": TOOL,
            },
        )
    await savepoint.rollback()


async def test_the_table_forces_row_level_security(connection: AsyncConnection) -> None:
    flags = (
        await connection.execute(
            text("SELECT relrowsecurity, relforcerowsecurity FROM pg_class WHERE relname = :t"),
            {"t": TABLE},
        )
    ).one()
    policies = await connection.scalar(
        text(
            "SELECT count(*) FROM pg_policies WHERE tablename = :t "
            "AND policyname = 'tenant_isolation' AND qual LIKE '%app.tenant_id%' "
            "AND with_check LIKE '%app.tenant_id%'"
        ),
        {"t": TABLE},
    )

    assert (flags[0], flags[1], policies) == (True, True, 1)


async def _denied(connection: AsyncConnection, sql: str) -> bool:
    # Whether the statement fails for lack of privilege; nothing it does is kept.
    savepoint = await connection.begin_nested()
    try:
        await connection.execute(text(sql))
    except DBAPIError as error:
        message = str(error)
    else:
        message = ""
    await savepoint.rollback()
    return "permission denied" in message


@pytest.mark.usefixtures("world")
async def test_privileges_per_role(connection: AsyncConnection) -> None:
    # Only the worker uses the table, and it never changes a row: it reads and inserts. The API
    # role gets nothing, so it can't read or forge a checkpoint.
    statements = {
        "select": f"SELECT count(*) FROM {TABLE}",  # noqa: S608
        # Fails on a NOT NULL column, after the privilege check: no "permission denied" if allowed.
        "insert": f"INSERT INTO {TABLE} (id) VALUES (gen_random_uuid())",  # noqa: S608
        "update": f"UPDATE {TABLE} SET summary = summary",  # noqa: S608
        "delete": f"DELETE FROM {TABLE}",  # noqa: S608
    }
    denied: dict[str, dict[str, bool]] = {}
    for role in (APP_ROLE, WORKER_ROLE):
        await connection.execute(text("RESET ROLE"))
        await as_role(connection, role)
        denied[role] = {name: await _denied(connection, sql) for name, sql in statements.items()}

    assert denied[APP_ROLE] == dict.fromkeys(statements, True)
    assert denied[WORKER_ROLE] == {
        "select": False,
        "insert": False,
        "update": True,
        "delete": True,
    }


async def _query(url: str, statement: str, **params: object) -> list[object]:
    engine = create_async_engine(url, poolclass=NullPool)
    try:
        async with engine.connect() as conn:
            return list((await conn.execute(text(statement), params)).scalars())
    finally:
        await engine.dispose()


async def test_the_revision_downgrades_and_upgrades(
    test_env: IntegrationEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    owner_url = test_env.test_migration_database_url.get_secret_value()
    exists = "SELECT to_regclass('public.video_stage_results')::text"
    version = "SELECT version_num FROM alembic_version"
    monkeypatch.setenv("MIGRATION_DATABASE_URL", owner_url)
    config = Config(str(ROOT / "alembic.ini"))
    try:
        assert await _query(owner_url, exists) == [TABLE]

        # Alembic's env runs its own event loop, so it goes to a thread.
        await asyncio.to_thread(command.downgrade, config, PREVIOUS_REVISION)
        assert await _query(owner_url, exists) == [None]
        assert await _query(owner_url, version) == [PREVIOUS_REVISION]

        await asyncio.to_thread(command.upgrade, config, REVISION)
        assert await _query(owner_url, exists) == [TABLE]
        assert await _query(owner_url, version) == [REVISION]
    finally:
        # Always back to head: the rest of the suite needs the full schema.
        await asyncio.to_thread(command.upgrade, config, "head")
