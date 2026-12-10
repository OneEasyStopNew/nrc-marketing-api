# X API v2 calls (NRC-71). Server-side only: tokens leave this module only encrypted by the
# caller, and no exception message or log line carries one.
#
# Endpoints (docs.x.com, checked 10 Dec 2026):
#   POST {api}/2/oauth2/token     authorization_code (+ PKCE verifier) or refresh_token; HTTP
#                                 Basic with the client id and secret (confidential client)
#   POST {api}/2/oauth2/revoke    token + token_type_hint, same Basic auth
#   GET  {api}/2/users/me
#   POST {api}/2/media/upload     simple (one request) upload of one image, multipart
#   POST {api}/2/tweets           {"text", "media": {"media_ids": [...]}}
#   GET  {api}/2/tweets/{id}      and  GET {api}/2/users/{id}/tweets  (reconcile)

import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Final, Protocol

import httpx
from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationError

_ID: Final = re.compile(r"[0-9]{1,32}", re.ASCII)
_SECONDS: Final = re.compile(r"[0-9]{1,6}", re.ASCII)
_RETRYABLE_STATUSES: Final = frozenset({500, 502, 503, 504})
# OAuth errors on the token endpoint that mean "this grant is gone": reconnect.
_GRANT_GONE: Final = frozenset({"invalid_grant", "invalid_request", "invalid_token"})
_MAX_MESSAGE: Final = 300
# X keeps an uploaded image usable for 24 hours (expires_after_secs).
MEDIA_LIFETIME: Final = timedelta(hours=24)
# What the simple upload accepts for a post image (media_category tweet_image).
IMAGE_CATEGORY: Final = "tweet_image"
RECENT_POSTS_MAX: Final = 100


class XApiError(Exception):
    """A failed X call. The message never carries a token.

    status: the HTTP status, None when no answer came back.
    reason: X's OAuth error (e.g. invalid_request) or problem title (e.g. Forbidden).
    ambiguous: the request may have been carried out but the answer was lost or unusable (read
    timeout, 5xx, a 2xx without a usable body). For a write this means "maybe done".
    unreached: the request never reached X (connect failure): safe to retry.
    """

    def __init__(
        self,
        message: str,
        *,
        status: int | None = None,
        reason: str | None = None,
        ambiguous: bool = False,
        unreached: bool = False,
        retry_after_seconds: float | None = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.reason = reason
        self.ambiguous = ambiguous
        self.unreached = unreached
        self.retry_after_seconds = retry_after_seconds

    @property
    def token_invalid(self) -> bool:
        # 401 on an API call: the access token was refused. A 400 OAuth error on the token
        # endpoint: the refresh token was revoked, already used or has expired.
        return self.status == 401 or (self.status == 400 and self.reason in _GRANT_GONE)

    @property
    def throttled(self) -> bool:
        return self.status == 429

    @property
    def permission_denied(self) -> bool:
        # 403: the app or the account may not do this (missing scope, suspended account, or a
        # duplicate post). Not a transient failure.
        return self.status == 403

    @property
    def transient(self) -> bool:
        return (
            self.throttled or self.ambiguous or self.unreached or self.status in _RETRYABLE_STATUSES
        )


@dataclass(frozen=True, slots=True)
class XTokens:
    access_token: SecretStr
    # Sent with offline.access. X rotates it: each refresh returns a new one and ends the old.
    refresh_token: SecretStr | None
    expires_at: datetime
    scopes: frozenset[str]


@dataclass(frozen=True, slots=True)
class XUser:
    id: str
    username: str
    name: str | None


@dataclass(frozen=True, slots=True)
class XPostInfo:
    id: str
    text: str
    created_at: datetime | None


class _X(BaseModel):
    # X adds fields over time; keep what we read, ignore the rest.
    model_config = ConfigDict(extra="ignore")


class _TokenBody(_X):
    access_token: SecretStr
    expires_in: int = Field(ge=1, le=86_400)
    refresh_token: SecretStr | None = None
    scope: str = Field(default="", max_length=1000)


class _OAuthError(_X):
    error: str = Field(max_length=64)


class _Problem(_X):
    title: str | None = Field(default=None, max_length=200)
    detail: str | None = None


class _UserData(_X):
    id: str = Field(pattern=r"^[0-9]{1,32}$")
    username: str = Field(max_length=50)
    name: str | None = Field(default=None, max_length=300)


class _UserBody(_X):
    data: _UserData


class _MediaData(_X):
    id: str = Field(pattern=r"^[0-9]{1,32}$")


class _MediaBody(_X):
    data: _MediaData


class _PostData(_X):
    id: str = Field(pattern=r"^[0-9]{1,32}$")
    text: str = Field(default="", max_length=30_000)
    created_at: datetime | None = None


class _PostBody(_X):
    data: _PostData | None = None


class _PostList(_X):
    data: list[_PostData] = Field(default=[], max_length=RECENT_POSTS_MAX)


def _parse[M: _X](model: type[M], body: object) -> M:
    try:
        return model.model_validate(body)
    except ValidationError:
        # The validation error can echo input values (tokens); keep only the shape's name.
        raise XApiError(f"X answered with an unexpected {model.__name__}") from None


def checked_id(value: str) -> str:
    # Ids go into URL paths: digits only, so nothing else can reach the path.
    if not _ID.fullmatch(value):
        raise ValueError("an X id is digits only")
    return value


class XApi(Protocol):
    async def exchange_code(
        self, code: str, *, redirect_uri: str, code_verifier: SecretStr
    ) -> XTokens: ...

    async def refresh(self, refresh_token: SecretStr) -> XTokens: ...

    async def revoke(self, refresh_token: SecretStr) -> None: ...

    async def me(self, access_token: SecretStr) -> XUser: ...

    async def upload_image(
        self, access_token: SecretStr, data: bytes, *, mime_type: str
    ) -> str: ...

    async def create_post(
        self, access_token: SecretStr, text: str, *, media_ids: tuple[str, ...]
    ) -> str: ...

    async def get_post(self, access_token: SecretStr, post_id: str) -> XPostInfo | None: ...

    async def recent_posts(
        self, access_token: SecretStr, user_id: str, *, since: datetime
    ) -> list[XPostInfo]: ...


def _retry_after(response: httpx.Response) -> float | None:
    value = response.headers.get("retry-after", "")
    return float(value) if _SECONDS.fullmatch(value) else None


def _error(response: httpx.Response) -> XApiError:
    # X's two error shapes: OAuth {"error": "invalid_request", ...} on the token endpoints and
    # RFC 7807 problems {"title", "detail", "status"} on the API. Neither echoes a token.
    reason: str | None = None
    message = f"X answered {response.status_code}"
    try:
        body = response.json()
    except ValueError:
        body = None
    if isinstance(body, dict):
        try:
            if isinstance(body.get("error"), str):
                reason = _OAuthError.model_validate(body).error
            else:
                problem = _Problem.model_validate(body)
                reason = problem.title
                message = (problem.detail or message)[:_MAX_MESSAGE]
        except ValidationError:
            reason = None
    return XApiError(
        message,
        status=response.status_code,
        reason=reason,
        ambiguous=response.status_code in _RETRYABLE_STATUSES,
        retry_after_seconds=_retry_after(response),
    )


def _json(response: httpx.Response) -> object:
    try:
        return response.json()
    except ValueError:
        raise XApiError(f"X answered {response.status_code} without JSON", ambiguous=True) from None


class HttpXApi:
    def __init__(
        self,
        http: httpx.AsyncClient,
        *,
        api_base_url: str,
        client_id: str,
        client_secret: SecretStr,
    ) -> None:
        self._http = http
        self._api = api_base_url.rstrip("/")
        self._client = httpx.BasicAuth(client_id, client_secret.get_secret_value())

    async def _send(self, request: httpx.Request, *, auth: httpx.Auth | None = None) -> object:
        try:
            response = await self._http.send(request, auth=auth)
        except httpx.ConnectError, httpx.ConnectTimeout:
            raise XApiError("X could not be reached", unreached=True) from None
        except httpx.HTTPError as exc:
            # The request may have arrived. str(exc) can include the URL; keep only the type.
            raise XApiError(f"X request failed ({type(exc).__name__})", ambiguous=True) from None
        if response.is_error:
            raise _error(response)
        return _json(response)

    async def _token(self, form: dict[str, str]) -> XTokens:
        body = await self._send(
            self._http.build_request("POST", f"{self._api}/2/oauth2/token", data=form),
            auth=self._client,
        )
        token = _parse(_TokenBody, body)
        return XTokens(
            access_token=token.access_token,
            refresh_token=token.refresh_token,
            expires_at=datetime.now(UTC) + timedelta(seconds=token.expires_in),
            scopes=frozenset(token.scope.split()),
        )

    async def exchange_code(
        self, code: str, *, redirect_uri: str, code_verifier: SecretStr
    ) -> XTokens:
        return await self._token(
            {
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": redirect_uri,
                "code_verifier": code_verifier.get_secret_value(),
            }
        )

    async def refresh(self, refresh_token: SecretStr) -> XTokens:
        return await self._token(
            {"grant_type": "refresh_token", "refresh_token": refresh_token.get_secret_value()}
        )

    async def revoke(self, refresh_token: SecretStr) -> None:
        await self._send(
            self._http.build_request(
                "POST",
                f"{self._api}/2/oauth2/revoke",
                data={
                    "token": refresh_token.get_secret_value(),
                    "token_type_hint": "refresh_token",
                },
            ),
            auth=self._client,
        )

    def _headers(self, access_token: SecretStr) -> dict[str, str]:
        return {"Authorization": f"Bearer {access_token.get_secret_value()}"}

    async def me(self, access_token: SecretStr) -> XUser:
        body = await self._send(
            self._http.build_request(
                "GET", f"{self._api}/2/users/me", headers=self._headers(access_token)
            )
        )
        user = _parse(_UserBody, body).data
        return XUser(id=user.id, username=user.username, name=user.name)

    async def upload_image(self, access_token: SecretStr, data: bytes, *, mime_type: str) -> str:
        # The one-request ("simple") v2 upload, enough for a JPEG or PNG up to 5 MB. The field
        # names follow docs.x.com's media upload reference; GIFs and video need the chunked
        # INIT/APPEND/FINALIZE flow, which is not built (NRC-71 posts one still image).
        body = await self._send(
            self._http.build_request(
                "POST",
                f"{self._api}/2/media/upload",
                headers=self._headers(access_token),
                data={"media_category": IMAGE_CATEGORY, "media_type": mime_type},
                files={"media": ("image", data, mime_type)},
            )
        )
        return _parse(_MediaBody, body).data.id

    async def create_post(
        self, access_token: SecretStr, text: str, *, media_ids: tuple[str, ...]
    ) -> str:
        payload: dict[str, object] = {"text": text}
        if media_ids:
            payload["media"] = {"media_ids": [checked_id(media_id) for media_id in media_ids]}
        body = await self._send(
            self._http.build_request(
                "POST", f"{self._api}/2/tweets", headers=self._headers(access_token), json=payload
            )
        )
        post = _parse(_PostBody, body).data
        if post is None:
            # A 2xx without the post: it may exist. The caller treats this as "maybe done".
            raise XApiError("X accepted the post without returning it", ambiguous=True)
        return post.id

    async def get_post(self, access_token: SecretStr, post_id: str) -> XPostInfo | None:
        body = await self._send(
            self._http.build_request(
                "GET",
                f"{self._api}/2/tweets/{checked_id(post_id)}",
                params={"tweet.fields": "created_at"},
                headers=self._headers(access_token),
            )
        )
        # A deleted or unknown post is a 200 with "errors" and no "data".
        post = _parse(_PostBody, body).data
        return None if post is None else XPostInfo(post.id, post.text, post.created_at)

    async def recent_posts(
        self, access_token: SecretStr, user_id: str, *, since: datetime
    ) -> list[XPostInfo]:
        body = await self._send(
            self._http.build_request(
                "GET",
                f"{self._api}/2/users/{checked_id(user_id)}/tweets",
                params={
                    "start_time": since.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "max_results": str(RECENT_POSTS_MAX),
                    "tweet.fields": "created_at",
                },
                headers=self._headers(access_token),
            )
        )
        return [XPostInfo(p.id, p.text, p.created_at) for p in _parse(_PostList, body).data]
