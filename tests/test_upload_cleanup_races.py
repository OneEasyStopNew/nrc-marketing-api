"""The upload cleanup job racing the upload endpoints, on committed data (NRC-3).

Each side uses its own connections, as in production: the API through its routes, the job through
run_once as marketing_worker. Row locks only conflict across connections, so these are the tests
that show the guards hold.
"""

import asyncio
import hashlib
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from asgi_lifespan import LifespanManager
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPrivateKey
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.api.deps import get_optional_storage, get_signing_keys, get_storage
from app.core.config import Settings
from app.db.session import create_engine, create_sessionmaker
from app.main import create_app
from app.services.storage import ObjectStorage
from app.workers import cleanup
from tests.conftest import (
    AuthHeaders,
    IntegrationEnv,
    SeededTenant,
    StaticKeys,
    needs_seaweedfs,
    object_versions,
    put_version,
)

pytestmark = needs_seaweedfs

ASSETS = "/v1/marketing/assets"
BODY = b"synthetic-race"


@pytest.fixture
def bucket(cleanup_bucket: str) -> str:
    return cleanup_bucket


@pytest.fixture
def settings(cleanup_settings: Settings) -> Settings:
    return cleanup_settings


@pytest.fixture
def storage(cleanup_storage: ObjectStorage) -> ObjectStorage:
    return cleanup_storage


@pytest.fixture
async def worker_sessions(
    test_env: IntegrationEnv, settings: Settings
) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine = create_engine(settings, test_env.test_worker_database_url)
    try:
        yield create_sessionmaker(engine)
    finally:
        await engine.dispose()


@pytest.fixture
async def owner(test_env: IntegrationEnv, bucket: str) -> AsyncIterator[Any]:
    engine = create_async_engine(
        test_env.test_migration_database_url.get_secret_value(), poolclass=NullPool
    )

    async def execute(statement: str, **params: object) -> list[Any]:
        async with engine.begin() as conn:
            result = await conn.execute(text(statement), params)
            return list(result.all()) if result.returns_rows else []

    try:
        yield execute
    finally:
        # The job's own rows carry no tenant, so the tenant cleanup doesn't remove them.
        for table in (
            "storage_cleanup_audit",
            "storage_cleanup_intents",
            "storage_cleanup_cursors",
        ):
            await execute(f"DELETE FROM {table} WHERE bucket = :b", b=bucket)  # noqa: S608
        await engine.dispose()


def _app(signing_key: RSAPrivateKey, storage: ObjectStorage) -> FastAPI:
    app = create_app()
    app.dependency_overrides[get_signing_keys] = lambda: StaticKeys(signing_key)
    app.dependency_overrides[get_storage] = lambda: storage
    app.dependency_overrides[get_optional_storage] = lambda: storage
    return app


async def _pending(owner: Any, tenant: SeededTenant, bucket: str, *, sub: str) -> tuple[UUID, str]:
    # An upload whose link expired 25 hours ago, its file already in storage.
    upload_id = uuid4()
    key = f"uploads/2026/12/{upload_id}.png"
    await owner(
        "INSERT INTO media_uploads (id, tenant_id, study_id, purpose, state, name,"
        " declared_mime_type, declared_size_bytes, declared_checksum_sha256, bucket, s3_key,"
        " upload_url_expires_at, identifiable_person, created_by)"
        " VALUES (:id, :t, :s, 'creative_media', 'PENDING_UPLOAD', '[SYNTHETIC] photo.png',"
        " 'image/png', :size, :checksum, :bucket, :key, now() - interval '25 hours', 'no', :sub)",
        id=upload_id,
        t=tenant.tenant_id,
        s=tenant.study_id,
        size=len(BODY),
        checksum=hashlib.sha256(BODY).hexdigest(),
        bucket=bucket,
        key=key,
        sub=sub,
    )
    put_version(bucket, key, BODY)
    return upload_id, key


async def _state(owner: Any, upload_id: UUID) -> Any:
    rows = await owner(
        "SELECT state, upload_url_expires_at > now() AS link_valid, bytes_deleted_at"
        " FROM media_uploads WHERE id = :id",
        id=upload_id,
    )
    return rows[0]


async def test_complete_and_expiry_racing_never_split_an_upload(
    committed_tenant: SeededTenant,
    signing_key: RSAPrivateKey,
    owner: Any,
    bucket: str,
    storage: ObjectStorage,
    settings: Settings,
    worker_sessions: async_sessionmaker[AsyncSession],
) -> None:
    # Either the complete wins (the upload goes on to inspection with its file) or the expiry
    # does (the complete reports EXPIRED and the file is gone); never a mix.
    uploads = [await _pending(owner, committed_tenant, bucket, sub="creator-a") for _ in range(5)]
    headers = AuthHeaders(signing_key)("creator-a", committed_tenant.tenant_id)
    app = _app(signing_key, storage)

    async with (
        LifespanManager(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as http,
    ):
        _, responses = await asyncio.gather(
            cleanup.run_once(worker_sessions, storage, settings, dry_run=False),
            asyncio.gather(
                *(
                    http.post(f"{ASSETS}/{upload_id}/complete", headers=headers)
                    for upload_id, _ in uploads
                )
            ),
        )

    for (upload_id, key), response in zip(uploads, responses, strict=True):
        assert response.status_code == 202, response.text
        row = await _state(owner, upload_id)
        assert response.json()["status"] == row.state
        if row.state == "QUARANTINED":
            assert len(object_versions(bucket, key)) == 1
        else:
            assert row.state == "EXPIRED"
            assert object_versions(bucket, key) == []


async def test_a_new_link_and_expiry_racing_never_split_an_upload(
    committed_tenant: SeededTenant,
    signing_key: RSAPrivateKey,
    owner: Any,
    bucket: str,
    storage: ObjectStorage,
    settings: Settings,
    worker_sessions: async_sessionmaker[AsyncSession],
) -> None:
    uploads = [await _pending(owner, committed_tenant, bucket, sub="creator-a") for _ in range(5)]
    headers = AuthHeaders(signing_key)("creator-a", committed_tenant.tenant_id)
    app = _app(signing_key, storage)

    async with (
        LifespanManager(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as http,
    ):
        _, responses = await asyncio.gather(
            cleanup.run_once(worker_sessions, storage, settings, dry_run=False),
            asyncio.gather(
                *(
                    http.post(f"{ASSETS}/{upload_id}/upload-url", headers=headers)
                    for upload_id, _ in uploads
                )
            ),
        )

    for (upload_id, key), response in zip(uploads, responses, strict=True):
        row = await _state(owner, upload_id)
        if response.status_code == 200:
            # The new link won: still pending, with a valid link and its file.
            assert (row.state, row.link_valid) == ("PENDING_UPLOAD", True)
            assert len(object_versions(bucket, key)) == 1
        else:
            assert response.status_code == 409, response.text
            assert response.json()["details"] == {"status": "EXPIRED"}
            assert row.state == "EXPIRED"
            assert object_versions(bucket, key) == []


async def test_only_one_cleanup_runs_at_a_time(
    committed_tenant: SeededTenant,
    owner: Any,
    bucket: str,
    test_env: IntegrationEnv,
    storage: ObjectStorage,
    settings: Settings,
    worker_sessions: async_sessionmaker[AsyncSession],
) -> None:
    upload_id, key = await _pending(owner, committed_tenant, bucket, sub="creator-a")
    engine = create_async_engine(
        test_env.test_migration_database_url.get_secret_value(), poolclass=NullPool
    )
    try:
        async with engine.begin() as holder:
            # Another run holds the lock.
            await holder.execute(
                text("SELECT pg_advisory_xact_lock(hashtextextended('upload-cleanup', 0))")
            )
            skipped = await cleanup.run_once(worker_sessions, storage, settings, dry_run=False)
    finally:
        await engine.dispose()

    assert skipped is None
    assert (await _state(owner, upload_id)).state == "PENDING_UPLOAD"
    assert len(object_versions(bucket, key)) == 1
    report = await cleanup.run_once(worker_sessions, storage, settings, dry_run=False)
    assert report is not None
    assert (await _state(owner, upload_id)).state == "EXPIRED"


async def test_a_stray_claimed_between_the_check_and_the_delete_is_kept(
    committed_tenant: SeededTenant,
    owner: Any,
    bucket: str,
    storage: ObjectStorage,
    settings: Settings,
    worker_sessions: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stray = f"uploads/2026/12/{uuid4()}.png"
    version = put_version(bucket, stray, BODY)
    real_referenced = cleanup._referenced
    calls = 0

    async def claim_after_first_check(run: Any, keys: set[str]) -> Any:
        # An upload for this key commits right after the first check found it unreferenced.
        nonlocal calls
        calls += 1
        found = await real_referenced(run, keys)
        if calls == 1:
            await owner(
                "INSERT INTO media_uploads (id, tenant_id, study_id, purpose, state, name,"
                " declared_mime_type, declared_size_bytes, declared_checksum_sha256, bucket,"
                " s3_key, s3_version_id, upload_url_expires_at, identifiable_person, created_by)"
                " VALUES (gen_random_uuid(), :t, :s, 'creative_media', 'READY',"
                " '[SYNTHETIC] photo.png', 'image/png', 9, :c, :b, :k, :v, now(), 'no',"
                " 'creator-a')",
                t=committed_tenant.tenant_id,
                s=committed_tenant.study_id,
                c="0" * 64,
                b=bucket,
                k=stray,
                v=version,
            )
        return found

    monkeypatch.setattr(cleanup, "_referenced", claim_after_first_check)

    report = await cleanup.run_once(
        worker_sessions, storage, settings, dry_run=False, now=datetime.now(UTC) + timedelta(days=8)
    )

    assert report is not None
    assert calls == 2
    assert object_versions(bucket, stray) == [version]
    assert sum(report.deleted_versions.values()) == 0


class _ProcessLost(BaseException):
    # Stands for the worker process dying: nothing in the job catches it.
    pass


async def _intents(owner: Any, key: str) -> list[tuple[str | None, str]]:
    rows = await owner(
        "SELECT outcome, s3_version_id FROM storage_cleanup_intents WHERE s3_key = :k"
        " ORDER BY created_at",
        k=key,
    )
    return [(row.outcome, row.s3_version_id) for row in rows]


async def _audit(owner: Any, key: str) -> list[tuple[str, str]]:
    rows = await owner(
        "SELECT reason, s3_version_id FROM storage_cleanup_audit WHERE s3_key = :k", k=key
    )
    return [(row.reason, row.s3_version_id) for row in rows]


async def test_a_restart_after_storage_deleted_but_before_the_settle_keeps_the_audit(
    owner: Any,
    bucket: str,
    storage: ObjectStorage,
    settings: Settings,
    worker_sessions: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stray = f"uploads/2026/12/{uuid4()}.png"
    version = put_version(bucket, stray, BODY)
    later = datetime.now(UTC) + timedelta(days=8)
    real_delete = ObjectStorage.delete_versions

    async def deletes_then_dies(self: ObjectStorage, versions: Any) -> Any:
        await real_delete(self, versions)
        raise _ProcessLost("after storage delete")

    monkeypatch.setattr(ObjectStorage, "delete_versions", deletes_then_dies)
    with pytest.raises(_ProcessLost, match="after storage delete"):
        await cleanup.run_once(worker_sessions, storage, settings, dry_run=False, now=later)

    # Storage deleted it and nothing was settled: only the committed intent records it.
    assert object_versions(bucket, stray) == []
    assert await _audit(owner, stray) == []
    assert await _intents(owner, stray) == [(None, version)]

    monkeypatch.setattr(ObjectStorage, "delete_versions", real_delete)
    report = await cleanup.run_once(worker_sessions, storage, settings, dry_run=False, now=later)

    assert report is not None
    assert report.reconciled == 1
    assert await _audit(owner, stray) == [("STRAY_OBJECT", version)]
    assert await _intents(owner, stray) == [("DELETED", version)]
    again = await cleanup.run_once(worker_sessions, storage, settings, dry_run=False, now=later)
    assert again is not None
    assert again.reconciled == 0
    assert len(await _audit(owner, stray)) == 1


async def test_an_intent_whose_delete_never_ran_is_settled_and_retried(
    owner: Any,
    bucket: str,
    storage: ObjectStorage,
    settings: Settings,
    worker_sessions: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stray = f"uploads/2026/12/{uuid4()}.png"
    version = put_version(bucket, stray, BODY)
    later = datetime.now(UTC) + timedelta(days=8)
    real_delete = ObjectStorage.delete_versions

    async def dies_first(self: ObjectStorage, versions: Any) -> Any:
        raise _ProcessLost("before storage delete")

    monkeypatch.setattr(ObjectStorage, "delete_versions", dies_first)
    with pytest.raises(_ProcessLost, match="before storage delete"):
        await cleanup.run_once(worker_sessions, storage, settings, dry_run=False, now=later)
    monkeypatch.setattr(ObjectStorage, "delete_versions", real_delete)

    report = await cleanup.run_once(worker_sessions, storage, settings, dry_run=False, now=later)

    # Still in storage, so not deleted; the same run then deletes it under a new intent.
    assert report is not None
    assert report.reconciled == 1
    assert object_versions(bucket, stray) == []
    assert await _intents(owner, stray) == [("NOT_DELETED", version), ("DELETED", version)]
    assert await _audit(owner, stray) == [("STRAY_OBJECT", version)]
