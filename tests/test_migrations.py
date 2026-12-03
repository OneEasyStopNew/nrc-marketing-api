# Migration details that a schema comparison (alembic check) does not cover.

import asyncio
import importlib.util
import re
from typing import Any

import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, create_async_engine
from sqlalchemy.pool import NullPool

from tests.conftest import ROOT, IntegrationEnv

# The revision under the approvals migration (20261201_e3b9c41d7a52) in this combined chain:
# #35's study wording approvals.
APPROVALS_DOWN_REVISION = "9b3e5d71c2a4"
WORKER_ROLE = "marketing_worker"
# NRC-7's revisions, newest first, and the revision under the oldest of them (policy ingestion's
# last one). Each downgrade of one step must land on the next entry.
NRC_7_CHAIN = ("9b2e6d4f1a57", "7d3f1b9c2e40", "c4e81d27a9b3", "c4e7a2b9d150")
# What policy ingestion (8e41b6d0a7c3, NRC-4) gives the worker, which no NRC-7 revision may take
# away: table privileges, and the column-level UPDATE that moves its queues.
POLICY_WORKER_GRANTS = {
    "policy_bundles": {"SELECT"},
    "policy_nodes": {"SELECT"},
    "policy_edges": {"SELECT"},
    "policy_rules": {"SELECT"},
    "policy_rule_wordings": {"SELECT"},
    "policy_sources": {"SELECT"},
    "policy_source_clauses": {"SELECT", "INSERT"},
    "policy_node_embeddings": {"SELECT", "INSERT"},
    "policy_index_builds": {"SELECT", "INSERT", "UPDATE"},
    "policy_audit_events": {"INSERT"},
}
POLICY_WORKER_COLUMN_UPDATES = {
    "policy_bundles": ("lifecycle_state", "updated_at", "last_error_code", "leased_until"),
    "policy_sources": ("extraction_state", "page_count", "lease_owner", "failed_attempts"),
}
# What each NRC-7 revision adds for the worker.
NRC_7_GRANTS = {
    "c4e81d27a9b3": {
        ("creatives", "SELECT"),
        ("study_snapshots", "SELECT"),
        ("context_manifests", "SELECT"),
        ("context_manifests", "INSERT"),
        ("validation_runs", "SELECT"),
        ("validation_runs", "INSERT"),
    },
    "7d3f1b9c2e40": {
        ("text_validation_sets", "SELECT"),
        ("text_suggestions", "SELECT"),
        ("text_suggestions", "INSERT"),
    },
    "9b2e6d4f1a57": set(),
}
# Tenant tables NRC-7 does not own: their row level security must survive its rollback.
NOT_OWNED_TABLES = (*POLICY_WORKER_GRANTS, "creatives", "study_snapshots", "jobs", "outbox_events")
KEPT_NRC_5_TABLES = ("context_manifests", "validation_runs")
NRC_7_REVISION_FILES = (
    "20261123_c4e81d27a9b3_validation_jobs.py",
    "20261130_7d3f1b9c2e40_text_validation_sets.py",
    "20261130_9b2e6d4f1a57_job_reuse_key.py",
)


async def _query(url: str, statement: str, **params: object) -> list[Any]:
    engine = create_async_engine(url, poolclass=NullPool)
    try:
        async with engine.connect() as conn:
            return list((await conn.execute(text(statement), params)).all())
    finally:
        await engine.dispose()


async def _worker_grants(owner_url: str) -> set[tuple[str, str]]:
    rows = await _query(
        owner_url,
        "SELECT table_name, privilege_type FROM information_schema.role_table_grants "
        "WHERE grantee = :role AND table_schema = 'public'",
        role=WORKER_ROLE,
    )
    return {(row.table_name, row.privilege_type) for row in rows}


async def _policy_column_grants(owner_url: str) -> set[tuple[str, str, str]]:
    # Every column-level privilege the worker holds on the policy tables, compared exactly: a
    # downgrade that took one lease or state column away would otherwise go unseen.
    rows = await _query(
        owner_url,
        "SELECT table_name, column_name, privilege_type FROM information_schema.role_column_grants "
        "WHERE grantee = :role AND table_schema = 'public' AND table_name = ANY(:tables)",
        role=WORKER_ROLE,
        tables=list(POLICY_WORKER_GRANTS),
    )
    return {(row.table_name, row.column_name, row.privilege_type) for row in rows}


async def _assert_policy_grants_held(worker_url: str) -> None:
    # As the worker's own login, which is only a member of the worker role.
    (me,) = await _query(
        worker_url,
        "SELECT pg_has_role(current_user, :role, 'member') AS member, rolsuper, rolbypassrls "
        "FROM pg_roles WHERE rolname = current_user",
        role=WORKER_ROLE,
    )
    assert (me.member, me.rolsuper, me.rolbypassrls) == (True, False, False)
    for table, privileges in POLICY_WORKER_GRANTS.items():
        for privilege in privileges:
            (held,) = await _query(
                worker_url,
                "SELECT has_table_privilege(current_user, :table, :privilege) AS held",
                table=table,
                privilege=privilege,
            )
            assert held.held, f"{table} {privilege}"
    for table, columns in POLICY_WORKER_COLUMN_UPDATES.items():
        for column in columns:
            (held,) = await _query(
                worker_url,
                "SELECT has_column_privilege(current_user, :table, :column, 'UPDATE') AS held",
                table=table,
                column=column,
            )
            assert held.held, f"{table}.{column} UPDATE"


async def _assert_forced_row_level_security(owner_url: str, tables: tuple[str, ...]) -> None:
    rows = await _query(
        owner_url,
        "SELECT c.relname, c.relrowsecurity, c.relforcerowsecurity, "
        "(SELECT count(*) FROM pg_policies p WHERE p.tablename = c.relname "
        " AND p.policyname = 'tenant_isolation') AS policies "
        "FROM pg_class c WHERE c.relname = ANY(:tables) AND c.relkind = 'r'",
        tables=list(tables),
    )
    assert {row.relname for row in rows} == set(tables)
    for row in rows:
        assert (row.relrowsecurity, row.relforcerowsecurity, row.policies) == (True, True, 1), (
            row.relname
        )


async def _version(owner_url: str) -> str:
    (row,) = await _query(owner_url, "SELECT version_num FROM alembic_version")
    return str(row.version_num)


async def test_the_worker_login_holds_every_policy_grant_at_head(
    test_env: IntegrationEnv,
) -> None:
    await _assert_policy_grants_held(test_env.test_worker_database_url.get_secret_value())


async def test_rolling_back_nrc_7_one_revision_at_a_time_leaves_the_policy_worker_grants(
    test_env: IntegrationEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    owner_url = test_env.test_migration_database_url.get_secret_value()
    worker_url = test_env.test_worker_database_url.get_secret_value()
    monkeypatch.setenv("MIGRATION_DATABASE_URL", owner_url)
    config = Config(str(ROOT / "alembic.ini"))
    # The real head of this branch, whatever is stacked on NRC-7 here.
    head = ScriptDirectory.from_config(config).get_current_head()
    assert await _version(owner_url) == head
    at_head = await _worker_grants(owner_url)
    policy_columns = await _policy_column_grants(owner_url)
    assert policy_columns
    removed: set[tuple[str, str]] = set()
    try:
        # Later tickets' revisions (channel accounts, social sets, publications, ...) sit on
        # NRC-7's newest one: step down to it first, and count NRC-7's grants from there.
        await asyncio.to_thread(command.downgrade, config, NRC_7_CHAIN[0])
        assert await _version(owner_url) == NRC_7_CHAIN[0]
        at_nrc_7 = await _worker_grants(owner_url)
        assert await _policy_column_grants(owner_url) == policy_columns
        for step, revision in enumerate(NRC_7_CHAIN[:-1]):
            # Alembic's env runs its own event loop, so it goes to a thread.
            await asyncio.to_thread(command.downgrade, config, "-1")
            assert await _version(owner_url) == NRC_7_CHAIN[step + 1]

            # Exactly this revision's own grants are gone: revoking too much loses a policy
            # grant, too little leaves one of NRC-7's behind.
            removed |= NRC_7_GRANTS[revision]
            assert await _worker_grants(owner_url) == at_nrc_7 - removed, revision
            assert await _policy_column_grants(owner_url) == policy_columns, revision
            await _assert_policy_grants_held(worker_url)
            await _assert_forced_row_level_security(owner_url, NOT_OWNED_TABLES)
            await _assert_forced_row_level_security(owner_url, KEPT_NRC_5_TABLES)

        # Rolling NRC-7 forward again restores the same grants: the round trip is idempotent.
        await asyncio.to_thread(command.upgrade, config, NRC_7_CHAIN[0])
        assert await _version(owner_url) == NRC_7_CHAIN[0]
        assert await _worker_grants(owner_url) == at_nrc_7
        await _assert_policy_grants_held(worker_url)
    finally:
        # Always back to head: the rest of the suite needs the full schema. A killed run is
        # repaired by the next session's fixture, which migrates from base again.
        await asyncio.to_thread(command.upgrade, config, "head")

    # And so does rolling forward to the real head.
    assert await _version(owner_url) == head
    assert await _worker_grants(owner_url) == at_head
    await _assert_policy_grants_held(worker_url)


def test_no_nrc_7_downgrade_revokes_every_privilege() -> None:
    for name in NRC_7_REVISION_FILES:
        source = (ROOT / "migrations" / "versions" / name).read_text(encoding="utf-8")
        assert not re.search(r"REVOKE\s+ALL", source, re.IGNORECASE), name


def test_validation_jobs_grants_nothing_on_policy_tables() -> None:
    # The policy-table grants of the worker belong to policy ingestion (8e41b6d0a7c3) alone.
    path = ROOT / "migrations" / "versions" / NRC_7_REVISION_FILES[0]
    spec = importlib.util.spec_from_file_location("validation_jobs_revision", path)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    granted = set(module.WORKER_GRANTS)

    assert granted == {"creatives", "study_snapshots", "context_manifests", "validation_runs"}
    assert not granted & set(POLICY_WORKER_GRANTS)


def test_publications_revision_grants_only_on_its_own_tables() -> None:
    # The worker's reads on creatives, study_snapshots and validation_runs belong to NRC-7
    # (c4e81d27a9b3): granting them here too would revoke them on this revision's downgrade.
    path = ROOT / "migrations" / "versions" / "20261201_2f8f82d7391c_publications.py"
    spec = importlib.util.spec_from_file_location("publications_revision", path)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    own = set(module.NEW_TABLES)

    assert set(module.APP_GRANTS) <= own
    assert set(module.WORKER_GRANTS) <= own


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
