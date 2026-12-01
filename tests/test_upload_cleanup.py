"""The upload cleanup job (NRC-3) against Postgres and the local SeaweedFS.

Each test gets its own versioned bucket, so the stray scan never sees objects that other tests or
other checkouts keep in the shared test bucket. Rows are inserted as the owner; the job runs as
marketing_worker on the test's connection (rolled back afterwards).
"""

import json
import logging
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import boto3
import httpx
import pytest
from botocore.config import Config as BotoConfig
from sqlalchemy import Row, text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.core.config import Settings, get_settings
from app.models.enums import CleanupReason, UploadState
from app.services.storage import ObjectStorage, StorageError
from app.workers import cleanup
from app.workers.cleanup import CleanupConfigError
from tests.conftest import (
    ENDPOINT,
    AuthHeaders,
    SeededTenant,
    Sessions,
    World,
    as_role,
    needs_seaweedfs,
)

pytestmark = needs_seaweedfs

CHECKSUM = "0" * 64
HOUR = timedelta(hours=1)
DAY = timedelta(days=1)


@pytest.fixture(autouse=True)
def local_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    # Local-only values that open the SeaweedFS container, not AWS.
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "localdev")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "localdev-password")
    monkeypatch.delenv("AWS_PROFILE", raising=False)


def _raw() -> Any:
    return boto3.client(
        "s3",
        endpoint_url=ENDPOINT,
        region_name="us-east-1",
        config=BotoConfig(s3={"addressing_style": "path"}),
    )


def _empty_and_remove(bucket: str) -> None:
    raw = _raw()
    listed = raw.list_object_versions(Bucket=bucket)
    objects = [
        {"Key": item["Key"], "VersionId": item["VersionId"]}
        for item in listed.get("Versions", []) + listed.get("DeleteMarkers", [])
    ]
    if objects:
        raw.delete_objects(Bucket=bucket, Delete={"Objects": objects})
    raw.delete_bucket(Bucket=bucket)


@pytest.fixture
def bucket(local_credentials: None) -> Iterator[str]:
    name = f"nrc-test-cleanup-{uuid4().hex[:12]}"
    raw = _raw()
    raw.create_bucket(Bucket=name)
    raw.put_bucket_versioning(Bucket=name, VersioningConfiguration={"Status": "Enabled"})
    yield name
    _empty_and_remove(name)


@pytest.fixture
def settings(bucket: str) -> Settings:
    return get_settings().model_copy(
        update={
            "aws_s3_bucket": bucket,
            "aws_endpoint_url_s3": ENDPOINT,
            "s3_force_path_style": True,
            "aws_profile": None,
        }
    )


@pytest.fixture
def storage(settings: Settings) -> ObjectStorage:
    return ObjectStorage(settings)


def _put(bucket: str, key: str, body: bytes = b"synthetic") -> str:
    version: str = _raw().put_object(Bucket=bucket, Key=key, Body=body)["VersionId"]
    return version


def _versions(bucket: str, key: str) -> list[str]:
    listed = _raw().list_object_versions(Bucket=bucket, Prefix=key)
    return sorted(
        item["VersionId"]
        for item in listed.get("Versions", []) + listed.get("DeleteMarkers", [])
        if item["Key"] == key
    )


async def _owner(
    connection: AsyncConnection,
    tenant_id: UUID | None,
    statement: str,
    params: dict[str, Any] | None = None,
) -> list[Row[Any]]:
    await connection.execute(text("RESET ROLE"))
    await connection.execute(
        text("SELECT set_config('app.tenant_id', :t, true)"),
        {"t": "" if tenant_id is None else str(tenant_id)},
    )
    result = await connection.execute(text(statement), params or {})
    return list(result.all()) if result.returns_rows else []


async def _upload(
    connection: AsyncConnection,
    tenant: SeededTenant,
    bucket: str,
    state: UploadState,
    *,
    url_expired_ago: timedelta = 2 * DAY,
    rejected_ago: timedelta | None = None,
    reason: str | None = None,
    hold: bool = False,
    pinned: str | None = None,
    folder: str = "uploads/2026/12",
) -> tuple[UUID, str]:
    upload_id = uuid4()
    key = f"{folder}/{upload_id}.png"
    await _owner(
        connection,
        tenant.tenant_id,
        "INSERT INTO media_uploads (id, tenant_id, study_id, purpose, state, name,"
        " declared_mime_type, declared_size_bytes, declared_checksum_sha256, bucket, s3_key,"
        " s3_version_id, upload_url_expires_at, identifiable_person, created_by, reason_code,"
        " reason_message, rejected_at, retention_hold)"
        " VALUES (:id, :tenant, :study, 'creative_media', :state, 'synthetic.png', 'image/png',"
        " 9, :checksum, :bucket, :key, :pinned, clock_timestamp() - CAST(:expired AS interval),"
        " 'no', 'creator-a', :reason, :reason,"
        " CASE WHEN CAST(:rejected AS interval) IS NULL THEN NULL"
        " ELSE clock_timestamp() - CAST(:rejected AS interval) END, :hold)",
        {
            "id": upload_id,
            "tenant": tenant.tenant_id,
            "study": tenant.study_id,
            "state": state.value,
            "checksum": CHECKSUM,
            "bucket": bucket,
            "key": key,
            "pinned": pinned,
            "expired": url_expired_ago,
            "reason": reason,
            "rejected": rejected_ago,
            "hold": hold,
        },
    )
    return upload_id, key


async def _row(connection: AsyncConnection, tenant: SeededTenant, upload_id: UUID) -> Row[Any]:
    rows = await _owner(
        connection,
        tenant.tenant_id,
        "SELECT state, reason_code, bytes_deleted_at, cleanup_attempts, updated_at"
        " FROM media_uploads WHERE id = :id",
        {"id": upload_id},
    )
    return rows[0]


async def _audit(connection: AsyncConnection, key: str) -> list[tuple[str, str, bool]]:
    rows = await _owner(
        connection,
        None,
        "SELECT reason, s3_version_id, is_delete_marker FROM storage_cleanup_audit"
        " WHERE s3_key = :k ORDER BY s3_version_id",
        {"k": key},
    )
    return [(row.reason, row.s3_version_id, row.is_delete_marker) for row in rows]


async def _run(
    sessions: Sessions,
    storage: ObjectStorage,
    settings: Settings,
    *,
    dry_run: bool = False,
    now: datetime | None = None,
) -> cleanup.CleanupReport:
    report = await cleanup.run_once(sessions, storage, settings, dry_run=dry_run, now=now)
    assert report is not None
    return report


async def test_an_unfinished_upload_expires_after_its_retention_and_its_bytes_go(
    connection: AsyncConnection,
    world: World,
    bucket: str,
    sessions: Sessions,
    storage: ObjectStorage,
    settings: Settings,
) -> None:
    upload_id, key = await _upload(
        connection, world.a, bucket, UploadState.PENDING_UPLOAD, url_expired_ago=25 * HOUR
    )
    # Two PUTs under the link and a delete marker: every version and marker must go.
    _put(bucket, key, b"first")
    _put(bucket, key, b"second")
    _raw().delete_object(Bucket=bucket, Key=key)
    before = _versions(bucket, key)

    report = await _run(sessions, storage, settings)

    row = await _row(connection, world.a, upload_id)
    assert (row.state, row.reason_code) == ("EXPIRED", "UPLOAD_EXPIRED")
    assert row.bytes_deleted_at is not None
    assert _versions(bucket, key) == []
    audit = await _audit(connection, key)
    assert sorted(version for _, version, _ in audit) == before
    assert {reason for reason, _, _ in audit} == {CleanupReason.UPLOAD_EXPIRED.value}
    assert sum(marker for _, _, marker in audit) == 1
    assert report.expired == 1
    assert report.deleted_versions[CleanupReason.UPLOAD_EXPIRED] == 3
    assert report.finished_uploads == 1
    assert report.deleted_bytes[CleanupReason.UPLOAD_EXPIRED] == len(b"first") + len(b"second")


async def test_an_unfinished_upload_within_its_retention_is_kept(
    connection: AsyncConnection,
    world: World,
    bucket: str,
    sessions: Sessions,
    storage: ObjectStorage,
    settings: Settings,
) -> None:
    upload_id, key = await _upload(
        connection, world.a, bucket, UploadState.PENDING_UPLOAD, url_expired_ago=23 * HOUR
    )
    _put(bucket, key)

    report = await _run(sessions, storage, settings)

    assert (await _row(connection, world.a, upload_id)).state == "PENDING_UPLOAD"
    assert len(_versions(bucket, key)) == 1
    assert report.expired == 0


async def test_malware_bytes_go_at_once_and_are_rechecked_after_the_link_expires(
    connection: AsyncConnection,
    world: World,
    bucket: str,
    sessions: Sessions,
    storage: ObjectStorage,
    settings: Settings,
) -> None:
    # Rejected while its upload link is still valid: a PUT may still land after the delete.
    upload_id, key = await _upload(
        connection,
        world.a,
        bucket,
        UploadState.REJECTED,
        url_expired_ago=-10 * timedelta(minutes=1),
        rejected_ago=timedelta(seconds=1),
        reason="MALWARE_DETECTED",
    )
    _put(bucket, key, b"flagged")

    await _run(sessions, storage, settings)

    assert _versions(bucket, key) == []
    assert (await _row(connection, world.a, upload_id)).bytes_deleted_at is None
    # A late PUT under the still-valid link puts the bytes back.
    _put(bucket, key, b"flagged-again")
    await _owner(
        connection,
        world.a.tenant_id,
        "UPDATE media_uploads SET upload_url_expires_at = clock_timestamp() - interval '1 second'"
        " WHERE id = :id",
        {"id": upload_id},
    )

    report = await _run(sessions, storage, settings)

    assert _versions(bucket, key) == []
    row = await _row(connection, world.a, upload_id)
    assert row.bytes_deleted_at is not None
    assert row.state == "REJECTED"
    assert report.deleted_versions[CleanupReason.MALWARE_REJECTED] == 1
    assert {reason for reason, _, _ in await _audit(connection, key)} == {
        CleanupReason.MALWARE_REJECTED.value
    }


@pytest.mark.parametrize(("rejected_ago", "deleted"), [(6 * DAY, False), (8 * DAY, True)])
async def test_other_rejected_files_are_kept_seven_days(
    connection: AsyncConnection,
    world: World,
    bucket: str,
    sessions: Sessions,
    storage: ObjectStorage,
    settings: Settings,
    rejected_ago: timedelta,
    deleted: bool,
) -> None:
    upload_id, key = await _upload(
        connection,
        world.a,
        bucket,
        UploadState.REJECTED,
        rejected_ago=rejected_ago,
        reason="TYPE_MISMATCH",
    )
    _put(bucket, key)

    await _run(sessions, storage, settings)

    assert (_versions(bucket, key) == []) is deleted
    row = await _row(connection, world.a, upload_id)
    assert (row.bytes_deleted_at is not None) is deleted
    assert (row.state, row.reason_code) == ("REJECTED", "TYPE_MISMATCH")


@pytest.mark.parametrize(
    ("state", "hold"),
    [
        (UploadState.READY, False),
        (UploadState.QUARANTINED, False),
        (UploadState.SCANNING, False),
        (UploadState.REJECTED, True),
    ],
)
async def test_ready_in_inspection_and_held_uploads_are_never_touched(
    connection: AsyncConnection,
    world: World,
    bucket: str,
    sessions: Sessions,
    storage: ObjectStorage,
    settings: Settings,
    state: UploadState,
    hold: bool,
) -> None:
    upload_id, key = await _upload(
        connection,
        world.a,
        bucket,
        state,
        url_expired_ago=30 * DAY,
        rejected_ago=30 * DAY if state is UploadState.REJECTED else None,
        reason="MALWARE_DETECTED" if state is UploadState.REJECTED else None,
        hold=hold,
    )
    version = _put(bucket, key)
    before = await _row(connection, world.a, upload_id)

    await _run(sessions, storage, settings, now=datetime.now(UTC) + 365 * DAY)

    after = await _row(connection, world.a, upload_id)
    assert tuple(after) == tuple(before)
    assert _versions(bucket, key) == [version]


async def test_a_dry_run_reports_what_it_would_delete_and_changes_nothing(
    connection: AsyncConnection,
    world: World,
    bucket: str,
    sessions: Sessions,
    storage: ObjectStorage,
    settings: Settings,
    caplog: pytest.LogCaptureFixture,
) -> None:
    upload_id, key = await _upload(
        connection, world.a, bucket, UploadState.PENDING_UPLOAD, url_expired_ago=25 * HOUR
    )
    _put(bucket, key, b"pending")
    stray = f"uploads/2026/12/{uuid4()}.png"
    _put(bucket, stray)

    with caplog.at_level(logging.INFO, logger="app.workers.cleanup"):
        report = await _run(
            sessions, storage, settings, dry_run=True, now=datetime.now(UTC) + 8 * DAY
        )

    assert (await _row(connection, world.a, upload_id)).state == "PENDING_UPLOAD"
    assert len(_versions(bucket, key)) == 1
    assert len(_versions(bucket, stray)) == 1
    assert await _audit(connection, key) == []
    assert report.dry_run
    assert report.expired == 1
    assert report.deleted_versions[CleanupReason.UPLOAD_EXPIRED] == 1
    assert report.deleted_versions[CleanupReason.STRAY_OBJECT] == 1
    messages = [record.getMessage() for record in caplog.records]
    assert any("would delete" in m and str(upload_id) in m for m in messages)
    assert any("would delete" in m and stray in m for m in messages)
    assert any(m.startswith("upload cleanup finished") and "dry_run=True" in m for m in messages)
    assert not any("X-Amz" in m or "http" in m for m in messages)


async def test_a_second_run_finds_nothing_more_to_do(
    connection: AsyncConnection,
    world: World,
    bucket: str,
    sessions: Sessions,
    storage: ObjectStorage,
    settings: Settings,
) -> None:
    _, key = await _upload(
        connection, world.a, bucket, UploadState.PENDING_UPLOAD, url_expired_ago=25 * HOUR
    )
    _put(bucket, key)
    await _run(sessions, storage, settings)

    again = await _run(sessions, storage, settings)

    assert again.expired == 0
    assert sum(again.deleted_versions.values()) == 0
    assert len(await _audit(connection, key)) == 1


async def test_strays_go_only_when_old_and_unreferenced(
    connection: AsyncConnection,
    world: World,
    bucket: str,
    sessions: Sessions,
    storage: ObjectStorage,
    settings: Settings,
) -> None:
    # A READY upload pins one version; a later PUT left another under the same key.
    pinned = f"uploads/2026/12/{uuid4()}.png"
    kept_version = _put(bucket, pinned, b"pinned")
    extra_version = _put(bucket, pinned, b"extra!")
    await _upload(connection, world.a, bucket, UploadState.READY, pinned=kept_version)
    await _owner(
        connection,
        world.a.tenant_id,
        "UPDATE media_uploads SET s3_key = :k WHERE s3_version_id = :v",
        {"k": pinned, "v": kept_version},
    )
    # A pending upload pins nothing yet: everything under its key stays.
    _, pending = await _upload(
        connection, world.a, bucket, UploadState.PENDING_UPLOAD, url_expired_ago=-HOUR
    )
    _put(bucket, pending)
    _put(bucket, pending)
    # No row at all: a crash between the PUT and the commit, in either folder.
    orphan_upload = f"uploads/2026/12/{uuid4()}.png"
    orphan_generated = f"generated-images/2026/12/{uuid4()}.png"
    _put(bucket, orphan_upload, b"orphan")
    _put(bucket, orphan_generated, b"orphan")
    # Outside the cleanup folders: never listed, however old.
    policy = f"policies/2026/12/{uuid4()}.pdf"
    _put(bucket, policy)

    young = await _run(sessions, storage, settings, now=datetime.now(UTC) + 6 * DAY)
    assert sum(young.deleted_versions.values()) == 0

    report = await _run(sessions, storage, settings, now=datetime.now(UTC) + 8 * DAY)

    assert _versions(bucket, pinned) == [kept_version]
    assert await _audit(connection, pinned) == [
        (CleanupReason.STRAY_VERSION.value, extra_version, False)
    ]
    assert len(_versions(bucket, pending)) == 2
    assert _versions(bucket, orphan_upload) == []
    assert _versions(bucket, orphan_generated) == []
    assert len(_versions(bucket, policy)) == 1
    assert report.deleted_versions[CleanupReason.STRAY_OBJECT] == 2
    assert report.deleted_versions[CleanupReason.STRAY_VERSION] == 1


async def test_an_archived_or_generated_asset_is_kept_as_any_asset(
    connection: AsyncConnection,
    world: World,
    bucket: str,
    sessions: Sessions,
    storage: ObjectStorage,
    settings: Settings,
) -> None:
    upload_id, key = await _upload(connection, world.a, bucket, UploadState.READY)
    version = _put(bucket, key)
    await _owner(
        connection,
        world.a.tenant_id,
        "UPDATE media_uploads SET s3_version_id = :v WHERE id = :id",
        {"v": version, "id": upload_id},
    )
    await _owner(
        connection,
        world.a.tenant_id,
        "INSERT INTO assets (id, tenant_id, origin, upload_id, study_id, bucket, s3_key,"
        " s3_version_id, mime_type, width_px, height_px, size_bytes, checksum_sha256,"
        " created_by) SELECT id, tenant_id, 'uploaded', id, study_id, bucket, s3_key,"
        " s3_version_id, 'image/png', 1, 1, 9, :c, created_by FROM media_uploads WHERE id = :id",
        {"id": upload_id, "c": CHECKSUM},
    )
    await _owner(
        connection,
        world.a.tenant_id,
        "INSERT INTO asset_archive_events (id, tenant_id, asset_id, action, actor)"
        " VALUES (gen_random_uuid(), :t, :a, 'archived', 'creator-a')",
        {"t": world.a.tenant_id, "a": upload_id},
    )

    await _run(sessions, storage, settings, now=datetime.now(UTC) + 365 * DAY)

    assert _versions(bucket, key) == [version]


async def test_a_storage_failure_is_retried_on_the_next_run(
    connection: AsyncConnection,
    world: World,
    bucket: str,
    sessions: Sessions,
    storage: ObjectStorage,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    upload_id, key = await _upload(
        connection,
        world.a,
        bucket,
        UploadState.REJECTED,
        rejected_ago=timedelta(seconds=1),
        reason="MALWARE_DETECTED",
    )
    _put(bucket, key)
    one_attempt = settings.model_copy(update={"upload_cleanup_max_attempts": 1})
    real_delete = ObjectStorage.delete_versions

    async def failing(self: ObjectStorage, versions: Any) -> Any:
        raise StorageError

    monkeypatch.setattr(ObjectStorage, "delete_versions", failing)
    with caplog.at_level(logging.ERROR, logger="app.workers.cleanup"):
        report = await _run(sessions, storage, one_attempt)

    row = await _row(connection, world.a, upload_id)
    assert (row.cleanup_attempts, row.bytes_deleted_at) == (1, None)
    assert report.failed == 1
    assert any(
        "upload cleanup keeps failing" in r.getMessage() and str(upload_id) in r.getMessage()
        for r in caplog.records
    )

    monkeypatch.setattr(ObjectStorage, "delete_versions", real_delete)
    await _run(sessions, storage, one_attempt)

    assert _versions(bucket, key) == []
    assert (await _row(connection, world.a, upload_id)).bytes_deleted_at is not None


async def test_an_unversioned_bucket_is_refused(
    sessions: Sessions, settings: Settings, local_credentials: None
) -> None:
    name = f"nrc-test-cleanup-{uuid4().hex[:12]}"
    _raw().create_bucket(Bucket=name)
    try:
        unversioned = ObjectStorage(settings.model_copy(update={"aws_s3_bucket": name}))
        with pytest.raises(CleanupConfigError, match="versioning"):
            await cleanup.run_once(sessions, unversioned, settings, dry_run=True)
    finally:
        _empty_and_remove(name)


async def test_the_worker_role_runs_the_job(connection: AsyncConnection) -> None:
    # The functions are the only way across tenants; the API role can't call them.
    await as_role(connection, "marketing_app")
    allowed = await connection.scalar(
        text(
            "SELECT has_function_privilege(current_user,"
            " 'upload_cleanup_candidates(integer, integer, integer, integer)', 'EXECUTE')"
        )
    )
    assert allowed is False


def _upload_example(name: str) -> dict[str, Any]:
    path = Path(__file__).resolve().parents[1] / "contracts" / "examples" / "uploads.json"
    body: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))[name]["body"]
    return body


async def test_an_expired_upload_reads_like_the_contract_example(
    connection: AsyncConnection,
    world: World,
    bucket: str,
    sessions: Sessions,
    storage: ObjectStorage,
    settings: Settings,
    client: httpx.AsyncClient,
    auth: AuthHeaders,
) -> None:
    upload_id, _ = await _upload(
        connection, world.a, bucket, UploadState.PENDING_UPLOAD, url_expired_ago=25 * HOUR
    )
    await _run(sessions, storage, settings)
    await connection.execute(text("SET LOCAL ROLE marketing_app"))

    response = await client.get(
        f"/v1/marketing/assets/uploads/{upload_id}", headers=auth("creator-a", world.a.tenant_id)
    )
    reissued = await client.post(
        f"/v1/marketing/assets/{upload_id}/upload-url",
        headers=auth("creator-a", world.a.tenant_id),
    )

    expected = _upload_example("upload_expired")
    body = response.json()
    assert list(body) == list(expected)
    assert (body["status"], body["reason"]) == (expected["status"], expected["reason"])
    assert reissued.status_code == 409
    assert reissued.json()["code"] == "UPLOAD_NOT_PENDING"
