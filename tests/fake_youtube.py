"""A SIMULATED Google OAuth server and YouTube Data API v3 for the NRC-37 tests.

It speaks HTTP through httpx.MockTransport, so the real client (HttpYouTubeApi) is what the tests
exercise. Nothing here reaches Google: every token, code, channel and video id is made up. It
follows the documented behaviour the code relies on: PKCE S256 on the code exchange, one-time
codes, refresh and revoke, channels.list mine=true, the resumable upload protocol (308 with a
Range header, "bytes */total" status queries, 404 for an expired session, only the last byte
creating a video) and videos.list status fields.
"""

import base64
import hashlib
import json
import re
import secrets
from dataclasses import dataclass, field
from typing import Final
from urllib.parse import parse_qs, urlsplit

import httpx
from pydantic import SecretStr

from app.services.youtube_api import REQUESTED_SCOPES, HttpYouTubeApi

API_BASE: Final = "https://www.googleapis.com"
OAUTH_BASE: Final = "https://oauth2.googleapis.com"
CLIENT_ID: Final = "123456789012-abcdefghijklmnop.apps.googleusercontent.com"
CLIENT_SECRET: Final = "fake-client-secret"  # noqa: S105 (fake)
CHANNEL_ID: Final = "UCsyntheticClinicChan001"
OTHER_CHANNEL_ID: Final = "UCsyntheticOtherChann002"
_RANGE: Final = re.compile(r"bytes (\d+)-(\d+)/(\d+)", re.ASCII)
_STATUS_QUERY: Final = re.compile(r"bytes \*/(\d+)", re.ASCII)


@dataclass
class FakeChannel:
    id: str
    title: str
    handle: str | None = "@syntheticclinic"
    is_linked: bool = True
    long_uploads_status: str = "eligible"


@dataclass
class FakeSession:
    resource: dict[str, object]
    total: int
    mime_type: str
    channel_id: str
    data: bytearray = field(default_factory=bytearray)
    expired: bool = False
    video_id: str | None = None


@dataclass
class FakeVideo:
    id: str
    channel_id: str
    resource: dict[str, object]
    size: int
    upload_status: str = "uploaded"
    privacy_status: str = "private"
    processing_status: str = "processing"
    failure_reason: str | None = None
    rejection_reason: str | None = None
    duration_ms: int | None = None
    width: int | None = None
    height: int | None = None
    rotation: str | None = None


# A chunk fault: "lost_after_store" stores the bytes, then the answer never arrives;
# "lost_before_store" drops the request; an int answers that status without storing; None is a
# normal answer.
ChunkFault = str | int | None


@dataclass
class FakeYouTube:
    channels: dict[str, FakeChannel] = field(
        default_factory=lambda: {
            "google-user-1": FakeChannel(CHANNEL_ID, "Synthetic Research Clinic"),
            "google-user-2": FakeChannel(OTHER_CHANNEL_ID, "Synthetic Other Channel", None),
        }
    )
    # Scopes the user leaves ticked on Google's consent screen (granular consent).
    granted: tuple[str, ...] = REQUESTED_SCOPES
    give_refresh_token: bool = True
    codes: dict[str, tuple[str, str, str]] = field(default_factory=dict)
    refresh_tokens: dict[str, str] = field(default_factory=dict)
    access_tokens: dict[str, str] = field(default_factory=dict)
    revoked: list[str] = field(default_factory=list)
    sessions: dict[str, FakeSession] = field(default_factory=dict)
    videos: dict[str, FakeVideo] = field(default_factory=dict)
    requests: list[httpx.Request] = field(default_factory=list)
    # Fault injection.
    down: bool = False
    revoke_down: bool = False
    start_errors: list[tuple[int, str]] = field(default_factory=list)
    chunk_faults: list[ChunkFault] = field(default_factory=list)
    status_faults: list[ChunkFault] = field(default_factory=list)
    # What videos.list reports: polls left before "processed", and the privacy YouTube keeps.
    polls_until_processed: int = 0
    final_privacy: str | None = None
    final_upload_status: str = "processed"
    final_reason: str | None = None
    video_streams: tuple[int, int, str | None] | None = None
    location_host: str = "www.googleapis.com"

    # ---- what the browser does at Google

    def consent(self, authorization_url: str, *, user: str = "google-user-1") -> str:
        """The user signs in and allows access; returns the authorization code Google sends."""
        query = parse_qs(urlsplit(authorization_url).query)
        assert query["code_challenge_method"] == ["S256"]
        code = f"code-{secrets.token_hex(8)}"
        self.codes[code] = (query["code_challenge"][0], query["redirect_uri"][0], user)
        return code

    def api(self, http: httpx.AsyncClient) -> HttpYouTubeApi:
        return HttpYouTubeApi(
            http,
            oauth_base_url=OAUTH_BASE,
            api_base_url=API_BASE,
            client_id=CLIENT_ID,
            client_secret=SecretStr(CLIENT_SECRET),
            chunk_timeout_seconds=30,
        )

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    def grant_for(self, user: str = "google-user-1") -> str:
        # A refresh token as if the user had connected earlier (for publishing tests).
        token = f"refresh-{secrets.token_hex(6)}-SECRET"
        self.refresh_tokens[token] = user
        return token

    def uploads_started(self) -> int:
        return len(self.sessions)

    # ---- the HTTP side

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.down and request.url.host != self.location_host:
            raise httpx.ConnectError("simulated outage", request=request)
        path = request.url.path
        if request.url.host == "oauth2.googleapis.com":
            if path == "/token":
                return self._token(dict(parse_qs(request.content.decode())))
            if path == "/revoke":
                return self._revoke(dict(parse_qs(request.content.decode())))
        if path == "/youtube/v3/channels":
            return self._channels(request)
        if path == "/upload/youtube/v3/videos" and request.method == "POST":
            return self._start(request)
        if path == "/upload/youtube/v3/videos" and request.method == "PUT":
            return self._put(request)
        if path == "/youtube/v3/videos":
            return self._videos(request)
        return httpx.Response(404, json={"error": {"code": 404, "message": "Not Found"}})

    @staticmethod
    def _oauth_error(error: str) -> httpx.Response:
        return httpx.Response(400, json={"error": error, "error_description": "simulated"})

    @staticmethod
    def _api_error(status: int, reason: str) -> httpx.Response:
        return httpx.Response(
            status,
            json={"error": {"code": status, "message": reason, "errors": [{"reason": reason}]}},
        )

    def _issue_access(self, user: str) -> str:
        token = f"access-{secrets.token_hex(6)}-SECRET"
        self.access_tokens[token] = user
        return token

    def _token(self, form: dict[str, list[str]]) -> httpx.Response:
        def one(name: str) -> str:
            return form.get(name, [""])[0]

        if one("client_id") != CLIENT_ID or one("client_secret") != CLIENT_SECRET:
            return self._oauth_error("invalid_client")
        scope = " ".join(self.granted)
        if one("grant_type") == "authorization_code":
            found = self.codes.pop(one("code"), None)  # one-time
            if found is None:
                return self._oauth_error("invalid_grant")
            challenge, redirect_uri, user = found
            digest = hashlib.sha256(one("code_verifier").encode()).digest()
            if base64.urlsafe_b64encode(digest).rstrip(b"=").decode() != challenge:
                return self._oauth_error("invalid_grant")
            if one("redirect_uri") != redirect_uri:
                return self._oauth_error("redirect_uri_mismatch")
            body: dict[str, object] = {
                "access_token": self._issue_access(user),
                "expires_in": 3599,
                "scope": scope,
                "token_type": "Bearer",
            }
            if self.give_refresh_token:
                body["refresh_token"] = self.grant_for(user)
            return httpx.Response(200, json=body)
        if one("grant_type") == "refresh_token":
            owner = self.refresh_tokens.get(one("refresh_token"))
            if owner is None:
                return self._oauth_error("invalid_grant")
            return httpx.Response(
                200,
                json={
                    "access_token": self._issue_access(owner),
                    "expires_in": 3599,
                    "scope": scope,
                    "token_type": "Bearer",
                },
            )
        return self._oauth_error("unsupported_grant_type")

    def _revoke(self, form: dict[str, list[str]]) -> httpx.Response:
        if self.revoke_down:
            return httpx.Response(503, json={"error": "temporarily_unavailable"})
        token = form.get("token", [""])[0]
        user = self.refresh_tokens.get(token) or self.access_tokens.get(token)
        if user is None:
            return self._oauth_error("invalid_token")
        self.revoked.append(token)
        # Revoking ends every grant of that user for this project.
        for store in (self.refresh_tokens, self.access_tokens):
            for key in [k for k, v in store.items() if v == user]:
                del store[key]
        return httpx.Response(200)

    def _user(self, request: httpx.Request) -> str | None:
        header = request.headers.get("authorization", "")
        return self.access_tokens.get(header.removeprefix("Bearer "))

    def _channels(self, request: httpx.Request) -> httpx.Response:
        user = self._user(request)
        if user is None:
            return self._api_error(401, "authError")
        channel = self.channels.get(user)
        items = []
        if channel is not None:
            items.append(
                {
                    "id": channel.id,
                    "snippet": {"title": channel.title, "customUrl": channel.handle},
                    "status": {
                        "isLinked": channel.is_linked,
                        "longUploadsStatus": channel.long_uploads_status,
                    },
                }
            )
        return httpx.Response(200, json={"kind": "youtube#channelListResponse", "items": items})

    def _start(self, request: httpx.Request) -> httpx.Response:
        user = self._user(request)
        if user is None:
            return self._api_error(401, "authError")
        if self.start_errors:
            status, reason = self.start_errors.pop(0)
            return self._api_error(status, reason)
        assert request.url.params["uploadType"] == "resumable"
        upload_id = secrets.token_hex(8)
        self.sessions[upload_id] = FakeSession(
            resource=json.loads(request.content),
            total=int(request.headers["x-upload-content-length"]),
            mime_type=request.headers["x-upload-content-type"],
            channel_id=self.channels[user].id,
        )
        location = (
            f"https://{self.location_host}/upload/youtube/v3/videos"
            f"?uploadType=resumable&upload_id={upload_id}"
        )
        return httpx.Response(200, headers={"Location": location})

    def _put(self, request: httpx.Request) -> httpx.Response:
        session = self.sessions.get(request.url.params.get("upload_id", ""))
        if session is None or session.expired:
            return httpx.Response(404, json={"error": {"code": 404, "message": "Not Found"}})
        if self._user(request) is None:
            return self._api_error(401, "authError")
        content_range = request.headers["content-range"]
        query = _STATUS_QUERY.fullmatch(content_range)
        if query is not None:
            fault = self.status_faults.pop(0) if self.status_faults else None
            if fault is not None:
                return self._fault(fault, request)
            return self._answer(session)
        match = _RANGE.fullmatch(content_range)
        assert match is not None, content_range
        first, last, total = (int(g) for g in match.groups())
        assert total == session.total
        fault = self.chunk_faults.pop(0) if self.chunk_faults else None
        if fault == "lost_before_store" or isinstance(fault, int):
            return self._fault(fault or "lost_before_store", request)
        if first != len(session.data) or last - first + 1 != len(request.content):
            return httpx.Response(400, json={"error": {"code": 400, "message": "bad range"}})
        session.data.extend(request.content)
        answer = self._answer(session)
        if fault == "lost_after_store":
            raise httpx.ReadTimeout("simulated lost answer", request=request)
        return answer

    def _fault(self, fault: str | int, request: httpx.Request) -> httpx.Response:
        if isinstance(fault, int):
            return self._api_error(fault, "backendError" if fault >= 500 else "simulated")
        raise httpx.ReadTimeout("simulated lost request", request=request)

    def _answer(self, session: FakeSession) -> httpx.Response:
        if len(session.data) < session.total:
            headers = {"Range": f"bytes=0-{len(session.data) - 1}"} if session.data else {}
            return httpx.Response(308, headers=headers)
        if session.video_id is None:
            # Only the last byte creates the video, once per session.
            session.video_id = f"vid{secrets.token_hex(4)}"
            status = session.resource.get("status")
            assert isinstance(status, dict)
            self.videos[session.video_id] = FakeVideo(
                id=session.video_id,
                channel_id=session.channel_id,
                resource=session.resource,
                size=session.total,
                privacy_status=str(status["privacyStatus"]),
            )
        video = self.videos[session.video_id]
        return httpx.Response(201, json=self._resource(video, owner=False))

    def _resource(self, video: FakeVideo, *, owner: bool) -> dict[str, object]:
        status: dict[str, object] = {
            "uploadStatus": video.upload_status,
            "privacyStatus": video.privacy_status,
        }
        if video.failure_reason:
            status["failureReason"] = video.failure_reason
        if video.rejection_reason:
            status["rejectionReason"] = video.rejection_reason
        body: dict[str, object] = {"kind": "youtube#video", "id": video.id, "status": status}
        if owner:
            body["processingDetails"] = {"processingStatus": video.processing_status}
            if video.duration_ms is not None:
                body["fileDetails"] = {
                    "durationMs": video.duration_ms,
                    "videoStreams": [
                        {
                            "widthPixels": video.width,
                            "heightPixels": video.height,
                            "rotation": video.rotation or "none",
                        }
                    ],
                }
        return body

    def _videos(self, request: httpx.Request) -> httpx.Response:
        if self._user(request) is None:
            return self._api_error(401, "authError")
        video = self.videos.get(request.url.params.get("id", ""))
        if video is None:
            return httpx.Response(200, json={"items": []})
        if self.polls_until_processed > 0:
            self.polls_until_processed -= 1
        elif video.upload_status == "uploaded":
            video.upload_status = self.final_upload_status
            video.processing_status = (
                "succeeded" if self.final_upload_status == "processed" else "failed"
            )
            if self.final_upload_status == "rejected":
                video.rejection_reason = self.final_reason
            if self.final_upload_status == "failed":
                video.failure_reason = self.final_reason
            if self.final_privacy is not None:
                video.privacy_status = self.final_privacy
            if self.video_streams is not None:
                width, height, rotation = self.video_streams
                video.width, video.height, video.rotation = width, height, rotation
                video.duration_ms = 42_000
        return httpx.Response(200, json={"items": [self._resource(video, owner=True)]})
