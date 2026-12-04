"""Ad spend and results per campaign and ad, synced from Meta (NRC-54).

A sync reads one social set's ad account with the token NRC-51 stored (decrypted here, never
logged or returned): campaigns, ad sets (for budgets), ads, daily Insights per campaign and per
ad for the last AD_SPEND_SYNC_LOOKBACK_DAYS days, and lifetime spend per campaign. All of it is
read with GETs and only aggregate figures come back; nothing about a patient, lead or person is
sent to Meta.

Writes happen in one transaction after Meta answered everything, so a failed or throttled sync
records the failure and leaves the last good figures untouched. Each sync replaces the days it
read, so reading a day again overwrites it and never adds to it.

Pacing (per campaign, evaluated at each successful sync, formula in evaluate_pacing) raises an
AD_PACING_ALERT event in social_access_events and a warning log line when a campaign enters
AHEAD or OVER_BUDGET, and AD_PACING_CLEARED when it leaves them.
"""

import logging
import secrets
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from types import MappingProxyType
from typing import Final
from uuid import UUID, uuid4

from pydantic import SecretStr
from sqlalchemy import (
    BigInteger,
    ColumnElement,
    Label,
    cast,
    delete,
    func,
    or_,
    select,
    text,
    update,
)
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.crypto import TokenCipher, TokenDecryptError
from app.core.errors import (
    AdAccountNotReadableError,
    AdSpendSyncRunningError,
    AdSpendSyncTooSoonError,
    DependencyUnavailableError,
    FeatureNotAvailableError,
    NotFoundError,
)
from app.models import (
    AdCampaign,
    AdCampaignAd,
    AdDailyMetric,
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
    SyncOutcome,
    SyncTrigger,
)
from app.models.social_access import AccessEventAction
from app.schemas.ad_spend import (
    AdCampaignPage,
    AdCampaignRead,
    AdPage,
    AdRead,
    AdSpendFreshness,
    AdSpendSummaryRead,
    AdSpendSyncRead,
    BudgetRead,
    FreshnessStatus,
    PacingAlertRead,
    PacingRead,
    PendingFigure,
    SpendDay,
    SpendMetrics,
    SpendPageQuery,
    SpendWindow,
    SpendWindowQuery,
)
from app.services.account_access import record_event
from app.services.channel_accounts import PUBLISHABLE
from app.services.meta_ads import READ_SCOPE
from app.services.meta_graph import (
    AdsReport,
    MetaAdSet,
    MetaAdsReportGraph,
    MetaCampaign,
    MetaGraphError,
    MetaInsightDay,
    MetaReportTooLargeError,
    MetaThrottledError,
)

logger = logging.getLogger(__name__)

# Meta's currency offsets: budgets come in the currency's minor unit (cents), except these, whose
# offset is 1 (Marketing API "Currencies" reference).
_OFFSET_ONE: Final = frozenset(
    {"CLP", "COP", "CRC", "HUF", "ISK", "IDR", "JPY", "KRW", "PYG", "TWD", "VND"}
)
_CENTS: Final = Decimal("0.01")
_RATIO: Final = Decimal("0.0001")
_ACTIVE: Final = "ACTIVE"
# A sync holds the set this long at most; a crashed one frees it when the time is up.
SYNC_LEASE: Final = timedelta(minutes=15)
# Pacing floors: a budget is never prorated over less than an hour of the day (daily) or a day of
# the flight (lifetime), so the first minutes of delivery don't raise alerts on cents.
_DAILY_FLOOR_SECONDS: Final = 3600
_LIFETIME_FLOOR: Final = timedelta(days=1)
_AFTER_DEC_15: Final = (
    "Comes after 15 Dec: needs a campaign code on every lead and screened and enrolled counts "
    "per campaign."
)
PENDING_FIGURES: Final = (
    PendingFigure(figure="cost_per_enrolled", message=_AFTER_DEC_15, depends_on=["NRC-54"]),
    PendingFigure(figure="screened_per_campaign", message=_AFTER_DEC_15, depends_on=["NRC-54"]),
    PendingFigure(figure="enrolled_per_campaign", message=_AFTER_DEC_15, depends_on=["NRC-54"]),
)
_ERROR_CODES: Final[Mapping[type[MetaGraphError], str]] = MappingProxyType(
    {MetaThrottledError: "THROTTLED", MetaReportTooLargeError: "REPORT_TOO_LARGE"}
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


def to_major(minor: int | None, currency: str) -> Decimal | None:
    """A Marketing API budget (minor units, e.g. cents) in the currency's major unit."""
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


NO_BUDGET: Final = Budget(BudgetType.NONE, BudgetLevel.NONE, None, None, None)


def campaign_budget(campaign: MetaCampaign, ad_sets: Iterable[MetaAdSet], currency: str) -> Budget:
    """The campaign's budget, or the sum of its active ad sets' budgets when it has none.

    Ad set budgets are summed only when all of them use the same kind (all daily or all
    lifetime); a mix has no single figure to pace against and gives NO_BUDGET.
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
    # The active ad sets pace the campaign; while none is active (paused), all of them show
    # the budget it would run with.
    own = [s for s in ad_sets if s.campaign_id == campaign.campaign_id]
    active = [s for s in own if s.effective_status == _ACTIVE] or own
    if active and all(s.daily_budget is not None for s in active):
        total = sum((s.daily_budget or 0 for s in active), 0)
        return Budget(
            BudgetType.DAILY,
            BudgetLevel.AD_SET,
            to_major(total, currency),
            campaign.start_time,
            campaign.stop_time,
        )
    if active and all(s.lifetime_budget is not None for s in active):
        starts = [s.start_time for s in active if s.start_time is not None]
        ends = [s.end_time for s in active if s.end_time is not None]
        total = sum((s.lifetime_budget or 0 for s in active), 0)
        return Budget(
            BudgetType.LIFETIME,
            BudgetLevel.AD_SET,
            to_major(total, currency),
            min(starts) if starts else campaign.start_time,
            # Without an end on every ad set there is no flight to prorate over.
            max(ends) if len(ends) == len(active) else None,
        )
    return NO_BUDGET


@dataclass(frozen=True, slots=True)
class LocalDay:
    """The ad account's calendar day at a moment, with how much of it has passed."""

    day: date
    elapsed_seconds: float
    length_seconds: float


@dataclass(frozen=True, slots=True)
class Pacing:
    state: PacingState
    ratio: Decimal | None
    expected: Decimal | None
    actual: Decimal | None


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
    ratio = actual / expected. OVER_BUDGET when actual > the whole budget (today's, or the
    flight's); AHEAD when ratio >= 1 + tolerance_pct / 100; otherwise ON_TRACK. Not ACTIVE, or
    outside the flight: NOT_RUNNING. No budget, or a lifetime budget without start and stop:
    NO_BUDGET.
    """
    if effective_status != _ACTIVE:
        return Pacing(PacingState.NOT_RUNNING, None, None, None)
    if budget.amount is None or budget.amount <= 0 or budget.type is BudgetType.NONE:
        return Pacing(PacingState.NO_BUDGET, None, None, None)
    if budget.type is BudgetType.DAILY:
        if budget.start_time is not None and now < budget.start_time:
            return Pacing(PacingState.NOT_RUNNING, None, None, None)
        elapsed = max(local_day.elapsed_seconds, _DAILY_FLOOR_SECONDS)
        share = Decimal(min(elapsed / local_day.length_seconds, 1.0))
        actual = today_spend
    else:
        start, stop = budget.start_time, budget.stop_time
        if start is None or stop is None or stop <= start:
            return Pacing(PacingState.NO_BUDGET, None, None, None)
        if now < start:
            return Pacing(PacingState.NOT_RUNNING, None, None, None)
        flight = stop - start
        share = Decimal(min(max(now - start, _LIFETIME_FLOOR) / flight, 1.0))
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


async def _ad_account(db: AsyncSession, tenant_id: UUID, set_id: UUID) -> SocialSetAdAccount:
    found = await db.scalar(
        select(SocialSetAdAccount).where(
            SocialSetAdAccount.tenant_id == tenant_id, SocialSetAdAccount.social_set_id == set_id
        )
    )
    if found is None:
        exists = await db.scalar(
            select(SocialSet.id).where(SocialSet.tenant_id == tenant_id, SocialSet.id == set_id)
        )
        raise NotFoundError("Social set not found." if exists is None else "No ad account.")
    return found


def unreadable_reason(account: SocialSetAdAccount) -> str | None:
    """Why the account can't be synced now, or None when it can."""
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
    return LocalDay(row.day, float(row.elapsed), float(row.length))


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
    """Exponential backoff with jitter (50-100%), from the base up to the max."""
    exponent = min(max(failures - 1, 0), 20)
    delay = min(
        settings.ad_spend_retry_max_seconds, settings.ad_spend_retry_base_seconds * 2.0**exponent
    )
    return delay * _jitter.uniform(0.5, 1.0)


async def _claim(db: AsyncSession, account: SocialSetAdAccount, now: datetime) -> AdSpendSync:
    """Take the set's sync lease, creating its sync row on first use.

    Raises:
        AdSpendSyncRunningError: another sync holds the lease.
    """
    statement = pg_insert(AdSpendSync).values(
        id=uuid4(),
        tenant_id=account.tenant_id,
        social_set_id=account.social_set_id,
        ad_account_id=account.ad_account_id,
        lease_until=now + SYNC_LEASE,
        consecutive_failures=0,
    )
    claimed = await db.scalar(
        statement.on_conflict_do_update(
            index_elements=["tenant_id", "social_set_id"],
            set_={"lease_until": statement.excluded.lease_until},
            where=or_(AdSpendSync.lease_until.is_(None), AdSpendSync.lease_until <= now),
        ).returning(AdSpendSync.id)
    )
    if claimed is None:
        await db.rollback()
        raise AdSpendSyncRunningError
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
    return sync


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


async def _record_failure(
    db: AsyncSession,
    sync: AdSpendSync,
    *,
    code: str,
    message: str,
    regain_seconds: int | None,
    trigger: SyncTrigger,
    now: datetime,
    settings: Settings,
) -> AdSpendSync:
    failures = sync.consecutive_failures + 1
    delay = max(retry_delay(failures, settings), float(regain_seconds or 0))
    sync.last_attempt_at = now
    sync.last_outcome = SyncOutcome.THROTTLED if code == "THROTTLED" else SyncOutcome.FAILED
    sync.last_trigger = trigger
    sync.last_error_code = code
    sync.last_error_message = message[:300]
    sync.consecutive_failures = failures
    sync.next_attempt_at = now + timedelta(seconds=delay)
    sync.lease_until = None
    sync.updated_at = now
    db.add(sync)
    await db.commit()
    logger.warning(
        "ad spend sync failed tenant=%s social_set=%s code=%s failures=%s retry_after=%s",
        sync.tenant_id,
        sync.social_set_id,
        code,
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
    trigger: SyncTrigger,
    now: datetime | None = None,
) -> SyncResult:
    """Sync one social set's ad account. The session must be bound to tenant_id.

    A failure (Meta error, throttling, unreadable token) is recorded on the sync row and returned
    as outcome FAILED or THROTTLED; the stored figures are not touched.

    Raises:
        NotFoundError: no such set, or it has no ad account.
        AdAccountNotReadableError: the ad account is not usable or lacks ads_read.
        AdSpendSyncRunningError: another sync of this set is running.
    """
    now = now or _now()
    account = await _ad_account(db, tenant_id, set_id)
    reason = unreadable_reason(account)
    if reason is not None or account.token_encrypted is None:
        state = account.state.value
        await db.rollback()
        raise AdAccountNotReadableError(reason, details={"state": state})
    sync = await _claim(db, account, now)
    try:
        token = SecretStr(
            cipher.decrypt(
                account.token_encrypted, context=_token_context(account.tenant_id, account.id)
            )
        )
    except TokenDecryptError:
        failed = await _record_failure(
            db,
            sync,
            code="TOKEN_UNREADABLE",
            message="The stored ad account token can't be read; connect the ad account again.",
            regain_seconds=None,
            trigger=trigger,
            now=now,
            settings=settings,
        )
        return SyncResult(SyncOutcome.FAILED, failed)
    today = await local_day(db, now, account.timezone_name)
    since, until = _window(sync, today.day, settings)
    await db.commit()
    try:
        report = await graph.ads_report(
            token,
            account.ad_account_id,
            since=since,
            until=until,
            usage_ceiling_pct=settings.ad_spend_usage_ceiling_pct,
        )
    except MetaGraphError as exc:
        code = _ERROR_CODES.get(type(exc)) or (
            "TOKEN_INVALID" if exc.token_invalid else "META_ERROR"
        )
        regain = exc.regain_seconds if isinstance(exc, MetaThrottledError) else None
        failed = await _record_failure(
            db,
            sync,
            code=code,
            message=str(exc),
            regain_seconds=regain,
            trigger=trigger,
            now=now,
            settings=settings,
        )
        outcome = failed.last_outcome or SyncOutcome.FAILED
        return SyncResult(outcome, failed)
    return await _store(
        db,
        account,
        sync,
        report,
        window=(since, until),
        today=today,
        trigger=trigger,
        now=now,
        settings=settings,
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
    report: AdsReport,
    window: tuple[date, date],
    now: datetime,
) -> int:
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
    if rows:
        await db.execute(pg_insert(AdDailyMetric), rows)
    return len({row["metric_date"] for row in rows})


async def _upsert_ads(
    db: AsyncSession, account: SocialSetAdAccount, report: AdsReport, now: datetime
) -> None:
    if not report.ads:
        return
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
            for ad in report.ads
        ]
    )
    kept = ("meta_campaign_id", "meta_adset_id", "name", "configured_status", "effective_status")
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
    report: AdsReport,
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
        budget = campaign_budget(campaign, report.ad_sets, account.currency)
        lifetime = report.lifetime_spend.get(campaign.campaign_id, Decimal(0))
        pacing = evaluate_pacing(
            effective_status=campaign.effective_status,
            budget=budget,
            today_spend=today_spend.get(campaign.campaign_id, Decimal(0)),
            lifetime_spend=lifetime,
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
                "first_seen_at": now,
                "last_seen_at": now,
                "updated_at": now,
            }
        )
    if rows:
        statement = pg_insert(AdCampaign).values(rows)
        unchanged = {"id", "tenant_id", "social_set_id", "ad_account_id", "meta_campaign_id"}
        unchanged.add("first_seen_at")
        await db.execute(
            statement.on_conflict_do_update(
                index_elements=["tenant_id", "social_set_id", "ad_account_id", "meta_campaign_id"],
                set_={name: statement.excluded[name] for name in rows[0] if name not in unchanged},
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
    if not gone:
        return
    stopped = Pacing(PacingState.NOT_RUNNING, None, None, None)
    for campaign_id in gone:
        await _pacing_event(db, account, None, campaign_id, before[campaign_id], stopped)
    await db.execute(
        update(AdCampaign)
        .where(
            AdCampaign.tenant_id == account.tenant_id,
            AdCampaign.social_set_id == account.social_set_id,
            AdCampaign.ad_account_id == account.ad_account_id,
            AdCampaign.meta_campaign_id.in_(gone),
        )
        .values(
            pacing_state=PacingState.NOT_RUNNING,
            pacing_ratio=None,
            pacing_expected_spend=None,
            pacing_actual_spend=None,
            pacing_evaluated_at=now,
            updated_at=now,
        )
        .execution_options(synchronize_session=False)
    )


async def _store(
    db: AsyncSession,
    account: SocialSetAdAccount,
    sync: AdSpendSync,
    report: AdsReport,
    *,
    window: tuple[date, date],
    today: LocalDay,
    trigger: SyncTrigger,
    now: datetime,
    settings: Settings,
) -> SyncResult:
    alerts = await _upsert_campaigns(db, account, report, today, now, settings)
    await _upsert_ads(db, account, report, now)
    await _replace_metrics(db, account, report, window, now)
    since, until = window
    sync.synced_from_date = min(since, sync.synced_from_date or since)
    sync.synced_to_date = max(until, sync.synced_to_date or until)
    sync.last_attempt_at = now
    sync.last_synced_at = now
    sync.last_outcome = SyncOutcome.SUCCEEDED
    sync.last_trigger = trigger
    sync.last_error_code = None
    sync.last_error_message = None
    sync.consecutive_failures = 0
    sync.next_attempt_at = now + timedelta(seconds=settings.ad_spend_sync_interval_seconds)
    sync.peak_usage_pct = report.peak_usage_pct
    sync.lease_until = None
    sync.updated_at = now
    db.add(sync)
    await db.commit()
    days = (until - since).days + 1
    logger.info(
        "ad spend synced tenant=%s social_set=%s campaigns=%s ads=%s days=%s alerts=%s usage=%s",
        account.tenant_id,
        account.social_set_id,
        len(report.campaigns),
        len(report.ads),
        days,
        alerts,
        report.peak_usage_pct,
    )
    return SyncResult(
        SyncOutcome.SUCCEEDED,
        sync,
        campaigns=len(report.campaigns),
        ads=len(report.ads),
        days=days,
        pacing_alerts=alerts,
    )


async def manual_sync(
    db: AsyncSession,
    tenant_id: UUID,
    set_id: UUID,
    *,
    graph: MetaAdsReportGraph,
    cipher: TokenCipher,
    settings: Settings,
) -> AdSpendSyncRead:
    """Sync now, for an admin. The session must be bound to tenant_id.

    Raises:
        FeatureNotAvailableError: AD_SPEND_SYNC_ENABLED is off.
        NotFoundError, AdAccountNotReadableError, AdSpendSyncRunningError: see sync_social_set.
        AdSpendSyncTooSoonError: within the manual interval, or while Meta's limit cools down.
        DependencyUnavailableError: Meta failed or throttled; recorded, figures kept.
    """
    if not settings.ad_spend_sync_enabled:
        raise FeatureNotAvailableError("Ad spend sync is not switched on here.")
    now = _now()
    account = await _ad_account(db, tenant_id, set_id)
    previous = await _sync_row(db, tenant_id, set_id)
    if previous is not None and previous.ad_account_id == account.ad_account_id:
        earliest = _earliest_manual(previous, settings)
        if earliest is not None and now < earliest:
            await db.rollback()
            raise AdSpendSyncTooSoonError(details={"retry_after_at": earliest.isoformat()})
    result = await sync_social_set(
        db,
        tenant_id,
        set_id,
        graph=graph,
        cipher=cipher,
        settings=settings,
        trigger=SyncTrigger.MANUAL,
        now=now,
    )
    if result.outcome is not SyncOutcome.SUCCEEDED:
        retry_at = result.sync.next_attempt_at
        raise DependencyUnavailableError(
            "Meta did not give the figures; the last synced ones are kept.",
            details={
                "error_code": result.sync.last_error_code,
                "retry_after_at": retry_at.isoformat() if retry_at else None,
            },
        )
    return AdSpendSyncRead(
        outcome=result.outcome,
        freshness=freshness(result.sync, account, now, settings, None),
        campaigns=result.campaigns,
        ads=result.ads,
        days=result.days,
        pacing_alerts=result.pacing_alerts,
    )


def _earliest_manual(sync: AdSpendSync, settings: Settings) -> datetime | None:
    times: list[datetime] = []
    if sync.last_attempt_at is not None:
        interval = timedelta(seconds=settings.ad_spend_manual_min_interval_seconds)
        times.append(sync.last_attempt_at + interval)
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
    """NRC-45-style freshness of the stored figures for the set's current ad account."""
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
    account: SocialSetAdAccount, level: MetricLevel, window: SpendWindowQuery
) -> list[ColumnElement[bool]]:
    return [
        AdDailyMetric.tenant_id == account.tenant_id,
        AdDailyMetric.social_set_id == account.social_set_id,
        AdDailyMetric.ad_account_id == account.ad_account_id,
        AdDailyMetric.level == level,
        AdDailyMetric.metric_date.between(window.from_date, window.to_date),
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


async def spend_summary(
    db: AsyncSession, tenant_id: UUID, set_id: UUID, window: SpendWindowQuery, settings: Settings
) -> AdSpendSummaryRead:
    now = _now()
    account = await _ad_account(db, tenant_id, set_id)
    sync = await _sync_row(db, tenant_id, set_id)
    fresh = freshness(sync, account, now, settings, (window.from_date, window.to_date))
    where = _window_filter(account, MetricLevel.CAMPAIGN, window)
    totals = (await db.execute(select(*_sums()).where(*where))).one()
    per_day = {
        row.metric_date: row
        for row in await db.execute(
            select(AdDailyMetric.metric_date, *_sums())
            .where(*where)
            .group_by(AdDailyMetric.metric_date)
        )
    }
    campaigns = (
        await db.scalars(
            select(AdCampaign)
            .where(
                AdCampaign.tenant_id == tenant_id,
                AdCampaign.social_set_id == set_id,
                AdCampaign.ad_account_id == account.ad_account_id,
            )
            .order_by(AdCampaign.meta_campaign_id)
        )
    ).all()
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
        campaigns=len(campaigns),
        pacing_alerts=[
            PacingAlertRead(
                meta_campaign_id=c.meta_campaign_id, name=c.name, pacing=_pacing_read(c, settings)
            )
            for c in campaigns
            if c.pacing_state in ALERT_STATES
        ],
        pending=list(PENDING_FIGURES),
    )


async def list_campaigns(
    db: AsyncSession, tenant_id: UUID, set_id: UUID, query: SpendPageQuery, settings: Settings
) -> AdCampaignPage:
    now = _now()
    account = await _ad_account(db, tenant_id, set_id)
    sync = await _sync_row(db, tenant_id, set_id)
    totals = (
        select(AdDailyMetric.meta_object_id.label("object_id"), *_sums())
        .where(*_window_filter(account, MetricLevel.CAMPAIGN, query))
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
            *_window_filter(account, MetricLevel.AD, query),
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
                last_seen_at=ad.last_seen_at,
            )
            for ad, spend, impressions, clicks, results in page
        ],
        next_cursor=page[-1][0].meta_ad_id if len(rows) > query.limit else None,
    )
