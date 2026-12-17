# The worker's database role and the lease function: who may do what, checked in the database.

from pathlib import Path
from typing import Any
from uuid import UUID

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection

from app.workers.common import WorkerConfigError, worker_database_url
from tests.conftest import (
    APP_ROLE,
    WORKER_ROLE,
    AuthHeaders,
    Sessions,
    World,
    _creative,
    _post_job,
    as_role,
)

LEASE = "lease_outbox_events(text, integer, integer, text[])"
ROLES = (APP_ROLE, WORKER_ROLE)
CHECK_INPUT_TABLES = (
    "creatives",
    "study_snapshots",
    "policy_bundles",
    "policy_sources",
    "policy_source_clauses",
    "policy_nodes",
    "policy_rules",
    "policy_edges",
    "policy_node_embeddings",
    "policy_index_builds",
)


async def _bind(connection: AsyncConnection, tenant_id: UUID | None) -> None:
    await connection.execute(
        text("SELECT set_config('app.tenant_id', :t, true)"),
        {"t": "" if tenant_id is None else str(tenant_id)},
    )


@pytest.fixture
async def job_in_a(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, sessions: Sessions
) -> None:
    creative_id = await _creative(client, auth, world.a, sessions)
    assert (await _post_job(client, auth, world, creative_id)).status_code == 202


@pytest.mark.usefixtures("job_in_a")
@pytest.mark.parametrize("role", ROLES)
async def test_no_role_reads_another_tenants_outbox_rows(
    connection: AsyncConnection, world: World, role: str
) -> None:
    await as_role(connection, role)
    visible: dict[str, int] = {}
    for name, tenant in (("own", world.a.tenant_id), ("other", world.b.tenant_id), ("none", None)):
        await _bind(connection, tenant)
        visible[name] = int(
            await connection.scalar(
                text(
                    "SELECT count(*) FROM outbox_events"
                    " WHERE tenant_id = :a AND event_type = 'job.run'"
                ),
                {"a": world.a.tenant_id},
            )
            or 0
        )

    assert visible == {"own": 1, "other": 0, "none": 0}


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
async def test_only_the_worker_role_leases_events(connection: AsyncConnection) -> None:
    lease = "SELECT * FROM lease_outbox_events('probe', 1, 5, ARRAY['job.run'])"
    denied: dict[str, bool] = {}
    for role in ROLES:
        await as_role(connection, role)
        denied[role] = await _denied(connection, lease)

    assert denied == {APP_ROLE: True, WORKER_ROLE: False}


@pytest.mark.usefixtures("world")
async def test_only_the_worker_role_reads_and_updates_provider_spend(
    connection: AsyncConnection,
) -> None:
    statements = {
        "select": "SELECT count(*) FROM provider_spend",
        "update": "UPDATE provider_spend SET updated_at = updated_at",
        "insert": "INSERT INTO provider_spend (provider) VALUES ('probe')",
        "delete": "DELETE FROM provider_spend WHERE provider = 'probe'",
    }
    denied: dict[str, dict[str, bool]] = {}
    for role in ROLES:
        await as_role(connection, role)
        denied[role] = {name: await _denied(connection, sql) for name, sql in statements.items()}

    assert denied[APP_ROLE] == {"select": True, "update": True, "insert": True, "delete": True}
    assert denied[WORKER_ROLE] == {"select": False, "update": False, "insert": True, "delete": True}


async def test_lease_function_checklist(connection: AsyncConnection) -> None:
    # Dinesh's review list: fixed search_path, EXECUTE for marketing_worker only, ids out only.
    row = (
        await connection.execute(
            text(
                "SELECT p.proconfig, p.prosecdef, pg_get_function_result(p.oid) AS result,"
                " p.prosrc, pg_get_userbyid(p.proowner) AS owner,"
                " has_function_privilege('marketing_app', p.oid, 'EXECUTE') AS app,"
                " has_function_privilege('marketing_worker', p.oid, 'EXECUTE') AS worker,"
                " coalesce(array_to_string(p.proacl, ','), '') AS acl"
                " FROM pg_proc AS p WHERE p.oid = CAST(:f AS regprocedure)"
            ),
            {"f": LEASE},
        )
    ).one()

    assert row.proconfig == ["search_path=pg_catalog, public, pg_temp"]
    assert row.result == ("TABLE(event_id uuid, tenant_id uuid, job_id uuid, event_type text)")
    assert (row.app, row.worker) == (False, True)
    # No PUBLIC entry ("=X/owner") in the ACL.
    assert not any(entry.startswith("=") for entry in row.acl.split(","))
    assert row.prosecdef
    assert "FOR UPDATE SKIP LOCKED" in row.prosrc


async def test_only_the_four_argument_lease_function_exists(connection: AsyncConnection) -> None:
    # No three-argument overload: it would lease every event type.
    matches = (
        await connection.scalars(
            text(
                "SELECT p.oid = CAST(:f AS regprocedure) FROM pg_proc AS p"
                " WHERE p.proname = 'lease_outbox_events'"
            ),
            {"f": LEASE},
        )
    ).all()

    assert matches == [True]


async def test_outbox_lease_policy_is_scoped_to_the_function_owner(
    connection: AsyncConnection,
) -> None:
    owner = await connection.scalar(
        text("SELECT pg_get_userbyid(proowner) FROM pg_proc WHERE oid = CAST(:f AS regprocedure)"),
        {"f": LEASE},
    )
    roles = await connection.scalar(
        text(
            "SELECT roles FROM pg_policies"
            " WHERE tablename = 'outbox_events' AND policyname = 'outbox_lease'"
        )
    )

    assert roles == [owner]
    assert owner not in ROLES


def test_worker_refuses_to_start_without_its_database_url(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # No .env in this directory, and no variable.
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("WORKER_DATABASE_URL", raising=False)

    with pytest.raises(WorkerConfigError, match="WORKER_DATABASE_URL"):
        worker_database_url()


async def test_worker_role_has_exactly_the_table_privileges_it_uses(
    connection: AsyncConnection,
) -> None:
    expected = {
        "creative_versions": {"SELECT"},
        # The dispatch guard reads a carousel's ordered images (NRC-32).
        "creative_media_items": {"SELECT"},
        # The image check of a validation-only version reads its client version (NRC-40).
        "client_creative_versions": {"SELECT"},
        "jobs": {"SELECT", "UPDATE"},
        "credit_reservations": {"SELECT", "UPDATE"},
        "outbox_events": {"SELECT", "INSERT", "UPDATE"},
        "assets": {"SELECT", "INSERT"},
        "provider_spend": {"SELECT", "UPDATE"},
        # Text validation (NRC-7): the inputs of a check, and its manifest and run, insert-only.
        **{table: {"SELECT"} for table in CHECK_INPUT_TABLES},
        "context_manifests": {"SELECT", "INSERT"},
        "validation_runs": {"SELECT", "INSERT"},
        # One-click text validation: the worker reads the set and stores its suggestions once.
        "text_validation_sets": {"SELECT"},
        "text_suggestions": {"SELECT", "INSERT"},
        # NRC-26 cost caps: what each paid validation call cost, insert-only (SELECT for the
        # ORM's RETURNING).
        "validation_spend": {"SELECT", "INSERT"},
        # The media worker (NRC-3) moves uploads through inspection; the API creates them.
        "media_uploads": {"SELECT", "UPDATE"},
        # The policy worker (NRC-4) reads the graph, writes clauses, embeddings and builds, and
        # records audit events; its UPDATEs are column-level (next test).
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
        # No job_operator_actions: operator actions go through the API (NRC-6), so a worker login
        # can neither read nor record one (tests/test_job_operator_api.py).
        # The dispatch gate (NRC-31) re-checks access right before sending and records the
        # outcome; it writes history but cannot read it back.
        "channel_accounts": {"SELECT"},
        "memberships": {"SELECT"},
        "membership_studies": {"SELECT"},
        "social_set_accounts": {"SELECT"},
        "access_group_members": {"SELECT"},
        "access_group_grants": {"SELECT"},
        "social_access_events": {"INSERT"},
        # Publication dispatch (NRC-14): moves publications and attempts on and keeps the
        # per-account backoff. What dispatch re-reads (creatives, study_snapshots, policy_bundles,
        # validation_runs) is already readable for the validation and policy workers above.
        "publications": {"SELECT", "UPDATE"},
        "publication_attempts": {"SELECT", "UPDATE"},
        # NRC-32: dispatch re-reads every item of a carousel or multi-photo post.
        "publication_items": {"SELECT"},
        "tenant_publishing_pauses": {"SELECT"},
        "publication_account_backoff": {"SELECT", "INSERT", "UPDATE"},
        # NRC-12's dispatch guard (NRC-49): reads approvals and records why one went stale.
        "approvals": {"SELECT"},
        "approval_invalidations": {"SELECT", "INSERT"},
        # NRC-40: the guard re-reads a client post, its media and its report before each send;
        # its lock on client_creatives is a column grant on updated_at, not listed here.
        "client_creatives": {"SELECT"},
        "client_creative_media": {"SELECT"},
        "validation_reports": {"SELECT"},
        # The upload cleanup job (NRC-3) records each deleted object version; nothing reads or
        # changes those rows through this role.
        "storage_cleanup_audit": {"INSERT"},
        # It commits an intent before each deletion and settles it after (only the outcome
        # columns, a column grant not listed here), and saves where each folder's scan stopped.
        "storage_cleanup_intents": {"SELECT", "INSERT"},
        "storage_cleanup_cursors": {"SELECT", "INSERT", "UPDATE"},
        # The video validation job (NRC-9) reuses a finished media stage for the same bytes; rows
        # are never changed.
        "video_stage_results": {"SELECT", "INSERT"},
        # The ad spend sync (NRC-54) reads the bound ad account (to decrypt its token), keeps its
        # own sync row, upserts campaigns and ads, and replaces the synced days' figures (deleted
        # and inserted again, never updated).
        "social_set_ad_accounts": {"SELECT"},
        "ad_spend_syncs": {"SELECT", "INSERT", "UPDATE"},
        "ad_campaigns": {"SELECT", "INSERT", "UPDATE"},
        "ad_campaign_ads": {"SELECT", "INSERT", "UPDATE"},
        "ad_daily_metrics": {"SELECT", "INSERT", "DELETE"},
        # The ads auto-pause (NRC-52) settles runs, writes their audit without reading it, sees
        # the tenant's emergency stop and decrypts the ad account's token to pause on Meta (the
        # SELECT on social_set_ad_accounts above, granted by NRC-54's migration).
        "ad_runs": {"SELECT", "UPDATE"},
        "ad_run_events": {"INSERT"},
        "tenant_ad_controls": {"SELECT"},
        # NRC-45: builds and expires analytics exports; UPDATE is a column grant (state and the
        # stored file), checked below.
        "analytics_exports": {"SELECT"},
        # The usage reconciliation (NRC-42, NRC-43) records its runs and the provider's usage
        # hours (last_seen_at is a column grant, next tests), computes each tenant's balance from
        # the recorded figures, opens and clears alerts (cleared_at, a column grant) and reads the
        # tenant allocation when a job reserves.
        "usage_reconciliation_runs": {"SELECT", "INSERT", "UPDATE"},
        "provider_usage_buckets": {"SELECT", "INSERT"},
        "provider_balance_entries": {"SELECT"},
        "usage_balance_records": {"SELECT", "INSERT"},
        "billing_alerts": {"SELECT", "INSERT"},
        "tenant_allocations": {"SELECT"},
        # Post insights (NRC-45): the collector upserts each post's collection row and its
        # metric snapshots; nothing deletes them.
        "post_insight_collections": {"SELECT", "INSERT", "UPDATE"},
        "post_insight_metrics": {"SELECT", "INSERT", "UPDATE"},
        # The same sync (NRC-70) opens, refreshes and resolves Meta policy alerts.
        "policy_alerts": {"SELECT", "INSERT", "UPDATE"},
        # The alert emails (NRC-100): the worker reads who gets them; an owner script writes them.
        "alert_recipients": {"SELECT"},
        # GuardDuty scan results taken off the media queue; the status and report time are a
        # column grant not listed here, and there is no delete.
    }
    rows = (
        await connection.execute(
            text(
                "SELECT table_name, privilege_type FROM information_schema.role_table_grants"
                " WHERE grantee = 'marketing_worker'"
            )
        )
    ).all()
    granted: dict[str, set[str]] = {}
    for row in rows:
        granted.setdefault(row.table_name, set()).add(row.privilege_type)

    assert granted == expected


async def test_worker_may_update_only_the_linkedin_dispatch_check_columns(
    connection: AsyncConnection,
) -> None:
    # NRC-36: publish_target() stores a refreshed token and the state LinkedIn reports. Threads'
    # token refresh in the publish flow also bumps capability_version (NRC-34).
    rows = await connection.execute(
        text(
            "SELECT table_name, column_name FROM information_schema.column_privileges"
            " WHERE grantee = 'marketing_worker' AND privilege_type = 'UPDATE'"
            " AND table_name = 'channel_accounts'"
        )
    )

    assert {row.column_name for row in rows} == {
        "token_encrypted",
        "token_expires_at",
        "state",
        "state_reason",
        "missing_permissions",
        "last_checked_at",
        "updated_at",
        "capability_version",
    }


@pytest.mark.parametrize(
    ("table", "column"),
    [("provider_usage_buckets", "last_seen_at"), ("billing_alerts", "cleared_at")],
)
async def test_worker_may_update_one_usage_column(
    connection: AsyncConnection, table: str, column: str
) -> None:
    # NRC-42/43: a usage hour's figures and an alert's opening are never rewritten.
    rows = await connection.execute(
        text(
            "SELECT column_name FROM information_schema.column_privileges"
            " WHERE grantee = 'marketing_worker' AND privilege_type = 'UPDATE'"
            " AND table_name = :table"
        ),
        {"table": table},
    )

    assert {row.column_name for row in rows} == {column}


async def test_worker_cannot_update_other_channel_account_columns(
    connection: AsyncConnection,
) -> None:
    # NRC-37: the same columns cover YouTube's pre-upload check; nothing else is writable, so a
    # worker cannot rebind an account to another channel, tenant or owner.
    await as_role(connection, WORKER_ROLE)
    for column in ("provider_account_id", "tenant_id", "granted_scopes", "connected_by"):
        statement = text(f"UPDATE channel_accounts SET {column} = {column}")  # noqa: S608  # fixed names
        # The savepoint rolls back the refused statement so the next one can run.
        with pytest.raises(DBAPIError, match="permission denied for table channel_accounts"):
            async with connection.begin_nested():
                await connection.execute(statement)


async def test_worker_may_lock_creatives_but_update_only_their_timestamp(
    connection: AsyncConnection,
) -> None:
    # The guard's SELECT ... FOR UPDATE needs an UPDATE privilege on some column (NRC-49).
    rows = (
        await connection.execute(
            text(
                "SELECT table_name, column_name FROM information_schema.column_privileges"
                " WHERE grantee = 'marketing_worker' AND privilege_type = 'UPDATE'"
                " AND table_name = 'creatives'"
            )
        )
    ).all()

    assert [(row.table_name, row.column_name) for row in rows] == [("creatives", "updated_at")]


async def test_worker_may_update_only_the_state_and_file_of_analytics_exports(
    connection: AsyncConnection,
) -> None:
    # NRC-45: never the filters, the study scope, spend visibility or the requester.
    rows = await connection.scalars(
        text(
            "SELECT a.attname FROM pg_attribute AS a"
            " WHERE a.attrelid = CAST('analytics_exports' AS regclass)"
            " AND a.attnum > 0 AND NOT a.attisdropped"
            " AND has_column_privilege('marketing_worker', a.attrelid, a.attnum, 'UPDATE')"
        )
    )

    assert set(rows.all()) == {
        "state",
        "attempts",
        "failure_code",
        "bucket",
        "s3_key",
        "s3_version_id",
        "size_bytes",
        "checksum_sha256",
        "updated_at",
        "started_at",
        "completed_at",
        "expires_at",
        "bytes_deleted_at",
    }


SWEEP = "analytics_exports_to_sweep(integer)"


async def test_export_sweep_function_is_for_the_worker_role_only(
    connection: AsyncConnection,
) -> None:
    # NRC-45: the sweep's one cross-tenant read. Fixed search_path, no PUBLIC entry, ids out only.
    row = (
        await connection.execute(
            text(
                "SELECT p.proconfig, p.prosecdef, pg_get_function_result(p.oid) AS result,"
                " has_function_privilege('marketing_app', p.oid, 'EXECUTE') AS app,"
                " has_function_privilege('marketing_worker', p.oid, 'EXECUTE') AS worker,"
                " coalesce(array_to_string(p.proacl, ','), '') AS acl"
                " FROM pg_proc AS p WHERE p.oid = CAST(:f AS regprocedure)"
            ),
            {"f": SWEEP},
        )
    ).one()

    assert row.proconfig == ["search_path=pg_catalog, public, pg_temp"]
    assert row.prosecdef
    assert row.result == "TABLE(export_id uuid, tenant_id uuid)"
    assert (row.app, row.worker) == (False, True)
    assert not any(entry.startswith("=") for entry in row.acl.split(","))


@pytest.mark.usefixtures("world")
async def test_restricted_roles_cannot_do_the_export_sweeps_work_themselves(
    connection: AsyncConnection,
) -> None:
    # The request path (marketing_app) may not run the sweep or change an export after creating
    # it; the sweep (marketing_worker) may run it but never deletes a row or inserts one.
    statements = {
        "sweep": "SELECT * FROM analytics_exports_to_sweep(1)",
        "update": "UPDATE analytics_exports SET state = state",
        "insert": "INSERT INTO analytics_exports (id) VALUES (gen_random_uuid())",
        "delete": "DELETE FROM analytics_exports",
    }
    denied: dict[str, dict[str, bool]] = {}
    for role in ROLES:
        await as_role(connection, role)
        denied[role] = {name: await _denied(connection, sql) for name, sql in statements.items()}

    assert denied[APP_ROLE] == {"sweep": True, "update": True, "insert": False, "delete": True}
    assert denied[WORKER_ROLE] == {"sweep": False, "update": False, "insert": True, "delete": True}


async def test_worker_updates_only_the_queue_columns_of_bundles_and_sources(
    connection: AsyncConnection,
) -> None:
    # Column-level UPDATE: the worker moves work through its queue and changes nothing else (not
    # the rules, the approver or the version).
    lease = {"available_at", "leased_until", "lease_owner", "attempts", "failed_attempts"}
    expected = {
        "policy_bundles": {"lifecycle_state", "updated_at", "last_error_code", *lease},
        "policy_sources": {
            "extraction_state",
            "extraction_error_code",
            "extracted_at",
            "page_count",
            *lease,
        },
    }
    granted: dict[str, set[str]] = {}
    for table in expected:
        rows = await connection.scalars(
            text(
                "SELECT a.attname FROM pg_attribute AS a WHERE a.attrelid = CAST(:t AS regclass)"
                " AND a.attnum > 0 AND NOT a.attisdropped"
                " AND has_column_privilege('marketing_worker', a.attrelid, a.attnum, 'UPDATE')"
            ),
            {"t": table},
        )
        granted[table] = set(rows.all())

    assert granted == expected


@pytest.mark.usefixtures("job_in_a")
async def test_lease_batch_is_clamped_to_1_through_50(
    connection: AsyncConnection, world: World
) -> None:
    await _bind(connection, world.a.tenant_id)
    # 60 due job.run events in all (the job's own plus 59 copies).
    await connection.execute(
        text(
            "INSERT INTO outbox_events (id, tenant_id, job_id, event_type, payload, attempts)"
            " SELECT gen_random_uuid(), o.tenant_id, o.job_id, o.event_type, o.payload, 0"
            " FROM outbox_events AS o, generate_series(1, 59)"
        )
    )
    await as_role(connection, WORKER_ROLE)
    lease = "SELECT count(*) FROM lease_outbox_events('probe', :batch, 60, ARRAY['job.run'])"

    too_many = await connection.scalar(text(lease), {"batch": 500})
    none = await connection.scalar(text(lease), {"batch": 0})

    assert (too_many, none) == (50, 1)


async def test_every_table_the_worker_touches_for_a_check_forces_tenant_isolation(
    connection: AsyncConnection,
) -> None:
    tables = [*CHECK_INPUT_TABLES, "context_manifests", "validation_runs"]
    unprotected = (
        await connection.scalars(
            text(
                "SELECT c.relname FROM pg_class AS c WHERE c.relname = ANY(:tables)"
                " AND NOT (c.relrowsecurity AND c.relforcerowsecurity AND EXISTS ("
                "SELECT 1 FROM pg_policies AS p WHERE p.tablename = c.relname"
                " AND p.policyname = 'tenant_isolation'))"
            ),
            {"tables": tables},
        )
    ).all()

    assert unprotected == []


@pytest.fixture
async def run_in_a(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    connection: AsyncConnection,
    sessions: Sessions,
) -> dict[str, Any]:
    # _creative also stores the brief validation run of tenant A, which the tests copy.
    await _creative(client, auth, world.a, sessions)
    row = (
        (
            await connection.execute(
                text(
                    "SELECT creative_id, creative_version, input_kind, state, input_hash,"
                    " policy_bundle_id, policy_bundle_version, study_snapshot_version"
                    " FROM validation_runs WHERE tenant_id = :a"
                ),
                {"a": world.a.tenant_id},
            )
        )
        .mappings()
        .one()
    )
    return dict(row)


async def _insert_run(connection: AsyncConnection, tenant_id: UUID, run: dict[str, Any]) -> None:
    await connection.execute(
        text(
            "INSERT INTO validation_runs (id, tenant_id, creative_id, creative_version,"
            " input_kind, state, input_hash, policy_bundle_id, policy_bundle_version,"
            " study_snapshot_version, result, created_by, judge_model_id, judge_attempts,"
            " reuse_key) VALUES (gen_random_uuid(), :tenant_id, :creative_id,"
            " :creative_version, :input_kind, :state, :input_hash, :policy_bundle_id,"
            " :policy_bundle_version, :study_snapshot_version, '{}'::jsonb, 'worker-test',"
            " 'simulator:judge-v1', 1, repeat('a', 64))"
        ),
        {**run, "tenant_id": tenant_id},
    )


async def _count(connection: AsyncConnection, table: str, tenant_id: UUID) -> int:
    # The table is one of the constants above, never input.
    return int(
        await connection.scalar(
            text(f"SELECT count(*) FROM {table} WHERE tenant_id = :t"),  # noqa: S608
            {"t": tenant_id},
        )
        or 0
    )


async def test_worker_reads_runs_and_policy_rules_of_its_own_tenant_only(
    connection: AsyncConnection, world: World, run_in_a: dict[str, Any]
) -> None:
    await as_role(connection, WORKER_ROLE)
    seen: dict[str, dict[str, int]] = {}
    for name, tenant in (("own", world.a.tenant_id), ("other", world.b.tenant_id), ("none", None)):
        await _bind(connection, tenant)
        seen[name] = {
            table: await _count(connection, table, world.a.tenant_id)
            for table in ("validation_runs", "policy_rules")
        }

    assert seen["own"]["validation_runs"] == 1
    assert seen["own"]["policy_rules"] > 0
    assert seen["other"] == seen["none"] == {"validation_runs": 0, "policy_rules": 0}


async def test_worker_inserts_a_run_for_its_tenant_but_not_another(
    connection: AsyncConnection, world: World, run_in_a: dict[str, Any]
) -> None:
    await as_role(connection, WORKER_ROLE)
    await _bind(connection, world.a.tenant_id)
    await _insert_run(connection, world.a.tenant_id, run_in_a)

    assert await _count(connection, "validation_runs", world.a.tenant_id) == 2

    await _bind(connection, world.b.tenant_id)
    with pytest.raises(DBAPIError, match="row-level security"):
        async with connection.begin_nested():
            await _insert_run(connection, world.a.tenant_id, run_in_a)


@pytest.mark.parametrize(
    "statement",
    ["UPDATE validation_runs SET outcome = 'PASS'", "DELETE FROM validation_runs"],
)
async def test_worker_cannot_change_or_delete_a_stored_run(
    connection: AsyncConnection, world: World, run_in_a: dict[str, Any], statement: str
) -> None:
    await as_role(connection, WORKER_ROLE)
    await _bind(connection, world.a.tenant_id)

    with pytest.raises(DBAPIError, match="permission denied"):
        async with connection.begin_nested():
            await connection.execute(text(statement))
