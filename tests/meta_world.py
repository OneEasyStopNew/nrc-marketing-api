"""Shared fake Meta and login helpers for the Meta tests (NRC-13, NRC-51, NRC-54).

Meta is faked: nothing here calls the real Graph or Marketing API. Tokens, ids, names and
figures are synthetic placeholders.
"""

import base64
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from urllib.parse import parse_qs, urlsplit
from uuid import UUID

import httpx
from pydantic import SecretStr
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.core.crypto import TokenCipher
from app.services.channel_accounts import MetaConfig
from app.services.meta_graph import (
    ADS_REQUESTED_SCOPES,
    REQUESTED_SCOPES,
    AdsReport,
    MetaAd,
    MetaAdAccount,
    MetaAdSet,
    MetaCampaign,
    MetaGraphError,
    MetaInsightDay,
    MetaInstagram,
    MetaPage,
    MetaReportTooLargeError,
    RejectedAd,
    TokenInfo,
    UserToken,
)
from tests.conftest import AuthHeaders, World

KEY = "k1:" + base64.b64encode(b"0" * 32).decode()
WEB = "https://app.example.org"
CALLBACK = "/webhooks/meta/oauth/callback"
USER_TOKEN = "user-token-SECRET-1"  # noqa: S105 (fake)
PAGE_TOKEN = "page-token-SECRET-1"  # noqa: S105 (fake)
ALL_SCOPES = frozenset(REQUESTED_SCOPES)
PAGE = MetaPage(
    id="1001",
    name="Synthetic Research Clinic",
    access_token=SecretStr(PAGE_TOKEN),
    tasks=frozenset({"CREATE_CONTENT", "MODERATE"}),
    instagram=MetaInstagram(id="1789", username="synthetic.clinic", name="Synthetic Clinic"),
)
OTHER_PAGE = MetaPage(
    id="2002",
    name="Synthetic Second Page",
    access_token=SecretStr("page-token-SECRET-2"),
    tasks=frozenset({"ANALYZE"}),
    instagram=None,
)


@dataclass
class FakeGraph:
    pages_list: list[MetaPage] = field(default_factory=lambda: [PAGE, OTHER_PAGE])
    granted: frozenset[str] = ALL_SCOPES
    token_info: TokenInfo | Exception = field(
        default_factory=lambda: TokenInfo(is_valid=True, expires_at=None, scopes=ALL_SCOPES)
    )
    codes: list[str] = field(default_factory=list)

    async def exchange_code(self, code: str, redirect_uri: str) -> UserToken:
        self.codes.append(code)
        if code != "good-code":
            raise MetaGraphError("Invalid verification code", code=100)
        return UserToken(SecretStr("short-lived"), None)

    async def long_lived_token(self, token: SecretStr) -> UserToken:
        return UserToken(SecretStr(USER_TOKEN), None)

    async def me(self, token: SecretStr) -> str:
        return "meta-user-1"

    async def granted_scopes(self, token: SecretStr) -> frozenset[str]:
        return self.granted

    async def pages(self, token: SecretStr) -> list[MetaPage]:
        assert token.get_secret_value() == USER_TOKEN
        return self.pages_list

    async def debug_token(self, token: SecretStr) -> TokenInfo:
        if isinstance(self.token_info, Exception):
            raise self.token_info
        return self.token_info


def _config(mode: str = "development") -> MetaConfig:
    return MetaConfig(
        app_id="123456789",
        redirect_uri=f"https://api.example.org{CALLBACK}",
        login_base_url="https://www.facebook.com",
        version="v26.0",
        web_app_url=WEB,
        ttl=timedelta(minutes=10),
        mode=mode,
        cipher=TokenCipher(SecretStr(KEY)),
    )


@asynccontextmanager
async def _as_owner(connection: AsyncConnection) -> AsyncIterator[None]:
    await connection.execute(text("RESET ROLE"))
    try:
        yield
    finally:
        await connection.execute(text("SET LOCAL ROLE marketing_app"))


async def _start(
    client: httpx.AsyncClient, auth: AuthHeaders, tenant: UUID, sub: str = "admin-a"
) -> tuple[str, str]:
    response = await client.post(
        "/v1/marketing/integrations/meta/connect",
        headers=auth(sub, tenant),
        json={"return_path": "/accounts"},
    )
    assert response.status_code == 201, response.text
    url = urlsplit(response.json()["authorization_url"])
    return response.json()["connection_id"], parse_qs(url.query)["state"][0]


async def _callback(client: httpx.AsyncClient, **params: str) -> dict[str, list[str]]:
    response = await client.get(CALLBACK, params=params)
    assert response.status_code == 303, response.text
    location = response.headers["location"]
    assert location.startswith(f"{WEB}/accounts?")
    assert response.headers["cache-control"] == "no-store"
    return parse_qs(urlsplit(location).query)


async def _connect(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    picks: list[dict[str, str]] | None = None,
) -> httpx.Response:
    connection_id, state = await _start(client, auth, world.a.tenant_id)
    await _callback(client, state=state, code="good-code")
    return await client.post(
        f"/v1/marketing/integrations/meta/connections/{connection_id}/accounts",
        headers=auth("admin-a", world.a.tenant_id),
        json={
            "accounts": picks
            or [
                {"channel": "facebook", "provider_account_id": "1001"},
                {"channel": "instagram", "provider_account_id": "1789"},
            ]
        },
    )


async def bind_tenant_on(connection: AsyncConnection, tenant_id: UUID) -> None:
    await connection.execute(
        text("SELECT set_config('app.tenant_id', :t, true)"), {"t": str(tenant_id)}
    )


# ---- Ads (NRC-51) and ad spend (NRC-54)

ADS_GRANTED = frozenset(ADS_REQUESTED_SCOPES)
# Synthetic stand-ins for the staging sandbox (an ad account with no payment method).
SANDBOX = MetaAdAccount(
    account_id="900000000000001",
    name="Synthetic NRC Sandbox",
    currency="USD",
    timezone_name="America/New_York",
    account_status=1,
    disable_reason=0,
    spend_cap=None,
    amount_spent=0,
    business_id="800000000000001",
    business_name="Synthetic NRC Portfolio",
)
CLIENT_ACCOUNT = MetaAdAccount(
    account_id="900000000000002",
    name="Synthetic Client Account",
    currency="EUR",
    timezone_name="Europe/Dublin",
    account_status=1,
    disable_reason=0,
    spend_cap=50000,
    amount_spent=1250,
    business_id="800000000000002",
    business_name="Synthetic Agency",
)
_EXPIRY = datetime(2027, 2, 1, tzinfo=UTC)

# Two synthetic campaigns of the sandbox: one with a daily campaign budget of $50.00 that spends
# $12.50 a day, one paused with a lifetime budget on its ad set.
AWARENESS = MetaCampaign(
    campaign_id="120000000000101",
    name="Synthetic Study Awareness",
    objective="OUTCOME_AWARENESS",
    status="ACTIVE",
    effective_status="ACTIVE",
    daily_budget=5000,
    lifetime_budget=None,
    start_time=datetime(2026, 11, 1, 5, tzinfo=UTC),
    stop_time=None,
)
LEADS = MetaCampaign(
    campaign_id="120000000000102",
    name="Synthetic Study Leads",
    objective="OUTCOME_LEADS",
    status="PAUSED",
    effective_status="PAUSED",
    daily_budget=None,
    lifetime_budget=None,
    start_time=datetime(2026, 11, 15, 5, tzinfo=UTC),
    stop_time=datetime(2027, 1, 15, 5, tzinfo=UTC),
)
LEADS_AD_SET = MetaAdSet(
    adset_id="120000000000201",
    campaign_id=LEADS.campaign_id,
    effective_status="PAUSED",
    daily_budget=None,
    lifetime_budget=150000,
    start_time=LEADS.start_time,
    end_time=LEADS.stop_time,
)
AWARENESS_ADS = (
    MetaAd(
        ad_id="120000000000301",
        name="Synthetic Ad A",
        campaign_id=AWARENESS.campaign_id,
        adset_id="120000000000202",
        status="ACTIVE",
        effective_status="ACTIVE",
    ),
    MetaAd(
        ad_id="120000000000302",
        name="Synthetic Ad B",
        campaign_id=AWARENESS.campaign_id,
        adset_id="120000000000202",
        status="ACTIVE",
        effective_status="ACTIVE",
    ),
)


@dataclass(frozen=True)
class DayFigures:
    # What the fake reports for an object on every day of the requested window.
    spend: Decimal
    impressions: int
    clicks: int
    results: int | None


@dataclass
class FakeAdsGraph(FakeGraph):
    # Extends NRC-13's fake: same login calls, plus the read-only Marketing API calls (NRC-51)
    # and the spend report (NRC-54).
    ad_accounts_list: list[MetaAdAccount] = field(default_factory=lambda: [SANDBOX, CLIENT_ACCOUNT])
    rejected: list[RejectedAd] = field(default_factory=list)
    ad_error: MetaGraphError | None = None
    ad_calls: list[str] = field(default_factory=list)
    campaigns: list[MetaCampaign] = field(default_factory=lambda: [AWARENESS, LEADS])
    ad_sets: list[MetaAdSet] = field(default_factory=lambda: [LEADS_AD_SET])
    ads: list[MetaAd] = field(default_factory=lambda: list(AWARENESS_ADS))
    # Per campaign id / ad id, the same figures every day of the window.
    campaign_days: dict[str, DayFigures] = field(
        default_factory=lambda: {
            AWARENESS.campaign_id: DayFigures(Decimal("12.50"), 1000, 40, 3),
        }
    )
    ad_days: dict[str, DayFigures] = field(
        default_factory=lambda: {
            AWARENESS_ADS[0].ad_id: DayFigures(Decimal("10.00"), 800, 30, 2),
            AWARENESS_ADS[1].ad_id: DayFigures(Decimal("2.50"), 200, 10, 1),
        }
    )
    lifetime_spend: dict[str, Decimal] = field(
        default_factory=lambda: {
            AWARENESS.campaign_id: Decimal("400.00"),
            LEADS.campaign_id: Decimal("80.00"),
        }
    )
    # Raised by ads_report instead of answering (a Meta failure or throttling, or any other
    # exception to stand for a bug).
    report_error: Exception | None = None
    # Awaited while the report is being read, before it answers (e.g. another sync takes over).
    during_report: Callable[[], Awaitable[None]] | None = None
    # Spend since each ad set began (Insights at level adset).
    adset_lifetime_spend: dict[str, Decimal] = field(default_factory=dict)
    # Every listing and day twice, as when Meta repeats a row across pages.
    repeat_rows: bool = False
    # A report for more days than this is too large (MetaReportTooLargeError), as when Meta's
    # rows for a long window take more than REPORT_MAX_PAGES pages.
    max_report_days: int | None = None
    peak_usage_pct: int = 12
    report_calls: list[tuple[str, date, date]] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.granted = ADS_GRANTED
        self.token_info = TokenInfo(is_valid=True, expires_at=_EXPIRY, scopes=ADS_GRANTED)

    async def ad_accounts(self, token: SecretStr) -> list[MetaAdAccount]:
        assert token.get_secret_value() == USER_TOKEN
        self.ad_calls.append("list")
        return self.ad_accounts_list

    async def ad_account(self, token: SecretStr, account_id: str) -> MetaAdAccount:
        assert token.get_secret_value() == USER_TOKEN
        self.ad_calls.append(f"account:{account_id}")
        if self.ad_error is not None:
            raise self.ad_error
        found = next((a for a in self.ad_accounts_list if a.account_id == account_id), None)
        if found is None:
            raise MetaGraphError("Unsupported get request", code=100)
        return found

    async def rejected_ads(self, token: SecretStr, account_id: str) -> list[RejectedAd]:
        self.ad_calls.append(f"rejected:{account_id}")
        return self.rejected

    async def ads_report(
        self, token: SecretStr, account_id: str, *, since: date, until: date, usage_ceiling_pct: int
    ) -> AdsReport:
        assert token.get_secret_value() == USER_TOKEN
        assert since <= until
        self.report_calls.append((account_id, since, until))
        if self.during_report is not None:
            hook, self.during_report = self.during_report, None
            await hook()
        if self.report_error is not None:
            raise self.report_error
        if self.max_report_days is not None and (until - since).days + 1 > self.max_report_days:
            raise MetaReportTooLargeError("More than 100 pages of insights")
        days = [since + timedelta(days=n) for n in range((until - since).days + 1)]
        ad_campaign = {ad.ad_id: ad.campaign_id for ad in self.ads}
        ad_adset = {ad.ad_id: ad.adset_id for ad in self.ads}

        def rows(
            figures: dict[str, DayFigures], campaign_of: dict[str, str]
        ) -> tuple[MetaInsightDay, ...]:
            return tuple(
                MetaInsightDay(
                    object_id=object_id,
                    campaign_id=campaign_of.get(object_id, object_id),
                    day=day,
                    spend=f.spend,
                    impressions=f.impressions,
                    clicks=f.clicks,
                    results=f.results,
                    result_indicator="actions:onsite_conversion.lead_grouped"
                    if f.results is not None
                    else None,
                    adset_id=ad_adset.get(object_id),
                )
                for object_id, f in figures.items()
                for day in days
            )

        copies = 2 if self.repeat_rows else 1
        return AdsReport(
            campaigns=tuple(self.campaigns) * copies,
            ad_sets=tuple(self.ad_sets),
            ads=tuple(self.ads) * copies,
            campaign_days=rows(self.campaign_days, {}) * copies,
            ad_days=rows(self.ad_days, ad_campaign) * copies,
            lifetime_spend=dict(self.lifetime_spend),
            adset_lifetime_spend=dict(self.adset_lifetime_spend),
            peak_usage_pct=self.peak_usage_pct,
        )
