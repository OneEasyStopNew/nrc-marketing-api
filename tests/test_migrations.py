# Migration details that a schema comparison (alembic check) does not cover.

import asyncio

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, create_async_engine
from sqlalchemy.pool import NullPool

from tests.conftest import ROOT, IntegrationEnv

VALIDATION_JOBS_REVISION = "c4e81d27a9b3"
BEFORE_VALIDATION_JOBS = "4b7d2e9f1a63"
# A right another revision (policy ingestion, NRC-4) gives the worker on a table that
# validation_jobs also grants SELECT on.
OTHER_REVISIONS_GRANT = "GRANT INSERT ON policy_node_embeddings TO marketing_worker"


async def _worker_can(engine_url: str, privilege: str, table: str) -> bool:
    engine = create_async_engine(engine_url, poolclass=NullPool)
    try:
        async with engine.connect() as conn:
            return bool(
                await conn.scalar(
                    text("SELECT has_table_privilege('marketing_worker', :table, :privilege)"),
                    {"table": table, "privilege": privilege},
                )
            )
    finally:
        await engine.dispose()


async def _execute(engine_url: str, statement: str) -> None:
    engine = create_async_engine(engine_url, poolclass=NullPool)
    try:
        async with engine.begin() as conn:
            await conn.execute(text(statement))  # fixed statements of this module
    finally:
        await engine.dispose()


async def test_validation_jobs_downgrade_keeps_other_revisions_worker_grants(
    test_env: IntegrationEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    url = test_env.test_migration_database_url.get_secret_value()
    monkeypatch.setenv("MIGRATION_DATABASE_URL", url)
    config = Config(str(ROOT / "alembic.ini"))
    await _execute(url, OTHER_REVISIONS_GRANT)
    try:
        # Alembic's env runs its own event loop, so it goes to a thread.
        await asyncio.to_thread(command.downgrade, config, BEFORE_VALIDATION_JOBS)

        # What this revision granted is gone; what another revision granted stays.
        assert not await _worker_can(url, "SELECT", "policy_node_embeddings")
        assert not await _worker_can(url, "SELECT", "validation_runs")
        assert await _worker_can(url, "INSERT", "policy_node_embeddings")
    finally:
        await asyncio.to_thread(command.upgrade, config, "head")
        await _execute(url, "REVOKE INSERT ON policy_node_embeddings FROM marketing_worker")


async def test_due_index_leads_with_the_event_type(connection: AsyncConnection) -> None:
    definition = await connection.scalar(
        text("SELECT indexdef FROM pg_indexes WHERE indexname = 'ix_outbox_events_due'")
    )

    assert "(event_type, available_at)" in str(definition)
    assert "WHERE (processed_at IS NULL)" in str(definition)
