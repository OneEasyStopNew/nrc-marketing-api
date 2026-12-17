# Migration details that a schema comparison (alembic check) does not cover.

import asyncio
import importlib.util
import json
import re
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any, Final
from uuid import UUID, uuid4

import httpx
import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from asgi_lifespan import LifespanManager
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPrivateKey
from sqlalchemy import URL, make_url, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncConnection, create_async_engine
from sqlalchemy.pool import NullPool

from app.api.deps import get_signing_keys
from app.main import create_app
from tests.conftest import (
    ROOT,
    AuthHeaders,
    IntegrationEnv,
    SeededTenant,
    Sessions,
    StaticKeys,
    World,
    _creative,
    _post_job,
)

# The foundation schema, the first one deployed. Data written there must survive every upgrade.
BASELINE: Final = "de579cd5c63a"
SCRATCH_SUFFIX: Final = "_upgrade"
BASELINE_TABLES: Final = (
    "tenants",
    "memberships",
    "studies",
    "study_snapshots",
    "membership_studies",
    "creatives",
    "creative_versions",
    "idempotency_records",
)

# The revision under the approvals migration (20261201_e3b9c41d7a52) in this combined chain:
# #35's study wording approvals.
APPROVALS_DOWN_REVISION = "9b3e5d71c2a4"
# NRC-65 (057e0b4c6512) makes study_ad_settings.irb_number nullable on top of this revision
# (one-person mode, #89, in the release order).
IRB_OPTIONAL_DOWN_REVISION = "578e64c25f2e"
APP_ROLE = "marketing_app"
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
    head = ScriptDirectory.from_config(config).get_current_head()
    assert head is not None
    assert await _version(owner_url) == head
    at_head = await _worker_grants(owner_url)
    # Columns added after NRC-7 (the worker can read them too) go away with their own revision.
    later_columns = {("policy_rules", "violation_outcome", "SELECT")}
    policy_columns = await _policy_column_grants(owner_url)
    assert policy_columns
    removed: set[tuple[str, str]] = set()
    try:
        # Later revisions (other tickets', and main's media archive and cleanup) sit on NRC-7's
        # newest one: step down to it first, and count NRC-7's grants from there.
        await asyncio.to_thread(command.downgrade, config, NRC_7_CHAIN[0])
        assert await _version(owner_url) == NRC_7_CHAIN[0]
        at_nrc_7 = await _worker_grants(owner_url)
        assert await _policy_column_grants(owner_url) == policy_columns - later_columns
        for step, revision in enumerate(NRC_7_CHAIN[:-1]):
            # Alembic's env runs its own event loop, so it goes to a thread.
            await asyncio.to_thread(command.downgrade, config, "-1")
            assert await _version(owner_url) == NRC_7_CHAIN[step + 1]

            # Exactly this revision's own grants are gone: revoking too much loses a policy
            # grant, too little leaves one of NRC-7's behind.
            removed |= NRC_7_GRANTS[revision]
            assert await _worker_grants(owner_url) == at_nrc_7 - removed, revision
            assert await _policy_column_grants(owner_url) == policy_columns - later_columns, (
                revision
            )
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

    # Back at the real head, every grant is as it was before the test.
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


async def test_one_person_mode_is_off_by_default_and_read_only_for_the_api(
    connection: AsyncConnection,
) -> None:
    # NRC-65 (578e64c25f2e): every tenant starts off; only the owner can turn it on.
    column = (
        await connection.execute(
            text(
                "SELECT is_nullable, column_default FROM information_schema.columns"
                " WHERE table_name = 'tenants' AND column_name = 'one_person_mode'"
            )
        )
    ).one()
    api_can = (
        await connection.execute(
            text(
                "SELECT has_column_privilege(:role, 'tenants', 'one_person_mode', 'SELECT'),"
                " has_column_privilege(:role, 'tenants', 'one_person_mode', 'UPDATE'),"
                " has_table_privilege(:role, 'tenants', 'UPDATE')"
            ),
            {"role": APP_ROLE},
        )
    ).one()

    assert (column.is_nullable, column.column_default) == ("NO", "false")
    assert tuple(api_can) == (True, False, False)


def _migrate(owner_url: URL, revision: str, *, down: bool = False) -> None:
    # Never let this point anywhere but the scratch database: a downgrade here drops tables.
    assert str(owner_url.database).endswith(SCRATCH_SUFFIX)
    step = command.downgrade if down else command.upgrade
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("MIGRATION_DATABASE_URL", owner_url.render_as_string(hide_password=False))
        step(Config(str(ROOT / "alembic.ini")), revision)


@pytest.fixture
async def scratch_database(test_env: IntegrationEnv) -> AsyncIterator[URL]:
    # A database of its own, so a failure here can't leave the shared test database half-migrated.
    owner_url = make_url(test_env.test_migration_database_url.get_secret_value())
    name = f"{owner_url.database}{SCRATCH_SUFFIX}"
    # Database names can't be bound parameters; this one comes from test config, checked here.
    assert re.fullmatch(r"[a-z0-9_]+", name, flags=re.ASCII)
    drop = text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
    admin = create_async_engine(owner_url, poolclass=NullPool, isolation_level="AUTOCOMMIT")
    try:
        async with admin.connect() as conn:
            await conn.execute(drop)
            await conn.execute(text(f'CREATE DATABASE "{name}"'))
        yield owner_url.set(database=name)
    finally:
        async with admin.connect() as conn:
            await conn.execute(drop)
        await admin.dispose()


async def _seed_baseline(conn: AsyncConnection) -> dict[str, Any]:
    ids = {"tenant": uuid4(), "study": uuid4(), "snapshot": uuid4(), "creative": uuid4()}
    await conn.execute(
        text("SELECT set_config('app.tenant_id', :t, true)"), {"t": str(ids["tenant"])}
    )
    statements = (
        "INSERT INTO tenants (id, name) VALUES (:tenant, 'Baseline tenant')",
        "INSERT INTO memberships (tenant_id, user_sub, roles)"
        " VALUES (:tenant, 'creator-baseline', ARRAY['creator'])",
        "INSERT INTO studies (id, tenant_id, title) VALUES (:study, :tenant, '[SYNTHETIC] Study')",
        "INSERT INTO study_snapshots (id, tenant_id, study_id, version, recruitment_status,"
        " language, facts, source_ref, approved_by, approved_at, is_synthetic)"
        " VALUES (:snapshot, :tenant, :study, 1, 'recruiting', 'en',"
        " '{\"claims\": [\"Approved claim\"]}', 'synthetic:baseline', 'approver',"
        " '2026-11-04T10:00:00+00:00', true)",
        "INSERT INTO membership_studies (tenant_id, user_sub, study_id)"
        " VALUES (:tenant, 'creator-baseline', :study)",
        "INSERT INTO creatives (id, tenant_id, study_id, original_prompt, current_version,"
        " created_by)"
        " VALUES (:creative, :tenant, :study, 'Baseline prompt', 1, 'creator-baseline')",
        "INSERT INTO creative_versions (id, tenant_id, creative_id, version, prompt, caption,"
        " study_snapshot_id, language, channel, post_format, created_by)"
        " VALUES (gen_random_uuid(), :tenant, :creative, 1, 'Baseline prompt', 'Caption',"
        " :snapshot, 'en', 'facebook', 'feed_image', 'creator-baseline')",
        "INSERT INTO idempotency_records (tenant_id, route, key, request_hash, resource_id)"
        " VALUES (:tenant, 'POST /creatives', 'baseline-key', repeat('a', 64), :creative)",
    )
    for statement in statements:
        await conn.execute(text(statement), ids)
    return ids


async def _rows(conn: AsyncConnection) -> dict[str, list[dict[str, Any]]]:
    rows: dict[str, list[dict[str, Any]]] = {}
    for table in BASELINE_TABLES:
        # Table names are the constants above, never input.
        result = await conn.execute(text(f"SELECT to_jsonb(t) FROM {table} t"))  # noqa: S608
        rows[table] = list(result.scalars())
    return rows


async def test_upgrade_from_the_baseline_keeps_existing_records(
    scratch_database: URL, test_env: IntegrationEnv
) -> None:
    await asyncio.to_thread(_migrate, scratch_database, BASELINE)
    owner = create_async_engine(scratch_database, poolclass=NullPool)
    try:
        async with owner.begin() as conn:
            ids = await _seed_baseline(conn)
            before = await _rows(conn)

        await asyncio.to_thread(_migrate, scratch_database, "head")

        async with owner.begin() as conn:
            after = await _rows(conn)
    finally:
        await owner.dispose()

    for table, (old_row,) in before.items():
        (new_row,) = after[table]
        old, new = dict(old_row), dict(new_row)
        if table == "study_snapshots":
            # NRC-2 (9b3e5d71c2a4) adds approved_claim_records and required_disclosure_records
            # to facts; every key the snapshot already had keeps its value.
            assert old.pop("facts").items() <= new.pop("facts").items()
        # Upgrades may add columns, but every existing column keeps exactly its old value.
        assert old.items() <= new.items(), table
    assert after["memberships"][0]["display_name"] is None

    # The API's role still reaches the old rows through its grants and row-level security.
    app_url = make_url(test_env.test_database_url.get_secret_value()).set(
        database=scratch_database.database
    )
    app = create_async_engine(app_url, poolclass=NullPool)
    try:
        async with app.begin() as conn:
            await conn.execute(
                text("SELECT set_config('app.tenant_id', :t, true)"), {"t": str(ids["tenant"])}
            )
            prompt = await conn.scalar(text("SELECT prompt FROM creative_versions"))
    finally:
        await app.dispose()
    assert prompt == "Baseline prompt"


async def _irb_number_column(conn: AsyncConnection, tenant: object) -> tuple[str, list[Any]]:
    nullable = await conn.scalar(
        text(
            "SELECT is_nullable FROM information_schema.columns"
            " WHERE table_name = 'study_ad_settings' AND column_name = 'irb_number'"
        )
    )
    await conn.execute(text("SELECT set_config('app.tenant_id', :t, true)"), {"t": str(tenant)})
    values = list(await conn.scalars(text("SELECT irb_number FROM study_ad_settings")))
    return str(nullable), values


async def test_irb_number_is_optional_and_a_downgrade_fills_the_gaps(
    scratch_database: URL,
) -> None:
    # NRC-65: a settings row without an IRB number survives a downgrade (placeholder) and the
    # column is nullable again after the upgrade.
    await asyncio.to_thread(_migrate, scratch_database, BASELINE)
    owner = create_async_engine(scratch_database, poolclass=NullPool)
    try:
        async with owner.begin() as conn:
            ids = await _seed_baseline(conn)
        await asyncio.to_thread(_migrate, scratch_database, "head")
        async with owner.begin() as conn:
            await conn.execute(
                text("SELECT set_config('app.tenant_id', :t, true)"), {"t": str(ids["tenant"])}
            )
            await conn.execute(
                text(
                    "INSERT INTO study_ad_settings (tenant_id, study_id, irb_number,"
                    " monthly_spend_cap, currency, updated_by)"
                    " VALUES (:tenant, :study, NULL, 50000, 'USD', 'admin-baseline')"
                ),
                ids,
            )
            at_head = await _irb_number_column(conn, ids["tenant"])

        await asyncio.to_thread(_migrate, scratch_database, IRB_OPTIONAL_DOWN_REVISION, down=True)
        async with owner.begin() as conn:
            downgraded = await _irb_number_column(conn, ids["tenant"])
        await asyncio.to_thread(_migrate, scratch_database, "head")
        async with owner.begin() as conn:
            upgraded = await _irb_number_column(conn, ids["tenant"])
    finally:
        await owner.dispose()

    assert at_head == ("YES", [None])
    assert downgraded == ("NO", ["IRB-NOT-SET"])
    assert upgraded == ("YES", ["IRB-NOT-SET"])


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


# NRC-40's image runs for validation-only uploads (20261210_8d3a5c1e7f20).
CLIENT_IMAGE_RUNS: Final = "8d3a5c1e7f20"
# Parents (policy bundle, study snapshot) are not part of what this checks: replica mode skips
# their foreign keys, the CHECK constraints still apply.
_CLIENT_IMAGE_SEED: Final = (
    "SET LOCAL session_replication_role = replica",
    "INSERT INTO tenants (id, name) VALUES (:tenant, 'Rollback tenant')",
    "INSERT INTO studies (id, tenant_id, title) VALUES (:study, :tenant, '[SYNTHETIC] Study')",
    "INSERT INTO client_creatives (id, tenant_id, study_id, origin, workflow_mode,"
    " current_version, created_by) VALUES (:creative, :tenant, :study, 'CLIENT_UPLOAD',"
    " 'VALIDATION_ONLY', 1, 'reviewer-a')",
    "INSERT INTO client_creative_versions (id, tenant_id, creative_id, version, origin,"
    " workflow_mode, change, language, channel, post_format, content_sha256, created_by)"
    " VALUES (gen_random_uuid(), :tenant, :creative, 1, 'CLIENT_UPLOAD', 'VALIDATION_ONLY',"
    " 'INITIAL', 'en', 'facebook', 'feed_image', repeat('c', 64), 'reviewer-a')",
    "INSERT INTO validation_runs (id, tenant_id, input_kind, state, input_hash,"
    " policy_bundle_id, policy_bundle_version, study_snapshot_version, result, created_by,"
    " client_creative_id, client_creative_version) VALUES (:run, :tenant, 'image', 'SUCCEEDED',"
    " repeat('a', 64), gen_random_uuid(), 1, 1, '{}', 'reviewer-a', :creative, 1)",
    "INSERT INTO jobs (id, tenant_id, kind, study_snapshot_id, study_snapshot_version, state,"
    " attempt_count, max_attempts, deadline_at, created_by, client_creative_id,"
    " client_creative_version) VALUES (:job, :tenant, 'image_validation', gen_random_uuid(), 1,"
    " 'QUEUED', 0, 3, now() + interval '1 hour', 'reviewer-a', :creative, 1)",
    "INSERT INTO outbox_events (id, tenant_id, event_type, payload, attempts, job_id)"
    " VALUES (gen_random_uuid(), :tenant, 'validation.requested', '{}', 0, :job)",
    "INSERT INTO validation_reports (id, tenant_id, creative_id, creative_version,"
    " content_sha256, state, ready_for_approval, media, components, blockers, created_by)"
    " VALUES (:report, :tenant, :creative, 1, repeat('c', 64), 'RUNNING', false, '[]',"
    " CAST(:components AS jsonb), '[]', 'reviewer-a')",
    "INSERT INTO validation_reports (id, tenant_id, creative_id, creative_version,"
    " content_sha256, state, ready_for_approval, media, components, blockers, created_by)"
    " VALUES (:other_report, :tenant, :creative, 1, repeat('c', 64), 'SUCCEEDED', true, '[]',"
    " '[{\"component\": \"text\", \"media_checks\": []}]', '[]', 'reviewer-a')",
    # A live check's recorded cost (592a551820e3) references the job and goes with it.
    "INSERT INTO validation_spend (id, tenant_id, job_id, purpose, model_id,"
    " estimate_usd_micros, cost_usd_micros, usage_reported, state) VALUES (gen_random_uuid(),"
    " :tenant, :job, 'judge', 'model-a', 10, 10, true, 'settled')",
)


def _image_components(ids: dict[str, Any]) -> str:
    # A finished check of the first image and one still waiting on its job for the second.
    checks = [
        {
            "position": 0,
            "asset_id": str(ids["asset"]),
            "status": "COMPLETED",
            "job_id": None,
            "validation_run_id": str(ids["run"]),
        },
        {
            "position": 1,
            "asset_id": str(ids["asset"]),
            "status": "PENDING",
            "job_id": str(ids["job"]),
            "validation_run_id": None,
        },
    ]
    return json.dumps([{"component": "image", "media_checks": checks}])


async def test_rolling_back_client_image_runs_invalidates_the_reports_that_used_them(
    scratch_database: URL,
) -> None:
    config = Config(str(ROOT / "alembic.ini"))
    script = ScriptDirectory.from_config(config).get_revision(CLIENT_IMAGE_RUNS)
    assert script is not None
    assert isinstance(script.down_revision, str)
    await asyncio.to_thread(_migrate, scratch_database, CLIENT_IMAGE_RUNS)
    ids: dict[str, Any] = {
        key: uuid4() for key in ("tenant", "study", "creative", "run", "job", "asset", "report")
    }
    ids["other_report"] = uuid4()
    owner = create_async_engine(scratch_database, poolclass=NullPool)
    try:
        async with owner.begin() as conn:
            for statement in _CLIENT_IMAGE_SEED:
                await conn.execute(text(statement), {**ids, "components": _image_components(ids)})

        await asyncio.to_thread(_migrate, scratch_database, script.down_revision, down=True)

        async with owner.connect() as conn:
            reports = {
                row.id: row
                for row in await conn.execute(
                    text(
                        "SELECT id, invalidated_at, invalidation_reason, components::text AS c"
                        " FROM validation_reports"
                    )
                )
            }
            leftovers = await conn.scalar(
                text(
                    "SELECT (SELECT count(*) FROM validation_runs WHERE id = :run)"
                    " + (SELECT count(*) FROM jobs WHERE id = :job)"
                    " + (SELECT count(*) FROM outbox_events WHERE job_id = :job)"
                    " + (SELECT count(*) FROM validation_spend WHERE job_id = :job)"
                ),
                ids,
            )
        # The report names neither the deleted run nor the pending job, keeps its image pins and
        # is no longer current; the report that used no image check is left as it was.
        used = reports[ids["report"]]
        assert used.invalidated_at is not None
        assert used.invalidation_reason.startswith("Image checks removed by a rollback")
        assert str(ids["run"]) not in used.c
        assert str(ids["job"]) not in used.c
        assert used.c.count(str(ids["asset"])) == 2
        other = reports[ids["other_report"]]
        assert (other.invalidated_at, other.invalidation_reason) == (None, None)
        assert leftovers == 0

        await asyncio.to_thread(_migrate, scratch_database, CLIENT_IMAGE_RUNS)
        async with owner.connect() as conn:
            version = await conn.scalar(text("SELECT version_num FROM alembic_version"))
        assert version == CLIENT_IMAGE_RUNS
    finally:
        await owner.dispose()


# NRC-40's caption validation jobs for validation-only creatives (20261210_f3c7a1d9e5b2).
CLIENT_CAPTION_RUNS: Final = "f3c7a1d9e5b2"
_CAPTION_JOB_SEED: Final = (
    "INSERT INTO jobs (id, tenant_id, kind, study_snapshot_id, study_snapshot_version, state,"
    " attempt_count, max_attempts, deadline_at, created_by, client_creative_id,"
    " client_creative_version) VALUES (:job, :tenant, 'text_validation', gen_random_uuid(), 1,"
    " 'QUEUED', 0, 3, now() + interval '1 hour', 'reviewer-a', :creative, 1)"
)
_CLIENT_CAPTION_SEED: Final = (
    *_CLIENT_IMAGE_SEED[:5],
    "INSERT INTO validation_runs (id, tenant_id, input_kind, state, input_hash,"
    " policy_bundle_id, policy_bundle_version, study_snapshot_version, result, created_by,"
    " client_creative_id, client_creative_version) VALUES (:run, :tenant, 'text', 'SUCCEEDED',"
    " repeat('a', 64), gen_random_uuid(), 1, 1, '{}', 'reviewer-a', :creative, 1)",
    _CAPTION_JOB_SEED,
    "INSERT INTO jobs (id, tenant_id, kind, study_snapshot_id, study_snapshot_version, state,"
    " attempt_count, max_attempts, deadline_at, created_by, client_creative_id,"
    " client_creative_version) VALUES (:image_job, :tenant, 'image_validation',"
    " gen_random_uuid(), 1, 'QUEUED', 0, 3, now() + interval '1 hour', 'reviewer-a',"
    " :creative, 1)",
    "INSERT INTO outbox_events (id, tenant_id, event_type, payload, attempts, job_id)"
    " VALUES (gen_random_uuid(), :tenant, 'validation.run', '{}', 0, :job)",
    "INSERT INTO validation_reports (id, tenant_id, creative_id, creative_version,"
    " content_sha256, state, ready_for_approval, media, components, blockers, created_by)"
    " VALUES (:report, :tenant, :creative, 1, repeat('c', 64), 'RUNNING', false, '[]',"
    " CAST(:components AS jsonb), '[]', 'reviewer-a')",
    "INSERT INTO validation_reports (id, tenant_id, creative_id, creative_version,"
    " content_sha256, state, ready_for_approval, media, components, blockers, created_by)"
    " VALUES (:other_report, :tenant, :creative, 1, repeat('c', 64), 'SUCCEEDED', false, '[]',"
    " CAST(:other_components AS jsonb), '[]', 'reviewer-a')",
    # A live check's recorded cost (592a551820e3) references the job and goes with it.
    "INSERT INTO validation_spend (id, tenant_id, job_id, purpose, model_id,"
    " estimate_usd_micros, cost_usd_micros, usage_reported, state) VALUES (gen_random_uuid(),"
    " :tenant, :job, 'judge', 'model-a', 10, 10, true, 'settled')",
)


async def test_rolling_back_client_caption_runs_invalidates_the_reports_that_used_them(
    scratch_database: URL,
) -> None:
    config = Config(str(ROOT / "alembic.ini"))
    script = ScriptDirectory.from_config(config).get_revision(CLIENT_CAPTION_RUNS)
    assert script is not None
    assert script.down_revision == CLIENT_IMAGE_RUNS
    await asyncio.to_thread(_migrate, scratch_database, CLIENT_CAPTION_RUNS)
    ids: dict[str, Any] = {
        key: uuid4() for key in ("tenant", "study", "creative", "run", "job", "image_job", "report")
    }
    ids["other_report"] = uuid4()
    # One report waits on the caption job and names the stored run; the other only on an image.
    caption = {"component": "caption", "job_id": str(ids["job"]), "validation_run_id": None}
    stored = {"component": "caption", "job_id": None, "validation_run_id": str(ids["run"])}
    image = {
        "component": "image",
        "media_checks": [{"position": 0, "job_id": str(ids["image_job"])}],
    }
    params = {
        **ids,
        "components": json.dumps([caption, stored]),
        "other_components": json.dumps([image]),
    }
    owner = create_async_engine(scratch_database, poolclass=NullPool)
    try:
        async with owner.begin() as conn:
            for statement in _CLIENT_CAPTION_SEED:
                await conn.execute(text(statement), params)

        await asyncio.to_thread(_migrate, scratch_database, CLIENT_IMAGE_RUNS, down=True)

        async with owner.connect() as conn:
            reports = {
                row.id: row
                for row in await conn.execute(
                    text(
                        "SELECT id, invalidated_at, invalidation_reason, components::text AS c"
                        " FROM validation_reports"
                    )
                )
            }
            leftovers = await conn.execute(
                text(
                    "SELECT (SELECT count(*) FROM validation_runs WHERE id = :run),"
                    " (SELECT count(*) FROM jobs WHERE id = :job),"
                    " (SELECT count(*) FROM outbox_events WHERE job_id = :job),"
                    " (SELECT count(*) FROM validation_spend WHERE job_id = :job),"
                    " (SELECT count(*) FROM jobs WHERE id = :image_job)"
                ),
                ids,
            )
        # The narrower CHECK is back: a caption job can't belong to a client creative.
        with pytest.raises(IntegrityError, match="ck_jobs_one_creative"):
            async with owner.begin() as conn:
                await conn.execute(text(_CAPTION_JOB_SEED), {**ids, "job": uuid4()})
        used = reports[ids["report"]]
        assert used.invalidated_at is not None
        assert used.invalidation_reason.startswith("Caption checks removed by a rollback")
        assert str(ids["run"]) not in used.c
        assert str(ids["job"]) not in used.c
        other = reports[ids["other_report"]]
        assert (other.invalidated_at, other.invalidation_reason) == (None, None)
        # The caption rows are gone; the image job (the earlier revision's) stays.
        assert tuple(leftovers.one()) == (0, 0, 0, 0, 1)

        await asyncio.to_thread(_migrate, scratch_database, CLIENT_CAPTION_RUNS)
        async with owner.connect() as conn:
            version = await conn.scalar(text("SELECT version_num FROM alembic_version"))
        assert version == CLIENT_CAPTION_RUNS
    finally:
        await owner.dispose()


# NRC-40's video validation jobs for validation-only uploads (20261216_e5b8d2c4a917).
CLIENT_VIDEO_RUNS: Final = "e5b8d2c4a917"
_VIDEO_JOB_SEED: Final = (
    "INSERT INTO jobs (id, tenant_id, kind, study_snapshot_id, study_snapshot_version, state,"
    " attempt_count, max_attempts, deadline_at, created_by, client_creative_id,"
    " client_creative_version) VALUES (:job, :tenant, 'video_validation', gen_random_uuid(), 1,"
    " 'QUEUED', 0, 3, now() + interval '1 hour', 'reviewer-a', :creative, 1)"
)
_CLIENT_VIDEO_SEED: Final = (
    *_CLIENT_IMAGE_SEED[:5],
    "INSERT INTO validation_runs (id, tenant_id, input_kind, state, input_hash,"
    " policy_bundle_id, policy_bundle_version, study_snapshot_version, result, created_by,"
    " client_creative_id, client_creative_version) VALUES (:run, :tenant, 'video', 'SUCCEEDED',"
    " repeat('a', 64), gen_random_uuid(), 1, 1, '{}', 'reviewer-a', :creative, 1)",
    _VIDEO_JOB_SEED,
    "INSERT INTO jobs (id, tenant_id, kind, study_snapshot_id, study_snapshot_version, state,"
    " attempt_count, max_attempts, deadline_at, created_by, client_creative_id,"
    " client_creative_version) VALUES (:image_job, :tenant, 'image_validation',"
    " gen_random_uuid(), 1, 'QUEUED', 0, 3, now() + interval '1 hour', 'reviewer-a',"
    " :creative, 1)",
    "INSERT INTO outbox_events (id, tenant_id, event_type, payload, attempts, job_id)"
    " VALUES (gen_random_uuid(), :tenant, 'validation.run', '{}', 0, :job)",
    "INSERT INTO validation_reports (id, tenant_id, creative_id, creative_version,"
    " content_sha256, state, ready_for_approval, media, components, blockers, created_by)"
    " VALUES (:report, :tenant, :creative, 1, repeat('c', 64), 'RUNNING', false, '[]',"
    " CAST(:components AS jsonb), '[]', 'reviewer-a')",
    "INSERT INTO validation_reports (id, tenant_id, creative_id, creative_version,"
    " content_sha256, state, ready_for_approval, media, components, blockers, created_by)"
    " VALUES (:other_report, :tenant, :creative, 1, repeat('c', 64), 'SUCCEEDED', false, '[]',"
    " CAST(:other_components AS jsonb), '[]', 'reviewer-a')",
    "INSERT INTO validation_spend (id, tenant_id, job_id, purpose, model_id,"
    " estimate_usd_micros, cost_usd_micros, usage_reported, state) VALUES (gen_random_uuid(),"
    " :tenant, :job, 'judge', 'model-a', 10, 10, true, 'settled')",
    "INSERT INTO job_operator_actions (id, tenant_id, job_id, action, operator, reason,"
    " job_state_before, job_state_after, reservation_state_before, reservation_state_after)"
    " VALUES (gen_random_uuid(), :tenant, :job, 'settle_not_billed', 'operator-1', 'checked',"
    " 'UNKNOWN', 'FAILED', 'HELD', 'RELEASED')",
)
# What the populated downgrade must leave untouched: the video run, its job and everything that
# references the job, and both reports as they were.
_CLIENT_VIDEO_HISTORY: Final = (
    "SELECT (SELECT count(*) FROM validation_runs WHERE id = :run),"
    " (SELECT count(*) FROM jobs WHERE id = :job),"
    " (SELECT count(*) FROM outbox_events WHERE job_id = :job),"
    " (SELECT count(*) FROM validation_spend WHERE job_id = :job),"
    " (SELECT count(*) FROM job_operator_actions WHERE job_id = :job),"
    " (SELECT count(*) FROM validation_reports WHERE invalidated_at IS NULL"
    " AND id IN (:report, :other_report)),"
    " (SELECT components::text FROM validation_reports WHERE id = :report)"
)


async def test_rolling_back_client_video_runs_refuses_while_their_history_exists(
    scratch_database: URL,
) -> None:
    config = Config(str(ROOT / "alembic.ini"))
    script = ScriptDirectory.from_config(config).get_revision(CLIENT_VIDEO_RUNS)
    assert script is not None
    assert isinstance(script.down_revision, str)
    await asyncio.to_thread(_migrate, scratch_database, CLIENT_VIDEO_RUNS)
    ids: dict[str, Any] = {
        key: uuid4() for key in ("tenant", "study", "creative", "run", "job", "image_job", "report")
    }
    ids["other_report"] = uuid4()
    # One report names the stored video run and waits on the video job; the other only on an
    # image.
    video = {
        "component": "video",
        "media_checks": [
            {"position": 0, "job_id": None, "validation_run_id": str(ids["run"])},
            {"position": 1, "job_id": str(ids["job"]), "validation_run_id": None},
        ],
    }
    image = {
        "component": "image",
        "media_checks": [{"position": 0, "job_id": str(ids["image_job"])}],
    }
    params = {
        **ids,
        "components": json.dumps([video]),
        "other_components": json.dumps([image]),
    }
    owner = create_async_engine(scratch_database, poolclass=NullPool)
    try:
        async with owner.begin() as conn:
            for statement in _CLIENT_VIDEO_SEED:
                await conn.execute(text(statement), params)
            before = tuple((await conn.execute(text(_CLIENT_VIDEO_HISTORY), ids)).one())

        # One video job and one video run exist, so the downgrade refuses before any change.
        with pytest.raises(RuntimeError, match="Refusing to downgrade e5b8d2c4a917: 2 "):
            await asyncio.to_thread(_migrate, scratch_database, script.down_revision, down=True)

        async with owner.connect() as conn:
            after = tuple((await conn.execute(text(_CLIENT_VIDEO_HISTORY), ids)).one())
            version = await conn.scalar(text("SELECT version_num FROM alembic_version"))
        # Run, job, outbox event, spend, operator action and both reports are as they were.
        assert before[:6] == (1, 1, 1, 1, 1, 2)
        assert after == before
        # Still at this revision, so the wider CHECKs were never touched.
        assert version == CLIENT_VIDEO_RUNS

        # With no validation-only video rows left, the downgrade goes through.
        async with owner.begin() as conn:
            for statement in (
                "DELETE FROM job_operator_actions WHERE job_id = :job",
                "DELETE FROM validation_spend WHERE job_id = :job",
                "DELETE FROM outbox_events WHERE job_id = :job",
            ):
                await conn.execute(text(statement), ids)
            await conn.execute(text("DELETE FROM jobs WHERE id = :job"), ids)
            await conn.execute(text("DELETE FROM validation_runs WHERE id = :run"), ids)
        await asyncio.to_thread(_migrate, scratch_database, script.down_revision, down=True)

        # The narrower CHECK is back: a video job can't belong to a client creative.
        with pytest.raises(IntegrityError, match="ck_jobs_one_creative"):
            async with owner.begin() as conn:
                await conn.execute(text(_VIDEO_JOB_SEED), {**ids, "job": uuid4()})
        async with owner.connect() as conn:
            image_jobs = await conn.scalar(
                text("SELECT count(*) FROM jobs WHERE id = :image_job"), ids
            )
        # The image job (an earlier revision's) stays.
        assert image_jobs == 1

        await asyncio.to_thread(_migrate, scratch_database, CLIENT_VIDEO_RUNS)
        async with owner.connect() as conn:
            version = await conn.scalar(text("SELECT version_num FROM alembic_version"))
        assert version == CLIENT_VIDEO_RUNS
    finally:
        await owner.dispose()


# NRC-40's cross-media validation jobs for validation-only versions (20261217_a4c8e2b6d913).
CLIENT_CROSS_MEDIA_JOBS: Final = "a4c8e2b6d913"
_CROSS_MEDIA_JOB_SEED: Final = (
    "INSERT INTO jobs (id, tenant_id, kind, study_snapshot_id, study_snapshot_version, state,"
    " attempt_count, max_attempts, deadline_at, created_by, client_creative_id,"
    " client_creative_version) VALUES (:job, :tenant, 'cross_media_validation',"
    " gen_random_uuid(), 1, 'QUEUED', 0, 3, now() + interval '1 hour', 'reviewer-a',"
    " :creative, 1)"
)
_CLIENT_CROSS_MEDIA_SEED: Final = (
    *_CLIENT_IMAGE_SEED[:5],
    _CROSS_MEDIA_JOB_SEED,
    "INSERT INTO outbox_events (id, tenant_id, event_type, payload, attempts, job_id)"
    " VALUES (gen_random_uuid(), :tenant, 'validation.run', '{}', 0, :job)",
)


async def test_rolling_back_cross_media_jobs_refuses_while_they_exist(
    scratch_database: URL,
) -> None:
    config = Config(str(ROOT / "alembic.ini"))
    script = ScriptDirectory.from_config(config).get_revision(CLIENT_CROSS_MEDIA_JOBS)
    assert script is not None
    assert isinstance(script.down_revision, str)
    await asyncio.to_thread(_migrate, scratch_database, CLIENT_CROSS_MEDIA_JOBS)
    ids: dict[str, Any] = {key: uuid4() for key in ("tenant", "study", "creative", "job")}
    owner = create_async_engine(scratch_database, poolclass=NullPool)
    try:
        async with owner.begin() as conn:
            for statement in _CLIENT_CROSS_MEDIA_SEED:
                await conn.execute(text(statement), ids)

        # The job exists, so the downgrade refuses before any change.
        with pytest.raises(RuntimeError, match="Refusing to downgrade a4c8e2b6d913: 1 "):
            await asyncio.to_thread(_migrate, scratch_database, script.down_revision, down=True)

        async with owner.connect() as conn:
            jobs = await conn.scalar(text("SELECT count(*) FROM jobs WHERE id = :job"), ids)
            events = await conn.scalar(
                text("SELECT count(*) FROM outbox_events WHERE job_id = :job"), ids
            )
            version = await conn.scalar(text("SELECT version_num FROM alembic_version"))
        # Job and outbox event are as they were, at this revision, with the wider CHECK.
        assert (jobs, events, version) == (1, 1, CLIENT_CROSS_MEDIA_JOBS)

        # With no cross-media job left, the downgrade goes through.
        async with owner.begin() as conn:
            await conn.execute(text("DELETE FROM outbox_events WHERE job_id = :job"), ids)
            await conn.execute(text("DELETE FROM jobs WHERE id = :job"), ids)
        await asyncio.to_thread(_migrate, scratch_database, script.down_revision, down=True)

        # The narrower CHECK is back: a cross-media job can't belong to a client creative.
        with pytest.raises(IntegrityError, match="ck_jobs_one_creative"):
            async with owner.begin() as conn:
                await conn.execute(text(_CROSS_MEDIA_JOB_SEED), {**ids, "job": uuid4()})

        await asyncio.to_thread(_migrate, scratch_database, CLIENT_CROSS_MEDIA_JOBS)
        async with owner.connect() as conn:
            version = await conn.scalar(text("SELECT version_num FROM alembic_version"))
        assert version == CLIENT_CROSS_MEDIA_JOBS
    finally:
        await owner.dispose()


# NRC-40's approvals and publications of validation-only creatives (20261210_c9e4b7a1d3f6).
CLIENT_APPROVALS: Final = "c9e4b7a1d3f6"
_CLIENT_APPROVAL_SEED: Final = (
    *_CLIENT_IMAGE_SEED[:5],
    "INSERT INTO approvals (id, tenant_id, sequence, decision, manifest, manifest_schema,"
    " manifest_sha256, approver_sub, approver_roles, adjudications, permission_policy,"
    " expires_at, client_creative_id, client_creative_version) VALUES (:approval, :tenant, 1,"
    " 'APPROVE', '{}', 'approval-manifest-client-v1', repeat('d', 64), 'reviewer-a',"
    " ARRAY['reviewer'], '[]', '{}', now() + interval '1 day', :creative, 1)",
    "INSERT INTO approval_invalidations (id, tenant_id, approval_id, reason, details, source)"
    " VALUES (gen_random_uuid(), :tenant, :approval, 'CONTENT_CHANGED', '{}', 'edit')",
    "INSERT INTO jobs (id, tenant_id, kind, study_snapshot_id, study_snapshot_version, state,"
    " attempt_count, max_attempts, deadline_at, created_by, client_creative_id,"
    " client_creative_version) VALUES (:job, :tenant, 'publication', gen_random_uuid(), 1,"
    " 'QUEUED', 0, 3, now() + interval '1 hour', 'publisher-a', :creative, 1)",
    "INSERT INTO outbox_events (id, tenant_id, event_type, payload, attempts, job_id)"
    " VALUES (gen_random_uuid(), :tenant, 'publication.dispatch', '{}', 0, :job)",
    "INSERT INTO publications (id, tenant_id, approval_id, approval_manifest_hash,"
    " channel_account_id, channel, content_type, state, publish_now, dispatch_at,"
    " capability_version, dispatch_authorization, correlation_id, created_by,"
    " client_creative_id, client_creative_version) VALUES (:publication, :tenant, :approval,"
    " repeat('d', 64), gen_random_uuid(), 'facebook', 'text', 'QUEUED', true, now(), 'v1',"
    " '{}', 'rollback', 'publisher-a', :creative, 1)",
    "INSERT INTO publication_attempts (id, tenant_id, publication_id, number, job_id, state,"
    " trigger, due_at, created_by) VALUES (gen_random_uuid(), :tenant, :publication, 1, :job,"
    " 'QUEUED', 'initial', now(), 'publisher-a')",
)


async def test_rolling_back_client_approvals_removes_their_approvals_and_publications(
    scratch_database: URL,
) -> None:
    config = Config(str(ROOT / "alembic.ini"))
    script = ScriptDirectory.from_config(config).get_revision(CLIENT_APPROVALS)
    assert script is not None
    assert script.down_revision == CLIENT_CAPTION_RUNS
    await asyncio.to_thread(_migrate, scratch_database, CLIENT_APPROVALS)
    ids = {key: uuid4() for key in ("tenant", "study", "creative", "approval", "job")}
    ids["publication"] = uuid4()
    owner = create_async_engine(scratch_database, poolclass=NullPool)
    try:
        async with owner.begin() as conn:
            for statement in _CLIENT_APPROVAL_SEED:
                await conn.execute(text(statement), ids)
        # An approval names one creative: never both kinds at once.
        with pytest.raises(IntegrityError, match="ck_approvals_one_creative"):
            async with owner.begin() as conn:
                await conn.execute(
                    text(
                        "UPDATE approvals SET creative_id = gen_random_uuid(),"
                        " creative_version = 1 WHERE id = :approval"
                    ),
                    ids,
                )

        await asyncio.to_thread(_migrate, scratch_database, CLIENT_CAPTION_RUNS, down=True)

        async with owner.connect() as conn:
            leftovers = await conn.execute(
                text(
                    "SELECT (SELECT count(*) FROM approvals),"
                    " (SELECT count(*) FROM approval_invalidations),"
                    " (SELECT count(*) FROM publications),"
                    " (SELECT count(*) FROM publication_attempts),"
                    " (SELECT count(*) FROM jobs WHERE id = :job),"
                    " (SELECT count(*) FROM outbox_events WHERE job_id = :job),"
                    " (SELECT count(*) FROM client_creatives)"
                ),
                ids,
            )
        # The client rows are gone; the client creative itself stays.
        assert tuple(leftovers.one()) == (0, 0, 0, 0, 0, 0, 1)

        await asyncio.to_thread(_migrate, scratch_database, CLIENT_APPROVALS)
        async with owner.connect() as conn:
            version = await conn.scalar(text("SELECT version_num FROM alembic_version"))
        assert version == CLIENT_APPROVALS
    finally:
        await owner.dispose()


async def test_job_video_options_are_nullable_and_the_duration_must_be_positive(
    connection: AsyncConnection,
) -> None:
    # Image jobs and every earlier job leave the three columns NULL; a zero or negative clip
    # length is refused by the table itself, not only by admission.
    columns = await connection.execute(
        text(
            "SELECT column_name, is_nullable FROM information_schema.columns"
            " WHERE table_name = 'jobs'"
            " AND column_name IN ('duration_seconds', 'audio', 'aspect_ratio')"
        )
    )
    constraint = await connection.scalar(
        text(
            "SELECT pg_get_constraintdef(oid) FROM pg_constraint"
            " WHERE conname LIKE '%duration_seconds_positive' AND conrelid = 'jobs'::regclass"
        )
    )

    assert {row.column_name: row.is_nullable for row in columns} == {
        "duration_seconds": "YES",
        "audio": "YES",
        "aspect_ratio": "YES",
    }
    assert constraint is not None
    assert "duration_seconds > 0" in constraint


# NRC-12 ads (b5d2e8a4c6f1) sits on this revision.
AD_IRB_DOWN_REVISION: Final = "46b9077ad6c3"
AD_IRB_COLUMNS: Final = (
    "post_for_ad",
    "irb_reference",
    "irb_board_name",
    "irb_approval_date",
    "irb_note",
)


def _downgrade(owner_url: URL, revision: str) -> None:
    # Same guard as _migrate: only ever the scratch database.
    assert str(owner_url.database).endswith(SCRATCH_SUFFIX)
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("MIGRATION_DATABASE_URL", owner_url.render_as_string(hide_password=False))
        command.downgrade(Config(str(ROOT / "alembic.ini")), revision)


async def _approval_columns(conn: AsyncConnection) -> set[str]:
    rows = await conn.execute(
        text(
            "SELECT column_name FROM information_schema.columns"
            " WHERE table_schema = 'public' AND table_name = 'approvals'"
        )
    )
    return {row.column_name for row in rows}


async def test_post_for_ad_columns_upgrade_existing_approvals_and_downgrade_cleanly(
    scratch_database: URL,
) -> None:
    # The baseline rows give the approval its tenant, creative and version.
    await asyncio.to_thread(_migrate, scratch_database, BASELINE)
    owner = create_async_engine(scratch_database, poolclass=NullPool)
    try:
        async with owner.begin() as conn:
            ids = await _seed_baseline(conn)
        await asyncio.to_thread(_migrate, scratch_database, AD_IRB_DOWN_REVISION)
        async with owner.begin() as conn:
            await conn.execute(
                text("SELECT set_config('app.tenant_id', :t, true)"), {"t": str(ids["tenant"])}
            )
            await conn.execute(
                text(
                    "INSERT INTO approvals (id, tenant_id, creative_id, creative_version,"
                    " sequence, decision, manifest, manifest_schema, manifest_sha256,"
                    " approver_sub, approver_roles, reason, adjudications, permission_policy,"
                    " expires_at)"
                    " VALUES (gen_random_uuid(), :tenant, :creative, 1, 1, 'APPROVE', '{}',"
                    " 'approval-manifest-v1', repeat('b', 64), 'reviewer-baseline',"
                    " ARRAY['reviewer'], NULL, '[]', '{}', now() + interval '30 days')"
                ),
                ids,
            )

        await asyncio.to_thread(_migrate, scratch_database, "head")
        async with owner.begin() as conn:
            upgraded = (
                await conn.execute(
                    text(
                        "SELECT post_for_ad, irb_reference, irb_board_name, irb_approval_date,"
                        " irb_note FROM approvals"
                    )
                )
            ).one()
            checks = set(
                await conn.scalars(
                    text(
                        "SELECT conname FROM pg_constraint"
                        " WHERE conrelid = 'approvals'::regclass AND contype = 'c'"
                    )
                )
            )

        await asyncio.to_thread(_downgrade, scratch_database, AD_IRB_DOWN_REVISION)
        async with owner.begin() as conn:
            columns = await _approval_columns(conn)
            kept = await conn.scalar(text("SELECT count(*) FROM approvals"))
    finally:
        await owner.dispose()

    # An approval recorded before NRC-12's question reads as not an ad, with no details.
    assert tuple(upgraded) == (False, None, None, None, None)
    assert {
        "ck_approvals_post_for_ad_only_on_approve",
        "ck_approvals_irb_only_with_post_for_ad",
    } <= checks
    assert columns.isdisjoint(AD_IRB_COLUMNS)
    assert kept == 1


# NRC-13's data deletion revision sits on #101's post insights one.
DATA_DELETION_DOWN_REVISION = "3819b71681c7"
_ACCOUNT = (
    "INSERT INTO channel_accounts (id, tenant_id, channel, provider_account_id, page_id, name,"
    " state, capability_version, connected_by, connected_at)"
    " VALUES (:id, :tenant, :channel, :provider_id, :provider_id, 'Synthetic', 'CONNECTED',"
    " 'v1', :by, '2026-12-01T10:00:00+00:00')"
)
_LOGIN = (
    "INSERT INTO meta_connect_sessions (id, tenant_id, state_hash, initiated_by, return_path,"
    " status, meta_user_id, candidates, expires_at, completed_at)"
    " VALUES (gen_random_uuid(), :tenant, md5(random()::text), :by, '/accounts', 'COMPLETED',"
    " :meta_user, CAST(:candidates AS jsonb), now(), :completed)"
)


async def test_data_deletion_revision_backfills_who_connected_accounts(
    scratch_database: URL,
) -> None:
    await asyncio.to_thread(_migrate, scratch_database, BASELINE)
    owner = create_async_engine(scratch_database, poolclass=NullPool)
    page, threads, unmatched = uuid4(), uuid4(), uuid4()
    try:
        async with owner.begin() as conn:
            ids = await _seed_baseline(conn)
        await asyncio.to_thread(_migrate, scratch_database, DATA_DELETION_DOWN_REVISION)
        async with owner.begin() as conn:
            await conn.execute(
                text("SELECT set_config('app.tenant_id', :t, true)"), {"t": str(ids["tenant"])}
            )
            tenant = ids["tenant"]
            for account, channel, provider_id, by in (
                (page, "facebook", "1001", "admin-a"),
                (threads, "threads", "26000000000000001", "admin-a"),
                (unmatched, "facebook", "2002", "admin-b"),
            ):
                await conn.execute(
                    text(_ACCOUNT),
                    {
                        "id": account,
                        "tenant": tenant,
                        "channel": channel,
                        "provider_id": provider_id,
                        "by": by,
                    },
                )
            listed = '[{"channel": "facebook", "provider_account_id": "1001", "name": "P"}]'
            for meta_user, completed in (
                # The login that bound the Page, and an older one by the same admin.
                ("10229000000000001", datetime(2026, 12, 1, 10, 0, 2, tzinfo=UTC)),
                ("10229000000000009", datetime(2026, 11, 1, 10, 0, 0, tzinfo=UTC)),
            ):
                await conn.execute(
                    text(_LOGIN),
                    {
                        "tenant": tenant,
                        "by": "admin-a",
                        "meta_user": meta_user,
                        "candidates": listed,
                        "completed": completed,
                    },
                )

        await asyncio.to_thread(_migrate, scratch_database, "head")
        async with owner.begin() as conn:
            await conn.execute(
                text("SELECT set_config('app.tenant_id', :t, true)"), {"t": str(ids["tenant"])}
            )
            rows = await conn.execute(text("SELECT id, provider_user_id FROM channel_accounts"))
            backfilled: dict[UUID, str | None] = {row[0]: row[1] for row in rows}
        await asyncio.to_thread(_downgrade, scratch_database, DATA_DELETION_DOWN_REVISION)
        async with owner.begin() as conn:
            table = await conn.scalar(text("SELECT to_regclass('data_deletion_requests')"))
            column = await conn.scalar(
                text(
                    "SELECT count(*) FROM information_schema.columns"
                    " WHERE table_name = 'channel_accounts' AND column_name = 'provider_user_id'"
                )
            )
    finally:
        await owner.dispose()

    assert backfilled == {
        page: "10229000000000001",
        threads: "26000000000000001",
        unmatched: None,
    }
    assert (table, column) == (None, 0)


# The head before c7a3e91f5b20 (operator identity), where the operator script wrote audit rows.
BEFORE_OPERATOR_IDENTITY: Final = "b5d2e8a4c6f1"


async def _accept_job(tenant: SeededTenant, signing_key: RSAPrivateKey, worker: Sessions) -> UUID:
    app = create_app()
    app.dependency_overrides[get_signing_keys] = lambda: StaticKeys(signing_key)
    auth = AuthHeaders(signing_key)
    async with (
        LifespanManager(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as http,
    ):
        creative_id = await _creative(http, auth, tenant, worker)
        response = await _post_job(http, auth, World(tenant, tenant), creative_id)
    assert response.status_code == 202
    return UUID(response.json()["job_id"])


async def test_audit_rows_from_the_operator_script_stay_readable_as_script_rows(
    committed_tenant: SeededTenant,
    signing_key: RSAPrivateKey,
    test_env: IntegrationEnv,
    committed_worker_sessions: Sessions,
) -> None:
    job_id = await _accept_job(committed_tenant, signing_key, committed_worker_sessions)
    owner = create_async_engine(
        test_env.test_migration_database_url.get_secret_value(), poolclass=NullPool
    )
    config = Config(str(ROOT / "alembic.ini"))
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv(
            "MIGRATION_DATABASE_URL", test_env.test_migration_database_url.get_secret_value()
        )
        # Alembic's env.py starts its own event loop, so it runs in a worker thread.
        await asyncio.to_thread(command.downgrade, config, BEFORE_OPERATOR_IDENTITY)
        try:
            async with owner.begin() as conn:
                # A row as the removed operator script wrote it: self-declared operator, no subject.
                await conn.execute(
                    text(
                        "INSERT INTO job_operator_actions (id, tenant_id, job_id, action, operator,"
                        " reason, job_state_before, job_state_after, reservation_state_before,"
                        " reservation_state_after) VALUES (:id, :t, :j, 'settle_not_billed',"
                        " 'operator-1', 'checked', 'UNKNOWN', 'FAILED', 'HELD', 'RELEASED')"
                    ),
                    {"id": uuid4(), "t": committed_tenant.tenant_id, "j": job_id},
                )
        finally:
            await asyncio.to_thread(command.upgrade, config, "head")

    async with owner.connect() as conn:
        row = (
            await conn.execute(
                text(
                    "SELECT operator, operator_sub, operator_source FROM job_operator_actions"
                    " WHERE job_id = :j"
                ),
                {"j": job_id},
            )
        ).one()
    await owner.dispose()
    assert tuple(row) == ("operator-1", None, "script")
