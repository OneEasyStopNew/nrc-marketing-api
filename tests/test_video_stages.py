# Video stage checkpoints (NRC-9): the store and run_stage over video_stage_results, as the worker
# role. Rollback tests use the shared test connection; the race test uses committed data and two
# separate connections, because on one connection a unique-index wait never happens.

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from uuid import UUID

import pytest
from sqlalchemy import String, func, select, text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession, create_async_engine
from sqlalchemy.pool import NullPool

from app.core.errors import VideoStageError
from app.db.session import bind_tenant
from app.models import VideoStageResult
from app.models.enums import VideoStage
from app.services.video_stages import (
    MAX_SUMMARY_BYTES,
    OUTPUT_KEY_MAX_LENGTH,
    TOOL_VERSION_MAX_LENGTH,
    StageKey,
    StageStore,
    StageSummary,
    run_stage,
)
from tests.conftest import (
    IntegrationEnv,
    SeededTenant,
    Sessions,
    World,
    seed_uploaded_asset,
)

CHECKSUM = "c" * 64
TOOL = "textract 2026-12"
OUTPUT_KEY = "video-stages/2026/12/ocr-synthetic.json"


@asynccontextmanager
async def _store(sessions: Sessions, tenant_id: UUID) -> AsyncIterator[StageStore]:
    async with sessions() as db:
        await bind_tenant(db, tenant_id)
        yield StageStore(db)


def _key(
    tenant_id: UUID,
    asset_id: UUID | str,
    *,
    stage: VideoStage = VideoStage.OCR,
    tool: str = TOOL,
    checksum: str = CHECKSUM,
) -> StageKey:
    return StageKey(tenant_id, checksum, stage, tool, UUID(str(asset_id)))


async def _count(sessions: Sessions, tenant_id: UUID) -> int:
    async with sessions() as db:
        await bind_tenant(db, tenant_id)
        return int(await db.scalar(select(func.count()).select_from(VideoStageResult)) or 0)


@pytest.fixture
async def asset_a(connection: AsyncConnection, world: World) -> str:
    return await seed_uploaded_asset(connection, world.a, checksum=CHECKSUM)


@pytest.fixture
async def asset_b(connection: AsyncConnection, world: World) -> str:
    return await seed_uploaded_asset(connection, world.b, checksum=CHECKSUM)


# ---- the store


async def test_put_then_get_round_trips(sessions: Sessions, world: World, asset_a: str) -> None:
    key = _key(world.a.tenant_id, asset_a)
    async with _store(sessions, world.a.tenant_id) as store:
        assert await store.get(key) is None

        put = await store.put(key, {"frames": [{"ms": 0, "text": "synthetic"}]}, OUTPUT_KEY)
        got = await store.get(key)

    assert got == put
    assert got is not None
    assert got.key == key
    assert got.summary == {"frames": [{"ms": 0, "text": "synthetic"}]}
    assert got.output_key == OUTPUT_KEY
    assert got.created_at.tzinfo is not None


async def test_a_second_put_returns_the_first_row_and_changes_nothing(
    sessions: Sessions, world: World, asset_a: str
) -> None:
    key = _key(world.a.tenant_id, asset_a)
    async with _store(sessions, world.a.tenant_id) as store:
        first = await store.put(key, {"answer": 1}, OUTPUT_KEY)

        second = await store.put(key, {"answer": 2}, "video-stages/2026/12/other.json")

        assert second == first
        count = await store.db.scalar(select(func.count()).select_from(VideoStageResult))
    assert count == 1
    assert second.summary == {"answer": 1}
    assert second.output_key == OUTPUT_KEY


@pytest.mark.parametrize(
    ("stage", "tool", "checksum"),
    [
        (VideoStage.JUDGE, TOOL, CHECKSUM),
        (VideoStage.OCR, "textract 2027-01", CHECKSUM),
        (VideoStage.OCR, TOOL, "d" * 64),
    ],
    ids=["other stage", "newer tool version", "other bytes"],
)
async def test_a_changed_stage_tool_or_bytes_is_a_separate_checkpoint(
    sessions: Sessions,
    world: World,
    asset_a: str,
    stage: VideoStage,
    tool: str,
    checksum: str,
) -> None:
    async with _store(sessions, world.a.tenant_id) as store:
        first = await store.put(_key(world.a.tenant_id, asset_a), {"n": 1})

        other = await store.put(
            _key(world.a.tenant_id, asset_a, stage=stage, tool=tool, checksum=checksum), {"n": 2}
        )

        assert other.id != first.id
        assert (await store.get(_key(world.a.tenant_id, asset_a))) == first
        count = await store.db.scalar(select(func.count()).select_from(VideoStageResult))
    assert count == 2


async def test_another_tenant_never_sees_a_checkpoint_and_equal_bytes_stay_independent(
    sessions: Sessions, world: World, asset_a: str, asset_b: str
) -> None:
    async with _store(sessions, world.a.tenant_id) as store_a:
        in_a = await store_a.put(_key(world.a.tenant_id, asset_a), {"owner": "a"})
        await store_a.db.commit()
    async with _store(sessions, world.b.tenant_id) as store_b:
        # The control: the same checksum, stage and tool for tenant B finds nothing of A's.
        assert await store_b.get(_key(world.b.tenant_id, asset_b)) is None

        in_b = await store_b.put(_key(world.b.tenant_id, asset_b), {"owner": "b"})
        await store_b.db.commit()

    assert in_b.id != in_a.id
    assert in_b.summary == {"owner": "b"}
    assert (
        await _count(sessions, world.a.tenant_id),
        await _count(sessions, world.b.tenant_id),
    ) == (
        1,
        1,
    )


async def test_a_key_for_another_tenant_than_the_session_is_refused(
    sessions: Sessions, world: World, asset_b: str
) -> None:
    async with _store(sessions, world.a.tenant_id) as store:
        with pytest.raises(VideoStageError, match="another tenant"):
            await store.get(_key(world.b.tenant_id, asset_b))
        with pytest.raises(VideoStageError, match="another tenant"):
            await store.put(_key(world.b.tenant_id, asset_b), {})


def _summary_of_bytes(size: int) -> dict[str, object]:
    # Encodes to exactly `size` bytes: the empty value's encoding plus the filler.
    overhead = len(json.dumps({"t": ""}, ensure_ascii=False))
    return {"t": "x" * (size - overhead)}


async def test_a_summary_at_the_size_cap_is_stored_and_one_byte_more_is_refused(
    sessions: Sessions, world: World, asset_a: str
) -> None:
    key = _key(world.a.tenant_id, asset_a)
    async with _store(sessions, world.a.tenant_id) as store:
        with pytest.raises(VideoStageError, match="over 262144 bytes"):
            await store.put(key, _summary_of_bytes(MAX_SUMMARY_BYTES + 1))
        assert await store.get(key) is None

        stored = await store.put(key, _summary_of_bytes(MAX_SUMMARY_BYTES))

    assert len(json.dumps(stored.summary, ensure_ascii=False)) == MAX_SUMMARY_BYTES


async def test_the_size_cap_counts_bytes_not_characters(
    sessions: Sessions, world: World, asset_a: str
) -> None:
    # Under the cap as characters, over it as UTF-8 bytes.
    summary: dict[str, object] = {"t": "é" * (MAX_SUMMARY_BYTES // 2)}
    async with _store(sessions, world.a.tenant_id) as store:
        with pytest.raises(VideoStageError, match="over 262144 bytes"):
            await store.put(_key(world.a.tenant_id, asset_a), summary)


@pytest.mark.parametrize(
    "summary",
    [{"s": {1, 2}}, {"n": float("nan")}, {"n": float("inf")}],
    ids=["a set", "NaN", "Infinity"],
)
async def test_a_summary_that_is_not_plain_json_is_refused(
    sessions: Sessions, world: World, asset_a: str, summary: dict[str, object]
) -> None:
    async with _store(sessions, world.a.tenant_id) as store:
        with pytest.raises(VideoStageError, match="not plain JSON"):
            await store.put(_key(world.a.tenant_id, asset_a), summary)


async def test_a_nul_character_is_refused_but_its_spelled_out_text_is_stored(
    sessions: Sessions, world: World, asset_a: str
) -> None:
    # jsonb cannot hold \u0000; the text backslash-u0000 is an ordinary string.
    async with _store(sessions, world.a.tenant_id) as store:
        with pytest.raises(VideoStageError, match="NUL"):
            await store.put(_key(world.a.tenant_id, asset_a), {"t": "a\x00b"})

        stored = await store.put(_key(world.a.tenant_id, asset_a), {"t": "\\u0000"})

    assert stored.summary == {"t": "\\u0000"}


@pytest.mark.parametrize(
    "output_key",
    [
        "https://bucket.example/video-stages/x.json",
        "s3://bucket/video-stages/x.json",
        "file:/tmp/x.json",
        "",
        " ",
        " video-stages/x.json",
        "/video-stages/x.json",
        "video-stages/x\n.json",
        "k" * (OUTPUT_KEY_MAX_LENGTH + 1),
    ],
    ids=[
        "https URL",
        "s3 URL",
        "file URL",
        "empty",
        "blank",
        "padded",
        "leading slash",
        "control character",
        "one over the column",
    ],
)
async def test_an_output_that_is_not_an_s3_key_is_refused(
    sessions: Sessions, world: World, asset_a: str, output_key: str
) -> None:
    async with _store(sessions, world.a.tenant_id) as store:
        with pytest.raises(VideoStageError, match="S3 key"):
            await store.put(_key(world.a.tenant_id, asset_a), {}, output_key)


async def test_an_output_key_at_the_column_length_is_stored(
    sessions: Sessions, world: World, asset_a: str
) -> None:
    output_key = "k" * OUTPUT_KEY_MAX_LENGTH
    async with _store(sessions, world.a.tenant_id) as store:
        stored = await store.put(_key(world.a.tenant_id, asset_a), {}, output_key)

    assert stored.output_key == output_key


@pytest.mark.parametrize(
    ("checksum", "tool"),
    [
        ("A" * 64, TOOL),
        ("a" * 63, TOOL),
        ("a" * 65, TOOL),
        ("a" * 64, ""),
        ("a" * 64, "   "),
        ("a" * 64, "t" * (TOOL_VERSION_MAX_LENGTH + 1)),
    ],
    ids=["uppercase", "63 characters", "65 characters", "empty tool", "blank tool", "long tool"],
)
def test_a_malformed_key_is_refused(checksum: str, tool: str) -> None:
    with pytest.raises(VideoStageError, match="checkpoint key"):
        _key(UUID(int=1), UUID(int=2), checksum=checksum, tool=tool)


def test_a_tool_version_at_the_column_length_is_a_valid_key() -> None:
    key = _key(UUID(int=1), UUID(int=2), tool="t" * TOOL_VERSION_MAX_LENGTH)

    assert len(key.tool_version) == TOOL_VERSION_MAX_LENGTH


def test_the_length_constants_match_the_columns() -> None:
    columns = VideoStageResult.__table__.c
    for name, limit in (
        ("tool_version", TOOL_VERSION_MAX_LENGTH),
        ("output_key", OUTPUT_KEY_MAX_LENGTH),
    ):
        column_type = columns[name].type
        assert isinstance(column_type, String)
        assert column_type.length == limit


# ---- run_stage


class StageFailedError(Exception):
    pass


class FakeStage:
    # A stage's compute and the lease renewal, recording what they saw and in which order.

    def __init__(
        self,
        db: AsyncSession,
        events: list[str],
        summary: dict[str, object],
        output_key: str | None = None,
        *,
        fail: bool = False,
    ) -> None:
        self.db = db
        self.events = events
        self.summary = summary
        self.output_key = output_key
        self.fail = fail
        self.in_transaction: list[bool] = []

    async def compute(self) -> StageSummary:
        self.events.append("compute")
        self.in_transaction.append(self.db.in_transaction())
        if self.fail:
            raise StageFailedError("the provider timed out")
        return self.summary, self.output_key

    async def heartbeat(self, db: AsyncSession) -> None:
        self.events.append("heartbeat")
        # A real heartbeat writes the lease, which opens a transaction run_stage must end.
        await db.execute(text("SELECT 1"))


async def test_run_stage_computes_stores_and_then_serves_the_checkpoint(
    sessions: Sessions, world: World, asset_a: str
) -> None:
    key = _key(world.a.tenant_id, asset_a)
    events: list[str] = []
    async with _store(sessions, world.a.tenant_id) as store:
        stage = FakeStage(store.db, events, {"words": 3}, OUTPUT_KEY)
        first = await run_stage(store, key, stage.compute, heartbeat=stage.heartbeat)
    async with _store(sessions, world.a.tenant_id) as other:
        later = FakeStage(other.db, events, {"words": 99})
        again = await run_stage(other, key, later.compute, heartbeat=later.heartbeat)

    assert first.summary == {"words": 3}
    assert first.output_key == OUTPUT_KEY
    assert again == first
    # The second run found the checkpoint: no second compute, no second lease renewal.
    assert events == ["heartbeat", "compute"]
    assert await _count(sessions, world.a.tenant_id) == 1


async def test_run_stage_computes_with_no_transaction_open_after_renewing_the_lease(
    sessions: Sessions, world: World, asset_a: str
) -> None:
    events: list[str] = []
    async with _store(sessions, world.a.tenant_id) as store:
        stage = FakeStage(store.db, events, {})

        await run_stage(
            store, _key(world.a.tenant_id, asset_a), stage.compute, heartbeat=stage.heartbeat
        )

        assert not store.db.in_transaction()
    assert stage.in_transaction == [False]
    assert events == ["heartbeat", "compute"]


async def test_a_failing_stage_stores_nothing_and_is_retried_alone(
    sessions: Sessions, world: World, asset_a: str
) -> None:
    key = _key(world.a.tenant_id, asset_a)
    events: list[str] = []
    async with _store(sessions, world.a.tenant_id) as store:
        failing = FakeStage(store.db, events, {}, fail=True)
        with pytest.raises(StageFailedError, match="the provider timed out"):
            await run_stage(store, key, failing.compute, heartbeat=failing.heartbeat)
        assert await store.get(key) is None
        await store.db.commit()

        retry = FakeStage(store.db, events, {"ok": True})
        retried = await run_stage(store, key, retry.compute, heartbeat=retry.heartbeat)

    assert retried.summary == {"ok": True}
    assert events == ["heartbeat", "compute", "heartbeat", "compute"]


async def test_a_stage_whose_summary_is_unusable_fails_the_job_and_stores_nothing(
    sessions: Sessions, world: World, asset_a: str
) -> None:
    key = _key(world.a.tenant_id, asset_a)
    async with _store(sessions, world.a.tenant_id) as store:
        stage = FakeStage(store.db, [], {"n": float("nan")})

        with pytest.raises(VideoStageError, match="not plain JSON"):
            await run_stage(store, key, stage.compute, heartbeat=stage.heartbeat)

        assert await store.get(key) is None


# ---- two workers


async def _lock_waiters(owner_url: str) -> int:
    engine = create_async_engine(owner_url, poolclass=NullPool)
    try:
        async with engine.connect() as conn:
            waiting = await conn.scalar(
                text(
                    "SELECT count(*) FROM pg_stat_activity"
                    " WHERE datname = current_database() AND wait_event_type = 'Lock'"
                )
            )
    finally:
        await engine.dispose()
    return int(waiting or 0)


async def _committed_asset(test_env: IntegrationEnv, tenant: SeededTenant) -> str:
    engine = create_async_engine(
        test_env.test_migration_database_url.get_secret_value(), poolclass=NullPool
    )
    try:
        async with engine.connect() as conn:
            asset = await seed_uploaded_asset(conn, tenant, checksum=CHECKSUM)
            await conn.commit()
    finally:
        await engine.dispose()
    return asset


async def test_two_workers_storing_the_same_checkpoint_leave_one_row(
    committed_worker_sessions: Sessions, committed_tenant: SeededTenant, test_env: IntegrationEnv
) -> None:
    asset = await _committed_asset(test_env, committed_tenant)
    key = _key(committed_tenant.tenant_id, asset)
    owner_url = test_env.test_migration_database_url.get_secret_value()
    async with (
        _store(committed_worker_sessions, committed_tenant.tenant_id) as first,
        _store(committed_worker_sessions, committed_tenant.tenant_id) as second,
    ):
        winner = await first.put(key, {"worker": "first"}, OUTPUT_KEY)
        # The second worker's insert waits on the first's uncommitted row; wait until it does.
        loser_task = asyncio.create_task(second.put(key, {"worker": "second"}, None))
        async with asyncio.timeout(10):
            while await _lock_waiters(owner_url) == 0:
                assert not loser_task.done(), "the second put did not wait for the first"
                await asyncio.sleep(0.05)

        await first.db.commit()
        loser = await loser_task
        await second.db.commit()

    # The loser got the winner's row, not its own values.
    assert loser == winner
    assert loser.summary == {"worker": "first"}
    assert loser.output_key == OUTPUT_KEY
    assert await _count(committed_worker_sessions, committed_tenant.tenant_id) == 1
