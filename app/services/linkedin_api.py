# LinkedIn API calls (NRC-36): OAuth, organization roles, media uploads and the versioned Posts
# API. Server-side only; tokens never leave here except encrypted, and no exception or log line
# carries one.
#
# Sources (Marketing version 202611, read 1 Dec 2026):
#   https://learn.microsoft.com/en-us/linkedin/shared/authentication/authorization-code-flow
#   https://learn.microsoft.com/en-us/linkedin/shared/authentication/programmatic-refresh-tokens
#   https://learn.microsoft.com/en-us/linkedin/shared/authentication/token-introspection
#   https://learn.microsoft.com/en-us/linkedin/marketing/community-management/organizations/organization-access-control-by-role
#   https://learn.microsoft.com/en-us/linkedin/marketing/community-management/organizations/organization-lookup-api
#   https://learn.microsoft.com/en-us/linkedin/marketing/community-management/shares/posts-api
#   .../shares/images-api, .../shares/videos-api, .../shares/documents-api,
#   .../shares/multiimage-post-api

import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Final, Protocol
from urllib.parse import quote, urlencode, urlsplit

import httpx
from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationError

# The permissions requested are in app/services/channel_capabilities/linkedin.py.
# Page roles that may create organic posts. LinkedIn also lets DIRECT_SPONSORED_CONTENT_POSTER
# call the Posts API, but only for sponsored (dark) posts.
PUBLISH_ROLES: Final = frozenset({"ADMINISTRATOR", "CONTENT_ADMINISTRATOR"})
RESTLI_PROTOCOL: Final = "2.0.0"
# Media uploads go to URLs LinkedIn returns; they must stay on LinkedIn's hosts.
_UPLOAD_HOSTS: Final = ("linkedin.com", ".linkedin.com", ".licdn.com")
_UPLOAD_TIMEOUT: Final = httpx.Timeout(60.0, connect=10.0)
_MAX_ROLE_PAGES: Final = 10
_LOOKUP_BATCH: Final = 50
# ASCII only: str.isdigit() also accepts other Unicode digits.
_NUMERIC_ID: Final = re.compile(r"[0-9]{1,20}")


class LinkedInError(Exception):
    """A LinkedIn failure. status/code are LinkedIn's; the message is LinkedIn's text, no token.

    sent is False only when the request never left this process (connection refused, connect
    timeout): only then is a write certainly not applied.
    """

    def __init__(
        self,
        message: str,
        *,
        status: int | None = None,
        code: str | None = None,
        retry_after: int | None = None,
        sent: bool = True,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.retry_after = retry_after
        self.sent = sent

    @property
    def token_invalid(self) -> bool:
        return self.status == 401

    @property
    def rate_limited(self) -> bool:
        return self.status == 429

    @property
    def transient(self) -> bool:
        # Worth trying again later: throttled, LinkedIn-side failure or no answer at all.
        return self.status is None or self.status == 429 or self.status >= 500


class UploadExpiredError(LinkedInError):
    # The upload URL's lifetime has passed: initialize a new upload (new media URN).
    pass


class MediaStatus(StrEnum):
    WAITING_UPLOAD = "WAITING_UPLOAD"
    PROCESSING = "PROCESSING"
    AVAILABLE = "AVAILABLE"
    PROCESSING_FAILED = "PROCESSING_FAILED"
    # This token may not read the asset (member tokens cannot read images back).
    UNKNOWN = "UNKNOWN"


@dataclass(frozen=True, slots=True)
class TokenGrant:
    access_token: SecretStr
    expires_at: datetime
    # Present only for apps LinkedIn enabled programmatic refresh for.
    refresh_token: SecretStr | None
    refresh_expires_at: datetime | None
    scopes: frozenset[str]


@dataclass(frozen=True, slots=True)
class TokenStatus:
    active: bool
    # active, expired or revoked, as LinkedIn reports it; "unknown" when it says nothing.
    status: str
    expires_at: datetime | None
    scopes: frozenset[str]


@dataclass(frozen=True, slots=True)
class Member:
    id: str
    name: str


@dataclass(frozen=True, slots=True)
class OrganizationRole:
    organization_id: str
    role: str
    member_urn: str | None


@dataclass(frozen=True, slots=True)
class Organization:
    id: str
    name: str
    vanity_name: str | None


@dataclass(frozen=True, slots=True)
class MediaUpload:
    # An image or document upload: one URL, one PUT.
    urn: str
    upload_url: str = field(repr=False)
    expires_at: datetime | None


@dataclass(frozen=True, slots=True)
class VideoPart:
    first_byte: int
    last_byte: int
    upload_url: str = field(repr=False)


@dataclass(frozen=True, slots=True)
class VideoUpload:
    urn: str
    upload_token: str = field(repr=False)
    parts: tuple[VideoPart, ...]
    expires_at: datetime | None


@dataclass(frozen=True, slots=True)
class MediaState:
    urn: str
    status: MediaStatus
    failure_reason: str | None = None


@dataclass(frozen=True, slots=True)
class PostRecord:
    urn: str
    lifecycle_state: str
    created_at: datetime | None
    commentary: str
    media_ids: tuple[str, ...]


class _Body(BaseModel):
    # LinkedIn adds fields over time; keep what we read, ignore the rest.
    model_config = ConfigDict(extra="ignore", populate_by_name=True)


class _TokenBody(_Body):
    access_token: SecretStr
    expires_in: int = Field(gt=0)
    refresh_token: SecretStr | None = None
    refresh_token_expires_in: int | None = None
    scope: str = ""


class _IntrospectBody(_Body):
    active: bool = False
    status: str | None = None
    expires_at: int | None = None
    scope: str = ""


class _MeBody(_Body):
    id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,64}$")
    localized_first_name: str = Field(default="", alias="localizedFirstName", max_length=150)
    localized_last_name: str = Field(default="", alias="localizedLastName", max_length=150)


class _AclElement(_Body):
    role: str
    state: str
    role_assignee: str | None = Field(default=None, alias="roleAssignee")
    # Older responses name the Page "organizationTarget", newer ones "organization".
    organization: str | None = None
    organization_target: str | None = Field(default=None, alias="organizationTarget")


class _Paging(_Body):
    start: int = 0
    count: int = 0
    total: int | None = None


class _AclBody(_Body):
    elements: list[_AclElement] = []
    paging: _Paging = _Paging()


class _OrgBody(_Body):
    id: int
    localized_name: str | None = Field(default=None, alias="localizedName", max_length=300)
    vanity_name: str | None = Field(default=None, alias="vanityName", max_length=300)


class _OrgLookupBody(_Body):
    results: dict[str, _OrgBody] = {}


class _UploadValue(_Body):
    upload_url: str = Field(alias="uploadUrl")
    upload_url_expires_at: int | None = Field(default=None, alias="uploadUrlExpiresAt")
    image: str | None = None
    document: str | None = None


class _UploadBody(_Body):
    value: _UploadValue


class _Instruction(_Body):
    upload_url: str = Field(alias="uploadUrl")
    first_byte: int = Field(alias="firstByte", ge=0)
    last_byte: int = Field(alias="lastByte", ge=0)


class _VideoValue(_Body):
    video: str
    upload_token: str = Field(default="", alias="uploadToken")
    upload_urls_expire_at: int | None = Field(default=None, alias="uploadUrlsExpireAt")
    upload_instructions: list[_Instruction] = Field(alias="uploadInstructions", min_length=1)


class _VideoBody(_Body):
    value: _VideoValue


class _MediaBody(_Body):
    status: str
    processing_failure_reason: str | None = Field(default=None, alias="processingFailureReason")


class _MediaRef(_Body):
    id: str


class _MultiImage(_Body):
    images: list[_MediaRef] = []


class _Content(_Body):
    media: _MediaRef | None = None
    multi_image: _MultiImage | None = Field(default=None, alias="multiImage")


class _PostBody(_Body):
    id: str
    lifecycle_state: str = Field(alias="lifecycleState")
    created_at: int | None = Field(default=None, alias="createdAt")
    commentary: str = ""
    content: _Content | None = None


class _PostsBody(_Body):
    elements: list[_PostBody] = []


class _ErrorBody(_Body):
    message: str = ""
    code: str | None = None
    error: str | None = None
    error_description: str | None = None


def _parse[M: _Body](model: type[M], body: object) -> M:
    try:
        return model.model_validate(body)
    except ValidationError:
        # The validation error can echo input values (tokens); keep only the shape's name.
        raise LinkedInError(f"LinkedIn answered with an unexpected {model.__name__}") from None


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _millis(value: int | None) -> datetime | None:
    return datetime.fromtimestamp(value / 1000, UTC) if value else None


def _scopes(value: str) -> frozenset[str]:
    # The token endpoint separates scopes with spaces or commas, introspection with commas.
    return frozenset(part for part in value.replace(",", " ").split() if part)


def _retry_after(response: httpx.Response) -> int | None:
    value = response.headers.get("retry-after", "").strip()
    return int(value) if re.fullmatch(r"[0-9]{1,9}", value) else None


def _urn_path(urn: str) -> str:
    return quote(urn, safe="")


def _check_upload_url(url: str) -> None:
    # The URL comes from LinkedIn's answer; never send a token or file anywhere else.
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if parts.scheme != "https" or not any(
        host == suffix or (suffix.startswith(".") and host.endswith(suffix))
        for suffix in _UPLOAD_HOSTS
    ):
        raise LinkedInError("LinkedIn returned an upload URL outside its own hosts")


def organization_urn(organization_id: str) -> str:
    return f"urn:li:organization:{organization_id}"


def person_urn(member_id: str) -> str:
    return f"urn:li:person:{member_id}"


class LinkedInApi(Protocol):
    def authorization_url(
        self, *, redirect_uri: str, state: str, scopes: tuple[str, ...]
    ) -> str: ...

    async def exchange_code(self, code: str, redirect_uri: str) -> TokenGrant: ...

    async def refresh(self, refresh_token: SecretStr) -> TokenGrant: ...

    async def introspect(self, token: SecretStr) -> TokenStatus: ...

    async def me(self, token: SecretStr) -> Member: ...

    async def organization_roles(self, token: SecretStr) -> list[OrganizationRole]: ...

    async def organizations(self, token: SecretStr, ids: list[str]) -> dict[str, Organization]: ...

    async def initialize_image_upload(self, token: SecretStr, owner: str) -> MediaUpload: ...

    async def initialize_document_upload(self, token: SecretStr, owner: str) -> MediaUpload: ...

    async def upload_file(self, token: SecretStr, upload: MediaUpload, data: bytes) -> None: ...

    async def initialize_video_upload(
        self, token: SecretStr, owner: str, size_bytes: int
    ) -> VideoUpload: ...

    async def upload_video_part(self, part: VideoPart, chunk: bytes) -> str: ...

    async def finalize_video_upload(
        self, token: SecretStr, upload: VideoUpload, part_ids: list[str]
    ) -> None: ...

    async def media_state(self, token: SecretStr, urn: str) -> MediaState: ...

    async def create_post(self, token: SecretStr, body: dict[str, object]) -> str: ...

    async def get_post(self, token: SecretStr, urn: str) -> PostRecord: ...

    async def recent_posts(self, token: SecretStr, author: str, count: int) -> list[PostRecord]: ...


class HttpLinkedInApi:
    def __init__(
        self,
        http: httpx.AsyncClient,
        *,
        api_base_url: str,
        oauth_base_url: str,
        version: str,
        client_id: str,
        client_secret: SecretStr,
        clock: Callable[[], datetime] = _utc_now,
    ) -> None:
        self._http = http
        self._api = api_base_url.rstrip("/")
        self._oauth = oauth_base_url.rstrip("/")
        self._version = version
        self._client_id = client_id
        self._client_secret = client_secret
        # The time token lifetimes start from and upload links are checked against. The
        # publisher takes the same clock, so both agree on when a link has expired.
        self._clock = clock

    # ---- transport

    async def _send(
        self,
        method: str,
        url: str,
        *,
        token: SecretStr | None = None,
        versioned: bool = True,
        restli_method: str | None = None,
        json: dict[str, object] | None = None,
        form: dict[str, str] | None = None,
        content: bytes | None = None,
        request_timeout: httpx.Timeout | None = None,
    ) -> httpx.Response:
        headers: dict[str, str] = {}
        if token is not None:
            headers["Authorization"] = f"Bearer {token.get_secret_value()}"
        if versioned:
            headers["Linkedin-Version"] = self._version
            headers["X-Restli-Protocol-Version"] = RESTLI_PROTOCOL
        if restli_method is not None:
            headers["X-RestLi-Method"] = restli_method
        if content is not None:
            headers["Content-Type"] = "application/octet-stream"
        try:
            response = await self._http.request(
                method,
                url,
                headers=headers,
                json=json,
                data=form,
                content=content,
                timeout=request_timeout
                if request_timeout is not None
                else httpx.USE_CLIENT_DEFAULT,
            )
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout) as exc:
            # Nothing reached LinkedIn. str(exc) can include the URL; keep only the type.
            raise LinkedInError(
                f"LinkedIn could not be reached ({type(exc).__name__})", sent=False
            ) from None
        except httpx.HTTPError as exc:
            # The request may have reached LinkedIn and been applied.
            raise LinkedInError(f"LinkedIn request failed ({type(exc).__name__})") from None
        if response.is_error:
            raise self._error(response)
        return response

    @staticmethod
    def _error(response: httpx.Response) -> LinkedInError:
        try:
            raw = response.json()
        except ValueError:
            raw = {}
        body = _parse(_ErrorBody, raw if isinstance(raw, dict) else {})
        message = (
            body.message or body.error_description or f"LinkedIn answered {response.status_code}"
        )
        error_class = UploadExpiredError if body.code == "EXPIRED_UPLOAD_URL" else LinkedInError
        return error_class(
            message[:300],
            status=response.status_code,
            code=body.code or body.error,
            retry_after=_retry_after(response),
        )

    @staticmethod
    def _json(response: httpx.Response) -> object:
        try:
            return response.json()
        except ValueError:
            raise LinkedInError(f"LinkedIn answered {response.status_code} without JSON") from None

    # ---- OAuth

    def authorization_url(self, *, redirect_uri: str, state: str, scopes: tuple[str, ...]) -> str:
        query = urlencode(
            {
                "response_type": "code",
                "client_id": self._client_id,
                "redirect_uri": redirect_uri,
                "state": state,
                "scope": " ".join(scopes),
            }
        )
        return f"{self._oauth}/oauth/v2/authorization?{query}"

    def _grant(self, response: httpx.Response) -> TokenGrant:
        body = _parse(_TokenBody, self._json(response))
        now = self._clock()
        return TokenGrant(
            access_token=body.access_token,
            expires_at=now + timedelta(seconds=body.expires_in),
            refresh_token=body.refresh_token,
            refresh_expires_at=(
                now + timedelta(seconds=body.refresh_token_expires_in)
                if body.refresh_token is not None and body.refresh_token_expires_in
                else None
            ),
            scopes=_scopes(body.scope),
        )

    async def exchange_code(self, code: str, redirect_uri: str) -> TokenGrant:
        response = await self._send(
            "POST",
            f"{self._oauth}/oauth/v2/accessToken",
            versioned=False,
            form={
                "grant_type": "authorization_code",
                "code": code,
                "client_id": self._client_id,
                "client_secret": self._client_secret.get_secret_value(),
                "redirect_uri": redirect_uri,
            },
        )
        return self._grant(response)

    async def refresh(self, refresh_token: SecretStr) -> TokenGrant:
        response = await self._send(
            "POST",
            f"{self._oauth}/oauth/v2/accessToken",
            versioned=False,
            form={
                "grant_type": "refresh_token",
                "refresh_token": refresh_token.get_secret_value(),
                "client_id": self._client_id,
                "client_secret": self._client_secret.get_secret_value(),
            },
        )
        return self._grant(response)

    async def introspect(self, token: SecretStr) -> TokenStatus:
        response = await self._send(
            "POST",
            f"{self._oauth}/oauth/v2/introspectToken",
            versioned=False,
            form={
                "client_id": self._client_id,
                "client_secret": self._client_secret.get_secret_value(),
                "token": token.get_secret_value(),
            },
        )
        body = _parse(_IntrospectBody, self._json(response))
        return TokenStatus(
            active=body.active,
            status=body.status or ("active" if body.active else "unknown"),
            expires_at=datetime.fromtimestamp(body.expires_at, UTC) if body.expires_at else None,
            scopes=_scopes(body.scope),
        )

    # ---- member and organizations

    async def me(self, token: SecretStr) -> Member:
        # The profile endpoint is not part of the versioned /rest API.
        response = await self._send("GET", f"{self._api}/v2/me", token=token, versioned=False)
        body = _parse(_MeBody, self._json(response))
        name = f"{body.localized_first_name} {body.localized_last_name}".strip()
        return Member(id=body.id, name=name or "LinkedIn member")

    async def organization_roles(self, token: SecretStr) -> list[OrganizationRole]:
        roles: list[OrganizationRole] = []
        start, count = 0, 100
        # At most 1,000 approved roles; more is not a real tenant.
        for _ in range(_MAX_ROLE_PAGES):
            query = urlencode(
                {"q": "roleAssignee", "state": "APPROVED", "start": start, "count": count}
            )
            response = await self._send(
                "GET", f"{self._api}/rest/organizationAcls?{query}", token=token
            )
            body = _parse(_AclBody, self._json(response))
            for item in body.elements:
                target = item.organization or item.organization_target or ""
                prefix, _, org_id = target.rpartition(":")
                if (
                    item.state != "APPROVED"
                    or prefix != "urn:li:organization"
                    or not _NUMERIC_ID.fullmatch(org_id)
                ):
                    continue
                roles.append(OrganizationRole(org_id, item.role, item.role_assignee))
            if len(body.elements) < count:
                break
            start += count
        return roles

    async def organizations(self, token: SecretStr, ids: list[str]) -> dict[str, Organization]:
        found: dict[str, Organization] = {}
        wanted = [org_id for org_id in dict.fromkeys(ids) if _NUMERIC_ID.fullmatch(org_id)]
        for offset in range(0, len(wanted), _LOOKUP_BATCH):
            batch = ",".join(wanted[offset : offset + _LOOKUP_BATCH])
            response = await self._send(
                "GET", f"{self._api}/rest/organizationsLookup?ids=List({batch})", token=token
            )
            body = _parse(_OrgLookupBody, self._json(response))
            for org in body.results.values():
                org_id = str(org.id)
                found[org_id] = Organization(
                    id=org_id,
                    name=org.localized_name or f"LinkedIn organization {org_id}",
                    vanity_name=org.vanity_name,
                )
        return found

    # ---- media

    async def _initialize(self, token: SecretStr, resource: str, owner: str) -> MediaUpload:
        response = await self._send(
            "POST",
            f"{self._api}/rest/{resource}?action=initializeUpload",
            token=token,
            json={"initializeUploadRequest": {"owner": owner}},
        )
        value = _parse(_UploadBody, self._json(response)).value
        urn = value.image if resource == "images" else value.document
        if not urn:
            raise LinkedInError(f"LinkedIn answered initializeUpload for {resource} without a URN")
        _check_upload_url(value.upload_url)
        return MediaUpload(urn, value.upload_url, _millis(value.upload_url_expires_at))

    async def initialize_image_upload(self, token: SecretStr, owner: str) -> MediaUpload:
        return await self._initialize(token, "images", owner)

    async def initialize_document_upload(self, token: SecretStr, owner: str) -> MediaUpload:
        return await self._initialize(token, "documents", owner)

    async def upload_file(self, token: SecretStr, upload: MediaUpload, data: bytes) -> None:
        if upload.expires_at is not None and upload.expires_at <= self._clock():
            raise UploadExpiredError("The upload URL has expired; initialize a new upload")
        _check_upload_url(upload.upload_url)
        await self._send(
            "PUT",
            upload.upload_url,
            token=token,
            versioned=False,
            content=data,
            request_timeout=_UPLOAD_TIMEOUT,
        )

    async def initialize_video_upload(
        self, token: SecretStr, owner: str, size_bytes: int
    ) -> VideoUpload:
        response = await self._send(
            "POST",
            f"{self._api}/rest/videos?action=initializeUpload",
            token=token,
            json={
                "initializeUploadRequest": {
                    "owner": owner,
                    "fileSizeBytes": size_bytes,
                    "uploadCaptions": False,
                    "uploadThumbnail": False,
                }
            },
        )
        value = _parse(_VideoBody, self._json(response)).value
        parts = tuple(
            VideoPart(item.first_byte, item.last_byte, item.upload_url)
            for item in sorted(value.upload_instructions, key=lambda item: item.first_byte)
        )
        for part in parts:
            _check_upload_url(part.upload_url)
        if parts[0].first_byte != 0 or parts[-1].last_byte != size_bytes - 1:
            raise LinkedInError("LinkedIn's upload parts do not cover the whole video")
        return VideoUpload(
            value.video, value.upload_token, parts, _millis(value.upload_urls_expire_at)
        )

    async def upload_video_part(self, part: VideoPart, chunk: bytes) -> str:
        # PUT one part (no Authorization header, as LinkedIn documents) and return its ETag.
        if len(chunk) != part.last_byte - part.first_byte + 1:
            raise ValueError(
                f"chunk is {len(chunk)} bytes; part {part.first_byte}-{part.last_byte} needs "
                f"{part.last_byte - part.first_byte + 1}"
            )
        _check_upload_url(part.upload_url)
        try:
            response = await self._send(
                "PUT",
                part.upload_url,
                versioned=False,
                content=chunk,
                request_timeout=_UPLOAD_TIMEOUT,
            )
        except LinkedInError as exc:
            if exc.status == 401:
                # LinkedIn's answer for a video part URL past uploadUrlsExpireAt.
                raise UploadExpiredError(
                    "The video upload URLs have expired; initialize a new upload", status=401
                ) from None
            raise
        etag = str(response.headers.get("etag", ""))
        if not etag:
            raise LinkedInError("LinkedIn accepted a video part without an ETag")
        return etag

    async def finalize_video_upload(
        self, token: SecretStr, upload: VideoUpload, part_ids: list[str]
    ) -> None:
        if len(part_ids) != len(upload.parts):
            raise ValueError(f"{len(part_ids)} part ids for {len(upload.parts)} parts")
        await self._send(
            "POST",
            f"{self._api}/rest/videos?action=finalizeUpload",
            token=token,
            json={
                "finalizeUploadRequest": {
                    "video": upload.urn,
                    "uploadToken": upload.upload_token,
                    "uploadedPartIds": part_ids,
                }
            },
        )

    async def media_state(self, token: SecretStr, urn: str) -> MediaState:
        kind = urn.split(":")[2] if urn.count(":") >= 3 else ""
        resource = {"image": "images", "video": "videos", "document": "documents"}.get(kind)
        if resource is None:
            raise ValueError(f"not a LinkedIn media URN: {urn!r}")
        try:
            response = await self._send(
                "GET", f"{self._api}/rest/{resource}/{_urn_path(urn)}", token=token
            )
        except LinkedInError as exc:
            if exc.status == 403:
                # Member tokens (w_member_social only) may not read assets back.
                return MediaState(urn, MediaStatus.UNKNOWN)
            raise
        body = _parse(_MediaBody, self._json(response))
        try:
            status = MediaStatus(body.status)
        except ValueError:
            raise LinkedInError("LinkedIn answered with an unknown media status") from None
        return MediaState(urn, status, body.processing_failure_reason)

    # ---- posts

    async def create_post(self, token: SecretStr, body: dict[str, object]) -> str:
        response = await self._send("POST", f"{self._api}/rest/posts", token=token, json=body)
        urn = str(response.headers.get("x-restli-id", ""))
        if response.status_code != 201 or not urn.startswith(("urn:li:share:", "urn:li:ugcPost:")):
            # Accepted without the id we need: the post may exist. The caller reconciles.
            raise LinkedInError(
                f"LinkedIn answered {response.status_code} without a post id",
                status=response.status_code,
            )
        return urn

    @staticmethod
    def _post(body: _PostBody) -> PostRecord:
        content = body.content
        media: tuple[str, ...] = ()
        if content is not None and content.media is not None:
            media = (content.media.id,)
        elif content is not None and content.multi_image is not None:
            media = tuple(image.id for image in content.multi_image.images)
        return PostRecord(
            urn=body.id,
            lifecycle_state=body.lifecycle_state,
            created_at=_millis(body.created_at),
            commentary=body.commentary,
            media_ids=media,
        )

    async def get_post(self, token: SecretStr, urn: str) -> PostRecord:
        response = await self._send(
            "GET", f"{self._api}/rest/posts/{_urn_path(urn)}?viewContext=AUTHOR", token=token
        )
        return self._post(_parse(_PostBody, self._json(response)))

    async def recent_posts(self, token: SecretStr, author: str, count: int) -> list[PostRecord]:
        query = urlencode(
            {
                "q": "author",
                "author": author,
                "count": min(max(count, 1), 100),
                "sortBy": "CREATED",
                "viewContext": "AUTHOR",
            }
        )
        response = await self._send(
            "GET", f"{self._api}/rest/posts?{query}", token=token, restli_method="FINDER"
        )
        return [self._post(item) for item in _parse(_PostsBody, self._json(response)).elements]
