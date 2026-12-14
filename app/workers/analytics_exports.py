"""Analytics exports on the workers (NRC-45): building the file, and the expiry sweep.

Building: the connector worker runs "analytics_export.run" outbox events through
AnalyticsExportHandler (registered in app.workers.connector). The session is bound to the
export's tenant, so RLS applies. The export moves queued -> running (committed, so the UI sees
it), the same aggregates as the read endpoints are computed under the scope fixed at request
time, the file is stored under its fixed key, and the export becomes ready with its expiry. A
redelivered event finds it ready and does nothing; a retried run overwrites the same key.

Sweep: run once per schedule with `uv run python -m app.workers.analytics_exports`. It connects
as marketing_worker, finds stored files past their expiry with analytics_exports_to_sweep()
(SECURITY DEFINER, ids only), marks a ready export expired, then deletes every version of its
file and records bytes_deleted_at. A storage failure leaves bytes_deleted_at empty, so the next
run tries again. Reads treat a ready export past its expiry as expired whether or not the sweep
has run.
"""

import argparse
import asyncio
import logging
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import timedelta
from typing import TYPE_CHECKING, Final, Protocol
from uuid import UUID

from sqlalchemy import Update, func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings, get_settings
from app.core.errors import AppError
from app.core.logging import configure_logging
from app.db.session import bind_tenant, create_engine, create_sessionmaker
from app.models import AnalyticsExport
from app.models.analytics_exports import EXPORT_FAILURE_CODE_MAX_CHARS, ExportState
from app.services.analytics.exports import CONTENT_TYPES, UNFINISHED, build_reports, render
from app.services.storage import (
    ObjectStorage,
    StorageError,
    StoredObject,
    analytics_export_key,
)
from app.workers.common import WorkerConfigError, backoff_seconds, worker_database_url

if TYPE_CHECKING:
    from app.workers.connector import LeasedEvent, Step

logger = logging.getLogger(__name__)

# failure_code values; shown to the UI.
STORAGE_UNAVAILABLE: Final = "STORAGE_UNAVAILABLE"
STORAGE_NOT_CONFIGURED: Final = "STORAGE_NOT_CONFIGURED"
_TO_SWEEP = text("SELECT export_id, tenant_id FROM analytics_exports_to_sweep(:batch)")
# Held for the whole sweep, in a transaction of its own: a second run finds it taken and exits.
_SINGLE_RUN = text(
    "SELECT pg_try_advisory_xact_lock(hashtextextended('analytics-export-sweep', 0))"
)


class ExportStore(Protocol):
    # What the worker needs of storage (ObjectStorage; tests may pass a failing fake).
    async def save_analytics_export(
        self, key: str, content: bytes, *, content_type: str
    ) -> StoredObject: ...

    async def delete_analytics_export(self, key: str) -> bool: ...


def _guarded(export_id: UUID, *states: ExportState) -> Update:
    # A finished export never changes again, whatever a late or duplicate run does.
    return (
        update(AnalyticsExport)
        .where(AnalyticsExport.id == export_id, AnalyticsExport.state.in_(states))
        .execution_options(synchronize_session=False)
    )


async def _fail(db: AsyncSession, export_id: UUID, code: str) -> None:
    # A stored leftover of the failed run (if any) expires now, so the sweep deletes it.
    await db.execute(
        _guarded(export_id, *UNFINISHED).values(
            state=ExportState.FAILED,
            failure_code=code[:EXPORT_FAILURE_CODE_MAX_CHARS],
            completed_at=func.now(),
            expires_at=func.now(),
            updated_at=func.now(),
        )
    )
    logger.warning("analytics export failed export=%s code=%s", export_id, code)


def _export_id(event: LeasedEvent) -> UUID | None:
    try:
        return UUID(str(event.payload["export_id"]))
    except KeyError, ValueError:
        return None


class AnalyticsExportHandler:
    # The EventHandler for "analytics_export.run" (registered in the connector). storage is None
    # when no bucket is configured: exports then fail at once instead of waiting forever.

    def __init__(self, storage: ExportStore | None) -> None:
        self._storage = storage

    async def handle(self, db: AsyncSession, event: LeasedEvent, step: Step) -> float | None:
        export_id = _export_id(event)
        if export_id is None:
            logger.error("analytics export event malformed event=%s", event.id)
            return None
        export = await db.scalar(
            select(AnalyticsExport)
            .where(AnalyticsExport.tenant_id == event.tenant_id, AnalyticsExport.id == export_id)
            .with_for_update()
        )
        if export is None or export.state not in UNFINISHED:
            # Gone, or a redelivery of an export that already finished.
            return None
        if self._storage is None:
            await _fail(db, export.id, STORAGE_NOT_CONFIGURED)
            return None
        return await self._run(db, export, self._storage, step)

    async def _run(
        self, db: AsyncSession, export: AnalyticsExport, storage: ExportStore, step: Step
    ) -> float | None:
        key = analytics_export_key(export.tenant_id, export.id, export.format.value)
        await step.heartbeat(db)
        # Committed before the slow part, so the UI shows running and the sweep knows the key.
        export.state = ExportState.RUNNING
        export.attempts += 1
        export.started_at = export.started_at or step.now
        export.s3_key = key
        export.updated_at = step.now
        attempts = export.attempts
        await db.commit()
        try:
            reports = await build_reports(db, export)
        except AppError as error:
            # The filters no longer resolve (e.g. the time zone left the database): final.
            await _fail(db, export.id, error.code)
            return None
        content = render(export, reports)
        await step.heartbeat(db)
        try:
            stored = await storage.save_analytics_export(
                key, content, content_type=CONTENT_TYPES[export.format]
            )
        except StorageError:
            if attempts >= step.settings.worker_event_max_attempts:
                await _fail(db, export.id, STORAGE_UNAVAILABLE)
                return None
            logger.warning("analytics export storage failed export=%s", export.id)
            return backoff_seconds(attempts, step.settings)
        await step.heartbeat(db)
        retention = timedelta(seconds=step.settings.analytics_export_retention_seconds)
        await db.execute(
            _guarded(export.id, ExportState.RUNNING).values(
                state=ExportState.READY,
                bucket=stored.bucket,
                s3_version_id=stored.version_id,
                size_bytes=stored.size_bytes,
                checksum_sha256=stored.checksum_sha256,
                completed_at=func.now(),
                expires_at=func.now() + retention,
                updated_at=func.now(),
                failure_code=None,
            )
        )
        logger.info("analytics export ready export=%s bytes=%s", export.id, stored.size_bytes)
        return None

    async def give_up(self, db: AsyncSession, event: LeasedEvent, code: str) -> None:
        export_id = _export_id(event)
        if export_id is not None:
            await _fail(db, export_id, code)


# ---- Expiry sweep


@dataclass(slots=True)
class SweepReport:
    expired: int = 0
    deleted: int = 0
    failed: int = 0


async def sweep(
    sessions: async_sessionmaker[AsyncSession], storage: ExportStore, settings: Settings
) -> SweepReport:
    # One pass over up to ANALYTICS_EXPORT_SWEEP_BATCH_SIZE files past their expiry.
    report = SweepReport()
    async with sessions() as lock_db:
        if not await lock_db.scalar(_SINGLE_RUN):
            logger.info("analytics export sweep already running; skipped")
            return report
        rows = (
            await lock_db.execute(_TO_SWEEP, {"batch": settings.analytics_export_sweep_batch_size})
        ).all()
        for row in rows:
            await _sweep_one(sessions, storage, row.export_id, row.tenant_id, report)
        await lock_db.commit()
    logger.info(
        "analytics export sweep expired=%s deleted=%s failed=%s",
        report.expired,
        report.deleted,
        report.failed,
    )
    return report


async def _sweep_one(
    sessions: async_sessionmaker[AsyncSession],
    storage: ExportStore,
    export_id: UUID,
    tenant_id: UUID,
    report: SweepReport,
) -> None:
    async with sessions() as db:
        await bind_tenant(db, tenant_id)
        # Expired first and committed: from here no link is handed out, even if deleting fails.
        expired = await db.scalar(
            _guarded(export_id, ExportState.READY)
            .where(AnalyticsExport.expires_at <= func.now())
            .values(state=ExportState.EXPIRED, updated_at=func.now())
            .returning(AnalyticsExport.id)
        )
        key = await db.scalar(
            select(AnalyticsExport.s3_key).where(
                AnalyticsExport.id == export_id,
                AnalyticsExport.expires_at <= func.now(),
                AnalyticsExport.bytes_deleted_at.is_(None),
            )
        )
        await db.commit()
        report.expired += expired is not None
        if key is None:
            return
        try:
            gone = await storage.delete_analytics_export(key)
        except StorageError:
            gone = False
        if not gone:
            report.failed += 1
            logger.warning("analytics export file not deleted export=%s", export_id)
            return
        await db.execute(
            update(AnalyticsExport)
            .where(AnalyticsExport.id == export_id, AnalyticsExport.bytes_deleted_at.is_(None))
            .values(bytes_deleted_at=func.now(), updated_at=func.now())
            .execution_options(synchronize_session=False)
        )
        await db.commit()
        report.deleted += 1


async def _main(settings: Settings) -> None:
    if not settings.aws_s3_bucket:
        raise WorkerConfigError("AWS_S3_BUCKET is not configured.")
    engine = create_engine(settings, worker_database_url())
    try:
        await sweep(create_sessionmaker(engine), ObjectStorage(settings), settings)
    finally:
        await engine.dispose()


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Delete analytics export files past expiry.")
    parser.parse_args(argv)
    settings = get_settings()
    configure_logging(settings.log_level)
    try:
        asyncio.run(_main(settings))
    except WorkerConfigError as error:
        logger.error("analytics export sweep refused to start: %s", error)
        raise SystemExit(1) from error


if __name__ == "__main__":
    main()
