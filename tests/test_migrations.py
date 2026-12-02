# Migration details that a schema comparison (alembic check) does not cover.

import asyncio

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, create_async_engine
from sqlalchemy.pool import NullPool

from tests.conftest import ROOT, IntegrationEnv

# The revision before the approvals migration (20261201_e3b9c41d7a52).
APPROVALS_DOWN_REVISION = "4b7d2e9f1a63"


async def test_due_index_leads_with_the_event_type(connection: AsyncConnection) -> None:
    definition = await connection.scalar(
        text("SELECT indexdef FROM pg_indexes WHERE indexname = 'ix_outbox_events_due'")
    )

    assert "(event_type, available_at)" in str(definition)
    assert "WHERE (processed_at IS NULL)" in str(definition)


async def test_approval_tables_downgrade_and_upgrade_cleanly(test_env: IntegrationEnv) -> None:
    # Runs on its own connections (no shared test transaction holds these tables).
    config = Config(str(ROOT / "alembic.ini"))
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv(
            "MIGRATION_DATABASE_URL", test_env.test_migration_database_url.get_secret_value()
        )
        # Alembic's env.py starts its own event loop, so it runs in a worker thread.
        await asyncio.to_thread(command.downgrade, config, APPROVALS_DOWN_REVISION)
        after_downgrade = await _approval_tables(test_env)
        await asyncio.to_thread(command.upgrade, config, "head")
    after_upgrade = await _approval_tables(test_env)

    assert after_downgrade == set()
    assert after_upgrade == {"approvals", "approval_invalidations"}


async def _approval_tables(test_env: IntegrationEnv) -> set[str]:
    engine = create_async_engine(
        test_env.test_migration_database_url.get_secret_value(), poolclass=NullPool
    )
    try:
        async with engine.connect() as conn:
            rows = await conn.execute(
                text(
                    "SELECT tablename FROM pg_tables WHERE schemaname = 'public'"
                    " AND tablename IN ('approvals', 'approval_invalidations')"
                )
            )
            return {row.tablename for row in rows}
    finally:
        await engine.dispose()
