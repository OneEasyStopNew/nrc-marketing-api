"""Upload cleanup job (NRC-3): expires abandoned uploads and deletes bytes nobody may keep.

Run once per schedule with `uv run python -m app.workers.cleanup [--dry-run]`. It connects as
marketing_worker. Defaults follow the development and staging retention agreed on 25 Nov 2026
(settings UPLOAD_*_RETENTION_SECONDS, STRAY_OBJECT_MIN_AGE_SECONDS); production refuses
UPLOAD_CLEANUP_MODE=delete until NRC confirms its retention policy.

What one run does, bounded by UPLOAD_CLEANUP_BATCH_SIZE and UPLOAD_CLEANUP_MAX_PAGES:

1. Uploads due for cleanup (upload_cleanup_candidates(), creative media only):
   - an unfinished upload whose last URL expired more than the pending retention ago becomes
     EXPIRED (UPLOAD_EXPIRED). The update is guarded on the state and the expiry, so a complete
     or a new URL that wins first keeps the upload;
   - an EXPIRED or REJECTED upload past its retention loses every version and delete marker of
     its object, deleted by version id. Its row, reason and timestamps stay. bytes_deleted_at is
     set only when a listing made after its upload URL expired finds nothing, so a PUT under a
     still-valid URL is caught on a later run.
   READY uploads, uploads in inspection and uploads under retention_hold are never touched; the
   state is read again under the upload's tenant right before deleting.
2. Strays under uploads/ and generated-images/ (nothing else is listed): an object version older
   than STRAY_OBJECT_MIN_AGE_SECONDS whose key no upload or asset of any tenant uses
   (storage_keys_referenced()), or, for a key whose READY upload or asset pins one version, any
   other version. References are checked again right before each delete.

dry_run deletes and changes nothing: it logs what it would delete and a summary. delete mode
writes one storage_cleanup_audit row per deleted version. Storage failures count
cleanup_attempts and are retried on the next run; at UPLOAD_CLEANUP_MAX_ATTEMPTS an error is
logged. Only one run at a time: a second one finds the lock taken and exits. Logs carry ids,
keys and version ids only: never contents or URLs.
"""

import argparse
import asyncio
import logging
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Final
from uuid import UUID, uuid4

from sqlalchemy import func, insert, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings, get_settings
from app.core.logging import configure_logging
from app.db.session import bind_tenant, create_engine, create_sessionmaker
from app.models import MediaUpload, StorageCleanupAudit
from app.models.enums import CleanupReason, UploadReasonCode, UploadState
from app.services.storage import CLEANUP_PREFIXES, ObjectStorage, ObjectVersion, StorageError
from app.services.uploads import reason_columns
from app.workers.common import WorkerConfigError, worker_database_url

logger = logging.getLogger(__name__)

# Held for the whole run, in a transaction of its own: a second run finds it taken and exits.
_SINGLE_RUN = text("SELECT pg_try_advisory_xact_lock(hashtextextended('upload-cleanup', 0))")
_CANDIDATES = text(
    "SELECT upload_id, tenant_id FROM upload_cleanup_candidates("
    ":batch, :pending, :malware, :rejected)"
)
_REFERENCED = text(
    "SELECT s3_key, s3_version_id, keep_all FROM storage_keys_referenced(:bucket, :keys)"
)
# States whose bytes the per-upload cleanup may delete; every other state keeps them.
_DELETABLE: Final = (UploadState.EXPIRED, UploadState.REJECTED)


class CleanupConfigError(WorkerConfigError):
    # The bucket can't be cleaned safely (not versioned): the run refuses to start.
    pass


@dataclass(slots=True)
class CleanupReport:
    run_id: UUID
    dry_run: bool
    # Uploads moved to EXPIRED (or, in a dry run, that would be).
    expired: int = 0
    deleted_versions: Counter[CleanupReason] = field(default_factory=Counter)
    deleted_bytes: Counter[CleanupReason] = field(default_factory=Counter)
    # Uploads confirmed to have no bytes left (bytes_deleted_at set).
    finished_uploads: int = 0
    failed: int = 0
    # A stray folder had more pages than UPLOAD_CLEANUP_MAX_PAGES; the rest waits for later runs.
    stray_scan_truncated: bool = False

    def count(self, reason: CleanupReason, versions: Sequence[ObjectVersion]) -> None:
        self.deleted_versions[reason] += len(versions)
        self.deleted_bytes[reason] += sum(v.size_bytes or 0 for v in versions)


@dataclass(frozen=True, slots=True)
class _Run:
    sessions: async_sessionmaker[AsyncSession]
    storage: ObjectStorage
    settings: Settings
    report: CleanupReport
    now: datetime


async def run_once(
    sessions: async_sessionmaker[AsyncSession],
    storage: ObjectStorage,
    settings: Settings,
    *,
    dry_run: bool,
    now: datetime | None = None,
) -> CleanupReport | None:
    """One bounded cleanup run. Returns None when another run holds the lock.

    now is the time strays are aged against (object timestamps come from storage); database
    retention uses the database clock.

    Raises:
        CleanupConfigError: the bucket is not versioned.
        StorageError: storage could not be reached to check the bucket.
    """
    if not await storage.versioning_enabled():
        raise CleanupConfigError(
            "The bucket does not have versioning enabled; the cleanup job only runs on a "
            "versioned bucket."
        )
    report = CleanupReport(run_id=uuid4(), dry_run=dry_run)
    run = _Run(sessions, storage, settings, report, now or datetime.now(UTC))
    async with sessions() as lock_db:
        if not await lock_db.scalar(_SINGLE_RUN):
            logger.info("upload cleanup skipped: another run is in progress")
            return None
        await _clean_uploads(run)
        for prefix in CLEANUP_PREFIXES:
            try:
                await _clean_strays(run, prefix)
            except StorageError:
                # The other folder and the summary still run; this one is scanned next time.
                report.failed += 1
                logger.warning("stray scan failed, retrying next run prefix=%s", prefix)
        # Ends the lock transaction (it holds nothing else), which releases the lock.
        await lock_db.commit()
    _log_summary(report)
    return report


# ---- Uploads


async def _clean_uploads(run: _Run) -> None:
    settings = run.settings
    async with run.sessions() as db:
        due = (
            await db.execute(
                _CANDIDATES,
                {
                    "batch": settings.upload_cleanup_batch_size,
                    "pending": settings.upload_pending_retention_seconds,
                    "malware": settings.upload_malware_retention_seconds,
                    "rejected": settings.upload_rejected_retention_seconds,
                },
            )
        ).all()
        await db.commit()
    for row in due:
        try:
            await _clean_upload(run, row.upload_id, row.tenant_id)
        except StorageError:
            await _failed(run, row.upload_id, row.tenant_id)
        except Exception:
            # Anything else is a bug: log it and go on with the next upload.
            run.report.failed += 1
            logger.exception(
                "upload cleanup failed upload=%s tenant=%s", row.upload_id, row.tenant_id
            )


async def _clean_upload(run: _Run, upload_id: UUID, tenant_id: UUID) -> None:
    async with run.sessions() as db:
        await bind_tenant(db, tenant_id)
        if await _expire(db, run, upload_id):
            run.report.expired += 1
        upload = await db.get(MediaUpload, upload_id, populate_existing=True)
        await db.commit()
    if upload is None or upload.retention_hold or upload.bytes_deleted_at is not None:
        return
    if run.report.dry_run and upload.state is UploadState.PENDING_UPLOAD:
        # It would have been expired above; report its bytes as that.
        reason = CleanupReason.UPLOAD_EXPIRED
    elif upload.state in _DELETABLE:
        reason = _reason(upload)
    else:
        return
    versions = await _versions_of(run.storage, upload.s3_key)
    if run.report.dry_run:
        _would_delete(run, reason, versions, upload=upload)
        return
    deleted = await _delete(run, reason, versions, tenant_id=tenant_id, upload_id=upload_id)
    if not deleted:
        raise StorageError
    await _finish_if_gone(run, upload)


async def _expire(db: AsyncSession, run: _Run, upload_id: UUID) -> bool:
    if run.report.dry_run:
        upload = await db.get(MediaUpload, upload_id)
        return upload is not None and upload.state is UploadState.PENDING_UPLOAD
    expired = await db.scalar(
        update(MediaUpload)
        .where(
            MediaUpload.id == upload_id,
            MediaUpload.state == UploadState.PENDING_UPLOAD,
            MediaUpload.upload_url_expires_at
            + timedelta(seconds=run.settings.upload_pending_retention_seconds)
            <= func.clock_timestamp(),
        )
        .values(
            state=UploadState.EXPIRED,
            updated_at=func.now(),
            **reason_columns(UploadReasonCode.UPLOAD_EXPIRED),
        )
        .returning(MediaUpload.id)
        .execution_options(synchronize_session=False)
    )
    if expired is not None:
        logger.info("upload expired upload=%s run=%s", upload_id, run.report.run_id)
    return expired is not None


def _reason(upload: MediaUpload) -> CleanupReason:
    if upload.state is UploadState.EXPIRED:
        return CleanupReason.UPLOAD_EXPIRED
    if upload.reason_code == UploadReasonCode.MALWARE_DETECTED:
        return CleanupReason.MALWARE_REJECTED
    return CleanupReason.REJECTED_RETENTION


async def _versions_of(storage: ObjectStorage, key: str) -> list[ObjectVersion]:
    # Every version and delete marker of exactly this key (a prefix listing can match longer
    # keys that start with it).
    found: list[ObjectVersion] = []
    key_marker: str | None = None
    version_marker: str | None = None
    while True:
        page = await storage.list_versions(
            key, key_marker=key_marker, version_marker=version_marker
        )
        found.extend(v for v in page.versions if v.key == key)
        if page.next_key_marker is None:
            return found
        key_marker, version_marker = page.next_key_marker, page.next_version_marker


async def _finish_if_gone(run: _Run, upload: MediaUpload) -> None:
    # Only a listing made after the upload URL expired proves no PUT can still add bytes.
    async with run.sessions() as db:
        await bind_tenant(db, upload.tenant_id)
        url_valid = await db.scalar(
            select(MediaUpload.upload_url_expires_at > func.clock_timestamp()).where(
                MediaUpload.id == upload.id
            )
        )
        await db.commit()
    if url_valid or await _versions_of(run.storage, upload.s3_key):
        return
    async with run.sessions() as db:
        await bind_tenant(db, upload.tenant_id)
        finished = await db.scalar(
            update(MediaUpload)
            .where(
                MediaUpload.id == upload.id,
                MediaUpload.state.in_(_DELETABLE),
                MediaUpload.bytes_deleted_at.is_(None),
            )
            .values(bytes_deleted_at=func.now(), updated_at=func.now())
            .returning(MediaUpload.id)
            .execution_options(synchronize_session=False)
        )
        await db.commit()
    if finished is not None:
        run.report.finished_uploads += 1


async def _failed(run: _Run, upload_id: UUID, tenant_id: UUID) -> None:
    run.report.failed += 1
    async with run.sessions() as db:
        await bind_tenant(db, tenant_id)
        attempts = await db.scalar(
            update(MediaUpload)
            .where(MediaUpload.id == upload_id)
            .values(cleanup_attempts=MediaUpload.cleanup_attempts + 1)
            .returning(MediaUpload.cleanup_attempts)
            .execution_options(synchronize_session=False)
        )
        await db.commit()
    if attempts is not None and attempts >= run.settings.upload_cleanup_max_attempts:
        logger.error(
            "upload cleanup keeps failing upload=%s tenant=%s attempts=%s",
            upload_id,
            tenant_id,
            attempts,
        )
    else:
        logger.warning(
            "upload cleanup failed, retrying next run upload=%s tenant=%s attempts=%s",
            upload_id,
            tenant_id,
            attempts,
        )


# ---- Strays


async def _clean_strays(run: _Run, prefix: str) -> None:
    oldest_allowed = run.now - timedelta(seconds=run.settings.stray_object_min_age_seconds)
    key_marker: str | None = None
    version_marker: str | None = None
    for _ in range(run.settings.upload_cleanup_max_pages):
        page = await run.storage.list_versions(
            prefix, key_marker=key_marker, version_marker=version_marker
        )
        old = [v for v in page.versions if v.last_modified <= oldest_allowed]
        if old:
            await _clean_stray_versions(run, old)
        if page.next_key_marker is None:
            return
        key_marker, version_marker = page.next_key_marker, page.next_version_marker
    run.report.stray_scan_truncated = True
    logger.warning(
        "stray scan stopped at the page limit prefix=%s pages=%s",
        prefix,
        run.settings.upload_cleanup_max_pages,
    )


async def _referenced(run: _Run, keys: set[str]) -> dict[str, set[str | None]]:
    # Key -> pinned versions it must keep; None in the set means keep every version.
    async with run.sessions() as db:
        rows = (
            await db.execute(_REFERENCED, {"bucket": run.storage.bucket, "keys": sorted(keys)})
        ).all()
        await db.commit()
    kept: dict[str, set[str | None]] = {}
    for row in rows:
        kept.setdefault(row.s3_key, set()).add(None if row.keep_all else row.s3_version_id)
    return kept


def _strays(
    versions: Sequence[ObjectVersion], kept: dict[str, set[str | None]]
) -> list[tuple[CleanupReason, ObjectVersion]]:
    found: list[tuple[CleanupReason, ObjectVersion]] = []
    for version in versions:
        pinned = kept.get(version.key)
        if pinned is None:
            found.append((CleanupReason.STRAY_OBJECT, version))
        elif None not in pinned and version.version_id not in pinned:
            found.append((CleanupReason.STRAY_VERSION, version))
    return found


async def _clean_stray_versions(run: _Run, versions: Sequence[ObjectVersion]) -> None:
    keys = {v.key for v in versions}
    planned = _strays(versions, await _referenced(run, keys))
    if not planned:
        return
    if run.report.dry_run:
        for reason, version in planned:
            _would_delete(run, reason, [version])
        return
    # Checked again right before deleting: an upload or asset may have claimed a key meanwhile.
    confirmed = _strays([v for _, v in planned], await _referenced(run, keys))
    batch = run.settings.upload_cleanup_batch_size
    for reason in (CleanupReason.STRAY_OBJECT, CleanupReason.STRAY_VERSION):
        group = [v for r, v in confirmed if r is reason]
        for start in range(0, len(group), batch):
            try:
                await _delete(run, reason, group[start : start + batch])
            except StorageError:
                run.report.failed += 1
                logger.warning("stray delete failed, retrying next run reason=%s", reason.value)


# ---- Deleting, auditing and reporting


async def _delete(
    run: _Run,
    reason: CleanupReason,
    versions: Sequence[ObjectVersion],
    *,
    tenant_id: UUID | None = None,
    upload_id: UUID | None = None,
) -> bool:
    """Delete these versions by id and audit each deleted one. True when none failed.

    Storage and the database can't commit together: each deleted version is logged first, so
    if the audit insert then fails (or the process dies) the log still records the deletion.
    """
    failed = False
    batch = run.settings.upload_cleanup_batch_size
    for start in range(0, len(versions), batch):
        result = await run.storage.delete_versions(versions[start : start + batch])
        failed = failed or bool(result.failed)
        if not result.deleted:
            continue
        run.report.count(reason, result.deleted)
        for version in result.deleted:
            logger.info(
                "deleted object version reason=%s key=%s version=%s upload=%s tenant=%s run=%s",
                reason.value,
                version.key,
                version.version_id,
                upload_id,
                tenant_id,
                run.report.run_id,
            )
        async with run.sessions() as db:
            # A plain INSERT: the worker may insert audit rows but not read them back, so no
            # RETURNING (the ORM would fetch created_at).
            await db.execute(
                insert(StorageCleanupAudit),
                [
                    {
                        "id": uuid4(),
                        "run_id": run.report.run_id,
                        "tenant_id": tenant_id,
                        "upload_id": upload_id,
                        "bucket": run.storage.bucket,
                        "s3_key": version.key,
                        "s3_version_id": version.version_id,
                        "is_delete_marker": version.is_delete_marker,
                        "size_bytes": version.size_bytes,
                        "reason": reason,
                    }
                    for version in result.deleted
                ],
            )
            await db.commit()
    return not failed


def _would_delete(
    run: _Run,
    reason: CleanupReason,
    versions: Sequence[ObjectVersion],
    *,
    upload: MediaUpload | None = None,
) -> None:
    run.report.count(reason, versions)
    for version in versions:
        logger.info(
            "would delete object version reason=%s key=%s version=%s size=%s upload=%s "
            "tenant=%s run=%s",
            reason.value,
            version.key,
            version.version_id,
            version.size_bytes,
            upload.id if upload else None,
            upload.tenant_id if upload else None,
            run.report.run_id,
        )


def _log_summary(report: CleanupReport) -> None:
    per_reason = " ".join(
        f"{reason.value}={report.deleted_versions[reason]}/{report.deleted_bytes[reason]}B"
        for reason in CleanupReason
    )
    logger.info(
        "upload cleanup finished run=%s dry_run=%s expired=%s finished_uploads=%s failed=%s "
        "stray_scan_truncated=%s %s",
        report.run_id,
        report.dry_run,
        report.expired,
        report.finished_uploads,
        report.failed,
        report.stray_scan_truncated,
        per_reason,
    )


# ---- Entry point


async def _main(settings: Settings, *, dry_run: bool) -> None:
    if not settings.aws_s3_bucket:
        raise WorkerConfigError("AWS_S3_BUCKET is missing (uploads live in object storage).")
    engine = create_engine(settings, worker_database_url())
    try:
        await run_once(
            create_sessionmaker(engine), ObjectStorage(settings), settings, dry_run=dry_run
        )
    finally:
        await engine.dispose()


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Run the upload cleanup job once.")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Report what would be deleted and change nothing, whatever UPLOAD_CLEANUP_MODE is.",
    )
    args = parser.parse_args(argv)
    settings = get_settings()
    configure_logging(settings.log_level)
    dry_run = args.dry_run or settings.upload_cleanup_mode == "dry_run"
    try:
        asyncio.run(_main(settings, dry_run=dry_run))
    except WorkerConfigError as error:
        logger.error("upload cleanup refused to start: %s", error)
        raise SystemExit(1) from error


if __name__ == "__main__":
    main()
