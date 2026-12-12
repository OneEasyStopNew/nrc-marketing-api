"""Scheduled post insights (NRC-45): engagement of published Facebook and Instagram posts.

Run once per schedule (a cron job, e.g. hourly) with `uv run python -m app.workers.post_insights`.
It connects as marketing_worker. Off unless POST_INSIGHTS_ENABLED=true: it then logs that it is
off and exits 0 without calling Meta.

One run takes up to POST_INSIGHTS_BATCH_SIZE posts that are due (post_insights_due(): confirmed,
not simulated, published within POST_INSIGHTS_BACKFILL_DAYS, never collected or
POST_INSIGHTS_INTERVAL_SECONDS after the last collection, or after the backoff of a failure), one
after another, each under its own tenant with app.services.post_insights.collect_post. Each
connected account may use POST_INSIGHTS_ACCOUNT_CALL_BUDGET Graph calls per run; posts past it
wait for the next run, and an account Meta throttles gets no more calls in this run. Any other
failure of one post is logged with its traceback and the run moves on.

On SIGTERM the run finishes the post it is reading and stops. Snapshots are idempotent per post,
metric and day, so an overlapping run only overwrites the same rows; schedule it with no
overlapping runs anyway (a Kubernetes CronJob with concurrencyPolicy: Forbid) to share Meta's
rate limits sensibly. Logs carry ids and error codes, never tokens.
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
from app.core.logging import configure_logging
from app.db.session import bind_tenant, create_engine, create_sessionmaker
from app.services.post_insights import AccountCallBudget, CollectOutcome, collect_post
from app.services.providers.meta_insights import HttpMetaInsights, MetaInsightsGraph
from app.workers.common import WorkerConfigError, stop_on_signals, worker_database_url

logger = logging.getLogger(__name__)

_DUE = text("SELECT tenant_id, publication_id FROM post_insights_due(:batch, :days)")


@dataclass(slots=True)
class InsightsRunReport:
    outcomes: Counter[CollectOutcome] = field(default_factory=Counter)
    errors: int = 0


async def due_posts(
    sessions: async_sessionmaker[AsyncSession], settings: Settings
) -> Sequence[tuple[UUID, UUID]]:
    async with sessions() as db:
        rows = [
            (row.tenant_id, row.publication_id)
            for row in await db.execute(
                _DUE,
                {
                    "batch": settings.post_insights_batch_size,
                    "days": settings.post_insights_backfill_days,
                },
            )
        ]
        await db.commit()
    return rows


async def run_once(
    sessions: async_sessionmaker[AsyncSession],
    graph: MetaInsightsGraph,
    cipher: TokenCipher,
    settings: Settings,
    *,
    stop: asyncio.Event | None = None,
    now: datetime | None = None,
) -> InsightsRunReport:
    """Collect every due post once. Returns what happened; never raises for one post's failure."""
    report = InsightsRunReport()
    if not settings.post_insights_enabled:
        logger.info("post insights are off (POST_INSIGHTS_ENABLED=false); nothing read")
        return report
    budget = AccountCallBudget(settings.post_insights_account_call_budget)
    for tenant_id, publication_id in await due_posts(sessions, settings):
        if stop is not None and stop.is_set():
            logger.info("post insights stopping early on a signal; the rest waits for next run")
            break
        async with sessions() as db:
            await bind_tenant(db, tenant_id)
            try:
                outcome = await collect_post(
                    db,
                    publication_id,
                    graph=graph,
                    cipher=cipher,
                    budget=budget,
                    settings=settings,
                    now=now or datetime.now(UTC),
                )
            except Exception:
                # Boundary of one post: its failure must not stop the others. Nothing of it was
                # committed, so it is due again in the next run.
                logger.exception(
                    "post insights crashed tenant=%s publication=%s", tenant_id, publication_id
                )
                report.errors += 1
                continue
        report.outcomes[outcome] += 1
    logger.info(
        "post insights finished collected=%s failed=%s stopped=%s deferred=%s skipped=%s errors=%s",
        report.outcomes[CollectOutcome.COLLECTED],
        report.outcomes[CollectOutcome.FAILED],
        report.outcomes[CollectOutcome.STOPPED],
        report.outcomes[CollectOutcome.DEFERRED],
        report.outcomes[CollectOutcome.SKIPPED],
        report.errors,
    )
    return report


def check_settings(settings: Settings) -> tuple[SecretStr, TokenCipher]:
    """The Meta app secret and token cipher the collection needs; refuses to start without."""
    secret, key = settings.meta_app_secret, settings.token_encryption_key
    if secret is None or key is None:
        raise WorkerConfigError(
            "META_APP_SECRET and TOKEN_ENCRYPTION_KEY are needed for the post insights job."
        )
    return secret, TokenCipher(key)


async def _main(settings: Settings) -> None:
    app_secret, cipher = check_settings(settings)
    stop = asyncio.Event()
    stop_on_signals(stop)
    engine = create_engine(settings, worker_database_url())
    try:
        async with httpx.AsyncClient(timeout=settings.http_timeout_seconds) as http:
            graph = HttpMetaInsights(
                http,
                graph_base_url=str(settings.meta_graph_base_url),
                version=settings.meta_graph_version,
                app_secret=app_secret,
            )
            await run_once(create_sessionmaker(engine), graph, cipher, settings, stop=stop)
    finally:
        await engine.dispose()


def main() -> None:
    settings = get_settings()
    configure_logging(settings.log_level)
    if not settings.post_insights_enabled:
        logger.info("post insights are off (POST_INSIGHTS_ENABLED=false); nothing to do")
        return
    try:
        asyncio.run(_main(settings))
    except WorkerConfigError as error:
        logger.error("post insights refused to start: %s", error)
        raise SystemExit(1) from error


if __name__ == "__main__":
    main()
