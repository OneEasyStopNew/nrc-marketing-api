"""Scheduled ad spend sync (NRC-54): reads spend and results of every due ad account from Meta.

Run once per schedule (a cron job, e.g. every 15 minutes) with
`uv run python -m app.workers.ad_spend`. It connects as marketing_worker. Off unless
AD_SPEND_SYNC_ENABLED=true: it then logs that it is off and exits 0 without calling Meta.

One run takes up to AD_SPEND_SYNC_BATCH_SIZE social sets whose ad account is readable and due
(ad_spend_sync_due(): never synced, asked for by an admin, AD_SPEND_SYNC_INTERVAL_SECONDS after
the last success, or after the backoff of a failure, and not leased by another sync), one after
another. Each set is synced with app.services.ad_spend.sync_social_set under its own tenant. A
failure or Meta throttling is recorded on that set (with a backoff, or Meta's own estimate) and
the run moves on; the last good figures stay. Any other failure is recorded as INTERNAL_ERROR on
the set (lease freed, backoff) and logged with its traceback. A set another run synced or put in
backoff since it was listed is skipped (the claim checks it is still due). Logs carry ids and
error codes, never tokens.

On SIGTERM the run takes no further set, gives the running sync AD_SPEND_STOP_GRACE_SECONDS to
finish, then cancels it; the cancelled sync frees its set (recorded as CANCELLED) before the
process exits, so only a killed process leaves a set held until its lease runs out. Schedule it
with no overlapping runs (a Kubernetes CronJob with concurrencyPolicy: Forbid).
"""

import asyncio
import logging
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from uuid import UUID

import httpx
from pydantic import SecretStr
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings, get_settings
from app.core.crypto import TokenCipher
from app.core.errors import (
    AdAccountNotReadableError,
    AdSpendSyncNotDueError,
    AdSpendSyncRunningError,
    NotFoundError,
)
from app.core.logging import configure_logging
from app.db.session import bind_tenant, create_engine, create_sessionmaker
from app.models.ad_spend import SyncOutcome
from app.services.ad_spend import sync_social_set
from app.services.meta_graph import HttpMetaGraph, MetaAdsReportGraph
from app.workers.common import WorkerConfigError, stop_on_signals, worker_database_url

logger = logging.getLogger(__name__)

_DUE = text("SELECT tenant_id, social_set_id FROM ad_spend_sync_due(:batch)")


@dataclass(slots=True)
class AdSpendRunReport:
    # Sets synced, failed or throttled; skipped ones were busy, not due any more or no longer
    # readable; cancelled ones were stopped on a signal after the grace.
    outcomes: Counter[SyncOutcome] = field(default_factory=Counter)
    skipped: int = 0
    errors: int = 0
    cancelled: int = 0


async def due_sets(
    sessions: async_sessionmaker[AsyncSession], batch: int
) -> Sequence[tuple[UUID, UUID]]:
    async with sessions() as db:
        rows = [
            (row.tenant_id, row.social_set_id) for row in await db.execute(_DUE, {"batch": batch})
        ]
        await db.commit()
    return rows


async def run_once(
    sessions: async_sessionmaker[AsyncSession],
    graph: MetaAdsReportGraph,
    cipher: TokenCipher,
    settings: Settings,
    *,
    stop: asyncio.Event | None = None,
    now: datetime | None = None,
) -> AdSpendRunReport:
    """Sync every due set once. Returns what happened; never raises for one set's failure."""
    report = AdSpendRunReport()
    if not settings.ad_spend_sync_enabled:
        logger.info("ad spend sync is off (AD_SPEND_SYNC_ENABLED=false); nothing read")
        return report
    stop = stop or asyncio.Event()
    for tenant_id, set_id in await due_sets(sessions, settings.ad_spend_sync_batch_size):
        if stop.is_set():
            logger.info("ad spend sync stopping early on a signal; the rest waits for next run")
            break
        sync = asyncio.create_task(
            _sync_one(sessions, graph, cipher, settings, report, tenant_id, set_id, now)
        )
        await _finish_or_cancel(sync, stop, settings.ad_spend_stop_grace_seconds)
        if sync.cancelled():
            report.cancelled += 1
    logger.info(
        "ad spend sync finished synced=%s failed=%s throttled=%s skipped=%s errors=%s cancelled=%s",
        report.outcomes[SyncOutcome.SUCCEEDED],
        report.outcomes[SyncOutcome.FAILED],
        report.outcomes[SyncOutcome.THROTTLED],
        report.skipped,
        report.errors,
        report.cancelled,
    )
    return report


async def _finish_or_cancel(sync: asyncio.Task[None], stop: asyncio.Event, grace: float) -> None:
    """Wait for one set's sync; once stop is set, give it `grace` seconds, then cancel it."""
    stopped = asyncio.create_task(stop.wait())
    try:
        await asyncio.wait({sync, stopped}, return_when=asyncio.FIRST_COMPLETED)
        if not sync.done():
            logger.info("ad spend sync stopping: waiting up to %ss for the running sync", grace)
            await asyncio.wait({sync}, timeout=grace)
    finally:
        # Also when this run is cancelled itself: never leave the sync running on its own. It
        # frees its set when cancelled (CANCELLED).
        stopped.cancel()
        if not sync.done():
            sync.cancel()
        await asyncio.wait({sync, stopped})


async def _sync_one(
    sessions: async_sessionmaker[AsyncSession],
    graph: MetaAdsReportGraph,
    cipher: TokenCipher,
    settings: Settings,
    report: AdSpendRunReport,
    tenant_id: UUID,
    set_id: UUID,
    now: datetime | None,
) -> None:
    async with sessions() as db:
        await bind_tenant(db, tenant_id)
        try:
            result = await sync_social_set(
                db,
                tenant_id,
                set_id,
                graph=graph,
                cipher=cipher,
                settings=settings,
                now=now or datetime.now(UTC),
            )
        except (
            AdSpendSyncRunningError,
            AdSpendSyncNotDueError,
            AdAccountNotReadableError,
            NotFoundError,
        ) as skip:
            # Changed between listing and syncing (another run took or synced it, a disconnect,
            # the ad account removed), or this sync outlived its lease and wrote nothing
            # (AdSpendSyncLeaseLostError); not an error.
            logger.info("ad spend sync skipped tenant=%s set=%s: %s", tenant_id, set_id, skip.code)
            report.skipped += 1
            return
        except Exception:
            # Boundary of one set: its failure must not stop the others. sync_social_set has
            # recorded it as INTERNAL_ERROR (backoff, lease freed) before re-raising.
            logger.exception("ad spend sync crashed tenant=%s set=%s", tenant_id, set_id)
            report.errors += 1
            return
    report.outcomes[result.outcome] += 1


def check_settings(settings: Settings) -> tuple[str, SecretStr, TokenCipher]:
    """The Meta app id, secret and token cipher the sync needs; refuses to start without them."""
    app_id, secret, key = (
        settings.meta_app_id,
        settings.meta_app_secret,
        settings.token_encryption_key,
    )
    if app_id is None or secret is None or key is None:
        raise WorkerConfigError(
            "META_APP_ID, META_APP_SECRET and TOKEN_ENCRYPTION_KEY are needed for the ad spend "
            "sync."
        )
    return app_id, secret, TokenCipher(key)


async def _main(settings: Settings) -> None:
    app_id, app_secret, cipher = check_settings(settings)
    stop = asyncio.Event()
    stop_on_signals(stop)
    engine = create_engine(settings, worker_database_url())
    try:
        async with httpx.AsyncClient(timeout=settings.http_timeout_seconds) as http:
            graph = HttpMetaGraph(
                http,
                graph_base_url=str(settings.meta_graph_base_url),
                version=settings.meta_graph_version,
                app_id=app_id,
                app_secret=app_secret,
            )
            await run_once(create_sessionmaker(engine), graph, cipher, settings, stop=stop)
    finally:
        await engine.dispose()


def main() -> None:
    settings = get_settings()
    configure_logging(settings.log_level)
    if not settings.ad_spend_sync_enabled:
        logger.info("ad spend sync is off (AD_SPEND_SYNC_ENABLED=false); nothing to do")
        return
    try:
        asyncio.run(_main(settings))
    except WorkerConfigError as error:
        logger.error("ad spend sync refused to start: %s", error)
        raise SystemExit(1) from error


if __name__ == "__main__":
    main()
