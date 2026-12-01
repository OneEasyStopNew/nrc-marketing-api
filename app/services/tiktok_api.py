# TikTok Login Kit (OAuth v2) and Content Posting API calls (NRC-35). Server-side only: tokens
# leave here only to the caller, which stores them encrypted, and no exception or log line
# carries one. Endpoints and fields follow developers.tiktok.com (checked 1 Dec 2026); see
# docs/tiktok-accounts.md for the pages used.

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Final, Literal, Protocol
from urllib.parse import urlsplit

import httpx
from pydantic import AliasChoices, BaseModel, ConfigDict, Field, SecretStr, ValidationError

SCOPE_BASIC: Final = "user.info.basic"
# Direct Post (publish to the profile) and upload to the creator's inbox are separate grants.
SCOPE_PUBLISH: Final = "video.publish"
SCOPE_UPLOAD: Final = "video.upload"
REQUESTED_SCOPES: Final = (SCOPE_BASIC, SCOPE_PUBLISH, SCOPE_UPLOAD)

TOKEN_PATH: Final = "/v2/oauth/token/"  # noqa: S105 (a URL path, not a secret)
REVOKE_PATH: Final = "/v2/oauth/revoke/"
CREATOR_INFO_PATH: Final = "/v2/post/publish/creator_info/query/"
VIDEO_INIT_PATH: Final = "/v2/post/publish/video/init/"
INBOX_VIDEO_INIT_PATH: Final = "/v2/post/publish/inbox/video/init/"
CONTENT_INIT_PATH: Final = "/v2/post/publish/content/init/"
STATUS_PATH: Final = "/v2/post/publish/status/fetch/"
# TikTok hands out upload URLs on its own hosts; anything else is refused (no SSRF through a
# forged init answer).
UPLOAD_HOST_SUFFIX: Final = ".tiktokapis.com"
# One chunk is at most 20 MiB here (see tiktok_publishing.plan_chunks); give it time to travel.
UPLOAD_TIMEOUT: Final = httpx.Timeout(120.0, connect=10.0)
_NOT_SENT: Final = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)


class TikTokApiError(Exception):
    """A TikTok failure. code is TikTok's error code (e.g. rate_limit_exceeded); never a token.

    maybe_accepted: the request may have been processed even though no clear answer came back
    (a timeout after sending, a 5xx, an unreadable success). A create call that ends like this
    must be reconciled, never sent again blindly.
    """

    def __init__(
        self,
        message: str,
        *,
        code: str | None = None,
        http_status: int | None = None,
        log_id: str | None = None,
        maybe_accepted: bool = False,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.http_status = http_status
        self.log_id = log_id
        self.maybe_accepted = maybe_accepted

    @property
    def token_invalid(self) -> bool:
        return self.code == "access_token_invalid"

    @property
    def scope_missing(self) -> bool:
        return self.code == "scope_not_authorized"

    @property
    def rate_limited(self) -> bool:
        return self.code == "rate_limit_exceeded" or self.http_status == 429

    @property
    def transient(self) -> bool:
        # Worth trying again later; says nothing about whether a create call was accepted.
        return (
            self.rate_limited
            or self.maybe_accepted
            or self.http_status is None
            or self.http_status >= 500
        )


@dataclass(frozen=True, slots=True)
class TikTokTokens:
    open_id: str
    scopes: frozenset[str]
    access_token: SecretStr
    expires_at: datetime
    refresh_token: SecretStr
    refresh_expires_at: datetime


@dataclass(frozen=True, slots=True)
class CreatorInfo:
    nickname: str | None
    username: str | None
    privacy_level_options: tuple[str, ...]
    comment_disabled: bool
    duet_disabled: bool
    stitch_disabled: bool
    max_video_post_duration_sec: int | None


@dataclass(frozen=True, slots=True)
class InitResult:
    publish_id: str
    # Only for FILE_UPLOAD; valid for one hour. Not stored: it is a bearer capability.
    upload_url: str | None


@dataclass(frozen=True, slots=True)
class PublishStatus:
    status: str
    fail_reason: str | None
    post_ids: tuple[str, ...]


class _In(BaseModel):
    # TikTok adds fields over time; keep what we read, ignore the rest.
    model_config = ConfigDict(extra="ignore")


class _Out(BaseModel):
    model_config = ConfigDict(extra="forbid")


class VideoPostInfo(_Out):
    title: str | None = None
    privacy_level: str
    disable_duet: bool
    disable_comment: bool
    disable_stitch: bool
    video_cover_timestamp_ms: int | None = None
    brand_content_toggle: bool
    brand_organic_toggle: bool
    is_aigc: bool


class FileUploadSource(_Out):
    source: Literal["FILE_UPLOAD"] = "FILE_UPLOAD"
    video_size: int
    chunk_size: int
    total_chunk_count: int


class PullVideoSource(_Out):
    source: Literal["PULL_FROM_URL"] = "PULL_FROM_URL"
    video_url: str


class PhotoPostInfo(_Out):
    title: str | None = None
    description: str | None = None
    # The rest apply to DIRECT_POST only and stay unset for MEDIA_UPLOAD.
    privacy_level: str | None = None
    disable_comment: bool | None = None
    auto_add_music: bool | None = None
    brand_content_toggle: bool | None = None
    brand_organic_toggle: bool | None = None


class PhotoSource(_Out):
    source: Literal["PULL_FROM_URL"] = "PULL_FROM_URL"
    photo_cover_index: int
    photo_images: list[str]


class PhotoInit(_Out):
    post_info: PhotoPostInfo
    source_info: PhotoSource
    post_mode: Literal["DIRECT_POST", "MEDIA_UPLOAD"]
    media_type: Literal["PHOTO"] = "PHOTO"
    is_aigc: bool


class _TokenBody(_In):
    open_id: str = Field(min_length=1, max_length=64)
    scope: str = ""
    access_token: SecretStr
    expires_in: int = Field(gt=0)
    refresh_token: SecretStr
    refresh_expires_in: int = Field(gt=0)


class _OAuthError(_In):
    error: str | None = None
    error_description: str | None = None
    log_id: str | None = None


class _ApiError(_In):
    code: str = ""
    message: str = ""
    log_id: str | None = Field(default=None, validation_alias=AliasChoices("log_id", "logid"))


class _Envelope(_In):
    data: dict[str, Any] = {}
    error: _ApiError = _ApiError()


class _CreatorBody(_In):
    creator_nickname: str | None = Field(default=None, max_length=300)
    creator_username: str | None = Field(default=None, max_length=300)
    privacy_level_options: list[str] = []
    comment_disabled: bool = True
    duet_disabled: bool = True
    stitch_disabled: bool = True
    max_video_post_duration_sec: int | None = Field(default=None, ge=0)


class _InitBody(_In):
    publish_id: str = Field(min_length=1, max_length=64)
    upload_url: str | None = Field(default=None, max_length=2048)


class _StatusBody(_In):
    status: str = Field(min_length=1, max_length=64)
    fail_reason: str | None = Field(default=None, max_length=128)
    # TikTok's own spelling.
    publicaly_available_post_id: list[int | str] = []


def _parse[M: _In](model: type[M], body: object, *, maybe_accepted: bool = False) -> M:
    try:
        return model.model_validate(body)
    except ValidationError:
        # The validation error can echo input values (tokens); keep only the shape's name.
        raise TikTokApiError(
            f"TikTok answered with an unexpected {model.__name__}", maybe_accepted=maybe_accepted
        ) from None


def _expiry(seconds: int) -> datetime:
    return datetime.now(UTC) + timedelta(seconds=seconds)


def _tokens(body: _TokenBody) -> TikTokTokens:
    return TikTokTokens(
        open_id=body.open_id,
        scopes=frozenset(s.strip() for s in body.scope.split(",") if s.strip()),
        access_token=body.access_token,
        expires_at=_expiry(body.expires_in),
        refresh_token=body.refresh_token,
        refresh_expires_at=_expiry(body.refresh_expires_in),
    )


class TikTokApi(Protocol):
    """What the connect flow and the publisher need from TikTok."""

    async def exchange_code(self, code: str, redirect_uri: str) -> TikTokTokens: ...

    async def refresh(self, refresh_token: SecretStr) -> TikTokTokens: ...

    async def revoke(self, access_token: SecretStr) -> None: ...

    async def creator_info(self, token: SecretStr) -> CreatorInfo: ...

    async def init_direct_video(
        self, token: SecretStr, post_info: VideoPostInfo, source: FileUploadSource | PullVideoSource
    ) -> InitResult: ...

    async def init_inbox_video(
        self, token: SecretStr, source: FileUploadSource | PullVideoSource
    ) -> InitResult: ...

    async def init_photo(self, token: SecretStr, request: PhotoInit) -> InitResult: ...

    async def upload_chunk(
        self, upload_url: str, chunk: bytes, *, first_byte: int, total_bytes: int, content_type: str
    ) -> bool: ...

    async def fetch_status(self, token: SecretStr, publish_id: str) -> PublishStatus: ...


class HttpTikTokApi:
    def __init__(
        self,
        http: httpx.AsyncClient,
        *,
        api_base_url: str,
        client_key: str,
        client_secret: SecretStr,
    ) -> None:
        self._http = http
        self._base = api_base_url.rstrip("/")
        self._client_key = client_key
        self._client_secret = client_secret

    async def _send(
        self, method: str, url: str, *, upload: bool = False, **kwargs: Any
    ) -> httpx.Response:
        # Every call has the shared client's timeout; a chunk upload gets a longer one.
        extra: dict[str, Any] = {"timeout": UPLOAD_TIMEOUT} if upload else {}
        try:
            return await self._http.request(method, url, **kwargs, **extra)
        except _NOT_SENT as exc:
            # Never reached TikTok: safe to try again.
            raise TikTokApiError(f"TikTok request not sent ({type(exc).__name__})") from None
        except httpx.HTTPError as exc:
            # str(exc) can include the URL (upload URLs carry a signature); keep only the type.
            raise TikTokApiError(
                f"TikTok request failed ({type(exc).__name__})", maybe_accepted=True
            ) from None

    async def _oauth(self, path: str, form: dict[str, str]) -> object:
        response = await self._send(
            "POST",
            f"{self._base}{path}",
            data={
                "client_key": self._client_key,
                "client_secret": self._client_secret.get_secret_value(),
                **form,
            },
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        try:
            body: object = response.json() if response.content else {}
        except ValueError:
            raise TikTokApiError(
                f"TikTok answered {response.status_code} without JSON",
                http_status=response.status_code,
            ) from None
        error = _parse(_OAuthError, body)
        if response.is_error or error.error:
            raise TikTokApiError(
                (error.error_description or f"TikTok answered {response.status_code}")[:300],
                code=error.error or None,
                http_status=response.status_code,
                log_id=error.log_id,
            )
        return body

    async def _posting(
        self, path: str, token: SecretStr, body: BaseModel | dict[str, str]
    ) -> dict[str, Any]:
        payload = (
            body.model_dump(mode="json", exclude_none=True) if isinstance(body, BaseModel) else body
        )
        response = await self._send(
            "POST",
            f"{self._base}{path}",
            json=payload,
            headers={
                "Authorization": f"Bearer {token.get_secret_value()}",
                "Content-Type": "application/json; charset=UTF-8",
            },
        )
        # A 5xx or an unreadable 2xx may still have been processed.
        unclear = response.status_code >= 500 or response.is_success
        try:
            raw: object = response.json()
        except ValueError:
            raise TikTokApiError(
                f"TikTok answered {response.status_code} without JSON",
                http_status=response.status_code,
                maybe_accepted=unclear,
            ) from None
        envelope = _parse(_Envelope, raw, maybe_accepted=unclear)
        if response.is_error or envelope.error.code != "ok":
            raise TikTokApiError(
                (envelope.error.message or f"TikTok answered {response.status_code}")[:300],
                code=envelope.error.code or None,
                http_status=response.status_code,
                log_id=envelope.error.log_id,
                maybe_accepted=response.status_code >= 500,
            )
        return envelope.data

    async def exchange_code(self, code: str, redirect_uri: str) -> TikTokTokens:
        body = await self._oauth(
            TOKEN_PATH,
            {"code": code, "grant_type": "authorization_code", "redirect_uri": redirect_uri},
        )
        return _tokens(_parse(_TokenBody, body))

    async def refresh(self, refresh_token: SecretStr) -> TikTokTokens:
        body = await self._oauth(
            TOKEN_PATH,
            {"grant_type": "refresh_token", "refresh_token": refresh_token.get_secret_value()},
        )
        return _tokens(_parse(_TokenBody, body))

    async def revoke(self, access_token: SecretStr) -> None:
        await self._oauth(REVOKE_PATH, {"token": access_token.get_secret_value()})

    async def creator_info(self, token: SecretStr) -> CreatorInfo:
        body = _parse(_CreatorBody, await self._posting(CREATOR_INFO_PATH, token, {}))
        return CreatorInfo(
            nickname=body.creator_nickname,
            username=body.creator_username,
            privacy_level_options=tuple(body.privacy_level_options),
            comment_disabled=body.comment_disabled,
            duet_disabled=body.duet_disabled,
            stitch_disabled=body.stitch_disabled,
            max_video_post_duration_sec=body.max_video_post_duration_sec,
        )

    async def _init(self, path: str, token: SecretStr, request: BaseModel) -> InitResult:
        body = _parse(_InitBody, await self._posting(path, token, request), maybe_accepted=True)
        if body.upload_url is not None:
            _check_upload_url(body.upload_url)
        return InitResult(publish_id=body.publish_id, upload_url=body.upload_url)

    async def init_direct_video(
        self, token: SecretStr, post_info: VideoPostInfo, source: FileUploadSource | PullVideoSource
    ) -> InitResult:
        return await self._init(
            VIDEO_INIT_PATH, token, _VideoInit(post_info=post_info, source_info=source)
        )

    async def init_inbox_video(
        self, token: SecretStr, source: FileUploadSource | PullVideoSource
    ) -> InitResult:
        return await self._init(INBOX_VIDEO_INIT_PATH, token, _InboxInit(source_info=source))

    async def init_photo(self, token: SecretStr, request: PhotoInit) -> InitResult:
        return await self._init(CONTENT_INIT_PATH, token, request)

    async def upload_chunk(
        self, upload_url: str, chunk: bytes, *, first_byte: int, total_bytes: int, content_type: str
    ) -> bool:
        """PUT one chunk. True once TikTok has the whole file (201), False for more (206)."""
        _check_upload_url(upload_url)
        last_byte = first_byte + len(chunk) - 1
        response = await self._send(
            "PUT",
            upload_url,
            content=chunk,
            headers={
                "Content-Type": content_type,
                "Content-Range": f"bytes {first_byte}-{last_byte}/{total_bytes}",
            },
            upload=True,
        )
        if response.status_code == httpx.codes.CREATED:
            return True
        if response.status_code == httpx.codes.PARTIAL_CONTENT:
            return False
        raise TikTokApiError(
            f"TikTok refused the upload chunk ({response.status_code})",
            code=_UPLOAD_CODES.get(response.status_code),
            http_status=response.status_code,
            maybe_accepted=response.status_code >= 500,
        )

    async def fetch_status(self, token: SecretStr, publish_id: str) -> PublishStatus:
        body = _parse(
            _StatusBody, await self._posting(STATUS_PATH, token, {"publish_id": publish_id})
        )
        return PublishStatus(
            status=body.status,
            fail_reason=body.fail_reason or None,
            post_ids=tuple(str(item) for item in body.publicaly_available_post_id),
        )


class _VideoInit(_Out):
    post_info: VideoPostInfo
    source_info: FileUploadSource | PullVideoSource


class _InboxInit(_Out):
    source_info: FileUploadSource | PullVideoSource


# Media transfer guide: 403 the upload URL expired, 404 no such upload, 416 out-of-order range.
_UPLOAD_CODES: Final = {403: "upload_url_expired", 404: "upload_not_found", 416: "range_mismatch"}


def _check_upload_url(url: str) -> None:
    parts = urlsplit(url)
    host = parts.hostname or ""
    if parts.scheme != "https" or parts.username or not host.endswith(UPLOAD_HOST_SUFFIX):
        raise TikTokApiError("TikTok returned an upload URL on an unexpected host")
