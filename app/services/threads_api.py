# Threads API calls (NRC-34). Server-side only: tokens leave this module only encrypted by the
# caller, and no exception message or log line carries one.
#
# Endpoints as documented for Threads API v1.0 (checked 2026-12-01):
#   POST {base}/oauth/access_token                  code -> short-lived token (1 hour) + user id
#   GET  {base}/access_token  th_exchange_token     short -> long-lived token (60 days)
#   GET  {base}/refresh_access_token  th_refresh_token   long-lived, at least 24 hours old
#   GET  {base}/{v}/debug_token  (app token "TH|<app id>|<app secret>")
#   GET  {base}/{v}/me?fields=id,username,name
#   GET  {base}/{v}/{user}/threads_publishing_limit
#   POST {base}/{v}/{user}/threads           create a media container
#   GET  {base}/{v}/{container}?fields=status,error_message
#   POST {base}/{v}/{user}/threads_publish   creation_id
#   GET  {base}/{v}/{media}?fields=...  and  GET {base}/{v}/{user}/threads
# The docs pass the token as a form field on POST and a query parameter on GET; this client does
# the same. httpx's request log is silenced (app.core.logging) and URLs never reach an error.

import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Any, Final, Protocol

import httpx
from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationError

_ID: Final = re.compile(r"^[0-9]{1,64}$")
# Graph error codes (shared with Meta's Graph API).
_TOKEN_INVALID_CODES: Final = frozenset({102, 190})
_THROTTLE_CODES: Final = frozenset({4, 17, 32, 613})
_TRANSIENT_CODES: Final = frozenset({1, 2})
_PERMISSION_CODE: Final = 10
_PERMISSION_RANGE: Final = range(200, 300)
_MAX_MESSAGE: Final = 300


class ThreadsApiError(Exception):
    """A failed Threads call. code/subcode are Threads' numbers; the message never has a token.

    ambiguous: the request may have been carried out but the answer was lost or unusable (read
    timeout, 5xx, a 2xx without a usable body). For a write this means "maybe done".
    """

    def __init__(
        self,
        message: str,
        *,
        code: int | None = None,
        subcode: int | None = None,
        http_status: int | None = None,
        ambiguous: bool = False,
        unreached: bool = False,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.subcode = subcode
        self.http_status = http_status
        self.ambiguous = ambiguous
        # The request never reached Threads (connection refused or timed out): safe to retry.
        self.unreached = unreached

    @property
    def token_invalid(self) -> bool:
        return self.code in _TOKEN_INVALID_CODES

    @property
    def throttled(self) -> bool:
        return self.http_status == 429 or self.code in _THROTTLE_CODES

    @property
    def permission_denied(self) -> bool:
        return self.code == _PERMISSION_CODE or (
            self.code is not None and self.code in _PERMISSION_RANGE
        )

    @property
    def transient(self) -> bool:
        # Worth retrying later: throttling, Threads-side trouble, or no definitive answer.
        return self.throttled or self.ambiguous or self.unreached or self.code in _TRANSIENT_CODES


class ThreadsMediaType(StrEnum):
    TEXT = "TEXT"
    IMAGE = "IMAGE"
    VIDEO = "VIDEO"
    CAROUSEL = "CAROUSEL"


class ContainerStatus(StrEnum):
    EXPIRED = "EXPIRED"  # not published within 24 hours
    ERROR = "ERROR"
    FINISHED = "FINISHED"  # ready to publish
    IN_PROGRESS = "IN_PROGRESS"
    PUBLISHED = "PUBLISHED"


@dataclass(frozen=True, slots=True)
class ShortLivedToken:
    access_token: SecretStr
    user_id: str


@dataclass(frozen=True, slots=True)
class LongLivedToken:
    access_token: SecretStr
    expires_at: datetime | None


@dataclass(frozen=True, slots=True)
class ThreadsTokenInfo:
    is_valid: bool
    expires_at: datetime | None
    # When the person's permission grant (90 days) runs out; refreshing extends it only for
    # public profiles.
    data_access_expires_at: datetime | None
    scopes: frozenset[str]
    user_id: str | None


@dataclass(frozen=True, slots=True)
class ThreadsProfile:
    id: str
    username: str | None
    name: str | None


@dataclass(frozen=True, slots=True)
class PublishingQuota:
    usage: int
    total: int
    duration_seconds: int


@dataclass(frozen=True, slots=True)
class ContainerState:
    status: ContainerStatus
    error_message: str | None


@dataclass(frozen=True, slots=True)
class ThreadsPostInfo:
    id: str
    media_type: str | None
    permalink: str | None
    shortcode: str | None
    timestamp: datetime | None
    text: str | None


@dataclass(frozen=True, slots=True)
class ContainerRequest:
    """One POST /{user}/threads. Fields left None are not sent."""

    media_type: ThreadsMediaType
    text: str | None = None
    image_url: str | None = None
    video_url: str | None = None
    is_carousel_item: bool = False
    children: tuple[str, ...] = ()
    alt_text: str | None = None
    link_attachment: str | None = None
    topic_tag: str | None = None
    reply_control: str | None = None
    # Threads' AI label. Only on the post itself: a carousel item with it is an error.
    is_made_with_ai: bool = False

    def form(self) -> dict[str, str]:
        fields: dict[str, str | None] = {
            "media_type": self.media_type.value,
            "text": self.text,
            "image_url": self.image_url,
            "video_url": self.video_url,
            "alt_text": self.alt_text,
            "link_attachment": self.link_attachment,
            "topic_tag": self.topic_tag,
            "reply_control": self.reply_control,
        }
        form = {name: value for name, value in fields.items() if value is not None}
        if self.is_carousel_item:
            form["is_carousel_item"] = "true"
        if self.children:
            form["children"] = ",".join(_checked_id(child) for child in self.children)
        if self.is_made_with_ai:
            form["is_made_with_ai"] = "true"
        return form


class _Body(BaseModel):
    # Threads adds fields over time; keep what we read, ignore the rest.
    model_config = ConfigDict(extra="ignore")


class _ShortTokenBody(_Body):
    access_token: SecretStr
    user_id: int | str


class _LongTokenBody(_Body):
    access_token: SecretStr
    expires_in: int | None = None


class _DebugData(_Body):
    is_valid: bool = False
    expires_at: int | None = None
    data_access_expires_at: int | None = None
    scopes: list[str] = []
    user_id: int | str | None = None


class _DebugBody(_Body):
    data: _DebugData


class _ProfileBody(_Body):
    id: str = Field(pattern=r"^[0-9]{1,64}$")
    username: str | None = Field(default=None, max_length=300)
    name: str | None = Field(default=None, max_length=300)


class _QuotaConfig(_Body):
    quota_total: int
    quota_duration: int


class _QuotaItem(_Body):
    quota_usage: int = 0
    config: _QuotaConfig


class _QuotaBody(_Body):
    data: list[_QuotaItem] = Field(min_length=1)


class _IdBody(_Body):
    id: str = Field(pattern=r"^[0-9]{1,64}$")


class _ContainerBody(_Body):
    status: ContainerStatus
    error_message: str | None = None


class _PostBody(_Body):
    id: str = Field(pattern=r"^[0-9]{1,64}$")
    media_type: str | None = None
    permalink: str | None = None
    shortcode: str | None = None
    timestamp: datetime | None = None
    text: str | None = None


class _PostsBody(_Body):
    data: list[_PostBody] = []


class _ErrorDetails(_Body):
    message: str = ""
    code: int | None = None
    error_subcode: int | None = None


class _ErrorBody(_Body):
    error: _ErrorDetails | None = None


def _checked_id(value: str) -> str:
    # Ids go into URL paths: digits only, so nothing can change the path.
    if not _ID.fullmatch(value):
        raise ValueError("not a Threads id")
    return value


def _parse[M: _Body](model: type[M], body: dict[str, Any]) -> M:
    try:
        return model.model_validate(body)
    except ValidationError:
        # The validation error can echo input values (tokens); keep only the shape's name. A
        # 2xx we cannot read may still have been carried out.
        raise ThreadsApiError(
            f"Threads answered with an unexpected {model.__name__}", ambiguous=True
        ) from None


def _timestamp(value: int | None) -> datetime | None:
    # 0 or missing means "does not expire".
    return datetime.fromtimestamp(value, UTC) if value else None


def _expiry(seconds: int | None) -> datetime | None:
    return datetime.now(UTC) + timedelta(seconds=seconds) if seconds else None


class ThreadsApi(Protocol):
    async def exchange_code(self, code: str, redirect_uri: str) -> ShortLivedToken: ...

    async def long_lived_token(self, token: SecretStr) -> LongLivedToken: ...

    async def refresh_token(self, token: SecretStr) -> LongLivedToken: ...

    async def debug_token(self, token: SecretStr) -> ThreadsTokenInfo: ...

    async def profile(self, token: SecretStr) -> ThreadsProfile: ...

    async def publishing_quota(self, token: SecretStr, user_id: str) -> PublishingQuota: ...

    async def create_container(
        self, token: SecretStr, user_id: str, request: ContainerRequest
    ) -> str: ...

    async def container_status(self, token: SecretStr, container_id: str) -> ContainerState: ...

    async def publish(self, token: SecretStr, user_id: str, creation_id: str) -> str: ...

    async def get_post(self, token: SecretStr, media_id: str) -> ThreadsPostInfo: ...

    async def recent_posts(
        self, token: SecretStr, user_id: str, *, since: datetime, limit: int = 25
    ) -> list[ThreadsPostInfo]: ...


class HttpThreadsApi:
    """The real client. Every call goes through the shared httpx client and its timeouts."""

    def __init__(
        self,
        http: httpx.AsyncClient,
        *,
        base_url: str,
        version: str,
        app_id: str,
        app_secret: SecretStr,
    ) -> None:
        self._http = http
        self._root = base_url.rstrip("/")
        self._base = f"{self._root}/{version}"
        self._app_id = app_id
        self._app_secret = app_secret

    def _app_token(self) -> str:
        return f"TH|{self._app_id}|{self._app_secret.get_secret_value()}"

    async def _call(
        self, method: str, url: str, *, params: dict[str, str] | None = None
    ) -> dict[str, Any]:
        try:
            if method == "POST":
                response = await self._http.post(url, data=params)
            else:
                response = await self._http.get(url, params=params)
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout) as exc:
            # Never reached Threads. str(exc) can include the URL; keep only the type.
            raise ThreadsApiError(
                f"Threads request failed ({type(exc).__name__})", unreached=True
            ) from None
        except httpx.HTTPError as exc:
            # Sent, but the answer was lost: the call may have been carried out.
            raise ThreadsApiError(
                f"Threads request failed ({type(exc).__name__})", ambiguous=True
            ) from None
        try:
            body = response.json()
        except ValueError:
            raise ThreadsApiError(
                f"Threads answered {response.status_code} without JSON",
                http_status=response.status_code,
                ambiguous=response.is_success or response.status_code >= 500,
            ) from None
        if not isinstance(body, dict):
            raise ThreadsApiError(
                "Threads answered with an unexpected body",
                http_status=response.status_code,
                ambiguous=True,
            )
        error = _parse(_ErrorBody, body).error
        if response.is_error or error is not None:
            details = error or _ErrorDetails()
            raise ThreadsApiError(
                (details.message or f"Threads answered {response.status_code}")[:_MAX_MESSAGE],
                code=details.code,
                subcode=details.error_subcode,
                http_status=response.status_code,
                ambiguous=response.status_code >= 500,
            )
        return body

    async def exchange_code(self, code: str, redirect_uri: str) -> ShortLivedToken:
        body = await self._call(
            "POST",
            f"{self._root}/oauth/access_token",
            params={
                "client_id": self._app_id,
                "client_secret": self._app_secret.get_secret_value(),
                "code": code,
                "grant_type": "authorization_code",
                "redirect_uri": redirect_uri,
            },
        )
        answer = _parse(_ShortTokenBody, body)
        return ShortLivedToken(answer.access_token, _checked_id(str(answer.user_id)))

    async def long_lived_token(self, token: SecretStr) -> LongLivedToken:
        body = await self._call(
            "GET",
            f"{self._root}/access_token",
            params={
                "grant_type": "th_exchange_token",
                "client_secret": self._app_secret.get_secret_value(),
                "access_token": token.get_secret_value(),
            },
        )
        answer = _parse(_LongTokenBody, body)
        return LongLivedToken(answer.access_token, _expiry(answer.expires_in))

    async def refresh_token(self, token: SecretStr) -> LongLivedToken:
        body = await self._call(
            "GET",
            f"{self._root}/refresh_access_token",
            params={"grant_type": "th_refresh_token", "access_token": token.get_secret_value()},
        )
        answer = _parse(_LongTokenBody, body)
        return LongLivedToken(answer.access_token, _expiry(answer.expires_in))

    async def debug_token(self, token: SecretStr) -> ThreadsTokenInfo:
        body = await self._call(
            "GET",
            f"{self._base}/debug_token",
            params={"input_token": token.get_secret_value(), "access_token": self._app_token()},
        )
        data = _parse(_DebugBody, body).data
        return ThreadsTokenInfo(
            is_valid=data.is_valid,
            expires_at=_timestamp(data.expires_at),
            data_access_expires_at=_timestamp(data.data_access_expires_at),
            scopes=frozenset(data.scopes),
            user_id=str(data.user_id) if data.user_id is not None else None,
        )

    async def profile(self, token: SecretStr) -> ThreadsProfile:
        body = await self._call(
            "GET",
            f"{self._base}/me",
            params={"fields": "id,username,name", "access_token": token.get_secret_value()},
        )
        answer = _parse(_ProfileBody, body)
        return ThreadsProfile(id=answer.id, username=answer.username, name=answer.name)

    async def publishing_quota(self, token: SecretStr, user_id: str) -> PublishingQuota:
        body = await self._call(
            "GET",
            f"{self._base}/{_checked_id(user_id)}/threads_publishing_limit",
            params={"fields": "quota_usage,config", "access_token": token.get_secret_value()},
        )
        item = _parse(_QuotaBody, body).data[0]
        return PublishingQuota(
            usage=item.quota_usage,
            total=item.config.quota_total,
            duration_seconds=item.config.quota_duration,
        )

    async def create_container(
        self, token: SecretStr, user_id: str, request: ContainerRequest
    ) -> str:
        body = await self._call(
            "POST",
            f"{self._base}/{_checked_id(user_id)}/threads",
            params={**request.form(), "access_token": token.get_secret_value()},
        )
        return _parse(_IdBody, body).id

    async def container_status(self, token: SecretStr, container_id: str) -> ContainerState:
        body = await self._call(
            "GET",
            f"{self._base}/{_checked_id(container_id)}",
            params={"fields": "id,status,error_message", "access_token": token.get_secret_value()},
        )
        answer = _parse(_ContainerBody, body)
        return ContainerState(status=answer.status, error_message=answer.error_message)

    async def publish(self, token: SecretStr, user_id: str, creation_id: str) -> str:
        body = await self._call(
            "POST",
            f"{self._base}/{_checked_id(user_id)}/threads_publish",
            params={
                "creation_id": _checked_id(creation_id),
                "access_token": token.get_secret_value(),
            },
        )
        return _parse(_IdBody, body).id

    async def get_post(self, token: SecretStr, media_id: str) -> ThreadsPostInfo:
        body = await self._call(
            "GET",
            f"{self._base}/{_checked_id(media_id)}",
            params={
                "fields": "id,media_type,permalink,shortcode,timestamp,text",
                "access_token": token.get_secret_value(),
            },
        )
        return _post(_parse(_PostBody, body))

    async def recent_posts(
        self, token: SecretStr, user_id: str, *, since: datetime, limit: int = 25
    ) -> list[ThreadsPostInfo]:
        body = await self._call(
            "GET",
            f"{self._base}/{_checked_id(user_id)}/threads",
            params={
                "fields": "id,media_type,permalink,shortcode,timestamp,text",
                "since": str(int(since.timestamp())),
                "limit": str(limit),
                "access_token": token.get_secret_value(),
            },
        )
        return [_post(item) for item in _parse(_PostsBody, body).data]


def _post(body: _PostBody) -> ThreadsPostInfo:
    return ThreadsPostInfo(
        id=body.id,
        media_type=body.media_type,
        permalink=body.permalink,
        shortcode=body.shortcode,
        timestamp=body.timestamp,
        text=body.text,
    )
