# Meta Graph API calls for connecting accounts (NRC-13). Server-side only; tokens never leave here
# except encrypted, and no exception or log line carries one.

import hashlib
import hmac
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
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
# Page task needed to publish as the Page.
PUBLISH_TASK: Final = "CREATE_CONTENT"


class MetaGraphError(Exception):
    """A Graph API failure. code/subcode are Meta's numbers; message is Meta's text, no token."""

    def __init__(self, message: str, *, code: int | None = None, subcode: int | None = None):
        super().__init__(message)
        self.code = code
        self.subcode = subcode

    @property
    def token_invalid(self) -> bool:
        # 190: invalid or expired access token. 102: session invalid.
        return self.code in (102, 190)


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
    """An ad account as the Marketing API describes it. Money is in the currency's basic unit."""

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
    # {"global": {"<policy>": "<text>"}, "placement_specific": {...}}; only text is kept.
    ad_review_feedback: dict[str, object] = {}


class _AdsBody(_Meta):
    data: list[_AdBody] = []


def _feedback(feedback: dict[str, object]) -> tuple[str, ...]:
    reasons: list[str] = []
    for group in feedback.values():
        if isinstance(group, dict):
            reasons.extend(
                f"{key}: {value}"[:300] for key, value in group.items() if isinstance(value, str)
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
    """Read-only Marketing API calls (NRC-51). Nothing here creates, edits or spends."""

    async def granted_scopes(self, token: SecretStr) -> frozenset[str]: ...

    async def ad_accounts(self, token: SecretStr) -> list[MetaAdAccount]: ...

    async def ad_account(self, token: SecretStr, account_id: str) -> MetaAdAccount: ...

    async def rejected_ads(self, token: SecretStr, account_id: str) -> list[RejectedAd]: ...

    async def debug_token(self, token: SecretStr) -> TokenInfo: ...


class MetaConnectGraph(MetaGraph, MetaAdsGraph, Protocol):
    """Everything the shared OAuth callback may need: organic (NRC-13) and ads (NRC-51) logins."""


AD_ACCOUNT_FIELDS: Final = (
    "account_id,name,currency,timezone_name,account_status,disable_reason,spend_cap,"
    "amount_spent,business{id,name}"
)
# Pages of 100 followed per listing; more than 1,000 ad accounts is not a real tenant.
_MAX_PAGES: Final = 10
# Business portfolios whose owned and client ad accounts are listed.
_MAX_BUSINESSES: Final = 20
RECENT_REJECTIONS: Final = 25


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

    async def _get(
        self, path: str, params: dict[str, str], token: SecretStr | None = None
    ) -> dict[str, Any]:
        headers = {}
        if token is not None:
            headers["Authorization"] = f"Bearer {token.get_secret_value()}"
            params = {**params, "appsecret_proof": self._proof(token)}
        try:
            response = await self._http.get(f"{self._base}/{path}", params=params, headers=headers)
        except httpx.HTTPError as exc:
            # str(exc) can include the request URL; keep only the type.
            raise MetaGraphError(f"Meta request failed ({type(exc).__name__})") from None
        try:
            body = response.json()
        except ValueError:
            raise MetaGraphError(f"Meta answered {response.status_code} without JSON") from None
        if not isinstance(body, dict):
            raise MetaGraphError("Meta answered with an unexpected body")
        error = _parse(_ErrorBody, body).error
        if response.is_error or error is not None:
            details = error or _ErrorDetails()
            raise MetaGraphError(
                (details.message or f"Meta answered {response.status_code}")[:300],
                code=details.code,
                subcode=details.error_subcode,
            )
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
