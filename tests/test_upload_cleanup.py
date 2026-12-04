"""The upload cleanup job (NRC-3) against Postgres and the local SeaweedFS.

Each test gets its own versioned bucket, so the stray scan never sees objects that other tests or
other checkouts keep in the shared test bucket. Rows are inserted as the owner; the job runs as
marketing_worker on the test's connection (rolled back afterwards).
"""

import json
import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy import Row, text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.core.config import Settings
from app.models.enums import CleanupReason, UploadState
from app.services.storage import DeletedVersions, ObjectStorage, StorageError
from app.workers import cleanup
from app.workers.cleanup import CleanupConfigError
from tests.conftest import (
    AuthHeaders,
    SeededTenant,
    Sessions,
    World,
    as_role,
    drop_test_bucket,
    needs_seaweedfs,
    object_versions,
    put_version,
    s3_test_client,
)

pytestmark = needs_seaweedfs

CHECKSUM = "0" * 64
HOUR = timedelta(hours=1)
DAY = timedelta(days=1)


@pytest.fixture
def bucket(cleanup_bucket: str) -> str:
    return cleanup_bucket


@pytest.fixture
def settings(cleanup_settings: Settings) -> Settings:
    return cleanup_settings


@pytest.fixture
def storage(cleanup_storage: ObjectStorage) -> ObjectStorage:
    return cleanup_storage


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
    ext: str = "png",
    mime: str = "image/png",
) -> tuple[UUID, str]:
    upload_id = uuid4()
    key = f"{folder}/{upload_id}.{ext}"
    await _owner(
        connection,
        tenant.tenant_id,
        "INSERT INTO media_uploads (id, tenant_id, study_id, purpose, state, name,"
        " declared_mime_type, declared_size_bytes, declared_checksum_sha256, bucket, s3_key,"
        " s3_version_id, upload_url_expires_at, identifiable_person, created_by, reason_code,"
        " reason_message, rejected_at, retention_hold)"
        " VALUES (:id, :tenant, :study, 'creative_media', :state, 'synthetic.png', :mime,"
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
            "mime": mime,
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
    put_version(bucket, key, b"first")
    put_version(bucket, key, b"second")
    s3_test_client().delete_object(Bucket=bucket, Key=key)
    before = object_versions(bucket, key)

    report = await _run(sessions, storage, settings)

    row = await _row(connection, world.a, upload_id)
    assert (row.state, row.reason_code) == ("EXPIRED", "UPLOAD_EXPIRED")
    assert row.bytes_deleted_at is not None
    assert object_versions(bucket, key) == []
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
    put_version(bucket, key)

    report = await _run(sessions, storage, settings)

    assert (await _row(connection, world.a, upload_id)).state == "PENDING_UPLOAD"
    assert len(object_versions(bucket, key)) == 1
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
    put_version(bucket, key, b"flagged")

    await _run(sessions, storage, settings)

    assert object_versions(bucket, key) == []
    assert (await _row(connection, world.a, upload_id)).bytes_deleted_at is None
    # A late PUT under the still-valid link puts the bytes back.
    put_version(bucket, key, b"flagged-again")
    await _owner(
        connection,
        world.a.tenant_id,
        "UPDATE media_uploads SET upload_url_expires_at = clock_timestamp() - interval '1 second'"
        " WHERE id = :id",
        {"id": upload_id},
    )

    report = await _run(sessions, storage, settings)

    assert object_versions(bucket, key) == []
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
    put_version(bucket, key)

    await _run(sessions, storage, settings)

    assert (object_versions(bucket, key) == []) is deleted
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
    version = put_version(bucket, key)
    before = await _row(connection, world.a, upload_id)

    await _run(sessions, storage, settings, now=datetime.now(UTC) + 365 * DAY)

    after = await _row(connection, world.a, upload_id)
    assert tuple(after) == tuple(before)
    assert object_versions(bucket, key) == [version]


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
    put_version(bucket, key, b"pending")
    stray = f"uploads/2026/12/{uuid4()}.png"
    put_version(bucket, stray)

    with caplog.at_level(logging.INFO, logger="app.workers.cleanup"):
        report = await _run(
            sessions, storage, settings, dry_run=True, now=datetime.now(UTC) + 8 * DAY
        )

    assert (await _row(connection, world.a, upload_id)).state == "PENDING_UPLOAD"
    assert len(object_versions(bucket, key)) == 1
    assert len(object_versions(bucket, stray)) == 1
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


async def test_an_upload_that_fails_for_another_reason_is_counted_and_goes_last(
    connection: AsyncConnection,
    world: World,
    bucket: str,
    sessions: Sessions,
    storage: ObjectStorage,
    settings: Settings,
) -> None:
    # A key outside the cleanup folders makes the storage guard raise ValueError, which is not a
    # StorageError: the failure must still count, or it keeps the front of every batch.
    broken, _ = await _upload(
        connection, world.a, bucket, UploadState.EXPIRED, folder="elsewhere/2026/12"
    )
    healthy, key = await _upload(connection, world.a, bucket, UploadState.EXPIRED)
    put_version(bucket, key)
    one_at_a_time = settings.model_copy(update={"upload_cleanup_batch_size": 1})

    first = await _run(sessions, storage, one_at_a_time)
    assert first.failed == 1
    assert (await _row(connection, world.a, broken)).cleanup_attempts == 1

    second = await _run(sessions, storage, one_at_a_time)

    # With one slot per run, the failed upload no longer takes it from the healthy one.
    assert (await _row(connection, world.a, healthy)).bytes_deleted_at is not None
    assert second.finished_uploads == 1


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
    put_version(bucket, key)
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
    kept_version = put_version(bucket, pinned, b"pinned")
    extra_version = put_version(bucket, pinned, b"extra!")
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
    put_version(bucket, pending)
    put_version(bucket, pending)
    # No row at all: a crash between the PUT and the commit, in either folder.
    orphan_upload = f"uploads/2026/12/{uuid4()}.png"
    orphan_generated = f"generated-images/2026/12/{uuid4()}.png"
    put_version(bucket, orphan_upload, b"orphan")
    put_version(bucket, orphan_generated, b"orphan")
    # Outside the cleanup folders: never listed, however old.
    policy = f"policies/2026/12/{uuid4()}.pdf"
    put_version(bucket, policy)

    young = await _run(sessions, storage, settings, now=datetime.now(UTC) + 6 * DAY)
    assert sum(young.deleted_versions.values()) == 0

    report = await _run(sessions, storage, settings, now=datetime.now(UTC) + 8 * DAY)

    assert object_versions(bucket, pinned) == [kept_version]
    assert await _audit(connection, pinned) == [
        (CleanupReason.STRAY_VERSION.value, extra_version, False)
    ]
    assert len(object_versions(bucket, pending)) == 2
    assert object_versions(bucket, orphan_upload) == []
    assert object_versions(bucket, orphan_generated) == []
    assert len(object_versions(bucket, policy)) == 1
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
    version = put_version(bucket, key)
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

    assert object_versions(bucket, key) == [version]


async def test_a_ready_video_keeps_its_pinned_version_and_loses_only_extra_versions(
    connection: AsyncConnection,
    world: World,
    bucket: str,
    sessions: Sessions,
    storage: ObjectStorage,
    settings: Settings,
) -> None:
    upload_id, key = await _upload(
        connection, world.a, bucket, UploadState.READY, ext="mp4", mime="video/mp4"
    )
    pinned = put_version(bucket, key, b"pinned")
    extra = put_version(bucket, key, b"extra!")
    await _owner(
        connection,
        world.a.tenant_id,
        "UPDATE media_uploads SET s3_version_id = :v WHERE id = :id",
        {"v": pinned, "id": upload_id},
    )
    await _owner(
        connection,
        world.a.tenant_id,
        "INSERT INTO assets (id, tenant_id, origin, upload_id, study_id, bucket, s3_key,"
        " s3_version_id, mime_type, width_px, height_px, size_bytes, checksum_sha256, created_by,"
        " duration_ms, frame_rate, container, video_codec, audio_codec, has_audio, inspector,"
        " inspector_version) SELECT id, tenant_id, 'uploaded', id, study_id, bucket, s3_key,"
        " s3_version_id, 'video/mp4', 320, 240, 9, :c, created_by, 2000, 30, 'mp4', 'h264',"
        " 'aac', true, 'ffprobe', 'synthetic' FROM media_uploads WHERE id = :id",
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

    assert object_versions(bucket, key) == [pinned]
    assert await _audit(connection, key) == [(CleanupReason.STRAY_VERSION.value, extra, False)]
    row = await _row(connection, world.a, upload_id)
    assert row.state == "READY"


async def test_a_rejected_video_loses_every_version_with_one_audit_row_each(
    connection: AsyncConnection,
    world: World,
    bucket: str,
    sessions: Sessions,
    storage: ObjectStorage,
    settings: Settings,
) -> None:
    upload_id, key = await _upload(
        connection,
        world.a,
        bucket,
        UploadState.REJECTED,
        rejected_ago=8 * DAY,
        reason="VIDEO_UNSUPPORTED_CODEC",
        ext="mp4",
        mime="video/mp4",
    )
    versions = sorted([put_version(bucket, key, b"one"), put_version(bucket, key, b"two")])

    await _run(sessions, storage, settings)

    assert object_versions(bucket, key) == []
    assert await _audit(connection, key) == [
        (CleanupReason.REJECTED_RETENTION.value, version, False) for version in versions
    ]
    row = await _row(connection, world.a, upload_id)
    assert row.bytes_deleted_at is not None
    assert (row.state, row.reason_code) == ("REJECTED", "VIDEO_UNSUPPORTED_CODEC")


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
    put_version(bucket, key)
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

    assert object_versions(bucket, key) == []
    assert (await _row(connection, world.a, upload_id)).bytes_deleted_at is not None


async def test_an_unversioned_bucket_is_refused(sessions: Sessions, settings: Settings) -> None:
    name = f"nrc-test-cleanup-{uuid4().hex[:12]}"
    s3_test_client().create_bucket(Bucket=name)
    try:
        unversioned = ObjectStorage(settings.model_copy(update={"aws_s3_bucket": name}))
        with pytest.raises(CleanupConfigError, match="versioning"):
            await cleanup.run_once(sessions, unversioned, settings, dry_run=True)
    finally:
        drop_test_bucket(name)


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


def _refuse_key(monkeypatch: pytest.MonkeyPatch, refused_key: str) -> None:
    # Storage deletes everything in a call except this key, which it reports as not deleted.
    real_delete = ObjectStorage.delete_versions

    async def refuses_one(self: ObjectStorage, versions: Any) -> DeletedVersions:
        done = await real_delete(self, [v for v in versions if v.key != refused_key])
        return DeletedVersions(
            deleted=done.deleted, failed=tuple(v for v in versions if v.key == refused_key)
        )

    monkeypatch.setattr(ObjectStorage, "delete_versions", refuses_one)


async def _intent_outcomes(connection: AsyncConnection, key: str) -> list[str | None]:
    rows = await _owner(
        connection,
        None,
        "SELECT outcome FROM storage_cleanup_intents WHERE s3_key = :k ORDER BY created_at",
        {"k": key},
    )
    return [row.outcome for row in rows]


async def test_a_refused_stray_version_is_reported_and_retried_without_a_second_audit(
    connection: AsyncConnection,
    bucket: str,
    sessions: Sessions,
    storage: ObjectStorage,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    deleted_key = f"uploads/2026/12/{uuid4()}.png"
    refused_key = f"uploads/2026/12/{uuid4()}.png"
    deleted_version = put_version(bucket, deleted_key)
    refused_version = put_version(bucket, refused_key)
    later = datetime.now(UTC) + 8 * DAY

    with monkeypatch.context() as patch, caplog.at_level(logging.WARNING, "app.workers.cleanup"):
        _refuse_key(patch, refused_key)
        mixed = await _run(sessions, storage, settings, now=later)

    assert mixed.failed == 1
    assert mixed.deleted_versions[CleanupReason.STRAY_OBJECT] == 1
    assert object_versions(bucket, deleted_key) == []
    assert object_versions(bucket, refused_key) == [refused_version]
    assert await _audit(connection, deleted_key) == [
        (CleanupReason.STRAY_OBJECT.value, deleted_version, False)
    ]
    assert await _audit(connection, refused_key) == []
    assert await _intent_outcomes(connection, deleted_key) == ["DELETED"]
    assert await _intent_outcomes(connection, refused_key) == ["NOT_DELETED"]
    # Visible: the log names the refused version, and only that one.
    refusals = [r.getMessage() for r in caplog.records if "not deleted" in r.getMessage()]
    assert any(refused_key in m and refused_version in m for m in refusals)
    assert not any(deleted_key in m for m in refusals)

    again = await _run(sessions, storage, settings, now=later)

    assert again.failed == 0
    assert object_versions(bucket, refused_key) == []
    assert await _intent_outcomes(connection, refused_key) == ["NOT_DELETED", "DELETED"]
    assert await _audit(connection, refused_key) == [
        (CleanupReason.STRAY_OBJECT.value, refused_version, False)
    ]
    # Exactly one audit row for the version that did go, however many runs follow.
    assert await _audit(connection, deleted_key) == [
        (CleanupReason.STRAY_OBJECT.value, deleted_version, False)
    ]


async def test_a_lasting_refusal_does_not_hold_the_scan_and_is_retried_on_the_next_pass(
    connection: AsyncConnection,
    bucket: str,
    sessions: Sessions,
    storage: ObjectStorage,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # One version per page and one page per run; three pages: the refused key, a middle one and a
    # later one.
    monkeypatch.setattr(cleanup, "STRAY_PAGE_SIZE", 1)
    one_page = settings.model_copy(update={"upload_cleanup_max_pages": 1})
    refused_key = f"uploads/2026/12/00000000-{uuid4()}.png"
    middle_key = f"uploads/2026/12/80000000-{uuid4()}.png"
    later_key = f"uploads/2026/12/ffffffff-{uuid4()}.png"
    refused_version = put_version(bucket, refused_key)
    middle_version = put_version(bucket, middle_key)
    later_version = put_version(bucket, later_key)
    later = datetime.now(UTC) + 8 * DAY

    with monkeypatch.context() as patch, caplog.at_level(logging.WARNING, "app.workers.cleanup"):
        _refuse_key(patch, refused_key)
        first = await _run(sessions, storage, one_page, now=later)
        # The refusal is reported, and the position moved past its page.
        assert first.failed == 1
        assert await _cursor(connection, bucket) == refused_key
        assert object_versions(bucket, middle_key) == [middle_version]

        second = await _run(sessions, storage, one_page, now=later)
        third = await _run(sessions, storage, one_page, now=later)
        # Later pages were reached and each version went exactly once.
        assert (second.failed, third.failed) == (0, 0)
        assert object_versions(bucket, middle_key) == []
        assert object_versions(bucket, later_key) == []
        assert await _cursor(connection, bucket) is None
        assert object_versions(bucket, refused_key) == [refused_version]

        # The refusal outlives a full pass: the next pass lists it again, still refused.
        fourth = await _run(sessions, storage, one_page, now=later)
        assert fourth.failed == 1
        assert await _intent_outcomes(connection, refused_key) == ["NOT_DELETED", "NOT_DELETED"]
        refusals = [r.getMessage() for r in caplog.records if "not deleted" in r.getMessage()]
        assert len([m for m in refusals if refused_key in m and refused_version in m]) == 2

    # Storage stops refusing: the pass after the next one reaches it and it goes, once.
    for _ in range(3):
        await _run(sessions, storage, one_page, now=later)

    assert object_versions(bucket, refused_key) == []
    assert await _audit(connection, refused_key) == [
        (CleanupReason.STRAY_OBJECT.value, refused_version, False)
    ]
    assert await _intent_outcomes(connection, refused_key) == [
        "NOT_DELETED",
        "NOT_DELETED",
        "DELETED",
    ]
    # Every other version still has exactly one audit row.
    assert await _audit(connection, middle_key) == [
        (CleanupReason.STRAY_OBJECT.value, middle_version, False)
    ]
    assert await _audit(connection, later_key) == [
        (CleanupReason.STRAY_OBJECT.value, later_version, False)
    ]


async def _cursor(connection: AsyncConnection, bucket: str) -> str | None:
    rows = await _owner(
        connection,
        None,
        "SELECT key_marker FROM storage_cleanup_cursors"
        " WHERE bucket = :b AND prefix = 'uploads/' AND NOT dry_run",
        {"b": bucket},
    )
    return rows[0].key_marker if rows else None


async def test_an_orphan_past_a_retained_first_page_is_reached_on_a_later_run(
    connection: AsyncConnection,
    world: World,
    bucket: str,
    sessions: Sessions,
    storage: ObjectStorage,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # One version per page and one page per run: the first page is a file that must stay.
    monkeypatch.setattr(cleanup, "STRAY_PAGE_SIZE", 1)
    one_page = settings.model_copy(update={"upload_cleanup_max_pages": 1})
    retained = f"uploads/2026/12/00000000-{uuid4()}.png"
    pinned = put_version(bucket, retained)
    upload_id, _ = await _upload(connection, world.a, bucket, UploadState.READY, pinned=pinned)
    await _owner(
        connection,
        world.a.tenant_id,
        "UPDATE media_uploads SET s3_key = :k WHERE id = :id",
        {"k": retained, "id": upload_id},
    )
    orphan = f"uploads/2026/12/ffffffff-{uuid4()}.png"
    orphan_version = put_version(bucket, orphan)
    later = datetime.now(UTC) + 8 * DAY

    first = await _run(sessions, storage, one_page, now=later)

    assert first.stray_scan_truncated
    assert object_versions(bucket, orphan) == [orphan_version]
    assert await _cursor(connection, bucket) == retained

    await _run(sessions, storage, one_page, now=later)

    assert object_versions(bucket, orphan) == []
    assert await _audit(connection, orphan) == [
        (CleanupReason.STRAY_OBJECT.value, orphan_version, False)
    ]
    # A full pass ended: the next run starts the folder from the beginning again.
    assert await _cursor(connection, bucket) is None
    assert object_versions(bucket, retained) == [pinned]


async def test_a_saved_position_storage_refuses_starts_the_folder_over(
    connection: AsyncConnection,
    bucket: str,
    sessions: Sessions,
    storage: ObjectStorage,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cleanup, "STRAY_PAGE_SIZE", 1)
    one_page = settings.model_copy(update={"upload_cleanup_max_pages": 1})
    for _ in range(2):
        put_version(bucket, f"uploads/2026/12/{uuid4()}.png")
    await _run(sessions, storage, one_page)
    assert await _cursor(connection, bucket) is not None
    real_list = ObjectStorage.list_versions

    async def refuses_markers(self: ObjectStorage, prefix: str, **kwargs: Any) -> Any:
        if kwargs.get("key_marker") is not None:
            raise StorageError
        return await real_list(self, prefix, **kwargs)

    monkeypatch.setattr(ObjectStorage, "list_versions", refuses_markers)
    report = await _run(sessions, storage, one_page)

    assert report.failed == 1
    assert await _cursor(connection, bucket) is None


async def test_a_failed_stray_listing_skips_that_folder_only(
    connection: AsyncConnection,
    bucket: str,
    sessions: Sessions,
    storage: ObjectStorage,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    orphan = f"generated-images/2026/12/{uuid4()}.png"
    put_version(bucket, orphan)
    real_list = ObjectStorage.list_versions

    async def uploads_unreachable(self: ObjectStorage, prefix: str, **kwargs: Any) -> Any:
        if prefix == "uploads/":
            raise StorageError
        return await real_list(self, prefix, **kwargs)

    monkeypatch.setattr(ObjectStorage, "list_versions", uploads_unreachable)
    with caplog.at_level(logging.INFO, logger="app.workers.cleanup"):
        report = await _run(sessions, storage, settings, now=datetime.now(UTC) + 8 * DAY)

    assert report.failed == 1
    assert object_versions(bucket, orphan) == []
    assert any(r.getMessage().startswith("upload cleanup finished") for r in caplog.records)
