# Meta Graph API calls for connecting accounts (NRC-13). Server-side only; tokens never leave here
# except encrypted, and no exception or log line carries one.

import hashlib
import hmac
import json
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any, Final, Protocol

import httpx
from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationError

# Minimum permissions for first-pass organic publishing to Pages and Instagram professional
# accounts through Facebook Login for Business. No inbox, ads or insights permissions.
FACEBOOK_SCOPES: Final = ("pages_show_list", "pages_read_engagement", "pages_manage_posts")
# Instagram API with Facebook Login: content publishing also needs pages_read_engagement on the
# linked Page (IG User Media and Content Publishing references, checked 1 Dec 2026, NRC-15).
INSTAGRAM_SCOPES: Final = ("instagram_basic", "instagram_content_publish", "pages_read_engagement")
# Needed to list Pages the person reaches through a Business portfolio.
SHARED_SCOPES: Final = ("business_management",)
# Each permission once, in a stable order (pages_read_engagement is in both lists).
REQUESTED_SCOPES: Final = tuple(dict.fromkeys(SHARED_SCOPES + FACEBOOK_SCOPES + INSTAGRAM_SCOPES))
# NRC-51: a separate, opt-in login for one ad account per social set. Organic connect never asks
# for these, so it keeps working when they are not granted. business_management lists the ad
# accounts reached through a Business portfolio.
ADS_SCOPES: Final = ("ads_read", "ads_management")
ADS_REQUESTED_SCOPES: Final = SHARED_SCOPES + ADS_SCOPES
# NRC-45: post insights (Page/post insights, Instagram media insights). Optional: asked for only
# with META_INSIGHTS_SCOPES_ENABLED, never in missing_permissions, so connecting works without
# them; the post insights job then records PERMISSION_MISSING.
FACEBOOK_OPTIONAL_SCOPES: Final = ("read_insights",)
INSTAGRAM_OPTIONAL_SCOPES: Final = ("instagram_manage_insights",)
OPTIONAL_REQUESTED_SCOPES: Final = FACEBOOK_OPTIONAL_SCOPES + INSTAGRAM_OPTIONAL_SCOPES
# Page task needed to publish as the Page.
PUBLISH_TASK: Final = "CREATE_CONTENT"


class MetaGraphError(Exception):
    # A Graph API failure. code/subcode are Meta's numbers; message is Meta's text, no token.

    def __init__(self, message: str, *, code: int | None = None, subcode: int | None = None):
        super().__init__(message)
        self.code = code
        self.subcode = subcode

    @property
    def token_invalid(self) -> bool:
        # 190: invalid or expired access token. 102: session invalid.
        return self.code in (102, 190)


# Marketing API rate limiting (NRC-54): 4 app level (subcodes 1504022/1504039 for Insights), 17
# user or ad account level, 613 ad account level, 80000/80003/80004/80014 Business Use Case.
THROTTLE_CODES: Final = frozenset({4, 17, 613, 80000, 80003, 80004, 80014})


class MetaThrottledError(MetaGraphError):
    """Meta's rate limits refused the call, or its usage headers reached our ceiling.

    regain_seconds is Meta's estimate of when access comes back (estimated_time_to_regain_access
    or reset_time_duration), when it gives one.
    """

    def __init__(
        self,
        message: str,
        *,
        code: int | None = None,
        subcode: int | None = None,
        regain_seconds: int | None = None,
    ):
        super().__init__(message, code=code, subcode=subcode)
        self.regain_seconds = regain_seconds


class MetaReportTooLargeError(MetaGraphError):
    # The report has more pages than one sync reads; none of it is stored.
    pass


@dataclass(frozen=True, slots=True)
class UserToken:
    access_token: SecretStr
    expires_at: datetime | None


@dataclass(frozen=True, slots=True)
class MetaInstagram:
    id: str
    username: str | None
    name: str | None


@dataclass(frozen=True, slots=True)
class MetaPage:
    id: str
    name: str
    access_token: SecretStr
    tasks: frozenset[str]
    instagram: MetaInstagram | None


@dataclass(frozen=True, slots=True)
class TokenInfo:
    is_valid: bool
    expires_at: datetime | None
    scopes: frozenset[str]


@dataclass(frozen=True, slots=True)
class MetaAdAccount:
    # An ad account as the Marketing API describes it. Money is in the currency's basic unit.

    account_id: str
    name: str
    currency: str
    timezone_name: str
    account_status: int
    disable_reason: int
    # Meta's spend_cap; "0" (no cap) becomes None.
    spend_cap: int | None
    amount_spent: int
    business_id: str | None
    business_name: str | None

    def safe_fields(self) -> dict[str, object]:
        # What a connect session stores and shows; never a token.
        return {
            "ad_account_id": self.account_id,
            "name": self.name,
            "currency": self.currency,
            "timezone_name": self.timezone_name,
            "account_status": self.account_status,
            "disable_reason": self.disable_reason,
            "spend_cap": self.spend_cap,
            "amount_spent": self.amount_spent,
            "business_id": self.business_id,
            "business_name": self.business_name,
        }


@dataclass(frozen=True, slots=True)
class RejectedAd:
    ad_id: str
    name: str
    effective_status: str
    reasons: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class MetaCampaign:
    # A campaign as the Marketing API lists it. Budgets are in the currency's minor unit.

    campaign_id: str
    name: str
    objective: str | None
    status: str
    effective_status: str
    daily_budget: int | None
    lifetime_budget: int | None
    start_time: datetime | None
    stop_time: datetime | None


@dataclass(frozen=True, slots=True)
class MetaAdSet:
    # Only what campaign pacing needs when the budget is set on the ad sets.
    adset_id: str
    campaign_id: str
    effective_status: str
    daily_budget: int | None
    lifetime_budget: int | None
    start_time: datetime | None
    end_time: datetime | None


@dataclass(frozen=True, slots=True)
class MetaAd:
    ad_id: str
    name: str
    campaign_id: str
    adset_id: str | None
    status: str
    effective_status: str
    # Meta's policy reasons (ad_review_feedback); empty unless Meta gave some.
    reasons: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class MetaInsightDay:
    """One day of Insights for a campaign or an ad, in the ad account's time zone.

    object_id is the campaign's id (level campaign) or the ad's id (level ad). spend is in major
    units. results is Meta's count of outcomes for the objective, None when Meta reports none.
    """

    object_id: str
    campaign_id: str
    day: date
    spend: Decimal
    impressions: int
    clicks: int
    results: int | None
    result_indicator: str | None
    # The ad set of an ad's day (level ad); None for campaign days.
    adset_id: str | None = None


@dataclass(frozen=True, slots=True)
class AdsReport:
    # Everything one spend sync reads for one ad account: GETs, aggregate figures only.

    campaigns: tuple[MetaCampaign, ...]
    ad_sets: tuple[MetaAdSet, ...]
    ads: tuple[MetaAd, ...]
    campaign_days: tuple[MetaInsightDay, ...]
    ad_days: tuple[MetaInsightDay, ...]
    # Spend since each campaign began (date_preset=maximum), by campaign id, in major units.
    lifetime_spend: Mapping[str, Decimal]
    # Spend since each ad set began, by ad set id: Insights includes deleted ad sets, which the
    # ad set listing leaves out, so pacing compares budgets with the spend of the same ad sets.
    adset_lifetime_spend: Mapping[str, Decimal]
    # Highest rate-limit use Meta's headers reported during the report, in percent.
    peak_usage_pct: int


class _Meta(BaseModel):
    # Meta adds fields over time; keep what we read, ignore the rest.
    model_config = ConfigDict(extra="ignore")


class _TokenBody(_Meta):
    access_token: SecretStr
    expires_in: int | None = None


class _MeBody(_Meta):
    id: str = Field(pattern=r"^[0-9]{1,64}$")


class _Permission(_Meta):
    permission: str
    status: str


class _PermissionsBody(_Meta):
    data: list[_Permission] = []


class _InstagramBody(_Meta):
    id: str = Field(pattern=r"^[0-9]{1,64}$")
    username: str | None = None
    name: str | None = None


class _PageBody(_Meta):
    id: str = Field(pattern=r"^[0-9]{1,64}$")
    name: str = Field(max_length=300)
    access_token: SecretStr
    tasks: list[str] = []
    instagram_business_account: _InstagramBody | None = None


class _Cursors(_Meta):
    after: str | None = None


class _Paging(_Meta):
    cursors: _Cursors = _Cursors()
    next: str | None = None


class _PagesBody(_Meta):
    data: list[_PageBody] = []
    paging: _Paging = _Paging()


class _DebugData(_Meta):
    is_valid: bool = False
    expires_at: int | None = None
    scopes: list[str] = []


class _DebugBody(_Meta):
    data: _DebugData


class _ErrorDetails(_Meta):
    message: str = ""
    code: int | None = None
    error_subcode: int | None = None


class _ErrorBody(_Meta):
    error: _ErrorDetails | None = None


class _BusinessRef(_Meta):
    id: str = Field(pattern=r"^[0-9]{1,64}$")
    name: str | None = Field(default=None, max_length=300)


class _AdAccountBody(_Meta):
    account_id: str = Field(pattern=r"^[0-9]{1,64}$")
    name: str = Field(default="", max_length=300)
    currency: str = Field(pattern=r"^[A-Z]{3}$")
    timezone_name: str = Field(max_length=64)
    account_status: int = Field(ge=0)
    disable_reason: int = Field(default=0, ge=0)
    # Numeric strings in the currency's basic unit (e.g. cents).
    spend_cap: str = Field(default="0", pattern=r"^[0-9]{1,20}$")
    amount_spent: str = Field(default="0", pattern=r"^[0-9]{1,20}$")
    business: _BusinessRef | None = None

    def to_account(self) -> MetaAdAccount:
        cap = int(self.spend_cap)
        return MetaAdAccount(
            account_id=self.account_id,
            name=self.name or f"act_{self.account_id}",
            currency=self.currency,
            timezone_name=self.timezone_name,
            account_status=self.account_status,
            disable_reason=self.disable_reason,
            spend_cap=cap or None,
            amount_spent=int(self.amount_spent),
            business_id=self.business.id if self.business else None,
            business_name=self.business.name if self.business else None,
        )


class _AdAccountsBody(_Meta):
    data: list[_AdAccountBody] = []
    paging: _Paging = _Paging()


class _BusinessesBody(_Meta):
    data: list[_BusinessRef] = []


class _AdBody(_Meta):
    id: str = Field(pattern=r"^[0-9]{1,64}$")
    name: str = Field(default="", max_length=400)
    effective_status: str = Field(default="", max_length=64)
    # {"global": {"<policy>": "<text>"}, "placement_specific": {"<platform>": {...}}}:
    # _feedback keeps the texts.
    ad_review_feedback: dict[str, object] = {}


class _AdsBody(_Meta):
    data: list[_AdBody] = []


_ID = r"^[0-9]{1,64}$"
_MINOR_UNITS = r"^[0-9]{1,20}$"
_COUNT = r"^[0-9]{1,20}$"
_AMOUNT = r"^[0-9]{1,15}(\.[0-9]{1,6})?$"
_STATUS = r"^[A-Z_]{1,32}$"


class _CampaignBody(_Meta):
    id: str = Field(pattern=_ID)
    name: str = Field(default="", max_length=400)
    objective: str | None = Field(default=None, max_length=64)
    status: str = Field(default="UNKNOWN", pattern=_STATUS)
    effective_status: str = Field(default="UNKNOWN", pattern=_STATUS)
    daily_budget: str | None = Field(default=None, pattern=_MINOR_UNITS)
    lifetime_budget: str | None = Field(default=None, pattern=_MINOR_UNITS)
    start_time: str | None = Field(default=None, max_length=40)
    stop_time: str | None = Field(default=None, max_length=40)


class _CampaignsBody(_Meta):
    data: list[_CampaignBody] = []
    paging: _Paging = _Paging()


class _AdSetBody(_Meta):
    id: str = Field(pattern=_ID)
    campaign_id: str = Field(pattern=_ID)
    effective_status: str = Field(default="UNKNOWN", pattern=_STATUS)
    daily_budget: str | None = Field(default=None, pattern=_MINOR_UNITS)
    lifetime_budget: str | None = Field(default=None, pattern=_MINOR_UNITS)
    start_time: str | None = Field(default=None, max_length=40)
    end_time: str | None = Field(default=None, max_length=40)


class _AdSetsBody(_Meta):
    data: list[_AdSetBody] = []
    paging: _Paging = _Paging()


class _ReportAdBody(_Meta):
    id: str = Field(pattern=_ID)
    name: str = Field(default="", max_length=400)
    campaign_id: str = Field(pattern=_ID)
    adset_id: str | None = Field(default=None, pattern=_ID)
    status: str = Field(default="UNKNOWN", pattern=_STATUS)
    effective_status: str = Field(default="UNKNOWN", pattern=_STATUS)
    ad_review_feedback: dict[str, object] = {}


class _ReportAdsBody(_Meta):
    data: list[_ReportAdBody] = []
    paging: _Paging = _Paging()


class _ResultValue(_Meta):
    value: str = Field(default="0", max_length=40)


class _Result(_Meta):
    # AdsInsightsResult: {"indicator": "actions:...", "values": [{"value": "12", ...}]}.
    indicator: str | None = Field(default=None, max_length=200)
    values: list[_ResultValue] = []


class _InsightBody(_Meta):
    campaign_id: str = Field(pattern=_ID)
    adset_id: str | None = Field(default=None, pattern=_ID)
    ad_id: str | None = Field(default=None, pattern=_ID)
    date_start: date
    spend: str = Field(default="0", pattern=_AMOUNT)
    impressions: str = Field(default="0", pattern=_COUNT)
    clicks: str = Field(default="0", pattern=_COUNT)
    results: list[_Result] | None = None


class _InsightsBody(_Meta):
    data: list[_InsightBody] = []
    paging: _Paging = _Paging()


def _minor(value: str | None) -> int | None:
    # "0" and a missing value both mean no budget at this level.
    if value is None:
        return None
    return int(value) or None


def _meta_time(value: str | None) -> datetime | None:
    # Meta writes times as 2026-12-01T10:00:00-0500 (the ad set reference also mentions UNIX
    # timestamps, and 0 for no end); they are kept in UTC.
    if not value or value == "0":
        return None
    if value.isascii() and value.isdigit() and len(value) <= 11:
        return datetime.fromtimestamp(int(value), UTC)
    try:
        return datetime.strptime(value, "%Y-%m-%dT%H:%M:%S%z").astimezone(UTC)
    except ValueError:
        raise MetaGraphError("Meta answered with an unexpected time") from None


def _results(results: list[_Result] | None) -> tuple[int | None, str | None]:
    # One entry per result type of the objective, each value a count of outcomes (the first
    # value is the default attribution). Counts are whole; anything else is rounded half up.
    if not results:
        return None, None
    total = Decimal(0)
    try:
        for result in results:
            if result.values:
                total += Decimal(result.values[0].value)
    except InvalidOperation:
        raise MetaGraphError("Meta answered with an unexpected result value") from None
    return int(total.to_integral_value(rounding=ROUND_HALF_UP)), results[0].indicator


def _day(body: _InsightBody, object_id: str) -> MetaInsightDay:
    results, indicator = _results(body.results)
    return MetaInsightDay(
        object_id=object_id,
        campaign_id=body.campaign_id,
        adset_id=body.adset_id,
        day=body.date_start,
        spend=Decimal(body.spend),
        impressions=int(body.impressions),
        clicks=int(body.clicks),
        results=results,
        result_indicator=indicator,
    )


def _reject_constant(name: str) -> object:
    raise ValueError(f"non-standard JSON constant {name}")


# Usage headers are small JSON objects; a larger one is not read.
_MAX_USAGE_HEADER: Final = 8192
_USAGE_HEADERS: Final = (
    "x-business-use-case-usage",
    "x-ad-account-usage",
    "x-fb-ads-insights-throttle",
)
_PCT_KEYS: Final = frozenset(
    {"call_count", "total_cputime", "total_time", "acc_id_util_pct", "app_id_util_pct"}
)


def _numbers(node: object, found: dict[str, list[float]]) -> None:
    # Every numeric value by key, at any depth: the business header nests a list per business.
    if isinstance(node, dict):
        for key, value in node.items():
            if isinstance(value, int | float) and not isinstance(value, bool):
                found.setdefault(str(key), []).append(float(value))
            else:
                _numbers(value, found)
    elif isinstance(node, list):
        for item in node:
            _numbers(item, found)


@dataclass(frozen=True, slots=True)
class Usage:
    # What Meta's rate-limit headers say about one response.

    peak_pct: int
    # Seconds until access is regained, when Meta estimates it.
    regain_seconds: int | None


def read_usage(headers: Mapping[str, str]) -> Usage:
    # Peak use (percent) and regain estimate from X-Business-Use-Case-Usage, X-Ad-Account-Usage
    # and X-FB-Ads-Insights-Throttle. A header that is missing or unreadable counts as no use.
    found: dict[str, list[float]] = {}
    for name in _USAGE_HEADERS:
        raw = headers.get(name)
        if raw is None or len(raw) > _MAX_USAGE_HEADER:
            continue
        try:
            _numbers(json.loads(raw, parse_constant=_reject_constant), found)
        except ValueError:
            continue
    pct = [value for key, values in found.items() if key in _PCT_KEYS for value in values]
    # estimated_time_to_regain_access is in minutes, reset_time_duration in seconds.
    regain = [minutes * 60 for minutes in found.get("estimated_time_to_regain_access", [])]
    regain += found.get("reset_time_duration", [])
    longest = max(regain, default=0)
    return Usage(
        peak_pct=int(min(max(pct, default=0), 1000)),
        regain_seconds=int(longest) if longest > 0 else None,
    )


def _feedback(feedback: dict[str, object]) -> tuple[str, ...]:
    # {"global": {key: reason}, "placement_specific": {platform: {key: reason}}}: a reason for one
    # platform only is nested one level deeper, and is shown with the platform's name.
    reasons: list[str] = []
    for group in feedback.values():
        if not isinstance(group, dict):
            continue
        for key, value in group.items():
            if isinstance(value, str):
                reasons.append(f"{key}: {value}"[:300])
            elif isinstance(value, dict):
                reasons.extend(
                    f"{key}: {name}: {reason}"[:300]
                    for name, reason in value.items()
                    if isinstance(reason, str)
                )
    return tuple(reasons[:10])


def _parse[M: _Meta](model: type[M], body: dict[str, Any]) -> M:
    try:
        return model.model_validate(body)
    except ValidationError:
        # The validation error can echo input values (tokens); keep only the shape's name.
        raise MetaGraphError(f"Meta answered with an unexpected {model.__name__}") from None


class MetaGraph(Protocol):
    async def exchange_code(self, code: str, redirect_uri: str) -> UserToken: ...

    async def long_lived_token(self, token: SecretStr) -> UserToken: ...

    async def me(self, token: SecretStr) -> str: ...

    async def granted_scopes(self, token: SecretStr) -> frozenset[str]: ...

    async def pages(self, token: SecretStr) -> list[MetaPage]: ...

    async def debug_token(self, token: SecretStr) -> TokenInfo: ...


class MetaAdsGraph(Protocol):
    # Read-only Marketing API calls (NRC-51). Nothing here creates, edits or spends.

    async def granted_scopes(self, token: SecretStr) -> frozenset[str]: ...

    async def ad_accounts(self, token: SecretStr) -> list[MetaAdAccount]: ...

    async def ad_account(self, token: SecretStr, account_id: str) -> MetaAdAccount: ...

    async def rejected_ads(self, token: SecretStr, account_id: str) -> list[RejectedAd]: ...

    async def debug_token(self, token: SecretStr) -> TokenInfo: ...


class MetaAdsReportGraph(Protocol):
    # The read-only listing and Insights calls of the ad spend sync (NRC-54).

    async def ads_report(
        self, token: SecretStr, account_id: str, *, since: date, until: date, usage_ceiling_pct: int
    ) -> AdsReport: ...


class MetaConnectGraph(MetaGraph, MetaAdsGraph, Protocol):
    # Everything the shared OAuth callback may need: organic (NRC-13) and ads (NRC-51) logins.
    pass


AD_ACCOUNT_FIELDS: Final = (
    "account_id,name,currency,timezone_name,account_status,disable_reason,spend_cap,"
    "amount_spent,business{id,name}"
)
# Pages of 100 followed per listing; more than 1,000 ad accounts is not a real tenant.
_MAX_PAGES: Final = 10
# Business portfolios whose owned and client ad accounts are listed.
_MAX_BUSINESSES: Final = 20
RECENT_REJECTIONS: Final = 25
# Spend sync (NRC-54): page sizes and the most pages one listing or report reads. Past that the
# sync fails (REPORT_TOO_LARGE) rather than store part of a report.
_LIST_PAGE_SIZE: Final = 200
_INSIGHTS_PAGE_SIZE: Final = 500
REPORT_MAX_PAGES: Final = 100
# ads_report reads this many listings (campaigns, ad sets, ads, daily insights per campaign and
# per ad, lifetime spend per campaign and per ad set), each up to REPORT_MAX_PAGES pages.
REPORT_LISTINGS: Final = 7
CAMPAIGN_FIELDS: Final = (
    "id,name,objective,status,effective_status,daily_budget,lifetime_budget,start_time,stop_time"
)
ADSET_FIELDS: Final = (
    "id,campaign_id,effective_status,daily_budget,lifetime_budget,start_time,end_time"
)
# ad_review_feedback carries Meta's policy reasons for a disapproved ad (NRC-70).
AD_FIELDS: Final = "id,name,campaign_id,adset_id,status,effective_status,ad_review_feedback"
INSIGHT_METRICS: Final = "spend,impressions,clicks,results"


def _expiry(seconds: int | None) -> datetime | None:
    # expires_in is seconds from now; missing or 0 means the token does not expire.
    return datetime.now(UTC) + timedelta(seconds=seconds) if seconds else None


class HttpMetaGraph:
    def __init__(
        self,
        http: httpx.AsyncClient,
        *,
        graph_base_url: str,
        version: str,
        app_id: str,
        app_secret: SecretStr,
    ) -> None:
        self._http = http
        self._base = f"{graph_base_url.rstrip('/')}/{version}"
        self._app_id = app_id
        self._app_secret = app_secret

    def _proof(self, token: SecretStr) -> str:
        # appsecret_proof: a stolen token alone cannot call the API as this app.
        secret = self._app_secret.get_secret_value().encode()
        return hmac.new(secret, token.get_secret_value().encode(), hashlib.sha256).hexdigest()

    async def _request(
        self, path: str, params: dict[str, str], token: SecretStr | None = None
    ) -> tuple[dict[str, Any], Usage]:
        headers = {}
        if token is not None:
            headers["Authorization"] = f"Bearer {token.get_secret_value()}"
            params = {**params, "appsecret_proof": self._proof(token)}
        try:
            response = await self._http.get(f"{self._base}/{path}", params=params, headers=headers)
        except httpx.HTTPError as exc:
            # str(exc) can include the request URL; keep only the type.
            raise MetaGraphError(f"Meta request failed ({type(exc).__name__})") from None
        usage = read_usage(response.headers)
        try:
            body = response.json()
        except ValueError:
            raise MetaGraphError(f"Meta answered {response.status_code} without JSON") from None
        if not isinstance(body, dict):
            raise MetaGraphError("Meta answered with an unexpected body")
        error = _parse(_ErrorBody, body).error
        if response.is_error or error is not None:
            details = error or _ErrorDetails()
            message = (details.message or f"Meta answered {response.status_code}")[:300]
            if details.code in THROTTLE_CODES:
                raise MetaThrottledError(
                    message,
                    code=details.code,
                    subcode=details.error_subcode,
                    regain_seconds=usage.regain_seconds,
                )
            raise MetaGraphError(message, code=details.code, subcode=details.error_subcode)
        return body, usage

    async def _get(
        self, path: str, params: dict[str, str], token: SecretStr | None = None
    ) -> dict[str, Any]:
        body, _ = await self._request(path, params, token)
        return body

    async def exchange_code(self, code: str, redirect_uri: str) -> UserToken:
        body = await self._get(
            "oauth/access_token",
            {
                "client_id": self._app_id,
                "client_secret": self._app_secret.get_secret_value(),
                "redirect_uri": redirect_uri,
                "code": code,
            },
        )
        answer = _parse(_TokenBody, body)
        return UserToken(answer.access_token, _expiry(answer.expires_in))

    async def long_lived_token(self, token: SecretStr) -> UserToken:
        body = await self._get(
            "oauth/access_token",
            {
                "grant_type": "fb_exchange_token",
                "client_id": self._app_id,
                "client_secret": self._app_secret.get_secret_value(),
                "fb_exchange_token": token.get_secret_value(),
            },
        )
        answer = _parse(_TokenBody, body)
        return UserToken(answer.access_token, _expiry(answer.expires_in))

    async def me(self, token: SecretStr) -> str:
        return _parse(_MeBody, await self._get("me", {"fields": "id"}, token)).id

    async def granted_scopes(self, token: SecretStr) -> frozenset[str]:
        body = _parse(_PermissionsBody, await self._get("me/permissions", {}, token))
        return frozenset(item.permission for item in body.data if item.status == "granted")

    async def pages(self, token: SecretStr) -> list[MetaPage]:
        fields = "id,name,access_token,tasks,instagram_business_account{id,username,name}"
        params = {"fields": fields, "limit": "100"}
        pages: list[MetaPage] = []
        path = "me/accounts"
        # Follow at most 10 pages of results (1,000 Pages); more is not a real tenant.
        for _ in range(10):
            body = _parse(_PagesBody, await self._get(path, params, token))
            pages.extend(
                MetaPage(
                    id=item.id,
                    name=item.name,
                    access_token=item.access_token,
                    tasks=frozenset(item.tasks),
                    instagram=MetaInstagram(id=ig.id, username=ig.username, name=ig.name)
                    if (ig := item.instagram_business_account) is not None
                    else None,
                )
                for item in body.data
            )
            after = body.paging.cursors.after
            if not body.paging.next or not after:
                break
            params = {**params, "after": after}
        return pages

    async def debug_token(self, token: SecretStr) -> TokenInfo:
        app_token = SecretStr(f"{self._app_id}|{self._app_secret.get_secret_value()}")
        body = await self._get("debug_token", {"input_token": token.get_secret_value()}, app_token)
        data = _parse(_DebugBody, body).data
        expires = data.expires_at
        return TokenInfo(
            is_valid=data.is_valid,
            # 0 means the token does not expire.
            expires_at=datetime.fromtimestamp(expires, UTC) if expires else None,
            scopes=frozenset(data.scopes),
        )

    async def _ad_account_pages(self, path: str, token: SecretStr) -> list[MetaAdAccount]:
        params = {"fields": AD_ACCOUNT_FIELDS, "limit": "100"}
        found: list[MetaAdAccount] = []
        for _ in range(_MAX_PAGES):
            body = _parse(_AdAccountsBody, await self._get(path, params, token))
            found.extend(item.to_account() for item in body.data)
            after = body.paging.cursors.after
            if not body.paging.next or not after:
                break
            params = {**params, "after": after}
        return found

    async def ad_accounts(self, token: SecretStr) -> list[MetaAdAccount]:
        """Ad accounts the person can use: their own, and those of their Business portfolios.

        Owned and client ad accounts of each portfolio are listed too, because a portfolio
        admin does not always see them under /me/adaccounts. Duplicates are merged by id.
        """
        found = {a.account_id: a for a in await self._ad_account_pages("me/adaccounts", token)}
        businesses = _parse(
            _BusinessesBody,
            await self._get("me/businesses", {"fields": "id,name", "limit": "100"}, token),
        )
        for business in businesses.data[:_MAX_BUSINESSES]:
            for edge in ("owned_ad_accounts", "client_ad_accounts"):
                for account in await self._ad_account_pages(f"{business.id}/{edge}", token):
                    found.setdefault(account.account_id, account)
        return sorted(found.values(), key=lambda a: (a.name.casefold(), a.account_id))

    async def ad_account(self, token: SecretStr, account_id: str) -> MetaAdAccount:
        body = await self._get(f"act_{account_id}", {"fields": AD_ACCOUNT_FIELDS}, token)
        return _parse(_AdAccountBody, body).to_account()

    async def rejected_ads(self, token: SecretStr, account_id: str) -> list[RejectedAd]:
        body = await self._get(
            f"act_{account_id}/ads",
            {
                "fields": "id,name,effective_status,ad_review_feedback",
                "effective_status": '["DISAPPROVED"]',
                "limit": str(RECENT_REJECTIONS),
            },
            token,
        )
        return [
            RejectedAd(
                ad_id=ad.id,
                name=ad.name,
                effective_status=ad.effective_status,
                reasons=_feedback(ad.ad_review_feedback),
            )
            for ad in _parse(_AdsBody, body).data
        ]

    async def _report_pages[M: _CampaignsBody | _AdSetsBody | _ReportAdsBody | _InsightsBody](
        self,
        path: str,
        params: dict[str, str],
        token: SecretStr,
        model: type[M],
        usage: list[Usage],
        ceiling_pct: int,
    ) -> list[M]:
        """Every page of one listing or report, stopping when Meta's use reaches the ceiling.

        Raises:
            MetaThrottledError: Meta refused the call, or reported use at or above ceiling_pct.
            MetaReportTooLargeError: more than REPORT_MAX_PAGES pages.
        """
        pages: list[M] = []
        for _ in range(REPORT_MAX_PAGES):
            body, seen = await self._request(path, params, token)
            usage.append(seen)
            page = _parse(model, body)
            pages.append(page)
            if seen.peak_pct >= ceiling_pct:
                raise MetaThrottledError(
                    f"Meta reports {seen.peak_pct}% of its rate limit used",
                    regain_seconds=seen.regain_seconds,
                )
            after = page.paging.cursors.after
            if not page.paging.next or not after:
                return pages
            params = {**params, "after": after}
        raise MetaReportTooLargeError(f"More than {REPORT_MAX_PAGES} pages of {model.__name__}")

    async def ads_report(
        self, token: SecretStr, account_id: str, *, since: date, until: date, usage_ceiling_pct: int
    ) -> AdsReport:
        """Campaigns, ad sets (for budgets), ads and daily Insights of one ad account.

        Every call is a GET for aggregate fields: nothing is created or changed on Meta, and
        nothing about a person is sent. Days are in the ad account's time zone.

        Raises:
            MetaThrottledError, MetaReportTooLargeError, MetaGraphError: nothing was read.
        """
        act = f"act_{account_id}"
        usage: list[Usage] = []
        listing = {"limit": str(_LIST_PAGE_SIZE)}
        daily = {
            "time_increment": "1",
            "time_range": json.dumps({"since": since.isoformat(), "until": until.isoformat()}),
            "limit": str(_INSIGHTS_PAGE_SIZE),
        }

        async def pages[M: _CampaignsBody | _AdSetsBody | _ReportAdsBody | _InsightsBody](
            path: str, params: dict[str, str], model: type[M]
        ) -> list[M]:
            return await self._report_pages(path, params, token, model, usage, usage_ceiling_pct)

        campaigns = await pages(
            f"{act}/campaigns", {**listing, "fields": CAMPAIGN_FIELDS}, _CampaignsBody
        )
        ad_sets = await pages(f"{act}/adsets", {**listing, "fields": ADSET_FIELDS}, _AdSetsBody)
        ads = await pages(f"{act}/ads", {**listing, "fields": AD_FIELDS}, _ReportAdsBody)
        campaign_days = await pages(
            f"{act}/insights",
            {**daily, "level": "campaign", "fields": f"campaign_id,{INSIGHT_METRICS}"},
            _InsightsBody,
        )
        ad_days = await pages(
            f"{act}/insights",
            {**daily, "level": "ad", "fields": f"ad_id,adset_id,campaign_id,{INSIGHT_METRICS}"},
            _InsightsBody,
        )
        lifetime_pages = await pages(
            f"{act}/insights",
            {
                "level": "campaign",
                "date_preset": "maximum",
                "fields": "campaign_id,spend",
                "limit": str(_INSIGHTS_PAGE_SIZE),
            },
            _InsightsBody,
        )
        adset_pages = await pages(
            f"{act}/insights",
            {
                "level": "adset",
                "date_preset": "maximum",
                "fields": "adset_id,campaign_id,spend",
                "limit": str(_INSIGHTS_PAGE_SIZE),
            },
            _InsightsBody,
        )
        lifetime: dict[str, Decimal] = {}
        for item in (row for page in lifetime_pages for row in page.data):
            lifetime[item.campaign_id] = lifetime.get(item.campaign_id, Decimal(0)) + Decimal(
                item.spend
            )
        adset_lifetime: dict[str, Decimal] = {}
        for item in (row for page in adset_pages for row in page.data):
            if item.adset_id is not None:
                adset_lifetime[item.adset_id] = adset_lifetime.get(
                    item.adset_id, Decimal(0)
                ) + Decimal(item.spend)
        return AdsReport(
            campaigns=tuple(
                MetaCampaign(
                    campaign_id=c.id,
                    name=c.name or c.id,
                    objective=c.objective,
                    status=c.status,
                    effective_status=c.effective_status,
                    daily_budget=_minor(c.daily_budget),
                    lifetime_budget=_minor(c.lifetime_budget),
                    start_time=_meta_time(c.start_time),
                    stop_time=_meta_time(c.stop_time),
                )
                for page in campaigns
                for c in page.data
            ),
            ad_sets=tuple(
                MetaAdSet(
                    adset_id=a.id,
                    campaign_id=a.campaign_id,
                    effective_status=a.effective_status,
                    daily_budget=_minor(a.daily_budget),
                    lifetime_budget=_minor(a.lifetime_budget),
                    start_time=_meta_time(a.start_time),
                    end_time=_meta_time(a.end_time),
                )
                for page in ad_sets
                for a in page.data
            ),
            ads=tuple(
                MetaAd(
                    ad_id=a.id,
                    name=a.name or a.id,
                    campaign_id=a.campaign_id,
                    adset_id=a.adset_id,
                    status=a.status,
                    effective_status=a.effective_status,
                    reasons=_feedback(a.ad_review_feedback),
                )
                for page in ads
                for a in page.data
            ),
            campaign_days=tuple(
                _day(row, row.campaign_id) for page in campaign_days for row in page.data
            ),
            ad_days=tuple(
                _day(row, row.ad_id)
                for page in ad_days
                for row in page.data
                if row.ad_id is not None
            ),
            lifetime_spend=lifetime,
            adset_lifetime_spend=adset_lifetime,
            peak_usage_pct=max((u.peak_pct for u in usage), default=0),
        )
