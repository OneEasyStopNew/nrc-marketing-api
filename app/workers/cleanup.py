"""Upload cleanup job (NRC-3): expires abandoned uploads and deletes bytes nobody may keep.

Run once per schedule with `uv run python -m app.workers.cleanup [--dry-run]`. It connects as
marketing_worker. Defaults follow the development and staging retention agreed on 25 Nov 2026
(settings UPLOAD_*_RETENTION_SECONDS, STRAY_OBJECT_MIN_AGE_SECONDS); production refuses
UPLOAD_CLEANUP_MODE=delete until NRC confirms its retention policy.

What one run does, bounded by UPLOAD_CLEANUP_BATCH_SIZE and UPLOAD_CLEANUP_MAX_PAGES:

0. Deletion intents an earlier run left open (delete mode only): each is settled from what
   storage now holds, so a run that died after storage deleted still leaves an audit row.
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
   other version. References are checked again right before each delete. Each folder's
   position is saved after every page (storage_cleanup_cursors), so the next run continues where
   this one ran out of pages and starts over only after a full pass. A version storage
   refuses is logged by key and version id, counted in failed= and settled NOT_DELETED, but it
   never holds the scan: the position moves on, so later pages are always reached. The refused
   version is still in storage, so the next full pass lists it and tries again; with a page
   limit that is once per pass, and every attempt is logged and counted again.

dry_run deletes and changes nothing but its own scan position (kept apart from delete mode's):
it logs what it would delete and a summary. In delete mode every version is first committed as
a storage_cleanup_intents row, then deleted, then settled together with its
storage_cleanup_audit row. Storage failures count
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
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings, get_settings
from app.core.logging import configure_logging
from app.db.session import bind_tenant, create_engine, create_sessionmaker
from app.models import (
    MediaUpload,
    StorageCleanupAudit,
    StorageCleanupCursor,
    StorageCleanupIntent,
)
from app.models.enums import CleanupOutcome, CleanupReason, UploadReasonCode, UploadState
from app.services.storage import (
    CLEANUP_PREFIXES,
    DELETE_BATCH_MAX,
    ObjectStorage,
    ObjectVersion,
    StorageError,
)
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
# Versions per stray listing page (the S3 maximum). A module constant so a test can page by one.
STRAY_PAGE_SIZE: Final = DELETE_BATCH_MAX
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
    # A stray folder had more pages than UPLOAD_CLEANUP_MAX_PAGES; the next run continues it.
    stray_scan_truncated: bool = False
    # Open deletion intents from earlier runs that this run settled.
    reconciled: int = 0

    def count(self, reason: CleanupReason, sizes: Sequence[int | None]) -> None:
        self.deleted_versions[reason] += len(sizes)
        self.deleted_bytes[reason] += sum(size or 0 for size in sizes)


@dataclass(frozen=True, slots=True)
class _Intent:
    # One version the job means to delete (a storage_cleanup_intents row).
    id: UUID
    run_id: UUID
    tenant_id: UUID | None
    upload_id: UUID | None
    reason: CleanupReason
    s3_key: str
    s3_version_id: str
    is_delete_marker: bool
    size_bytes: int | None

    @classmethod
    def of(cls, row: StorageCleanupIntent) -> _Intent:
        return cls(
            id=row.id,
            run_id=row.run_id,
            tenant_id=row.tenant_id,
            upload_id=row.upload_id,
            reason=row.reason,
            s3_key=row.s3_key,
            s3_version_id=row.s3_version_id,
            is_delete_marker=row.is_delete_marker,
            size_bytes=row.size_bytes,
        )


def _columns(intent: _Intent) -> dict[str, object]:
    # The columns an intent and its audit row share.
    return {
        "id": intent.id,
        "run_id": intent.run_id,
        "tenant_id": intent.tenant_id,
        "upload_id": intent.upload_id,
        "reason": intent.reason,
        "s3_key": intent.s3_key,
        "s3_version_id": intent.s3_version_id,
        "is_delete_marker": intent.is_delete_marker,
        "size_bytes": intent.size_bytes,
    }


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
        if not dry_run:
            await _reconcile(run)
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
            # Anything else is a bug: log it and go on with the next upload. It counts as an
            # attempt too, so the candidate order puts it behind uploads that can be cleaned.
            logger.exception(
                "upload cleanup failed upload=%s tenant=%s", row.upload_id, row.tenant_id
            )
            await _failed(run, row.upload_id, row.tenant_id)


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
    refused = await _delete(run, reason, versions, tenant_id=tenant_id, upload_id=upload_id)
    if refused:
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
    key_marker, version_marker = await _load_cursor(run, prefix)
    resumed = key_marker is not None
    for page_number in range(run.settings.upload_cleanup_max_pages):
        try:
            page = await run.storage.list_versions(
                prefix,
                key_marker=key_marker,
                version_marker=version_marker,
                max_keys=STRAY_PAGE_SIZE,
            )
        except StorageError:
            if resumed and page_number == 0:
                # A saved position storage refuses must not stall the scan for good.
                await _save_cursor(run, prefix, None, None)
            raise
        old = [v for v in page.versions if v.last_modified <= oldest_allowed]
        if old:
            # A refusal is counted and logged inside; it does not hold the scan on this page.
            await _clean_stray_versions(run, old)
        key_marker, version_marker = page.next_key_marker, page.next_version_marker
        # Saved after every page, so a run that dies mid-scan still moves the next one on.
        await _save_cursor(run, prefix, key_marker, version_marker)
        if key_marker is None:
            return
    run.report.stray_scan_truncated = True
    logger.info(
        "stray scan paused at the page limit, continuing next run prefix=%s pages=%s",
        prefix,
        run.settings.upload_cleanup_max_pages,
    )


async def _load_cursor(run: _Run, prefix: str) -> tuple[str | None, str | None]:
    async with run.sessions() as db:
        row = (
            await db.execute(
                select(StorageCleanupCursor.key_marker, StorageCleanupCursor.version_marker).where(
                    StorageCleanupCursor.bucket == run.storage.bucket,
                    StorageCleanupCursor.prefix == prefix,
                    StorageCleanupCursor.dry_run == run.report.dry_run,
                )
            )
        ).one_or_none()
        await db.commit()
    return (row.key_marker, row.version_marker) if row else (None, None)


async def _save_cursor(
    run: _Run, prefix: str, key_marker: str | None, version_marker: str | None
) -> None:
    # Both None: the next run starts this folder from the beginning.
    statement = pg_insert(StorageCleanupCursor).values(
        bucket=run.storage.bucket,
        prefix=prefix,
        dry_run=run.report.dry_run,
        key_marker=key_marker,
        version_marker=version_marker,
    )
    async with run.sessions() as db:
        await db.execute(
            statement.on_conflict_do_update(
                index_elements=[
                    StorageCleanupCursor.bucket,
                    StorageCleanupCursor.prefix,
                    StorageCleanupCursor.dry_run,
                ],
                set_={
                    "key_marker": statement.excluded.key_marker,
                    "version_marker": statement.excluded.version_marker,
                    "updated_at": func.now(),
                },
            )
        )
        await db.commit()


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
    """Delete the strays among these versions; versions storage refuses are counted in failed."""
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
            chunk = group[start : start + batch]
            try:
                refused = await _delete(run, reason, chunk)
            except StorageError:
                # The whole call failed: nothing in it was deleted.
                refused = len(chunk)
                logger.warning("stray delete failed, retrying next run reason=%s", reason.value)
            run.report.failed += refused


# ---- Deleting, auditing and reporting


async def _delete(
    run: _Run,
    reason: CleanupReason,
    versions: Sequence[ObjectVersion],
    *,
    tenant_id: UUID | None = None,
    upload_id: UUID | None = None,
) -> int:
    """Delete these versions by id, each under a committed intent.

    Returns how many versions storage refused; each is logged by key and version id and stays
    retryable (its intent is settled NOT_DELETED).

    Storage and the database can't commit together, so the intents are committed before
    storage is called and settled (with their audit rows) after. If the process dies in
    between, or storage raises, the intents stay open and the next run settles them.

    Raises:
        StorageError: storage could not be reached; this batch's intents stay open.
    """
    refused = 0
    batch = run.settings.upload_cleanup_batch_size
    for start in range(0, len(versions), batch):
        chunk = versions[start : start + batch]
        intents = [
            _Intent(
                id=uuid4(),
                run_id=run.report.run_id,
                tenant_id=tenant_id,
                upload_id=upload_id,
                reason=reason,
                s3_key=version.key,
                s3_version_id=version.version_id,
                is_delete_marker=version.is_delete_marker,
                size_bytes=version.size_bytes,
            )
            for version in chunk
        ]
        await _record_intents(run, intents)
        result = await run.storage.delete_versions(chunk)
        refused += len(result.failed)
        for version in result.failed:
            logger.warning(
                "object version not deleted, retrying next run reason=%s key=%s version=%s "
                "upload=%s tenant=%s run=%s",
                reason.value,
                version.key,
                version.version_id,
                upload_id,
                tenant_id,
                run.report.run_id,
            )
        await _settle(run, intents, gone={(v.key, v.version_id) for v in result.deleted})
    return refused


async def _record_intents(run: _Run, intents: Sequence[_Intent]) -> None:
    async with run.sessions() as db:
        # Core INSERT without RETURNING, like the audit rows.
        await db.execute(
            insert(StorageCleanupIntent),
            [{**_columns(intent), "bucket": run.storage.bucket} for intent in intents],
        )
        await db.commit()


async def _settle(run: _Run, intents: Sequence[_Intent], *, gone: set[tuple[str, str]]) -> None:
    """Close these intents: DELETED (with an audit row) when storage no longer has the version.

    Idempotent: only intents still open are closed and audited, so a repeat changes nothing.
    """
    deleted = [i for i in intents if (i.s3_key, i.s3_version_id) in gone]
    kept = [i for i in intents if (i.s3_key, i.s3_version_id) not in gone]
    async with run.sessions() as db:
        closed = await _close(db, deleted, CleanupOutcome.DELETED)
        await _close(db, kept, CleanupOutcome.NOT_DELETED)
        audited = [i for i in deleted if i.id in closed]
        if audited:
            # A plain INSERT: the worker may insert audit rows but not read them back.
            await db.execute(
                insert(StorageCleanupAudit),
                [{**_columns(i), "id": uuid4(), "bucket": run.storage.bucket} for i in audited],
            )
        await db.commit()
    for intent in audited:
        run.report.count(intent.reason, [intent.size_bytes])
        logger.info(
            "deleted object version reason=%s key=%s version=%s upload=%s tenant=%s run=%s",
            intent.reason.value,
            intent.s3_key,
            intent.s3_version_id,
            intent.upload_id,
            intent.tenant_id,
            intent.run_id,
        )


async def _close(
    db: AsyncSession, intents: Sequence[_Intent], outcome: CleanupOutcome
) -> set[UUID]:
    if not intents:
        return set()
    closed = await db.scalars(
        update(StorageCleanupIntent)
        .where(
            StorageCleanupIntent.id.in_([i.id for i in intents]),
            StorageCleanupIntent.settled_at.is_(None),
        )
        .values(outcome=outcome, settled_at=func.now())
        .returning(StorageCleanupIntent.id)
        .execution_options(synchronize_session=False)
    )
    return set(closed)


async def _reconcile(run: _Run) -> None:
    # Intents an earlier run left open (it died between storage and the settle, or storage
    # failed): storage now says what happened. A version still there was not deleted; a later
    # run deletes it again if it is still due.
    async with run.sessions() as db:
        rows = (
            await db.scalars(
                select(StorageCleanupIntent)
                .where(
                    StorageCleanupIntent.bucket == run.storage.bucket,
                    StorageCleanupIntent.settled_at.is_(None),
                )
                .order_by(StorageCleanupIntent.created_at, StorageCleanupIntent.id)
                .limit(run.settings.upload_cleanup_batch_size)
            )
        ).all()
        await db.commit()
    by_key: dict[str, list[_Intent]] = {}
    for row in rows:
        by_key.setdefault(row.s3_key, []).append(_Intent.of(row))
    for key, intents in by_key.items():
        try:
            present = {v.version_id for v in await _versions_of(run.storage, key)}
        except StorageError:
            run.report.failed += 1
            logger.warning("open deletion intents not settled, retrying next run key=%s", key)
            continue
        gone = {(key, i.s3_version_id) for i in intents if i.s3_version_id not in present}
        await _settle(run, intents, gone=gone)
        run.report.reconciled += len(intents)


def _would_delete(
    run: _Run,
    reason: CleanupReason,
    versions: Sequence[ObjectVersion],
    *,
    upload: MediaUpload | None = None,
) -> None:
    run.report.count(reason, [v.size_bytes for v in versions])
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
        "reconciled=%s stray_scan_truncated=%s %s",
        report.run_id,
        report.dry_run,
        report.expired,
        report.finished_uploads,
        report.failed,
        report.reconciled,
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
