# The upload cleanup job's database side (NRC-3): new media_uploads columns, the two
# cross-tenant functions and the deletion audit table. The job itself is tested in
# test_upload_cleanup.py.

from datetime import timedelta
from uuid import UUID, uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection

from app.models.enums import UploadState
from tests.conftest import APP_ROLE, WORKER_ROLE, SeededTenant, World, as_role

CANDIDATES = "upload_cleanup_candidates(integer, integer, integer, integer)"
REFERENCED = "storage_keys_referenced(text, text[])"
BUCKET = "synthetic-bucket"
CHECKSUM = "0" * 64
DAY = 86_400
WEEK = 7 * DAY


async def _bind(connection: AsyncConnection, tenant_id: UUID | None) -> None:
    await connection.execute(
        text("SELECT set_config('app.tenant_id', :t, true)"),
        {"t": "" if tenant_id is None else str(tenant_id)},
    )


async def _upload(
    connection: AsyncConnection,
    tenant: SeededTenant,
    state: UploadState,
    *,
    url_expired_ago: timedelta = timedelta(0),
    rejected_ago: timedelta | None = None,
    reason: str | None = None,
    hold: bool = False,
    bytes_deleted: bool = False,
    purpose: str = "creative_media",
) -> UUID:
    # As the owner under the tenant's binding (FORCE RLS applies to the owner too).
    upload_id = uuid4()
    await _bind(connection, tenant.tenant_id)
    await connection.execute(
        text(
            "INSERT INTO media_uploads (id, tenant_id, study_id, purpose, state, name,"
            " declared_mime_type, declared_size_bytes, declared_checksum_sha256, bucket, s3_key,"
            " upload_url_expires_at, identifiable_person, created_by, reason_code, rejected_at,"
            " retention_hold, bytes_deleted_at)"
            " VALUES (:id, :tenant, :study, :purpose, :state, 'synthetic.png',"
            " 'image/png', 1024, :checksum, :bucket, :key,"
            " clock_timestamp() - CAST(:expired AS interval), 'no', 'creator-a', :reason,"
            " CASE WHEN CAST(:rejected AS interval) IS NULL THEN NULL"
            " ELSE clock_timestamp() - CAST(:rejected AS interval) END,"
            " :hold, CASE WHEN :deleted THEN clock_timestamp() END)"
        ),
        {
            "id": upload_id,
            "tenant": tenant.tenant_id,
            # A policy source belongs to the tenant, not a study (NRC-4).
            "study": tenant.study_id if purpose == "creative_media" else None,
            "purpose": purpose,
            "state": state.value,
            "checksum": CHECKSUM,
            "bucket": BUCKET,
            "key": f"uploads/2026/12/{upload_id}.png",
            "expired": url_expired_ago,
            "rejected": rejected_ago,
            "reason": reason,
            "hold": hold,
            "deleted": bytes_deleted,
        },
    )
    return upload_id


async def _candidates(
    connection: AsyncConnection,
    *,
    batch: int = 50,
    pending: int = DAY,
    malware: int = 0,
    rejected: int = WEEK,
) -> set[UUID]:
    await as_role(connection, WORKER_ROLE)
    rows = (
        await connection.execute(
            text(
                "SELECT upload_id, tenant_id FROM"
                " upload_cleanup_candidates(:batch, :pending, :malware, :rejected)"
            ),
            {"batch": batch, "pending": pending, "malware": malware, "rejected": rejected},
        )
    ).all()
    await connection.execute(text("RESET ROLE"))
    return {row.upload_id for row in rows}


@pytest.mark.parametrize(
    ("name", "result"),
    [
        (CANDIDATES, "TABLE(upload_id uuid, tenant_id uuid)"),
        (REFERENCED, "TABLE(s3_key text, s3_version_id text, keep_all boolean)"),
    ],
)
async def test_cleanup_function_checklist(
    connection: AsyncConnection, name: str, result: str
) -> None:
    # Same review list as lease_media_uploads: fixed search_path, worker-only EXECUTE, ids out.
    row = (
        await connection.execute(
            text(
                "SELECT p.proconfig, p.prosecdef, pg_get_function_result(p.oid) AS result,"
                " has_function_privilege('marketing_app', p.oid, 'EXECUTE') AS app,"
                " has_function_privilege('marketing_worker', p.oid, 'EXECUTE') AS worker,"
                " coalesce(array_to_string(p.proacl, ','), '') AS acl"
                " FROM pg_proc AS p WHERE p.oid = CAST(:f AS regprocedure)"
            ),
            {"f": name},
        )
    ).one()

    assert row.proconfig == ["search_path=pg_catalog, public, pg_temp"]
    assert row.result == result
    assert (row.app, row.worker) == (False, True)
    assert not any(entry.startswith("=") for entry in row.acl.split(","))
    assert row.prosecdef


async def test_candidates_are_due_cleanups_across_tenants(
    connection: AsyncConnection, world: World
) -> None:
    hour = timedelta(hours=1)
    due = {
        # Unfinished: its last URL expired more than the pending retention ago.
        await _upload(connection, world.a, UploadState.PENDING_UPLOAD, url_expired_ago=25 * hour),
        # Already expired by an earlier run, bytes not yet confirmed gone.
        await _upload(connection, world.b, UploadState.EXPIRED, url_expired_ago=25 * hour),
        # Malware: no wait by default.
        await _upload(
            connection,
            world.a,
            UploadState.REJECTED,
            rejected_ago=timedelta(seconds=1),
            reason="MALWARE_DETECTED",
        ),
        # Other rejection, past its retention.
        await _upload(
            connection,
            world.b,
            UploadState.REJECTED,
            rejected_ago=8 * 24 * hour,
            reason="TYPE_MISMATCH",
        ),
    }
    not_due = {
        await _upload(connection, world.a, UploadState.PENDING_UPLOAD, url_expired_ago=23 * hour),
        await _upload(connection, world.a, UploadState.PENDING_UPLOAD, url_expired_ago=-hour),
        await _upload(
            connection,
            world.a,
            UploadState.REJECTED,
            rejected_ago=6 * 24 * hour,
            reason="TYPE_MISMATCH",
        ),
        await _upload(connection, world.a, UploadState.QUARANTINED, url_expired_ago=30 * hour),
        await _upload(connection, world.a, UploadState.SCANNING, url_expired_ago=30 * hour),
        await _upload(connection, world.a, UploadState.READY, url_expired_ago=30 * hour),
        await _upload(
            connection,
            world.a,
            UploadState.REJECTED,
            rejected_ago=30 * 24 * hour,
            reason="TYPE_MISMATCH",
            hold=True,
        ),
        await _upload(
            connection,
            world.a,
            UploadState.EXPIRED,
            url_expired_ago=30 * hour,
            bytes_deleted=True,
        ),
    }

    found = await _candidates(connection)

    assert found == due
    assert not found & not_due


async def test_policy_source_uploads_are_never_candidates(
    connection: AsyncConnection, world: World
) -> None:
    # Policy sources (NRC-4) live in their own bucket with their own retention; this job only
    # knows the media bucket, so even an old rejected one must not be picked up.
    hour = timedelta(hours=1)
    policy = {
        await _upload(
            connection,
            world.a,
            state,
            url_expired_ago=30 * 24 * hour,
            rejected_ago=30 * 24 * hour if state is UploadState.REJECTED else None,
            reason="MALWARE_DETECTED" if state is UploadState.REJECTED else None,
            purpose="policy_source",
        )
        for state in (UploadState.PENDING_UPLOAD, UploadState.EXPIRED, UploadState.REJECTED)
    }
    media = await _upload(
        connection, world.a, UploadState.PENDING_UPLOAD, url_expired_ago=30 * 24 * hour
    )

    found = await _candidates(connection)

    assert media in found
    assert not found & policy


async def test_a_rejection_without_rejected_at_counts_from_its_last_update(
    connection: AsyncConnection, world: World
) -> None:
    # Rows rejected before rejected_at existed have it NULL; nothing is backfilled.
    old = await _upload(
        connection, world.a, UploadState.REJECTED, rejected_ago=None, reason="TYPE_MISMATCH"
    )
    await _bind(connection, world.a.tenant_id)
    await connection.execute(
        text("UPDATE media_uploads SET updated_at = now() - interval '8 days' WHERE id = :id"),
        {"id": old},
    )

    assert await _candidates(connection) == {old}


async def test_candidates_are_bounded_and_retention_is_clamped(
    connection: AsyncConnection, world: World
) -> None:
    for _ in range(3):
        await _upload(
            connection,
            world.a,
            UploadState.REJECTED,
            rejected_ago=timedelta(seconds=1),
            reason="MALWARE_DETECTED",
        )

    assert len(await _candidates(connection, batch=2)) == 2
    assert len(await _candidates(connection, batch=0)) == 1
    # A negative retention is read as zero, never as "already due in the future".
    assert len(await _candidates(connection, malware=-WEEK)) == 3


async def test_referenced_keys_come_from_uploads_and_assets_in_every_tenant(
    connection: AsyncConnection, world: World
) -> None:
    pending = await _upload(connection, world.a, UploadState.PENDING_UPLOAD)
    ready = await _upload(connection, world.b, UploadState.READY)
    await _bind(connection, world.b.tenant_id)
    await connection.execute(
        text("UPDATE media_uploads SET s3_version_id = 'v-ready' WHERE id = :id"), {"id": ready}
    )
    await connection.execute(
        text(
            "INSERT INTO assets (id, tenant_id, origin, upload_id, study_id, bucket, s3_key,"
            " s3_version_id, mime_type, width_px, height_px, size_bytes, checksum_sha256,"
            " created_by) SELECT id, tenant_id, 'uploaded', id, study_id, bucket, s3_key,"
            " 'v-ready', 'image/png', 10, 10, 1024, :c, 'creator-b'"
            " FROM media_uploads WHERE id = :id"
        ),
        {"id": ready, "c": CHECKSUM},
    )
    keys = [f"uploads/2026/12/{pending}.png", f"uploads/2026/12/{ready}.png", "uploads/stray.png"]
    await as_role(connection, WORKER_ROLE)
    await _bind(connection, None)

    rows = (
        await connection.execute(
            text("SELECT s3_key, s3_version_id, keep_all FROM storage_keys_referenced(:b, :k)"),
            {"b": BUCKET, "k": keys},
        )
    ).all()
    other_bucket = (
        await connection.execute(
            text("SELECT count(*) FROM storage_keys_referenced('another-bucket', :k)"),
            {"k": keys},
        )
    ).scalar()

    # The pending upload pins no version yet: keep everything under its key.
    assert {(row.s3_key, row.s3_version_id, row.keep_all) for row in rows} == {
        (keys[0], None, True),
        (keys[1], "v-ready", False),
    }
    assert other_bucket == 0


async def _denied(connection: AsyncConnection, sql: str) -> bool:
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
async def test_the_deletion_audit_is_append_only_for_the_worker(
    connection: AsyncConnection,
) -> None:
    statements = {
        "select": "SELECT count(*) FROM storage_cleanup_audit",
        "insert": (
            "INSERT INTO storage_cleanup_audit (id, run_id, bucket, s3_key, s3_version_id,"
            " is_delete_marker, reason) VALUES (gen_random_uuid(), gen_random_uuid(),"
            " 'b', 'uploads/x.png', 'v1', false, 'STRAY_OBJECT')"
        ),
        "update": "UPDATE storage_cleanup_audit SET s3_key = s3_key",
        "delete": "DELETE FROM storage_cleanup_audit",
    }
    denied: dict[str, dict[str, bool]] = {}
    for role in (APP_ROLE, WORKER_ROLE):
        await as_role(connection, role)
        denied[role] = {name: await _denied(connection, sql) for name, sql in statements.items()}

    assert denied[APP_ROLE] == {"select": True, "insert": True, "update": True, "delete": True}
    assert denied[WORKER_ROLE] == {
        "select": True,
        "insert": False,
        "update": True,
        "delete": True,
    }


@pytest.mark.usefixtures("world")
async def test_deletion_intents_can_only_be_recorded_and_settled_by_the_worker(
    connection: AsyncConnection,
) -> None:
    statements = {
        "select": "SELECT count(*) FROM storage_cleanup_intents",
        "insert": (
            "INSERT INTO storage_cleanup_intents (id, run_id, bucket, s3_key, s3_version_id,"
            " is_delete_marker, reason) VALUES (gen_random_uuid(), gen_random_uuid(),"
            " 'b', 'uploads/x.png', 'v1', false, 'STRAY_OBJECT')"
        ),
        "settle": ("UPDATE storage_cleanup_intents SET outcome = 'DELETED', settled_at = now()"),
        "rewrite": "UPDATE storage_cleanup_intents SET s3_key = s3_key",
        "delete": "DELETE FROM storage_cleanup_intents",
    }
    denied: dict[str, dict[str, bool]] = {}
    for role in (APP_ROLE, WORKER_ROLE):
        await as_role(connection, role)
        denied[role] = {name: await _denied(connection, sql) for name, sql in statements.items()}

    assert all(denied[APP_ROLE].values())
    assert denied[WORKER_ROLE] == {
        "select": False,
        "insert": False,
        "settle": False,
        "rewrite": True,
        "delete": True,
    }


@pytest.mark.usefixtures("world")
async def test_stray_scan_cursors_belong_to_the_worker(connection: AsyncConnection) -> None:
    statements = {
        "select": "SELECT count(*) FROM storage_cleanup_cursors",
        "insert": (
            "INSERT INTO storage_cleanup_cursors (bucket, prefix, dry_run)"
            " VALUES ('b', 'uploads/', false)"
        ),
        "update": "UPDATE storage_cleanup_cursors SET key_marker = NULL",
        "delete": "DELETE FROM storage_cleanup_cursors",
    }
    denied: dict[str, dict[str, bool]] = {}
    for role in (APP_ROLE, WORKER_ROLE):
        await as_role(connection, role)
        denied[role] = {name: await _denied(connection, sql) for name, sql in statements.items()}

    assert all(denied[APP_ROLE].values())
    assert denied[WORKER_ROLE] == {
        "select": False,
        "insert": False,
        "update": False,
        "delete": True,
    }


async def test_new_upload_columns_default_to_no_hold_and_no_cleanup(
    connection: AsyncConnection, world: World
) -> None:
    upload_id = await _upload(connection, world.a, UploadState.PENDING_UPLOAD)
    await _bind(connection, world.a.tenant_id)
    await connection.execute(
        text("UPDATE media_uploads SET retention_hold = DEFAULT WHERE id = :id"), {"id": upload_id}
    )
    row = (
        await connection.execute(
            text(
                "SELECT retention_hold, cleanup_attempts, bytes_deleted_at, rejected_at"
                " FROM media_uploads WHERE id = :id"
            ),
            {"id": upload_id},
        )
    ).one()

    assert tuple(row) == (False, 0, None, None)
