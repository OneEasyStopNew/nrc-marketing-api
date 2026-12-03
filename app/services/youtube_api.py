# Google OAuth and YouTube Data API v3 calls (NRC-37). Server-side only: tokens and upload session
# URIs never leave here except encrypted, and no exception or log line carries one.
#
# Sources (checked 1 Dec 2026): developers.google.com/identity/protocols/oauth2/web-server,
# developers.google.com/youtube/v3/docs/videos/insert, .../guides/using_resumable_upload_protocol,
# .../docs/videos, .../docs/channels, .../determine_quota_cost, .../revision_history.

import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Final, Protocol
from urllib.parse import urlsplit

import httpx
from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationError

UPLOAD_SCOPE: Final = "https://www.googleapis.com/auth/youtube.upload"
# Reading the channel (channels.list mine=true) and the owner-only parts of our own videos
# (processingDetails, fileDetails) needs a read scope; youtube.upload alone does not give it.
READONLY_SCOPE: Final = "https://www.googleapis.com/auth/youtube.readonly"
REQUESTED_SCOPES: Final = (UPLOAD_SCOPE, READONLY_SCOPE)
# Parts sent with videos.insert. paidProductPlacementDetails: since 16 Nov 2026 leaving it out no
# longer means "no paid placement", so it is always sent explicitly.
INSERT_PARTS: Final = "snippet,status,paidProductPlacementDetails"
STATUS_PARTS: Final = "status,processingDetails,fileDetails"
# Data API answers that mean "slow down / out of quota": retry later, never as a new upload.
QUOTA_REASONS: Final = frozenset(
    {"quotaExceeded", "rateLimitExceeded", "userRateLimitExceeded", "uploadLimitExceeded"}
)
RETRYABLE_STATUSES: Final = frozenset({500, 502, 503, 504})
_CHANNEL_ID: Final = r"^UC[A-Za-z0-9_-]{22}$"
_VIDEO_ID: Final = r"^[A-Za-z0-9_-]{6,32}$"
# ASCII digits only: str.isdigit() also accepts characters such as "²" that int() refuses.
_STORED_RANGE: Final = re.compile(r"bytes=0-([0-9]{1,15})", re.ASCII)
_SECONDS: Final = re.compile(r"[0-9]{1,6}", re.ASCII)


class YouTubeApiError(Exception):
    """A Google OAuth or YouTube Data API failure. Never carries a token or session URI.

    status: HTTP status, or None when no answer came back (the request may still have arrived).
    reason: Google's error reason (e.g. invalid_grant, quotaExceeded, forbiddenPrivacySetting).
    """

    def __init__(
        self,
        message: str,
        *,
        status: int | None = None,
        reason: str | None = None,
        retry_after_seconds: float | None = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.reason = reason
        self.retry_after_seconds = retry_after_seconds

    @property
    def no_response(self) -> bool:
        return self.status is None

    @property
    def token_invalid(self) -> bool:
        # invalid_grant: refresh token revoked, expired (7 days in Testing) or reused past the
        # 100-token limit. 401 on a Data API call: the access token was refused.
        return self.reason == "invalid_grant" or self.status == 401

    @property
    def throttled(self) -> bool:
        return self.status == 429 or self.reason in QUOTA_REASONS

    @property
    def retryable(self) -> bool:
        return self.no_response or self.throttled or self.status in RETRYABLE_STATUSES


@dataclass(frozen=True, slots=True)
class GoogleTokens:
    access_token: SecretStr
    # Only on the first code exchange (access_type=offline, prompt=consent), or when Google
    # rotates it on refresh.
    refresh_token: SecretStr | None
    expires_at: datetime
    scopes: frozenset[str]
    # Set only when the user granted time-based access.
    refresh_expires_at: datetime | None


@dataclass(frozen=True, slots=True)
class YouTubeChannel:
    id: str
    title: str
    handle: str | None
    # A channel that is not linked to a YouTube identity cannot upload.
    is_linked: bool
    # allowed / eligible / disallowed: whether videos over 15 minutes can be uploaded.
    long_uploads_status: str | None


@dataclass(frozen=True, slots=True)
class ChunkResult:
    # complete: YouTube created the video and returned it (video_id set). Otherwise next_offset is
    # the first byte YouTube has not stored.
    complete: bool
    next_offset: int
    video_id: str | None = None
    upload_status: str | None = None
    privacy_status: str | None = None


@dataclass(frozen=True, slots=True)
class VideoInfo:
    id: str
    upload_status: str
    privacy_status: str
    failure_reason: str | None
    rejection_reason: str | None
    processing_status: str | None
    processing_failure_reason: str | None
    duration_ms: int | None
    width: int | None
    height: int | None
    rotation: str | None


class _Google(BaseModel):
    # Google adds fields over time; keep what we read, ignore the rest.
    model_config = ConfigDict(extra="ignore", populate_by_name=True)


class _TokenBody(_Google):
    access_token: SecretStr
    expires_in: int = Field(ge=1, le=86_400)
    refresh_token: SecretStr | None = None
    refresh_token_expires_in: int | None = None
    scope: str = ""


class _OAuthError(_Google):
    error: str


class _ErrorItem(_Google):
    reason: str | None = None


class _ApiErrorDetails(_Google):
    code: int | None = None
    message: str = ""
    errors: list[_ErrorItem] = []


class _ApiError(_Google):
    error: _ApiErrorDetails


class _ChannelSnippet(_Google):
    title: str = Field(max_length=300)
    custom_url: str | None = Field(default=None, alias="customUrl", max_length=300)


class _ChannelStatus(_Google):
    is_linked: bool = Field(default=False, alias="isLinked")
    long_uploads_status: str | None = Field(default=None, alias="longUploadsStatus")


class _Channel(_Google):
    id: str = Field(pattern=_CHANNEL_ID)
    snippet: _ChannelSnippet
    status: _ChannelStatus = _ChannelStatus()


class _ChannelList(_Google):
    items: list[_Channel] = []


class _VideoStatus(_Google):
    upload_status: str = Field(alias="uploadStatus", max_length=32)
    privacy_status: str = Field(alias="privacyStatus", max_length=32)
    failure_reason: str | None = Field(default=None, alias="failureReason", max_length=64)
    rejection_reason: str | None = Field(default=None, alias="rejectionReason", max_length=64)


class _ProcessingDetails(_Google):
    processing_status: str | None = Field(default=None, alias="processingStatus", max_length=32)
    failure_reason: str | None = Field(default=None, alias="processingFailureReason", max_length=64)


class _VideoStream(_Google):
    width_pixels: int | None = Field(default=None, alias="widthPixels")
    height_pixels: int | None = Field(default=None, alias="heightPixels")
    rotation: str | None = None


class _FileDetails(_Google):
    duration_ms: int | None = Field(default=None, alias="durationMs")
    video_streams: list[_VideoStream] = Field(default=[], alias="videoStreams")


class _Video(_Google):
    id: str = Field(pattern=_VIDEO_ID)
    status: _VideoStatus
    processing_details: _ProcessingDetails | None = Field(default=None, alias="processingDetails")
    file_details: _FileDetails | None = Field(default=None, alias="fileDetails")


class _VideoList(_Google):
    items: list[_Video] = []


def _parse[M: _Google](model: type[M], body: object) -> M:
    try:
        return model.model_validate(body)
    except ValidationError:
        # The validation error can echo input values (tokens); keep only the shape's name.
        raise YouTubeApiError(f"Google answered with an unexpected {model.__name__}") from None


class YouTubeApi(Protocol):
    async def exchange_code(
        self, code: str, *, redirect_uri: str, code_verifier: SecretStr
    ) -> GoogleTokens: ...

    async def refresh(self, refresh_token: SecretStr) -> GoogleTokens: ...

    async def revoke(self, token: SecretStr) -> None: ...

    async def my_channels(self, access_token: SecretStr) -> list[YouTubeChannel]: ...

    async def start_upload(
        self,
        access_token: SecretStr,
        resource: dict[str, object],
        *,
        size_bytes: int,
        mime_type: str,
        notify_subscribers: bool,
    ) -> SecretStr: ...

    async def upload_chunk(
        self,
        access_token: SecretStr,
        session_uri: SecretStr,
        data: bytes,
        *,
        offset: int,
        total: int,
    ) -> ChunkResult: ...

    async def upload_status(
        self, access_token: SecretStr, session_uri: SecretStr, *, total: int
    ) -> ChunkResult: ...

    async def get_video(self, access_token: SecretStr, video_id: str) -> VideoInfo | None: ...


def _retry_after(response: httpx.Response) -> float | None:
    value = response.headers.get("retry-after", "")
    return float(value) if _SECONDS.fullmatch(value) else None


def _error(response: httpx.Response) -> YouTubeApiError:
    # Google's two error shapes: OAuth {"error": "invalid_grant"} and the Data API
    # {"error": {"code", "message", "errors": [{"reason"}]}}. Messages never echo tokens.
    reason: str | None = None
    message = f"Google answered {response.status_code}"
    try:
        body = response.json()
    except ValueError:
        body = None
    error = body.get("error") if isinstance(body, dict) else None
    try:
        if isinstance(error, str):
            reason = _OAuthError.model_validate(body).error[:64]
        elif isinstance(error, dict):
            details = _ApiError.model_validate(body).error
            reason = next((item.reason for item in details.errors if item.reason), None)
            message = (details.message or message)[:300]
    except ValidationError:
        # An odd error body still has a status; the reason stays unknown.
        reason = None
    return YouTubeApiError(
        message,
        status=response.status_code,
        reason=reason,
        retry_after_seconds=_retry_after(response),
    )


def _range_end(response: httpx.Response) -> int:
    # 308 Resume Incomplete: "Range: bytes=0-N" means bytes 0..N are stored. No header: none are.
    match = _STORED_RANGE.fullmatch(response.headers.get("range", ""))
    return int(match.group(1)) + 1 if match else 0


class HttpYouTubeApi:
    def __init__(
        self,
        http: httpx.AsyncClient,
        *,
        oauth_base_url: str,
        api_base_url: str,
        client_id: str,
        client_secret: SecretStr,
        chunk_timeout_seconds: float,
    ) -> None:
        self._http = http
        self._oauth = oauth_base_url.rstrip("/")
        self._api = api_base_url.rstrip("/")
        self._api_host = urlsplit(self._api).netloc
        self._client_id = client_id
        self._client_secret = client_secret
        self._chunk_timeout = httpx.Timeout(chunk_timeout_seconds, connect=10)

    async def _send(self, request: httpx.Request) -> httpx.Response:
        try:
            return await self._http.send(request)
        except httpx.HTTPError as exc:
            # str(exc) can include the request URL (an upload session); keep only the type.
            raise YouTubeApiError(f"Google request failed ({type(exc).__name__})") from None

    async def _token(self, form: dict[str, str]) -> GoogleTokens:
        response = await self._send(
            self._http.build_request(
                "POST",
                f"{self._oauth}/token",
                data={
                    **form,
                    "client_id": self._client_id,
                    "client_secret": self._client_secret.get_secret_value(),
                },
            )
        )
        if response.is_error:
            raise _error(response)
        body = _parse(_TokenBody, _json(response))
        now = datetime.now(UTC)
        return GoogleTokens(
            access_token=body.access_token,
            refresh_token=body.refresh_token,
            expires_at=now + timedelta(seconds=body.expires_in),
            scopes=frozenset(body.scope.split()),
            refresh_expires_at=now + timedelta(seconds=body.refresh_token_expires_in)
            if body.refresh_token_expires_in
            else None,
        )

    async def exchange_code(
        self, code: str, *, redirect_uri: str, code_verifier: SecretStr
    ) -> GoogleTokens:
        return await self._token(
            {
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": redirect_uri,
                "code_verifier": code_verifier.get_secret_value(),
            }
        )

    async def refresh(self, refresh_token: SecretStr) -> GoogleTokens:
        return await self._token(
            {"grant_type": "refresh_token", "refresh_token": refresh_token.get_secret_value()}
        )

    async def revoke(self, token: SecretStr) -> None:
        # Revoking ends every grant this Google project holds for that Google account (all its
        # tokens), which is why one channel is connected in one tenant only.
        response = await self._send(
            self._http.build_request(
                "POST", f"{self._oauth}/revoke", data={"token": token.get_secret_value()}
            )
        )
        if response.is_error:
            raise _error(response)

    def _headers(self, access_token: SecretStr) -> dict[str, str]:
        return {"Authorization": f"Bearer {access_token.get_secret_value()}"}

    async def _get(self, access_token: SecretStr, path: str, params: dict[str, str]) -> object:
        response = await self._send(
            self._http.build_request(
                "GET", f"{self._api}{path}", params=params, headers=self._headers(access_token)
            )
        )
        if response.is_error:
            raise _error(response)
        return _json(response)

    async def my_channels(self, access_token: SecretStr) -> list[YouTubeChannel]:
        # channels.list, 1 quota unit. A Google sign-in reaches one channel (the brand account or
        # personal channel picked on Google's account chooser).
        body = await self._get(
            access_token, "/youtube/v3/channels", {"part": "id,snippet,status", "mine": "true"}
        )
        return [
            YouTubeChannel(
                id=item.id,
                title=item.snippet.title,
                handle=item.snippet.custom_url,
                is_linked=item.status.is_linked,
                long_uploads_status=item.status.long_uploads_status,
            )
            for item in _parse(_ChannelList, body).items
        ]

    async def start_upload(
        self,
        access_token: SecretStr,
        resource: dict[str, object],
        *,
        size_bytes: int,
        mime_type: str,
        notify_subscribers: bool,
    ) -> SecretStr:
        # Step 1 of the resumable protocol. Starting a session creates no video: only the last
        # byte does, so a lost answer here is safe to retry with a new session.
        response = await self._send(
            self._http.build_request(
                "POST",
                f"{self._api}/upload/youtube/v3/videos",
                params={
                    "uploadType": "resumable",
                    "part": INSERT_PARTS,
                    "notifySubscribers": "true" if notify_subscribers else "false",
                },
                headers={
                    **self._headers(access_token),
                    "X-Upload-Content-Length": str(size_bytes),
                    "X-Upload-Content-Type": mime_type,
                },
                json=resource,
            )
        )
        if response.is_error:
            raise _error(response)
        location = response.headers.get("location", "")
        parts = urlsplit(location)
        # The session URI is the only URL taken from an answer: it must be Google's upload host.
        if parts.scheme != urlsplit(self._api).scheme or parts.netloc != self._api_host:
            raise YouTubeApiError("Google answered without a usable upload session")
        return SecretStr(location)

    def _chunk_answer(self, response: httpx.Response) -> ChunkResult:
        if response.status_code == 308:
            return ChunkResult(complete=False, next_offset=_range_end(response))
        if response.status_code in (200, 201):
            video = _parse(_Video, _json(response))
            return ChunkResult(
                complete=True,
                next_offset=0,
                video_id=video.id,
                upload_status=video.status.upload_status,
                privacy_status=video.status.privacy_status,
            )
        raise _error(response)

    async def upload_chunk(
        self,
        access_token: SecretStr,
        session_uri: SecretStr,
        data: bytes,
        *,
        offset: int,
        total: int,
    ) -> ChunkResult:
        last = offset + len(data) - 1
        response = await self._send(
            self._http.build_request(
                "PUT",
                session_uri.get_secret_value(),
                headers={
                    **self._headers(access_token),
                    "Content-Range": f"bytes {offset}-{last}/{total}",
                },
                content=data,
                timeout=self._chunk_timeout,
            )
        )
        return self._chunk_answer(response)

    async def upload_status(
        self, access_token: SecretStr, session_uri: SecretStr, *, total: int
    ) -> ChunkResult:
        # Step 4.1: an empty PUT asks how much YouTube stored; a finished upload answers with the
        # video, exactly as the last chunk would have.
        response = await self._send(
            self._http.build_request(
                "PUT",
                session_uri.get_secret_value(),
                headers={**self._headers(access_token), "Content-Range": f"bytes */{total}"},
                content=b"",
            )
        )
        return self._chunk_answer(response)

    async def get_video(self, access_token: SecretStr, video_id: str) -> VideoInfo | None:
        # videos.list, 1 quota unit. processingDetails and fileDetails are owner-only.
        body = await self._get(
            access_token, "/youtube/v3/videos", {"part": STATUS_PARTS, "id": video_id}
        )
        items = _parse(_VideoList, body).items
        if not items:
            return None
        video = items[0]
        processing = video.processing_details or _ProcessingDetails()
        files = video.file_details or _FileDetails()
        stream = files.video_streams[0] if files.video_streams else _VideoStream()
        return VideoInfo(
            id=video.id,
            upload_status=video.status.upload_status,
            privacy_status=video.status.privacy_status,
            failure_reason=video.status.failure_reason,
            rejection_reason=video.status.rejection_reason,
            processing_status=processing.processing_status,
            processing_failure_reason=processing.failure_reason,
            duration_ms=files.duration_ms,
            width=stream.width_pixels,
            height=stream.height_pixels,
            rotation=stream.rotation,
        )


def _json(response: httpx.Response) -> object:
    try:
        return response.json()
    except ValueError:
        raise YouTubeApiError(f"Google answered {response.status_code} without JSON") from None
