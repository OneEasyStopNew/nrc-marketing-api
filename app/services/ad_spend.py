"""Ad spend and results per campaign and ad, synced from Meta (NRC-54).

A sync reads one social set's ad account with the token NRC-51 stored (decrypted here, never
logged or returned): campaigns, ad sets (for budgets), ads, daily Insights per campaign and per
ad for the last AD_SPEND_SYNC_LOOKBACK_DAYS days, and lifetime spend per campaign. All of it is
read with GETs and only aggregate figures come back; nothing about a patient, lead or person is
sent to Meta.

Only the scheduled job (app.workers.ad_spend) reads Meta; an admin's POST .../ad-spend/sync marks
the set due now and the job takes it first. A sync holds the set's lease, and writes only while the
lease is still the one it took (checked under a row lock in the write transaction), so a sync that
outlived its lease never writes over a newer one.

Writes happen in one transaction after Meta answered everything, so a failed or throttled sync
records the failure and leaves the last good figures untouched. Each sync replaces the days it
read, so reading a day again overwrites it and never adds to it. Any other failure after the
lease was taken (database error, a bug) is recorded as INTERNAL_ERROR with the usual backoff, and
frees the lease.

Pacing (per campaign, evaluated at each successful sync, formula in evaluate_pacing) raises an
AD_PACING_ALERT event in social_access_events and a warning log line when a campaign enters
AHEAD or OVER_BUDGET, and AD_PACING_CLEARED when it leaves them.
"""

import asyncio
import logging
import secrets
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from itertools import batched
from types import MappingProxyType
from typing import Any, Final
from uuid import UUID, uuid4

from pydantic import SecretStr
from sqlalchemy import (
    BigInteger,
    ColumnElement,
    DateTime,
    Label,
    and_,
    case,
    cast,
    delete,
    false,
    func,
    literal,
    or_,
    select,
    text,
    true,
    update,
)
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.crypto import TokenCipher, TokenDecryptError
from app.core.errors import (
    AdAccountNotReadableError,
    AdSpendSyncLeaseLostError,
    AdSpendSyncNotDueError,
    AdSpendSyncRunningError,
    AdSpendSyncTooSoonError,
    FeatureNotAvailableError,
    NotFoundError,
)
from app.models import (
    AdCampaign,
    AdCampaignAd,
    AdDailyMetric,
    AdRun,
    AdSpendSync,
    SocialSet,
    SocialSetAdAccount,
)
from app.models.ad_spend import (
    ALERT_STATES,
    BudgetLevel,
    BudgetType,
    MetricLevel,
    PacingState,
    SyncErrorCode,
    SyncOutcome,
    SyncTrigger,
)
from app.models.social_access import AccessEventAction
from app.schemas.ad_spend import (
    MAX_PACING_ALERTS,
    AdCampaignPage,
    AdCampaignRead,
    AdPage,
    AdRead,
    AdSpendFreshness,
    AdSpendSummaryRead,
    AdSpendSyncRequestRead,
    BudgetRead,
    FreshnessStatus,
    PacingAlertRead,
    PacingRead,
    RecruitmentFigures,
    SpendDay,
    SpendMetrics,
    SpendPageQuery,
    SpendWindow,
    SpendWindowQuery,
)
from app.services import recruitment_figures
from app.services.account_access import record_event
from app.services.alert_emails import queue_ad_alerts
from app.services.channel_accounts import PUBLISHABLE
from app.services.meta_ads import READ_SCOPE
from app.services.meta_graph import (
    REPORT_LISTINGS,
    REPORT_MAX_PAGES,
    AdsReport,
    MetaAd,
    MetaAdSet,
    MetaAdsReportGraph,
    MetaCampaign,
    MetaGraphError,
    MetaInsightDay,
    MetaReportTooLargeError,
    MetaThrottledError,
)
from app.services.policy_alerts import record_disapprovals

logger = logging.getLogger(__name__)

# Meta's currency offsets: budgets come in the currency's minor unit (cents), except these, whose
# offset is 1 (Marketing API "Currencies" reference).
_OFFSET_ONE: Final = frozenset(
    {"CLP", "COP", "CRC", "HUF", "ISK", "IDR", "JPY", "KRW", "PYG", "TWD", "VND"}
)
_CENTS: Final = Decimal("0.01")
_RATIO: Final = Decimal("0.0001")
_ACTIVE: Final = "ACTIVE"
_DELETED: Final = "DELETED"
# The shortest lease, and the margin over the slowest report the settings allow.
_MIN_LEASE_SECONDS: Final = 900
_LEASE_MARGIN_SECONDS: Final = 300
# Days per Marketing API report: a longer window is read in slices of this many days.
REPORT_SLICE_DAYS: Final = 30
# Rows per upsert statement: asyncpg takes at most 32,767 bind parameters per statement, and a
# campaign row has 23 columns, an ad row 13.
_UPSERT_CHUNK: Final = 1000
# Pacing floors: a budget is never prorated over less than an hour of the day (daily) or a day of
# the flight (lifetime), so the first minutes of delivery don't raise alerts on cents.
_DAILY_FLOOR_SECONDS: Final = 3600
_LIFETIME_FLOOR: Final = timedelta(days=1)
_ERROR_CODES: Final[Mapping[type[MetaGraphError], SyncErrorCode]] = MappingProxyType(
    {
        MetaThrottledError: SyncErrorCode.THROTTLED,
        MetaReportTooLargeError: SyncErrorCode.REPORT_TOO_LARGE,
    }
)
# Local date, seconds since local midnight and the local day's length (23 or 25 hours on DST
# days) of a moment in an IANA zone. The database's time zone data is used, so the API needs none.
_LOCAL_DAY = text(
    "WITH d AS (SELECT CAST(:now AS timestamptz) AS now, CAST(:tz AS text) AS tz,"
    " (CAST(:now AS timestamptz) AT TIME ZONE CAST(:tz AS text))::date AS day)"
    " SELECT day,"
    " extract(epoch FROM now - (day::timestamp AT TIME ZONE tz)) AS elapsed,"
    " extract(epoch FROM ((day + 1)::timestamp AT TIME ZONE tz)"
    "   - (day::timestamp AT TIME ZONE tz)) AS length"
    " FROM d"
)
_jitter = secrets.SystemRandom()


def _now() -> datetime:
    return datetime.now(UTC)


def _money(value: Decimal) -> Decimal:
    return value.quantize(_CENTS, rounding=ROUND_HALF_UP)


def sync_lease(settings: Settings) -> timedelta:
    """How long a sync holds its set per report slice: longer than the slowest slice allowed.

    Every listing of a slice's report may read REPORT_MAX_PAGES pages, each within the HTTP
    timeout; the lease is extended by this much before each further slice. A sync that still
    outlives it writes nothing (the lease check in _fence).
    """
    slowest = REPORT_LISTINGS * REPORT_MAX_PAGES * settings.http_timeout_seconds
    return timedelta(seconds=max(_MIN_LEASE_SECONDS, int(slowest) + _LEASE_MARGIN_SECONDS))


def to_major(minor: int | None, currency: str) -> Decimal | None:
    # A Marketing API budget (minor units, e.g. cents) in the currency's major unit.
    if minor is None:
        return None
    return Decimal(minor) / (1 if currency in _OFFSET_ONE else 100)


# ---- Pacing


@dataclass(frozen=True, slots=True)
class Budget:
    type: BudgetType
    level: BudgetLevel
    amount: Decimal | None
    start_time: datetime | None
    stop_time: datetime | None
    # For ad set budgets: the ad sets summed. Pacing compares with their spend only.
    adset_ids: frozenset[str] = frozenset()


NO_BUDGET: Final = Budget(BudgetType.NONE, BudgetLevel.NONE, None, None, None)


def campaign_budget(
    campaign: MetaCampaign,
    ad_sets: Iterable[MetaAdSet],
    currency: str,
    delivered_today: frozenset[str] = frozenset(),
) -> Budget:
    """The campaign's budget, or the sum of its ad sets' budgets when it has none.

    Deleted ad sets are left out (Meta's listing usually leaves them out anyway). The ad sets
    summed are kept in Budget.adset_ids, and pacing compares with their spend only (budget_spend),
    so spend of a deleted or unlisted ad set never counts against the others' budgets:
    - daily budgets: the ad sets running now or that spent today (delivered_today, ad set ids),
      because today's spend includes an ad set paused after spending this morning;
    - lifetime budgets: every listed ad set, because spend since the start includes ad sets that
      finished or were paused. The flight runs from the earliest start to the latest end.
    While none of them qualifies (all paused, nothing spent), all listed ad sets show the budget
    the campaign would run with. A mix of daily and lifetime budgets has no single figure to pace
    against and gives NO_BUDGET.
    """
    if campaign.daily_budget is not None:
        amount = to_major(campaign.daily_budget, currency)
        return Budget(
            BudgetType.DAILY, BudgetLevel.CAMPAIGN, amount, campaign.start_time, campaign.stop_time
        )
    if campaign.lifetime_budget is not None:
        amount = to_major(campaign.lifetime_budget, currency)
        return Budget(
            BudgetType.LIFETIME,
            BudgetLevel.CAMPAIGN,
            amount,
            campaign.start_time,
            campaign.stop_time,
        )
    kept = [
        s
        for s in ad_sets
        if s.campaign_id == campaign.campaign_id and s.effective_status != _DELETED
    ]
    if kept and all(s.lifetime_budget is not None for s in kept):
        starts = [s.start_time for s in kept if s.start_time is not None]
        ends = [s.end_time for s in kept if s.end_time is not None]
        total = sum((s.lifetime_budget or 0 for s in kept), 0)
        return Budget(
            BudgetType.LIFETIME,
            BudgetLevel.AD_SET,
            to_major(total, currency),
            min(starts) if starts else campaign.start_time,
            # Without an end on every ad set there is no flight to prorate over.
            max(ends) if len(ends) == len(kept) else None,
            frozenset(s.adset_id for s in kept),
        )
    running = [
        s for s in kept if s.effective_status == _ACTIVE or s.adset_id in delivered_today
    ] or kept
    if running and all(s.daily_budget is not None for s in running):
        total = sum((s.daily_budget or 0 for s in running), 0)
        return Budget(
            BudgetType.DAILY,
            BudgetLevel.AD_SET,
            to_major(total, currency),
            campaign.start_time,
            campaign.stop_time,
            frozenset(s.adset_id for s in running),
        )
    return NO_BUDGET


def budget_spend(
    budget: Budget,
    *,
    campaign_today: Decimal,
    campaign_lifetime: Decimal,
    adset_today: Mapping[str, Decimal],
    adset_lifetime: Mapping[str, Decimal],
) -> tuple[Decimal, Decimal]:
    # Today's and lifetime spend of what the budget covers: the campaign, or its summed ad sets.
    if budget.level is not BudgetLevel.AD_SET:
        return campaign_today, campaign_lifetime
    today = sum((adset_today.get(i, Decimal(0)) for i in budget.adset_ids), Decimal(0))
    lifetime = sum((adset_lifetime.get(i, Decimal(0)) for i in budget.adset_ids), Decimal(0))
    return today, lifetime


@dataclass(frozen=True, slots=True)
class LocalDay:
    # The ad account's calendar day at a moment, with how much of it has passed (seconds).

    day: date
    elapsed_seconds: int
    length_seconds: int


@dataclass(frozen=True, slots=True)
class Pacing:
    state: PacingState
    ratio: Decimal | None
    expected: Decimal | None
    actual: Decimal | None


_NOT_RUNNING: Final = Pacing(PacingState.NOT_RUNNING, None, None, None)
_NO_BUDGET: Final = Pacing(PacingState.NO_BUDGET, None, None, None)


def _seconds(span: timedelta) -> int:
    return span // timedelta(seconds=1)


def evaluate_pacing(
    *,
    effective_status: str,
    budget: Budget,
    today_spend: Decimal,
    lifetime_spend: Decimal,
    now: datetime,
    local_day: LocalDay,
    tolerance_pct: int,
) -> Pacing:
    """Pace a campaign's spend against its budget at `now`.

    Daily budget:    expected = budget x max(elapsed of the local day, 1 h) / length of the day
                     actual   = today's spend (local day of the ad account)
    Lifetime budget: expected = budget x max(now - start, 1 day) / (stop - start), at most budget
                     actual   = spend since the campaign began
    Shares are computed in Decimal from whole seconds. ratio = actual / expected. OVER_BUDGET when
    actual > the whole budget (today's, or the flight's); AHEAD when ratio >= 1 +
    tolerance_pct / 100; otherwise ON_TRACK. Not ACTIVE, before its start or from its stop on:
    NOT_RUNNING. No budget, or a lifetime budget without start and stop: NO_BUDGET.
    """
    if effective_status != _ACTIVE:
        return _NOT_RUNNING
    if budget.amount is None or budget.amount <= 0 or budget.type is BudgetType.NONE:
        return _NO_BUDGET
    start, stop = budget.start_time, budget.stop_time
    if budget.type is BudgetType.LIFETIME and (start is None or stop is None or stop <= start):
        return _NO_BUDGET
    if (start is not None and now < start) or (stop is not None and now >= stop):
        return _NOT_RUNNING
    if budget.type is BudgetType.DAILY:
        elapsed = max(local_day.elapsed_seconds, _DAILY_FLOOR_SECONDS)
        share = min(Decimal(elapsed) / Decimal(local_day.length_seconds), Decimal(1))
        actual = today_spend
    elif start is None or stop is None:  # pragma: no cover - ruled out by the NO_BUDGET check
        return _NO_BUDGET
    else:
        gone = max(_seconds(now - start), _seconds(_LIFETIME_FLOOR))
        share = min(Decimal(gone) / Decimal(_seconds(stop - start)), Decimal(1))
        actual = lifetime_spend
    expected = budget.amount * share
    ratio = (actual / expected).quantize(_RATIO, rounding=ROUND_HALF_UP)
    if actual > budget.amount:
        state = PacingState.OVER_BUDGET
    elif ratio >= 1 + Decimal(tolerance_pct) / 100:
        state = PacingState.AHEAD
    else:
        state = PacingState.ON_TRACK
    return Pacing(state, ratio, _money(expected), _money(actual))


# ---- Loading the set's ad account


async def _ad_account(
    db: AsyncSession, tenant_id: UUID, set_id: UUID, *, explain_missing: bool = True
) -> SocialSetAdAccount:
    """The set's ad account.

    Raises:
        NotFoundError: no such set, or it has no ad account. explain_missing=False (the worker,
            which may not read social_sets) says "No ad account." without looking the set up.
    """
    found = await db.scalar(
        select(SocialSetAdAccount).where(
            SocialSetAdAccount.tenant_id == tenant_id, SocialSetAdAccount.social_set_id == set_id
        )
    )
    if found is None and not explain_missing:
        await db.rollback()
        raise NotFoundError("No ad account.")
    if found is None:
        exists = await db.scalar(
            select(SocialSet.id).where(SocialSet.tenant_id == tenant_id, SocialSet.id == set_id)
        )
        raise NotFoundError("Social set not found." if exists is None else "No ad account.")
    return found


def unreadable_reason(account: SocialSetAdAccount) -> str | None:
    # Why the account can't be synced now, or None when it can.
    if account.state not in PUBLISHABLE or account.token_encrypted is None:
        return f"The ad account is {account.state.value}; connect it again to sync spend."
    if READ_SCOPE not in account.granted_scopes:
        return "Meta did not grant ads_read; connect the ad account again and allow it."
    return None


def _token_context(tenant_id: UUID, row_id: UUID) -> str:
    # The context NRC-51 encrypts the ad account token with (app.services.meta_ads).
    return f"meta-ad-account:{tenant_id}:{row_id}"


async def _sync_row(db: AsyncSession, tenant_id: UUID, set_id: UUID) -> AdSpendSync | None:
    found: AdSpendSync | None = await db.scalar(
        select(AdSpendSync)
        .where(AdSpendSync.tenant_id == tenant_id, AdSpendSync.social_set_id == set_id)
        .execution_options(populate_existing=True)
    )
    return found


async def local_day(db: AsyncSession, now: datetime, time_zone: str) -> LocalDay:
    row = (await db.execute(_LOCAL_DAY, {"now": now, "tz": time_zone})).one()
    return LocalDay(row.day, int(row.elapsed), int(row.length))


# ---- Sync


@dataclass(frozen=True, slots=True)
class SyncResult:
    outcome: SyncOutcome
    sync: AdSpendSync
    campaigns: int = 0
    ads: int = 0
    days: int = 0
    pacing_alerts: int = 0


def retry_delay(failures: int, settings: Settings) -> float:
    # Exponential backoff with jitter (50-100%), from the base up to the max.
    exponent = min(max(failures - 1, 0), 20)
    delay = min(
        settings.ad_spend_retry_max_seconds, settings.ad_spend_retry_base_seconds * 2.0**exponent
    )
    return delay * _jitter.uniform(0.5, 1.0)


def _lease_is_free(now: datetime) -> ColumnElement[bool]:
    return or_(AdSpendSync.lease_until.is_(None), AdSpendSync.lease_until <= now)


@dataclass(slots=True)
class _Lease:
    # The lease a sync holds: until when, as written on its sync row (extended per slice).

    until: datetime


def _due(now: datetime, excluded_account: ColumnElement[str]) -> ColumnElement[bool]:
    # The same test as ad_spend_sync_due(): a run that listed the set a while ago must not sync it
    # again if another run synced it or put it in backoff since. next_attempt_at may come from
    # the database's clock (an admin's request), so the later of both clocks counts.
    return or_(
        AdSpendSync.next_attempt_at.is_(None),
        AdSpendSync.next_attempt_at
        <= func.greatest(literal(now, DateTime(timezone=True)), func.clock_timestamp()),
        AdSpendSync.ad_account_id != excluded_account,
    )


async def _claim(
    db: AsyncSession, account: SocialSetAdAccount, now: datetime, settings: Settings
) -> tuple[AdSpendSync, _Lease]:
    """Take the set's sync lease, creating its sync row on first use.

    Returns the sync row and the lease taken: the sync writes only while the row still holds
    exactly that lease (_fence).

    Raises:
        AdSpendSyncRunningError: another sync holds the lease.
        AdSpendSyncNotDueError: the set is not due any more (synced, or backing off, since it was
            listed).
    """
    lease = now + sync_lease(settings)
    statement = pg_insert(AdSpendSync).values(
        id=uuid4(),
        tenant_id=account.tenant_id,
        social_set_id=account.social_set_id,
        ad_account_id=account.ad_account_id,
        lease_until=lease,
        consecutive_failures=0,
    )
    claimed = await db.scalar(
        statement.on_conflict_do_update(
            index_elements=["tenant_id", "social_set_id"],
            set_={"lease_until": statement.excluded.lease_until},
            where=and_(_lease_is_free(now), _due(now, statement.excluded.ad_account_id)),
        ).returning(AdSpendSync.id)
    )
    if claimed is None:
        held = await _sync_row(db, account.tenant_id, account.social_set_id)
        running = held is not None and _leased(held, now)
        await db.rollback()
        raise AdSpendSyncRunningError if running else AdSpendSyncNotDueError
    sync = await _sync_row(db, account.tenant_id, account.social_set_id)
    if sync is None:  # pragma: no cover - the row was just written in this transaction
        raise AdSpendSyncRunningError
    if sync.ad_account_id != account.ad_account_id:
        # Bound to another ad account since: its coverage starts again.
        sync.ad_account_id = account.ad_account_id
        sync.last_synced_at = None
        sync.synced_from_date = None
        sync.synced_to_date = None
        sync.consecutive_failures = 0
    await db.commit()
    return sync, _Lease(lease)


async def _fence(db: AsyncSession, tenant_id: UUID, set_id: UUID, lease: _Lease) -> AdSpendSync:
    """Lock the set's sync row for this transaction, if this sync still holds its lease.

    Another sync can claim the set once the lease ran out; from then on this one must not write,
    or older figures would land over newer ones. The row lock keeps the check and the writes in
    one step: a claim waits until this transaction ends.

    Raises:
        AdSpendSyncLeaseLostError: the lease is not this sync's any more; nothing was written.
    """
    sync: AdSpendSync | None = await db.scalar(
        select(AdSpendSync)
        .where(AdSpendSync.tenant_id == tenant_id, AdSpendSync.social_set_id == set_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if sync is None or sync.lease_until != lease.until:
        await db.rollback()
        logger.warning(
            "ad spend sync lost its lease tenant=%s social_set=%s; nothing written",
            tenant_id,
            set_id,
        )
        raise AdSpendSyncLeaseLostError
    return sync


async def _extend(
    db: AsyncSession, tenant_id: UUID, set_id: UUID, lease: _Lease, settings: Settings
) -> None:
    # Hold the set for one more slice of the report, if this sync still holds it.
    sync = await _fence(db, tenant_id, set_id, lease)
    lease.until = lease.until + sync_lease(settings)
    sync.lease_until = lease.until
    await db.commit()


def _trigger(sync: AdSpendSync) -> SyncTrigger:
    return SyncTrigger.SCHEDULED if sync.manual_requested_at is None else SyncTrigger.MANUAL


def _window(sync: AdSpendSync, today: date, settings: Settings) -> tuple[date, date]:
    # Re-read the lookback days, and anything missed since the last sync, at most the backfill.
    oldest = today - timedelta(days=settings.ad_spend_sync_backfill_days - 1)
    if sync.synced_to_date is None:
        return oldest, today
    since = min(
        today - timedelta(days=settings.ad_spend_sync_lookback_days - 1),
        sync.synced_to_date + timedelta(days=1),
    )
    return max(since, oldest), today


def slices(window: tuple[date, date]) -> list[tuple[date, date]]:
    # The window in REPORT_SLICE_DAYS slices, oldest first: one report per slice keeps each
    # within REPORT_MAX_PAGES pages (a 90-day first sync is three 30-day reports).
    since, until = window
    parts: list[tuple[date, date]] = []
    while since <= until:
        end = min(since + timedelta(days=REPORT_SLICE_DAYS - 1), until)
        parts.append((since, end))
        since = end + timedelta(days=1)
    return parts


def _merged(reports: Sequence[AdsReport]) -> AdsReport:
    # Listings and lifetime spend are the newest slice's; the days are every slice's.
    last = reports[-1]
    return AdsReport(
        campaigns=last.campaigns,
        ad_sets=last.ad_sets,
        ads=last.ads,
        campaign_days=tuple(day for r in reports for day in r.campaign_days),
        ad_days=tuple(day for r in reports for day in r.ad_days),
        lifetime_spend=last.lifetime_spend,
        adset_lifetime_spend=last.adset_lifetime_spend,
        peak_usage_pct=max(r.peak_usage_pct for r in reports),
    )


async def _record_failure(
    db: AsyncSession,
    tenant_id: UUID,
    set_id: UUID,
    lease: _Lease,
    *,
    code: SyncErrorCode,
    message: str,
    regain_seconds: int | None,
    now: datetime,
    settings: Settings,
) -> AdSpendSync:
    # Record a failed attempt, back off and free the lease; the figures stay as they are.
    sync = await _fence(db, tenant_id, set_id, lease)
    failures = sync.consecutive_failures + 1
    if code is SyncErrorCode.REPORT_TOO_LARGE:
        # Reading the same slice again soon fails the same way: wait the longest backoff.
        delay = float(settings.ad_spend_retry_max_seconds)
    else:
        delay = max(retry_delay(failures, settings), float(regain_seconds or 0))
    sync.last_attempt_at = now
    sync.last_outcome = (
        SyncOutcome.THROTTLED if code is SyncErrorCode.THROTTLED else SyncOutcome.FAILED
    )
    sync.last_trigger = _trigger(sync)
    sync.last_error_code = code
    sync.last_error_message = message[:300]
    sync.consecutive_failures = failures
    sync.next_attempt_at = now + timedelta(seconds=delay)
    sync.manual_requested_at = None
    sync.lease_until = None
    sync.updated_at = now
    await db.commit()
    logger.warning(
        "ad spend sync failed tenant=%s social_set=%s code=%s failures=%s retry_after=%s",
        tenant_id,
        set_id,
        code.value,
        failures,
        sync.next_attempt_at.isoformat(),
    )
    return sync


async def sync_social_set(
    db: AsyncSession,
    tenant_id: UUID,
    set_id: UUID,
    *,
    graph: MetaAdsReportGraph,
    cipher: TokenCipher,
    settings: Settings,
    now: datetime | None = None,
) -> SyncResult:
    """Sync one social set's ad account. The session must be bound to tenant_id.

    Run by the scheduled job; the trigger recorded is MANUAL when an admin asked for it. A
    failure (Meta error, throttling, unreadable token) is recorded on the sync row and returned
    as outcome FAILED or THROTTLED; the stored figures are not touched.

    Raises:
        NotFoundError: the set has no ad account (any more).
        AdAccountNotReadableError: the ad account is not usable or lacks ads_read.
        AdSpendSyncRunningError: another sync of this set is running.
        AdSpendSyncNotDueError: the set is not due any more (another run synced it, or it is
            backing off).
        AdSpendSyncLeaseLostError: this sync outlived its lease and another took over; nothing
            was written.
        asyncio.CancelledError: re-raised once the lease is freed (recorded as CANCELLED).
        Exception: anything else after the lease was taken, re-raised once recorded as
            INTERNAL_ERROR (with backoff, lease freed).
    """
    now = now or _now()
    account = await _ad_account(db, tenant_id, set_id, explain_missing=False)
    reason = unreadable_reason(account)
    if reason is not None:
        state = account.state.value
        await db.rollback()
        raise AdAccountNotReadableError(reason, details={"state": state})
    sync, lease = await _claim(db, account, now, settings)
    try:
        return await _run(
            db, account, sync, lease, graph=graph, cipher=cipher, settings=settings, now=now
        )
    except AdSpendSyncLeaseLostError:
        raise
    except asyncio.CancelledError:
        # Stopped (SIGTERM after the grace, or a cancel): free the set now rather than leave it
        # held until the lease runs out. Shielded, so a second cancel can't cut the record short.
        await asyncio.shield(
            _release(db, tenant_id, set_id, lease, now, settings, SyncErrorCode.CANCELLED)
        )
        raise
    except Exception:
        # Not Meta's answer but our own failure: record it so the set backs off and its lease is
        # freed now (not when it runs out), then let the caller log it with its traceback.
        await _release(db, tenant_id, set_id, lease, now, settings, SyncErrorCode.INTERNAL_ERROR)
        raise


_RELEASE_MESSAGES: Final[Mapping[SyncErrorCode, str]] = MappingProxyType(
    {
        SyncErrorCode.CANCELLED: "The sync was stopped (the job shut down); it runs again soon.",
        SyncErrorCode.INTERNAL_ERROR: "The sync failed unexpectedly; the worker's log has the "
        "details.",
    }
)


async def _release(
    db: AsyncSession,
    tenant_id: UUID,
    set_id: UUID,
    lease: _Lease,
    now: datetime,
    settings: Settings,
    code: SyncErrorCode,
) -> None:
    # Records why the sync ended and frees its lease, in a fresh transaction.
    try:
        await db.rollback()
        await _record_failure(
            db,
            tenant_id,
            set_id,
            lease,
            code=code,
            message=_RELEASE_MESSAGES[code],
            regain_seconds=None,
            now=now,
            settings=settings,
        )
    except AdSpendSyncLeaseLostError:
        return
    except Exception:
        # The caller re-raises the original failure; only this record is lost (the lease then
        # runs out as after a killed process).
        logger.exception(
            "ad spend sync could not record its end tenant=%s social_set=%s", tenant_id, set_id
        )
        await db.rollback()


async def _run(
    db: AsyncSession,
    account: SocialSetAdAccount,
    sync: AdSpendSync,
    lease: _Lease,
    *,
    graph: MetaAdsReportGraph,
    cipher: TokenCipher,
    settings: Settings,
    now: datetime,
) -> SyncResult:
    tenant_id, set_id = account.tenant_id, account.social_set_id
    try:
        if account.token_encrypted is None:  # pragma: no cover - unreadable_reason refuses it
            raise TokenDecryptError
        token = SecretStr(
            cipher.decrypt(account.token_encrypted, context=_token_context(tenant_id, account.id))
        )
    except TokenDecryptError:
        failed = await _record_failure(
            db,
            tenant_id,
            set_id,
            lease,
            code=SyncErrorCode.TOKEN_UNREADABLE,
            message="The stored ad account token can't be read; connect the ad account again.",
            regain_seconds=None,
            now=now,
            settings=settings,
        )
        return SyncResult(SyncOutcome.FAILED, failed)
    today = await local_day(db, now, account.timezone_name)
    window = _window(sync, today.day, settings)
    await db.commit()
    reports: list[AdsReport] = []
    try:
        for number, (since, until) in enumerate(slices(window)):
            if number:
                await _extend(db, tenant_id, set_id, lease, settings)
            reports.append(
                await graph.ads_report(
                    token,
                    account.ad_account_id,
                    since=since,
                    until=until,
                    usage_ceiling_pct=settings.ad_spend_usage_ceiling_pct,
                )
            )
    except MetaGraphError as exc:
        code = _ERROR_CODES.get(type(exc)) or (
            SyncErrorCode.TOKEN_INVALID if exc.token_invalid else SyncErrorCode.META_ERROR
        )
        regain = exc.regain_seconds if isinstance(exc, MetaThrottledError) else None
        message = str(exc)
        if code is SyncErrorCode.REPORT_TOO_LARGE:
            message = (
                f"Meta's report for {since} to {until} is larger than the sync reads "
                f"({REPORT_MAX_PAGES} pages a listing); tried again in "
                f"{settings.ad_spend_retry_max_seconds // 3600} h. {message}"
            )
        failed = await _record_failure(
            db,
            tenant_id,
            set_id,
            lease,
            code=code,
            message=message,
            regain_seconds=regain,
            now=now,
            settings=settings,
        )
        return SyncResult(failed.last_outcome or SyncOutcome.FAILED, failed)
    return await _store(
        db, account, lease, _merged(reports), window=window, today=today, now=now, settings=settings
    )


async def _previous_pacing(db: AsyncSession, account: SocialSetAdAccount) -> dict[str, PacingState]:
    rows = await db.execute(
        select(AdCampaign.meta_campaign_id, AdCampaign.pacing_state).where(
            AdCampaign.tenant_id == account.tenant_id,
            AdCampaign.social_set_id == account.social_set_id,
            AdCampaign.ad_account_id == account.ad_account_id,
        )
    )
    return {row.meta_campaign_id: row.pacing_state for row in rows}


async def _pacing_event(
    db: AsyncSession,
    account: SocialSetAdAccount,
    campaign: MetaCampaign | None,
    campaign_id: str,
    before: PacingState | None,
    pacing: Pacing,
) -> None:
    was_alert = before in ALERT_STATES
    is_alert = pacing.state in ALERT_STATES
    if pacing.state == before or not (was_alert or is_alert):
        return
    action = AccessEventAction.AD_PACING_ALERT if is_alert else AccessEventAction.AD_PACING_CLEARED
    details: dict[str, object] = {
        "ad_account_id": account.ad_account_id,
        "meta_campaign_id": campaign_id,
        "campaign_name": campaign.name if campaign else None,
        "from_state": before.value if before else None,
        "to_state": pacing.state.value,
        "ratio": str(pacing.ratio) if pacing.ratio is not None else None,
        "expected_spend": str(pacing.expected) if pacing.expected is not None else None,
        "actual_spend": str(pacing.actual) if pacing.actual is not None else None,
        "currency": account.currency,
    }
    await record_event(
        db,
        account.tenant_id,
        action,
        actor=None,
        social_set_id=account.social_set_id,
        details=details,
    )
    log = logger.warning if is_alert else logger.info
    log(
        "ad pacing %s tenant=%s social_set=%s campaign=%s state=%s ratio=%s",
        "alert" if is_alert else "cleared",
        account.tenant_id,
        account.social_set_id,
        campaign_id,
        pacing.state.value,
        pacing.ratio,
    )


@dataclass(frozen=True, slots=True)
class _Report:
    # The report with each campaign, ad and day once (Meta may repeat one across pages).

    campaigns: tuple[MetaCampaign, ...]
    ads: tuple[MetaAd, ...]
    campaign_days: tuple[MetaInsightDay, ...]
    ad_days: tuple[MetaInsightDay, ...]
    # Ad sets that spent on the account's current day (daily budgets of paused ones count then),
    # and what each spent then.
    delivered_today: frozenset[str]
    adset_today: Mapping[str, Decimal]


def _unique_days(days: Iterable[MetaInsightDay]) -> tuple[MetaInsightDay, ...]:
    return tuple({(d.object_id, d.day): d for d in days}.values())


def _deduplicated(report: AdsReport, today: date) -> _Report:
    ads = tuple({ad.ad_id: ad for ad in report.ads}.values())
    ad_days = _unique_days(report.ad_days)
    adset_of = {ad.ad_id: ad.adset_id for ad in ads}
    adset_today: dict[str, Decimal] = {}
    for day in ad_days:
        # Insights names the ad set even for ads the listing leaves out (deleted ones).
        adset = day.adset_id or adset_of.get(day.object_id)
        if day.day == today and adset is not None:
            adset_today[adset] = adset_today.get(adset, Decimal(0)) + day.spend
    return _Report(
        campaigns=tuple({c.campaign_id: c for c in report.campaigns}.values()),
        ads=ads,
        campaign_days=_unique_days(report.campaign_days),
        ad_days=ad_days,
        delivered_today=frozenset(a for a, spend in adset_today.items() if spend > 0),
        adset_today=MappingProxyType(adset_today),
    )


def _metric_rows(
    account: SocialSetAdAccount,
    level: MetricLevel,
    days: Sequence[MetaInsightDay],
    window: tuple[date, date],
    now: datetime,
) -> list[dict[str, object]]:
    since, until = window
    return [
        {
            "id": uuid4(),
            "tenant_id": account.tenant_id,
            "social_set_id": account.social_set_id,
            "ad_account_id": account.ad_account_id,
            "level": level,
            "meta_object_id": day.object_id,
            "meta_campaign_id": day.campaign_id,
            "metric_date": day.day,
            "currency": account.currency,
            "spend": day.spend,
            "impressions": day.impressions,
            "clicks": day.clicks,
            "results": day.results,
            "result_indicator": day.result_indicator,
            "synced_at": now,
        }
        for day in days
        if since <= day.day <= until
    ]


async def _replace_metrics(
    db: AsyncSession,
    account: SocialSetAdAccount,
    report: _Report,
    window: tuple[date, date],
    now: datetime,
) -> None:
    # The window's days are replaced as a whole: a day Meta no longer reports goes away, and a
    # day read twice is stored once.
    await db.execute(
        delete(AdDailyMetric).where(
            AdDailyMetric.tenant_id == account.tenant_id,
            AdDailyMetric.social_set_id == account.social_set_id,
            AdDailyMetric.ad_account_id == account.ad_account_id,
            AdDailyMetric.metric_date.between(*window),
        )
    )
    rows = _metric_rows(account, MetricLevel.CAMPAIGN, report.campaign_days, window, now)
    rows += _metric_rows(account, MetricLevel.AD, report.ad_days, window, now)
    for chunk in batched(rows, _UPSERT_CHUNK, strict=False):
        await db.execute(pg_insert(AdDailyMetric), list(chunk))


async def _upsert_ads(
    db: AsyncSession, account: SocialSetAdAccount, ads: Sequence[MetaAd], now: datetime
) -> None:
    kept = ("meta_campaign_id", "meta_adset_id", "name", "configured_status", "effective_status")
    for chunk in batched(ads, _UPSERT_CHUNK, strict=False):
        statement = pg_insert(AdCampaignAd).values(
            [
                {
                    "id": uuid4(),
                    "tenant_id": account.tenant_id,
                    "social_set_id": account.social_set_id,
                    "ad_account_id": account.ad_account_id,
                    "meta_ad_id": ad.ad_id,
                    "meta_campaign_id": ad.campaign_id,
                    "meta_adset_id": ad.adset_id,
                    "name": ad.name[:400],
                    "configured_status": ad.status,
                    "effective_status": ad.effective_status,
                    "first_seen_at": now,
                    "last_seen_at": now,
                    "updated_at": now,
                }
                for ad in chunk
            ]
        )
        await db.execute(
            statement.on_conflict_do_update(
                index_elements=["tenant_id", "social_set_id", "ad_account_id", "meta_ad_id"],
                set_={
                    **{name: statement.excluded[name] for name in kept},
                    "last_seen_at": statement.excluded.last_seen_at,
                    "updated_at": statement.excluded.updated_at,
                },
            )
        )


async def _upsert_campaigns(
    db: AsyncSession,
    account: SocialSetAdAccount,
    report: _Report,
    source: AdsReport,
    today: LocalDay,
    now: datetime,
    settings: Settings,
) -> int:
    before = await _previous_pacing(db, account)
    today_spend: dict[str, Decimal] = {}
    for day in report.campaign_days:
        if day.day == today.day:
            today_spend[day.object_id] = today_spend.get(day.object_id, Decimal(0)) + day.spend
    alerts = 0
    rows: list[dict[str, object]] = []
    for campaign in report.campaigns:
        budget = campaign_budget(campaign, source.ad_sets, account.currency, report.delivered_today)
        lifetime = source.lifetime_spend.get(campaign.campaign_id, Decimal(0))
        paced_today, paced_lifetime = budget_spend(
            budget,
            campaign_today=today_spend.get(campaign.campaign_id, Decimal(0)),
            campaign_lifetime=lifetime,
            adset_today=report.adset_today,
            adset_lifetime=source.adset_lifetime_spend,
        )
        pacing = evaluate_pacing(
            effective_status=campaign.effective_status,
            budget=budget,
            today_spend=paced_today,
            lifetime_spend=paced_lifetime,
            now=now,
            local_day=today,
            tolerance_pct=settings.ad_pacing_tolerance_pct,
        )
        alerts += pacing.state in ALERT_STATES
        await _pacing_event(
            db, account, campaign, campaign.campaign_id, before.get(campaign.campaign_id), pacing
        )
        rows.append(
            {
                "id": uuid4(),
                "tenant_id": account.tenant_id,
                "social_set_id": account.social_set_id,
                "ad_account_id": account.ad_account_id,
                "meta_campaign_id": campaign.campaign_id,
                "name": campaign.name[:400],
                "objective": campaign.objective,
                "configured_status": campaign.status,
                "effective_status": campaign.effective_status,
                "currency": account.currency,
                "budget_type": budget.type,
                "budget_level": budget.level,
                "budget_amount": budget.amount,
                "start_time": budget.start_time,
                "stop_time": budget.stop_time,
                "lifetime_spend": lifetime,
                "pacing_state": pacing.state,
                "pacing_ratio": pacing.ratio,
                "pacing_expected_spend": pacing.expected,
                "pacing_actual_spend": pacing.actual,
                "pacing_evaluated_at": now,
                "pacing_email_owed": pacing.state in ALERT_STATES,
                "first_seen_at": now,
                "last_seen_at": now,
                "updated_at": now,
            }
        )
    unchanged = {"id", "tenant_id", "social_set_id", "ad_account_id", "meta_campaign_id"}
    unchanged.add("first_seen_at")
    for chunk in batched(rows, _UPSERT_CHUNK, strict=False):
        statement = pg_insert(AdCampaign).values(list(chunk))
        stored: dict[str, ColumnElement[Any]] = {
            name: statement.excluded[name] for name in rows[0] if name not in unchanged
        }
        # A new alert state owes an email (NRC-100); the same one keeps what it still owes, so an
        # email that could not be queued is not forgotten; any other state owes none. AdCampaign's
        # columns are the row as it was before this update.
        stored["pacing_email_owed"] = case(
            (statement.excluded.pacing_state.not_in(ALERT_STATES), false()),
            (AdCampaign.pacing_state != statement.excluded.pacing_state, true()),
            else_=AdCampaign.pacing_email_owed,
        )
        await db.execute(
            statement.on_conflict_do_update(
                index_elements=["tenant_id", "social_set_id", "ad_account_id", "meta_campaign_id"],
                set_=stored,
            )
        )
    await _not_listed(db, account, {c.campaign_id for c in report.campaigns}, before, now)
    return alerts


async def _not_listed(
    db: AsyncSession,
    account: SocialSetAdAccount,
    listed: set[str],
    before: Mapping[str, PacingState],
    now: datetime,
) -> None:
    # Campaigns Meta no longer lists (deleted) stop pacing; an open alert on one is cleared.
    gone = [campaign_id for campaign_id in before if campaign_id not in listed]
    for campaign_id in gone:
        await _pacing_event(db, account, None, campaign_id, before[campaign_id], _NOT_RUNNING)
    for chunk in batched(gone, _UPSERT_CHUNK, strict=False):
        await db.execute(
            update(AdCampaign)
            .where(
                AdCampaign.tenant_id == account.tenant_id,
                AdCampaign.social_set_id == account.social_set_id,
                AdCampaign.ad_account_id == account.ad_account_id,
                AdCampaign.meta_campaign_id.in_(chunk),
            )
            .values(
                pacing_state=PacingState.NOT_RUNNING,
                pacing_ratio=None,
                pacing_expected_spend=None,
                pacing_actual_spend=None,
                pacing_evaluated_at=now,
                pacing_email_owed=False,
                updated_at=now,
            )
            .execution_options(synchronize_session=False)
        )


def coverage(first: date | None, last: date | None, window: tuple[date, date]) -> tuple[date, date]:
    """The days the stored figures cover once this window is stored.

    A window starting after the day that follows the covered ones (the set was not synced for
    longer than the backfill) leaves days nobody read, so the coverage restarts at the window.
    """
    since, until = window
    if first is None or last is None or since > last + timedelta(days=1):
        return since, until
    return min(since, first), max(until, last)


async def _queue_alert_email(db: AsyncSession, account: SocialSetAdAccount, now: datetime) -> None:
    # NRC-100: what is still to be emailed, as one email. Its own savepoint, like the alerts: a
    # failure is logged and the sync goes on. What is owed is stored on the alert and campaign
    # rows outside this savepoint, so the next sync queues it.
    try:
        async with db.begin_nested():
            await queue_ad_alerts(db, account, now)
    except SQLAlchemyError as error:
        logger.exception(
            "alert email not queued tenant=%s social_set=%s sqlstate=%s",
            account.tenant_id,
            account.social_set_id,
            getattr(getattr(error, "orig", None), "sqlstate", None),
        )


async def _store(
    db: AsyncSession,
    account: SocialSetAdAccount,
    lease: _Lease,
    report: AdsReport,
    *,
    window: tuple[date, date],
    today: LocalDay,
    now: datetime,
    settings: Settings,
) -> SyncResult:
    sync = await _fence(db, account.tenant_id, account.social_set_id, lease)
    unique = _deduplicated(report, today.day)
    alerts = await _upsert_campaigns(db, account, unique, report, today, now, settings)
    await _upsert_ads(db, account, unique.ads, now)
    # Same transaction as the ads, so an alert never exists for an ad the sync did not store. A
    # savepoint keeps a failing alert write from failing the spend sync; the error is logged.
    try:
        async with db.begin_nested():
            await record_disapprovals(db, account, unique.ads, now)
    except SQLAlchemyError as error:
        logger.exception(
            "policy alert write failed tenant=%s social_set=%s sqlstate=%s",
            account.tenant_id,
            account.social_set_id,
            getattr(getattr(error, "orig", None), "sqlstate", None),
        )
    await _queue_alert_email(db, account, now)
    await _replace_metrics(db, account, unique, window, now)
    sync.synced_from_date, sync.synced_to_date = coverage(
        sync.synced_from_date, sync.synced_to_date, window
    )
    sync.last_attempt_at = now
    sync.last_synced_at = now
    sync.last_outcome = SyncOutcome.SUCCEEDED
    sync.last_trigger = _trigger(sync)
    sync.last_error_code = None
    sync.last_error_message = None
    sync.consecutive_failures = 0
    sync.next_attempt_at = now + timedelta(seconds=settings.ad_spend_sync_interval_seconds)
    sync.manual_requested_at = None
    sync.peak_usage_pct = report.peak_usage_pct
    sync.lease_until = None
    sync.updated_at = now
    await db.commit()
    since, until = window
    days = (until - since).days + 1
    logger.info(
        "ad spend synced tenant=%s social_set=%s campaigns=%s ads=%s days=%s alerts=%s usage=%s",
        account.tenant_id,
        account.social_set_id,
        len(unique.campaigns),
        len(unique.ads),
        days,
        alerts,
        report.peak_usage_pct,
    )
    return SyncResult(
        SyncOutcome.SUCCEEDED,
        sync,
        campaigns=len(unique.campaigns),
        ads=len(unique.ads),
        days=days,
        pacing_alerts=alerts,
    )


async def request_sync(
    db: AsyncSession, tenant_id: UUID, set_id: UUID, *, settings: Settings
) -> AdSpendSyncRequestRead:
    """Mark the set due now, for an admin; the scheduled job reads Meta on its next run.

    The session must be bound to tenant_id. Nothing calls Meta here.

    Raises:
        FeatureNotAvailableError: AD_SPEND_SYNC_ENABLED is off.
        NotFoundError: no such set, or it has no ad account.
        AdAccountNotReadableError: the ad account is not usable or lacks ads_read.
        AdSpendSyncRunningError: a sync of this set is running.
        AdSpendSyncTooSoonError: within the manual interval of the last attempt or request, or
            while Meta's limit cools down.
    """
    if not settings.ad_spend_sync_enabled:
        raise FeatureNotAvailableError("Ad spend sync is not switched on here.")
    now = _now()
    account = await _ad_account(db, tenant_id, set_id)
    reason = unreadable_reason(account)
    if reason is not None:
        state = account.state.value
        await db.rollback()
        raise AdAccountNotReadableError(reason, details={"state": state})
    previous = await _sync_row(db, tenant_id, set_id)
    if previous is not None and previous.ad_account_id == account.ad_account_id:
        earliest = _earliest_manual(previous, settings)
        if earliest is not None and now < earliest and not _leased(previous, now):
            await db.rollback()
            raise AdSpendSyncTooSoonError(details={"retry_after_at": earliest.isoformat()})
    # Due from the database's clock, which ad_spend_sync_due() compares with.
    statement = pg_insert(AdSpendSync).values(
        id=uuid4(),
        tenant_id=tenant_id,
        social_set_id=set_id,
        ad_account_id=account.ad_account_id,
        consecutive_failures=0,
        next_attempt_at=func.now(),
        manual_requested_at=now,
    )
    requested = await db.scalar(
        statement.on_conflict_do_update(
            index_elements=["tenant_id", "social_set_id"],
            set_={"next_attempt_at": func.now(), "manual_requested_at": now, "updated_at": now},
            where=_lease_is_free(now),
        ).returning(AdSpendSync.id)
    )
    if requested is None:
        await db.rollback()
        raise AdSpendSyncRunningError
    await db.commit()
    sync = await _sync_row(db, tenant_id, set_id)
    logger.info("ad spend sync requested tenant=%s social_set=%s", tenant_id, set_id)
    return AdSpendSyncRequestRead(
        requested_at=now, freshness=freshness(sync, account, now, settings, None)
    )


def _leased(sync: AdSpendSync, now: datetime) -> bool:
    return sync.lease_until is not None and sync.lease_until > now


def _earliest_manual(sync: AdSpendSync, settings: Settings) -> datetime | None:
    interval = timedelta(seconds=settings.ad_spend_manual_min_interval_seconds)
    times = [t + interval for t in (sync.last_attempt_at, sync.manual_requested_at) if t]
    if sync.last_outcome is SyncOutcome.THROTTLED and sync.next_attempt_at is not None:
        times.append(sync.next_attempt_at)
    return max(times, default=None)


# ---- Reads


def freshness(
    sync: AdSpendSync | None,
    account: SocialSetAdAccount,
    now: datetime,
    settings: Settings,
    window: tuple[date, date] | None,
) -> AdSpendFreshness:
    # NRC-45-style freshness of the stored figures for the set's current ad account.
    current = sync if sync is not None and sync.ad_account_id == account.ad_account_id else None
    paused = (
        "Ad spend sync is not switched on here (AD_SPEND_SYNC_ENABLED)."
        if not settings.ad_spend_sync_enabled
        else unreadable_reason(account)
    )
    synced_at = current.last_synced_at if current else None
    stale_after = timedelta(seconds=settings.ad_spend_stale_after_seconds)
    if synced_at is None:
        status = FreshnessStatus.NEVER_SYNCED
    elif now - synced_at > stale_after:
        status = FreshnessStatus.STALE
    else:
        status = FreshnessStatus.FRESH
    first = current.synced_from_date if current else None
    last = current.synced_to_date if current else None
    covers = (
        window is not None
        and first is not None
        and last is not None
        and first <= window[0]
        and window[1] <= last
    )
    settled = last - timedelta(days=settings.ad_spend_sync_lookback_days) if last else None
    return AdSpendFreshness(
        status=status,
        as_of=now,
        last_synced_at=synced_at,
        last_attempt_at=current.last_attempt_at if current else None,
        last_outcome=current.last_outcome if current else None,
        last_trigger=current.last_trigger if current else None,
        last_error_code=current.last_error_code if current else None,
        last_error_message=current.last_error_message if current else None,
        next_sync_after=current.next_attempt_at if current else None,
        stale_after_seconds=settings.ad_spend_stale_after_seconds,
        synced_from_date=first,
        synced_to_date=last,
        covers_window=covers,
        complete=bool(covers and window is not None and settled and window[1] <= settled),
        sync_paused_reason=paused,
    )


def _metrics(
    spend: Decimal | None, impressions: int | None, clicks: int | None, results: int | None
) -> SpendMetrics:
    total = _money(spend or Decimal(0))
    return SpendMetrics(
        spend=total,
        impressions=impressions or 0,
        clicks=clicks or 0,
        results=results,
        cost_per_result=_money(total / results) if results else None,
    )


def _window_filter(
    account: SocialSetAdAccount,
    sync: AdSpendSync | None,
    level: MetricLevel,
    window: SpendWindowQuery,
) -> list[ColumnElement[bool]]:
    # Only days the current coverage holds count: rows of days outside it (left from before a gap
    # or an earlier binding of this ad account) are never added in.
    current = sync if sync is not None and sync.ad_account_id == account.ad_account_id else None
    first = current.synced_from_date if current else None
    last = current.synced_to_date if current else None
    covered: ColumnElement[bool] = (
        AdDailyMetric.metric_date.between(first, last)
        if first is not None and last is not None
        else false()
    )
    return [
        AdDailyMetric.tenant_id == account.tenant_id,
        AdDailyMetric.social_set_id == account.social_set_id,
        AdDailyMetric.ad_account_id == account.ad_account_id,
        AdDailyMetric.level == level,
        AdDailyMetric.metric_date.between(window.from_date, window.to_date),
        covered,
    ]


def _sums() -> tuple[Label[Decimal], Label[int], Label[int], Label[int]]:
    # SUM of a bigint is numeric in Postgres; the counts go back to bigint.
    return (
        func.sum(AdDailyMetric.spend).label("spend"),
        cast(func.sum(AdDailyMetric.impressions), BigInteger).label("impressions"),
        cast(func.sum(AdDailyMetric.clicks), BigInteger).label("clicks"),
        cast(func.sum(AdDailyMetric.results), BigInteger).label("results"),
    )


def _pacing_read(campaign: AdCampaign, settings: Settings) -> PacingRead:
    return PacingRead(
        state=campaign.pacing_state,
        alert=campaign.pacing_state in ALERT_STATES,
        ratio=campaign.pacing_ratio,
        expected_spend=_money(campaign.pacing_expected_spend)
        if campaign.pacing_expected_spend is not None
        else None,
        actual_spend=_money(campaign.pacing_actual_spend)
        if campaign.pacing_actual_spend is not None
        else None,
        tolerance_pct=settings.ad_pacing_tolerance_pct,
        evaluated_at=campaign.pacing_evaluated_at,
    )


async def _codes_of(
    db: AsyncSession,
    account: SocialSetAdAccount,
    level: MetricLevel,
    object_ids: Collection[str],
) -> dict[str, set[str]]:
    # The campaign codes of the ad runs on each Meta campaign (or ad) of this ad account.
    if not object_ids:
        return {}
    column = AdRun.meta_campaign_id if level is MetricLevel.CAMPAIGN else AdRun.meta_ad_id
    rows = await db.execute(
        select(column.label("object_id"), AdRun.campaign_code).where(
            AdRun.tenant_id == account.tenant_id,
            AdRun.social_set_id == account.social_set_id,
            AdRun.meta_ad_account_id == account.ad_account_id,
            AdRun.campaign_code.is_not(None),
            column.in_(object_ids),
        )
    )
    codes: dict[str, set[str]] = {}
    for row in rows:
        codes.setdefault(row.object_id, set()).add(row.campaign_code)
    return codes


async def _recruitment_by_object(
    db: AsyncSession,
    account: SocialSetAdAccount,
    level: MetricLevel,
    object_ids: Collection[str],
    window: SpendWindowQuery,
) -> tuple[dict[str, set[str]], dict[str, recruitment_figures.Totals]]:
    codes = await _codes_of(db, account, level, object_ids)
    every_code = {code for found in codes.values() for code in found}
    by_code = await recruitment_figures.totals_by_code(
        db, account.tenant_id, every_code, (window.from_date, window.to_date)
    )
    return codes, by_code


def _object_recruitment(
    codes: Mapping[str, set[str]],
    by_code: Mapping[str, recruitment_figures.Totals],
    object_id: str,
    spend: Decimal | None,
) -> RecruitmentFigures:
    found = codes.get(object_id, set())
    return recruitment_figures.figures(recruitment_figures.combined(by_code, found), spend)


async def _account_recruitment(
    db: AsyncSession,
    account: SocialSetAdAccount,
    where: Sequence[ColumnElement[bool]],
    window: SpendWindowQuery,
) -> RecruitmentFigures:
    # Every ad run with a campaign code on this ad account; spend counts their campaigns only,
    # so campaigns made outside the module don't lower the cost per enrolled.
    runs = (
        await db.execute(
            select(AdRun.campaign_code, AdRun.meta_campaign_id).where(
                AdRun.tenant_id == account.tenant_id,
                AdRun.social_set_id == account.social_set_id,
                AdRun.meta_ad_account_id == account.ad_account_id,
                AdRun.campaign_code.is_not(None),
            )
        )
    ).all()
    codes = {run.campaign_code for run in runs}
    campaign_ids = {run.meta_campaign_id for run in runs if run.meta_campaign_id is not None}
    spend = (
        await db.scalar(
            select(func.sum(AdDailyMetric.spend)).where(
                *where, AdDailyMetric.meta_object_id.in_(campaign_ids)
            )
        )
        if campaign_ids
        else None
    )
    by_code = await recruitment_figures.totals_by_code(
        db, account.tenant_id, codes, (window.from_date, window.to_date)
    )
    return recruitment_figures.figures(recruitment_figures.combined(by_code, codes), spend)


async def spend_summary(
    db: AsyncSession, tenant_id: UUID, set_id: UUID, window: SpendWindowQuery, settings: Settings
) -> AdSpendSummaryRead:
    now = _now()
    account = await _ad_account(db, tenant_id, set_id)
    sync = await _sync_row(db, tenant_id, set_id)
    fresh = freshness(sync, account, now, settings, (window.from_date, window.to_date))
    where = _window_filter(account, sync, MetricLevel.CAMPAIGN, window)
    totals = (await db.execute(select(*_sums()).where(*where))).one()
    per_day = {
        row.metric_date: row
        for row in await db.execute(
            select(AdDailyMetric.metric_date, *_sums())
            .where(*where)
            .group_by(AdDailyMetric.metric_date)
        )
    }
    of_account = (
        AdCampaign.tenant_id == tenant_id,
        AdCampaign.social_set_id == set_id,
        AdCampaign.ad_account_id == account.ad_account_id,
    )
    # Campaigns Meta listed at the last successful sync of this binding (each sync stamps them
    # with its time). Nothing counts before that sync: rows left from an earlier binding of the
    # same ad account are not shown, nor are their alerts.
    synced_at = fresh.last_synced_at
    listed: ColumnElement[bool] = (
        AdCampaign.last_seen_at >= synced_at if synced_at is not None else false()
    )
    in_alert = AdCampaign.pacing_state.in_(ALERT_STATES)
    campaign_count = await db.scalar(
        select(func.count()).select_from(AdCampaign).where(*of_account, listed)
    )
    alert_count = await db.scalar(
        select(func.count()).select_from(AdCampaign).where(*of_account, listed, in_alert)
    )
    alerts = (
        await db.scalars(
            select(AdCampaign)
            .where(*of_account, listed, in_alert)
            .order_by(AdCampaign.meta_campaign_id)
            .limit(MAX_PACING_ALERTS)
        )
    ).all()
    recruitment = await _account_recruitment(db, account, where, window)
    first, last = fresh.synced_from_date, fresh.synced_to_date
    days: list[SpendDay] = []
    day = window.from_date
    while day <= window.to_date:
        synced = first is not None and last is not None and first <= day <= last
        row = per_day.get(day)
        days.append(
            SpendDay(
                date=day,
                synced=synced,
                metrics=_metrics(
                    row.spend if row else None,
                    row.impressions if row else None,
                    row.clicks if row else None,
                    row.results if row else None,
                )
                if synced
                else None,
            )
        )
        day += timedelta(days=1)
    return AdSpendSummaryRead(
        social_set_id=set_id,
        ad_account_id=account.ad_account_id,
        currency=account.currency,
        window=SpendWindow(
            from_date=window.from_date, to_date=window.to_date, time_zone=account.timezone_name
        ),
        freshness=fresh,
        totals=_metrics(totals.spend, totals.impressions, totals.clicks, totals.results),
        daily=days,
        campaigns=campaign_count or 0,
        pacing_alert_count=alert_count or 0,
        pacing_alerts=[
            PacingAlertRead(
                meta_campaign_id=c.meta_campaign_id, name=c.name, pacing=_pacing_read(c, settings)
            )
            for c in alerts
        ],
        recruitment=recruitment,
        pending=[],
    )


async def list_campaigns(
    db: AsyncSession, tenant_id: UUID, set_id: UUID, query: SpendPageQuery, settings: Settings
) -> AdCampaignPage:
    now = _now()
    account = await _ad_account(db, tenant_id, set_id)
    sync = await _sync_row(db, tenant_id, set_id)
    totals = (
        select(AdDailyMetric.meta_object_id.label("object_id"), *_sums())
        .where(*_window_filter(account, sync, MetricLevel.CAMPAIGN, query))
        .group_by(AdDailyMetric.meta_object_id)
        .subquery()
    )
    statement = (
        select(AdCampaign, totals.c.spend, totals.c.impressions, totals.c.clicks, totals.c.results)
        .outerjoin(totals, totals.c.object_id == AdCampaign.meta_campaign_id)
        .where(
            AdCampaign.tenant_id == tenant_id,
            AdCampaign.social_set_id == set_id,
            AdCampaign.ad_account_id == account.ad_account_id,
        )
        .order_by(AdCampaign.meta_campaign_id)
        .limit(query.limit + 1)
    )
    if query.cursor is not None:
        statement = statement.where(AdCampaign.meta_campaign_id > query.cursor)
    rows = (await db.execute(statement)).all()
    page = rows[: query.limit]
    codes, by_code = await _recruitment_by_object(
        db, account, MetricLevel.CAMPAIGN, [row[0].meta_campaign_id for row in page], query
    )
    return AdCampaignPage(
        window=SpendWindow(
            from_date=query.from_date, to_date=query.to_date, time_zone=account.timezone_name
        ),
        freshness=freshness(sync, account, now, settings, (query.from_date, query.to_date)),
        items=[
            AdCampaignRead(
                meta_campaign_id=c.meta_campaign_id,
                name=c.name,
                objective=c.objective,
                configured_status=c.configured_status,
                effective_status=c.effective_status,
                currency=c.currency,
                budget=BudgetRead(
                    type=c.budget_type,
                    level=c.budget_level,
                    amount=_money(c.budget_amount) if c.budget_amount is not None else None,
                    start_time=c.start_time,
                    stop_time=c.stop_time,
                ),
                lifetime_spend=_money(c.lifetime_spend),
                pacing=_pacing_read(c, settings),
                metrics=_metrics(spend, impressions, clicks, results),
                recruitment=_object_recruitment(codes, by_code, c.meta_campaign_id, spend),
                last_seen_at=c.last_seen_at,
            )
            for c, spend, impressions, clicks, results in page
        ],
        next_cursor=page[-1][0].meta_campaign_id if len(rows) > query.limit else None,
    )


async def list_ads(
    db: AsyncSession,
    tenant_id: UUID,
    set_id: UUID,
    campaign_id: str,
    query: SpendPageQuery,
    settings: Settings,
) -> AdPage:
    now = _now()
    account = await _ad_account(db, tenant_id, set_id)
    known = await db.scalar(
        select(AdCampaign.id).where(
            AdCampaign.tenant_id == tenant_id,
            AdCampaign.social_set_id == set_id,
            AdCampaign.ad_account_id == account.ad_account_id,
            AdCampaign.meta_campaign_id == campaign_id,
        )
    )
    if known is None:
        raise NotFoundError("Campaign not found.")
    sync = await _sync_row(db, tenant_id, set_id)
    totals = (
        select(AdDailyMetric.meta_object_id.label("object_id"), *_sums())
        .where(
            *_window_filter(account, sync, MetricLevel.AD, query),
            AdDailyMetric.meta_campaign_id == campaign_id,
        )
        .group_by(AdDailyMetric.meta_object_id)
        .subquery()
    )
    statement = (
        select(
            AdCampaignAd, totals.c.spend, totals.c.impressions, totals.c.clicks, totals.c.results
        )
        .outerjoin(totals, totals.c.object_id == AdCampaignAd.meta_ad_id)
        .where(
            AdCampaignAd.tenant_id == tenant_id,
            AdCampaignAd.social_set_id == set_id,
            AdCampaignAd.ad_account_id == account.ad_account_id,
            AdCampaignAd.meta_campaign_id == campaign_id,
        )
        .order_by(AdCampaignAd.meta_ad_id)
        .limit(query.limit + 1)
    )
    if query.cursor is not None:
        statement = statement.where(AdCampaignAd.meta_ad_id > query.cursor)
    rows = (await db.execute(statement)).all()
    page = rows[: query.limit]
    codes, by_code = await _recruitment_by_object(
        db, account, MetricLevel.AD, [row[0].meta_ad_id for row in page], query
    )
    return AdPage(
        window=SpendWindow(
            from_date=query.from_date, to_date=query.to_date, time_zone=account.timezone_name
        ),
        freshness=freshness(sync, account, now, settings, (query.from_date, query.to_date)),
        items=[
            AdRead(
                meta_ad_id=ad.meta_ad_id,
                meta_campaign_id=ad.meta_campaign_id,
                meta_adset_id=ad.meta_adset_id,
                name=ad.name,
                configured_status=ad.configured_status,
                effective_status=ad.effective_status,
                metrics=_metrics(spend, impressions, clicks, results),
                recruitment=_object_recruitment(codes, by_code, ad.meta_ad_id, spend),
                last_seen_at=ad.last_seen_at,
            )
            for ad, spend, impressions, clicks, results in page
        ],
        next_cursor=page[-1][0].meta_ad_id if len(rows) > query.limit else None,
    )
