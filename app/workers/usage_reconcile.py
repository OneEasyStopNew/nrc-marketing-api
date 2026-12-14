"""Hourly usage reconciliation (NRC-42, NRC-43): one run of app.services.usage_reconciliation.

Run once per schedule (a Kubernetes CronJob, hourly, concurrencyPolicy: Forbid) with
`uv run python -m app.workers.usage_reconcile`. It connects as marketing_worker. Off unless
USAGE_RECONCILE_ENABLED=true: it then logs that it is off and exits 0 without calling
Higgsfield. In simulator generation mode nothing is billed, so it also exits 0. In live mode it
needs the Higgsfield key (HIGGSFIELD_API_KEY, or HIGGSFIELD_SECRET_ID read from Secrets Manager
as the connector worker does) and refuses to start without it.

A failed run (provider error, timeout) is recorded on its usage_reconciliation_runs row and the
process exits 0: the next run reads the same hours again. A crash exits 1. On SIGTERM the run is
cancelled and recorded as CANCELLED.
"""

import asyncio
import logging

from app.core.config import Settings, get_settings
from app.core.logging import configure_logging
from app.db.session import create_engine, create_sessionmaker
from app.models.enums import ReconciliationStatus
from app.services.providers.base import ProviderConfigError
from app.services.providers.higgsfield import ProviderSecretError, with_higgsfield_key
from app.services.providers.higgsfield_usage import HiggsfieldUsageClient
from app.services.usage_reconciliation import RunSummary, reconcile
from app.workers.common import WorkerConfigError, stop_on_signals, worker_database_url

logger = logging.getLogger(__name__)


def build_client(settings: Settings) -> HiggsfieldUsageClient:
    """The usage report client; refuses to start without a usable Higgsfield key."""
    try:
        settings = with_higgsfield_key(settings)
        return HiggsfieldUsageClient.from_settings(settings)
    except (ProviderSecretError, ProviderConfigError) as error:
        raise WorkerConfigError(str(error)) from None


async def run(settings: Settings) -> RunSummary | None:
    if settings.generation_mode != "live":
        logger.info(
            "usage reconciliation skipped: generation runs on the simulator, nothing billed"
        )
        return None
    client = await asyncio.to_thread(build_client, settings)
    engine = create_engine(settings, worker_database_url())
    stop = asyncio.Event()
    stop_on_signals(stop)
    try:
        task = asyncio.create_task(reconcile(create_sessionmaker(engine), client, settings))
        stopped = asyncio.create_task(stop.wait())
        await asyncio.wait({task, stopped}, return_when=asyncio.FIRST_COMPLETED)
        stopped.cancel()
        if not task.done():
            logger.info("usage reconciliation stopping on a signal")
            task.cancel()
        try:
            return await task
        except asyncio.CancelledError:
            current = asyncio.current_task()
            if current is not None and current.cancelling():
                raise
            # Cancelled here on a signal; reconcile() recorded the run as CANCELLED.
            return None
    finally:
        await client.aclose()
        await engine.dispose()


def main() -> None:
    settings = get_settings()
    configure_logging(settings.log_level)
    if not settings.usage_reconcile_enabled:
        logger.info("usage reconciliation is off (USAGE_RECONCILE_ENABLED=false); nothing to do")
        return
    try:
        summary = asyncio.run(run(settings))
    except WorkerConfigError as error:
        logger.error("usage reconciliation refused to start: %s", error)
        raise SystemExit(1) from error
    if summary is not None and summary.status is not ReconciliationStatus.SUCCEEDED:
        logger.error("usage reconciliation ended %s code=%s", summary.status, summary.error_code)
        # A failed Job in Kubernetes, not a Completed one (backoffLimit 0: no retry; the next
        # hourly run reads the same hours).
        raise SystemExit(1)


if __name__ == "__main__":
    main()
