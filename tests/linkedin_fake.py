"""A simulated LinkedIn API for the NRC-36 tests. Nothing here calls the real LinkedIn.

It answers the same URLs, headers and JSON shapes as LinkedIn's OAuth, organization ACL,
organization lookup, Images, Videos and Posts APIs (Marketing version 202611), keeps the state a
test needs (tokens, roles, assets, posts), records every request, and can be told to fail in
the ways that matter: throttling, a lost answer after a post was created, revoked access.
"""

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Final
from urllib.parse import parse_qs, unquote, urlsplit

import httpx
from pydantic import SecretStr

from app.services.channel_capabilities.linkedin import MEMBER_SCOPES, ORGANIZATION_SCOPES
from app.services.linkedin_api import HttpLinkedInApi

API_VERSION: Final = "202611"
CLIENT_ID: Final = "77abcdefgh1234"
CLIENT_SECRET: Final = "fake-client-secret"  # noqa: S105  # simulation only
ACCESS_1: Final = "li-access-SECRET-1"  # simulation only
ACCESS_2: Final = "li-access-SECRET-2"  # simulation only
REFRESH_1: Final = "li-refresh-SECRET-1"  # simulation only
ORG_ADMIN: Final = "2414183"
ORG_ANALYST: Final = "5515715"
MEMBER_ID: Final = "abCdEf12"
PART: Final = 4_194_304
SECRETS: Final = (ACCESS_1, ACCESS_2, REFRESH_1, CLIENT_SECRET)


@dataclass
class FakePost:
    urn: str
    author: str
    commentary: str
    media_ids: tuple[str, ...]
    created_at: int
    body: dict[str, object]


@dataclass
class FakeAsset:
    urn: str
    owner: str
    status: str = "WAITING_UPLOAD"
    data: bytes = b""
    parts: dict[int, bytes] = field(default_factory=dict)
    size: int = 0
    # Status reads that still say PROCESSING before AVAILABLE.
    processing_reads: int = 0


@dataclass
class FakeLinkedIn:
    scopes: tuple[str, ...] = ORGANIZATION_SCOPES
    roles: dict[str, str] = field(
        default_factory=lambda: {ORG_ADMIN: "ADMINISTRATOR", ORG_ANALYST: "ANALYST"}
    )
    valid_tokens: set[str] = field(default_factory=lambda: {ACCESS_1})
    refresh_ok: bool = True
    access_status: str = "active"
    down: bool = False
    member_reads_forbidden: bool = True
    # Every asset read refused, as for a Page token that lost its access.
    asset_reads_forbidden: bool = False
    processing_reads: int = 0
    # Behaviours for the next POST /rest/posts calls, consumed in order:
    # "429", "connect_error", "timeout_after_create", "500_after_create", "403".
    post_faults: list[str] = field(default_factory=list)
    upload_faults: list[str] = field(default_factory=list)
    posts: list[FakePost] = field(default_factory=list)
    assets: dict[str, FakeAsset] = field(default_factory=dict)
    requests: list[httpx.Request] = field(default_factory=list)
    codes: list[str] = field(default_factory=list)
    clock: Callable[[], datetime] = lambda: datetime.now(UTC)

    # ---- plumbing

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(self.handle))

    def api(self, http: httpx.AsyncClient) -> HttpLinkedInApi:
        return HttpLinkedInApi(
            http,
            api_base_url="https://api.linkedin.com",
            oauth_base_url="https://www.linkedin.com",
            version=API_VERSION,
            client_id=CLIENT_ID,
            client_secret=SecretStr(CLIENT_SECRET),
            # The fake's clock: its upload links expire a day after it hands them out.
            clock=self.clock,
        )

    def writes(self) -> list[httpx.Request]:
        return [
            r for r in self.requests if r.method in ("POST", "PUT") and "oauth" not in r.url.path
        ]

    @staticmethod
    def _json(status: int, body: object, headers: dict[str, str] | None = None) -> httpx.Response:
        return httpx.Response(status, json=body, headers=headers)

    def _error(self, status: int, code: str, message: str) -> httpx.Response:
        return self._json(status, {"status": status, "code": code, "message": message})

    def _authorized(self, request: httpx.Request) -> bool:
        header = request.headers.get("authorization", "")
        return header.removeprefix("Bearer ") in self.valid_tokens

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.down:
            return self._error(503, "SERVICE_UNAVAILABLE", "The service is temporarily unavailable")
        url = urlsplit(str(request.url))
        if url.netloc == "www.linkedin.com" and url.path.startswith("/oauth/v2/"):
            return self._oauth(request, url.path)
        if url.path.startswith("/dms-uploads/"):
            return self._upload(request, url.path)
        if url.netloc != "api.linkedin.com":
            return self._error(404, "NOT_FOUND", "unknown host")
        if not self._authorized(request):
            return self._error(
                401, "REVOKED_ACCESS_TOKEN", "The token used in the request has been revoked"
            )
        if url.path == "/v2/me":
            return self._json(
                200, {"id": MEMBER_ID, "localizedFirstName": "Asha", "localizedLastName": "Rao"}
            )
        if request.headers.get("linkedin-version") != API_VERSION or (
            request.headers.get("x-restli-protocol-version") != "2.0.0"
        ):
            return self._error(426, "VERSION_MISSING", "A version header is required")
        return self._rest(request, url.path, url.query)

    # ---- OAuth

    def _oauth(self, request: httpx.Request, path: str) -> httpx.Response:
        form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
        if form.get("client_id") != CLIENT_ID or form.get("client_secret") != CLIENT_SECRET:
            return self._json(401, {"error": "invalid_client", "error_description": "bad client"})
        if path == "/oauth/v2/introspectToken":
            active = form.get("token") in self.valid_tokens and self.access_status == "active"
            return self._json(
                200,
                {
                    "active": active,
                    "status": self.access_status
                    if form.get("token") in self.valid_tokens
                    else "revoked",
                    "expires_at": int(self.clock().timestamp()) + 5_184_000,
                    "scope": ",".join(self.scopes),
                    "auth_type": "3L",
                },
            )
        grant = form.get("grant_type")
        if grant == "authorization_code":
            self.codes.append(form.get("code", ""))
            if form.get("code") != "good-code":
                return self._json(
                    400,
                    {
                        "error": "invalid_request",
                        "error_description": "authorization code not found",
                    },
                )
            self.valid_tokens.add(ACCESS_1)
            return self._token(ACCESS_1)
        if grant == "refresh_token" and form.get("refresh_token") == REFRESH_1 and self.refresh_ok:
            self.valid_tokens.add(ACCESS_2)
            return self._token(ACCESS_2)
        return self._json(
            400,
            {
                "error": "invalid_request",
                "error_description": (
                    "The provided authorization grant or refresh token is invalid, expired or "
                    "revoked"
                ),
            },
        )

    def _token(self, access: str) -> httpx.Response:
        return self._json(
            200,
            {
                "access_token": access,
                "expires_in": 5_184_000,
                "refresh_token": REFRESH_1,
                "refresh_token_expires_in": 31_536_000,
                "scope": " ".join(self.scopes),
            },
        )

    # ---- REST

    def _rest(self, request: httpx.Request, path: str, query: str) -> httpx.Response:
        params = {k: v[0] for k, v in parse_qs(query).items()}
        if path == "/rest/organizationAcls" and params.get("q") == "roleAssignee":
            elements = [
                {
                    "role": role,
                    "state": "APPROVED",
                    "roleAssignee": f"urn:li:person:{MEMBER_ID}",
                    "organization": f"urn:li:organization:{org}",
                }
                for org, role in self.roles.items()
            ]
            return self._json(200, {"elements": elements, "paging": {"start": 0, "count": 100}})
        if path == "/rest/organizationsLookup":
            ids = unquote(query).removeprefix("ids=List(").removesuffix(")").split(",")
            names = {
                ORG_ADMIN: ("Synthetic Research Clinic", "synthetic-clinic"),
                ORG_ANALYST: ("Synthetic Second Page", None),
            }
            results = {
                i: {"id": int(i), "localizedName": names[i][0], "vanityName": names[i][1]}
                for i in ids
                if i in names
            }
            return self._json(200, {"results": results, "statuses": {}, "errors": {}})
        if path in ("/rest/images", "/rest/videos") and params.get("action") == "initializeUpload":
            return self._initialize(request, path)
        if path == "/rest/videos" and params.get("action") == "finalizeUpload":
            return self._finalize(request)
        for resource in ("images", "videos", "documents"):
            prefix = f"/rest/{resource}/"
            if path.startswith(prefix) and request.method == "GET":
                return self._asset(request, unquote(path.removeprefix(prefix)))
        if path == "/rest/posts" and request.method == "POST":
            return self._create_post(request)
        if path == "/rest/posts" and params.get("q") == "author":
            found = sorted(
                (p for p in self.posts if p.author == params.get("author")),
                key=lambda p: p.created_at,
                reverse=True,
            )[: int(params.get("count", "10"))]
            return self._json(200, {"elements": [self._post_json(p) for p in found], "paging": {}})
        if path.startswith("/rest/posts/"):
            urn = unquote(path.removeprefix("/rest/posts/"))
            post = next((p for p in self.posts if p.urn == urn), None)
            if post is None:
                return self._error(404, "NOT_FOUND", "Could not find entity")
            return self._json(200, self._post_json(post))
        return self._error(404, "NOT_FOUND", f"no fake for {request.method} {path}")

    @staticmethod
    def _post_json(post: FakePost) -> dict[str, object]:
        body: dict[str, object] = {
            "id": post.urn,
            "author": post.author,
            "lifecycleState": "PUBLISHED",
            "createdAt": post.created_at,
            # LinkedIn returns hashtags as templates.
            "commentary": post.commentary.replace("#coding", "{hashtag|\\#|coding}"),
        }
        if len(post.media_ids) > 1:
            body["content"] = {"multiImage": {"images": [{"id": m} for m in post.media_ids]}}
        elif post.media_ids:
            body["content"] = {"media": {"id": post.media_ids[0]}}
        return body

    def _initialize(self, request: httpx.Request, path: str) -> httpx.Response:
        payload = json.loads(request.content)["initializeUploadRequest"]
        n = len(self.assets) + 1
        expires = int(self.clock().timestamp() * 1000) + 86_400_000
        if path == "/rest/images":
            urn = f"urn:li:image:C4E10AQImg{n}"
            self.assets[urn] = FakeAsset(
                urn, payload["owner"], processing_reads=self.processing_reads
            )
            return self._json(
                200,
                {
                    "value": {
                        "uploadUrlExpiresAt": expires,
                        "uploadUrl": f"https://www.linkedin.com/dms-uploads/img{n}/uploaded-image/0?ut=x",
                        "image": urn,
                    }
                },
            )
        size = int(payload["fileSizeBytes"])
        urn = f"urn:li:video:C5505AQVid{n}"
        self.assets[urn] = FakeAsset(
            urn, payload["owner"], size=size, processing_reads=self.processing_reads
        )
        instructions = [
            {
                "uploadUrl": f"https://www.linkedin.com/dms-uploads/vid{n}/part/{i}?ut=x",
                "firstByte": start,
                "lastByte": min(start + PART, size) - 1,
            }
            for i, start in enumerate(range(0, size, PART))
        ]
        return self._json(
            200,
            {
                "value": {
                    "uploadUrlsExpireAt": expires,
                    "video": urn,
                    "uploadInstructions": instructions,
                    "uploadToken": "",
                }
            },
        )

    def _upload(self, request: httpx.Request, path: str) -> httpx.Response:
        if self.upload_faults:
            fault = self.upload_faults.pop(0)
            if fault == "expired":
                return self._error(400, "EXPIRED_UPLOAD_URL", "The upload URL is expired")
            return self._error(500, "INTERNAL_SERVER_ERROR", "upload failed")
        segments = path.split("/")
        tag = segments[2]
        if tag.startswith("img"):
            if not self._authorized(request):
                return self._error(401, "UNAUTHORIZED", "token required")
            urn = f"urn:li:image:C4E10AQImg{tag.removeprefix('img')}"
            asset = self.assets[urn]
            asset.data = request.content
            asset.status = "PROCESSING" if asset.processing_reads else "AVAILABLE"
            return httpx.Response(201)
        urn = f"urn:li:video:C5505AQVid{tag.removeprefix('vid')}"
        index = int(segments[4])
        self.assets[urn].parts[index] = request.content
        return httpx.Response(200, headers={"etag": f"/ambry-video/signedId/{tag}-{index}.bin"})

    def _finalize(self, request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)["finalizeUploadRequest"]
        asset = self.assets[payload["video"]]
        expected = [
            f"/ambry-video/signedId/vid{asset.urn.split('Vid')[1]}-{i}.bin"
            for i in range(len(asset.parts))
        ]
        if payload["uploadedPartIds"] != expected:
            return self._error(400, "INVALID_PART_IDS", "part ids do not match")
        asset.data = b"".join(asset.parts[i] for i in sorted(asset.parts))
        asset.status = "PROCESSING" if asset.processing_reads else "AVAILABLE"
        return httpx.Response(200)

    def _asset(self, request: httpx.Request, urn: str) -> httpx.Response:
        asset = self.assets.get(urn)
        if asset is None:
            return self._error(404, "NOT_FOUND", "Could not find entity")
        if self.asset_reads_forbidden or (
            self.member_reads_forbidden and asset.owner.startswith("urn:li:person:")
        ):
            return self._json(
                403, {"message": "Accessing this image resource is forbidden.", "status": 403}
            )
        if asset.status == "PROCESSING":
            asset.processing_reads -= 1
            if asset.processing_reads <= 0:
                asset.status = "AVAILABLE"
                return self._json(200, {"id": urn, "status": "PROCESSING"})
        return self._json(200, {"id": urn, "owner": asset.owner, "status": asset.status})

    def _create_post(self, request: httpx.Request) -> httpx.Response:
        fault = self.post_faults.pop(0) if self.post_faults else None
        if fault == "429":
            return self._error(429, "TOO_MANY_REQUESTS", "Resource level throttle limit reached")
        if fault == "connect_error":
            raise httpx.ConnectError("connection refused", request=request)
        if fault == "403":
            return self._error(
                403,
                "ACCESS_DENIED",
                "Not enough permissions to access: partnerApiPostsExternal.CREATE",
            )
        body = json.loads(request.content)
        content = body.get("content") or {}
        media: tuple[str, ...] = ()
        if "media" in content:
            media = (content["media"]["id"],)
        elif "multiImage" in content:
            media = tuple(i["id"] for i in content["multiImage"]["images"])
        for urn in media:
            if self.assets[urn].status != "AVAILABLE":
                return self._error(400, "MEDIA_ASSET_PROCESSING_FAILED", "Media asset is not ready")
        urn = f"urn:li:share:{6_844_785_523_593_134_080 + len(self.posts)}"
        self.posts.append(
            FakePost(
                urn=urn,
                author=body["author"],
                commentary=body["commentary"],
                media_ids=media,
                created_at=int(self.clock().timestamp() * 1000),
                body=body,
            )
        )
        if fault == "timeout_after_create":
            raise httpx.ReadTimeout("read timed out", request=request)
        if fault == "500_after_create":
            return self._error(
                500, "INTERNAL_SERVER_ERROR", "An unexpected server-side error occurred"
            )
        return httpx.Response(201, headers={"x-restli-id": urn})


def all_scopes() -> tuple[str, ...]:
    return ORGANIZATION_SCOPES + MEMBER_SCOPES
