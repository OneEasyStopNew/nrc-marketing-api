"""SIMULATED TikTok (NRC-35): an in-memory stand-in for Login Kit and the Content Posting API.

Nothing here talks to TikTok. It answers the real HTTP client (HttpTikTokApi) through
httpx.MockTransport with the endpoints, fields and error codes of TikTok's public docs, so the
client, the connect flow and the publisher are tested end to end without network access.
Every token it hands out contains "SIMULATED" so leak checks can look for it.
"""

import json
from collections import deque
from dataclasses import dataclass, field
from urllib.parse import parse_qs

import httpx

API_BASE = "https://open.tiktokapis.com"
UPLOAD_BASE = "https://open-upload.tiktokapis.com"
VERIFIED_PREFIX = "https://media.example.org/tiktok/"
ALL_SCOPES = ("user.info.basic", "video.publish", "video.upload")
PRIVATE_OPTIONS = ("FOLLOWER_OF_CREATOR", "MUTUAL_FOLLOW_FRIENDS", "SELF_ONLY")
PUBLIC_OPTIONS = ("PUBLIC_TO_EVERYONE", "MUTUAL_FOLLOW_FRIENDS", "SELF_ONLY")


@dataclass
class Creator:
    open_id: str
    nickname: str
    username: str
    scopes: tuple[str, ...] = ALL_SCOPES
    privacy_level_options: tuple[str, ...] = PRIVATE_OPTIONS
    comment_disabled: bool = False
    duet_disabled: bool = False
    stitch_disabled: bool = False
    max_video_post_duration_sec: int = 600
    # creator_info answers this error code instead (e.g. spam_risk_too_many_posts).
    blocked: str | None = None
    posts_left: int = 15


@dataclass
class Task:
    publish_id: str
    open_id: str
    inbox: bool
    privacy: str | None
    pulled: tuple[str, ...]
    size: int = 0
    received: int = 0
    polls: int = 0
    user_completed: bool = False
    fail_reason: str | None = None

    @property
    def uploaded(self) -> bool:
        return not self.pulled and self.size > 0 and self.received == self.size


@dataclass
class Injected:
    status: int
    code: str
    # Raise this transport error instead of answering; after=True processes the call first.
    exc: type[httpx.TransportError] | None = None
    after: bool = False


@dataclass
class FakeTikTok:
    audited: bool = False
    access_ttl: int = 7200
    creators: dict[str, Creator] = field(default_factory=dict)
    codes: dict[str, str] = field(default_factory=dict)
    access: dict[str, str] = field(default_factory=dict)
    refresh: dict[str, str] = field(default_factory=dict)
    tasks: dict[str, Task] = field(default_factory=dict)
    expired_urls: set[str] = field(default_factory=set)
    # Ordered log of what reached the fake: ("init", publish_id), ("chunk", "0-9/30"), ...
    log: list[tuple[str, str]] = field(default_factory=list)
    revoked: list[str] = field(default_factory=list)
    _injected: dict[str, deque[Injected]] = field(default_factory=dict)
    _serial: int = 0

    def add_creator(self, creator: Creator, code: str = "good-code") -> Creator:
        self.creators[creator.open_id] = creator
        self.codes[code] = creator.open_id
        return creator

    def inject(
        self,
        path: str,
        status: int = 500,
        code: str = "internal_error",
        *,
        exc: type[httpx.TransportError] | None = None,
        after: bool = False,
    ) -> None:
        """Make the next call to path fail (a TikTok error, or a transport error)."""
        self._injected.setdefault(path, deque()).append(Injected(status, code, exc, after))

    def creator_posts_inbox_draft(self, publish_id: str) -> None:
        self.tasks[publish_id].user_completed = True

    def calls(self, kind: str) -> int:
        return sum(1 for entry, _ in self.log if entry == kind)

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    # ---- routing

    def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        injected = self._take(path)
        if injected is not None and injected.exc is not None and not injected.after:
            raise injected.exc("simulated transport failure", request=request)
        if injected is not None and injected.exc is None:
            return self._error(path, injected.status, injected.code)
        response = self._route(request, path)
        if injected is not None and injected.exc is not None:
            # Processed, then the answer is lost on the way back.
            raise injected.exc("simulated lost answer", request=request)
        return response

    def _take(self, path: str) -> Injected | None:
        queue = self._injected.get(path)
        return queue.popleft() if queue else None

    def _route(self, request: httpx.Request, path: str) -> httpx.Response:
        if request.url.host == "open-upload.tiktokapis.com":
            return self._chunk(request)
        if path == "/v2/oauth/token/":
            return self._token(request)
        if path == "/v2/oauth/revoke/":
            return self._revoke(request)
        open_id = self.access.get(request.headers.get("authorization", "").removeprefix("Bearer "))
        if open_id is None:
            return self._error(path, 401, "access_token_invalid")
        creator = self.creators[open_id]
        body = json.loads(request.content or b"{}")
        if path == "/v2/post/publish/creator_info/query/":
            return self._creator_info(creator)
        if path == "/v2/post/publish/status/fetch/":
            return self._status(creator, body)
        return self._init(creator, path, body)

    # ---- OAuth

    def _issue(self, open_id: str) -> httpx.Response:
        self._serial += 1
        access = f"act.SIMULATED.{self._serial}"
        refresh = f"rft.SIMULATED.{self._serial}"
        self.access[access] = open_id
        self.refresh[refresh] = open_id
        return httpx.Response(
            200,
            json={
                "open_id": open_id,
                "scope": ",".join(self.creators[open_id].scopes),
                "access_token": access,
                "expires_in": self.access_ttl,
                "refresh_token": refresh,
                "refresh_expires_in": 15_552_000,
                "token_type": "Bearer",
            },
        )

    def _token(self, request: httpx.Request) -> httpx.Response:
        form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
        if form.get("client_key") != "simulated-client" or not form.get("client_secret"):
            return _oauth_error(401, "invalid_client")
        if form.get("grant_type") == "authorization_code":
            open_id = self.codes.pop(form.get("code", ""), None)
            if open_id is None:
                return _oauth_error(400, "invalid_grant")
            self.log.append(("exchange", open_id))
            return self._issue(open_id)
        if form.get("grant_type") == "refresh_token":
            # Each refresh replaces the refresh token; the old one stops working at once.
            open_id = self.refresh.pop(form.get("refresh_token", ""), None)
            if open_id is None:
                return _oauth_error(400, "invalid_grant")
            self.log.append(("refresh", open_id))
            return self._issue(open_id)
        return _oauth_error(400, "unsupported_grant_type")

    def _revoke(self, request: httpx.Request) -> httpx.Response:
        form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
        open_id = self.access.get(form.get("token", ""))
        if open_id is None:
            return _oauth_error(400, "invalid_request")
        self.revoked.append(open_id)
        for store in (self.access, self.refresh):
            for token in [t for t, owner in store.items() if owner == open_id]:
                del store[token]
        return httpx.Response(200, json={})

    # ---- Content Posting API

    def _error(self, path: str, status: int, code: str) -> httpx.Response:
        self.log.append(("error", f"{path} {code}"))
        return httpx.Response(
            status,
            json={"data": {}, "error": {"code": code, "message": code, "log_id": "SIMULATED"}},
        )

    def _creator_info(self, creator: Creator) -> httpx.Response:
        self.log.append(("creator_info", creator.open_id))
        if "video.publish" not in creator.scopes:
            return self._error("creator_info", 401, "scope_not_authorized")
        if creator.blocked is not None:
            return self._error("creator_info", 200, creator.blocked)
        return _ok(
            {
                "creator_avatar_url": "https://p16.example.org/avatar.jpeg",
                "creator_username": creator.username,
                "creator_nickname": creator.nickname,
                "privacy_level_options": list(creator.privacy_level_options),
                "comment_disabled": creator.comment_disabled,
                "duet_disabled": creator.duet_disabled,
                "stitch_disabled": creator.stitch_disabled,
                "max_video_post_duration_sec": creator.max_video_post_duration_sec,
            }
        )

    def _init(self, creator: Creator, path: str, body: dict[str, object]) -> httpx.Response:
        inbox = path == "/v2/post/publish/inbox/video/init/" or body.get("post_mode") == (
            "MEDIA_UPLOAD"
        )
        scope = "video.upload" if inbox else "video.publish"
        if scope not in creator.scopes:
            return self._error(path, 401, "scope_not_authorized")
        info = body.get("post_info")
        privacy = info.get("privacy_level") if isinstance(info, dict) else None
        if not inbox:
            if privacy not in creator.privacy_level_options:
                return self._error(path, 403, "privacy_level_option_mismatch")
            if not self.audited and "PUBLIC_TO_EVERYONE" in creator.privacy_level_options:
                return self._error(path, 403, "unaudited_client_can_only_post_to_private_accounts")
            if creator.posts_left <= 0:
                return self._error(path, 403, "spam_risk_too_many_posts")
        source = body.get("source_info")
        if not isinstance(source, dict):
            return self._error(path, 400, "invalid_param")
        pulled = tuple(
            source.get("photo_images") or ([source["video_url"]] if "video_url" in source else [])
        )
        if any(not str(url).startswith(VERIFIED_PREFIX) for url in pulled):
            return self._error(path, 403, "url_ownership_unverified")
        self._serial += 1
        publish_id = f"v_pub_SIMULATED~{self._serial}"
        task = Task(publish_id, creator.open_id, inbox, privacy, pulled)
        self.tasks[publish_id] = task
        self.log.append(("init", publish_id))
        data: dict[str, object] = {"publish_id": publish_id}
        if source.get("source") == "FILE_UPLOAD":
            task.size = int(source["video_size"])
            data["upload_url"] = f"{UPLOAD_BASE}/video/?upload_id={self._serial}&sig=SIMULATED"
        return _ok(data)

    def _chunk(self, request: httpx.Request) -> httpx.Response:
        upload_id = request.url.params["upload_id"]
        task = next(t for t in self.tasks.values() if t.publish_id.endswith(f"~{upload_id}"))
        first, last, total = _content_range(request.headers["content-range"])
        if first != task.received or total != task.size or len(request.content) != last - first + 1:
            return httpx.Response(416)
        task.received = last + 1
        self.log.append(("chunk", f"{first}-{last}/{total}"))
        return httpx.Response(201 if task.uploaded else 206)

    def _status(self, creator: Creator, body: dict[str, object]) -> httpx.Response:
        task = self.tasks.get(str(body.get("publish_id")))
        if task is None:
            return self._error("status", 400, "invalid_publish_id")
        if task.open_id != creator.open_id:
            return self._error("status", 400, "token_not_authorized_for_specified_publish_id")
        task.polls += 1
        self.log.append(("status", task.publish_id))
        if not task.pulled and not task.uploaded:
            return _ok({"status": "PROCESSING_UPLOAD", "uploaded_bytes": task.received})
        if task.pulled and task.polls == 1:
            return _ok({"status": "PROCESSING_DOWNLOAD", "downloaded_bytes": 1})
        if any(url in self.expired_urls for url in task.pulled):
            reason = "video_pull_failed" if len(task.pulled) == 1 else "photo_pull_failed"
            task.fail_reason = task.fail_reason or reason
        if task.fail_reason is not None:
            return _ok({"status": "FAILED", "fail_reason": task.fail_reason})
        if task.inbox and not task.user_completed:
            return _ok({"status": "SEND_TO_USER_INBOX"})
        visible = task.inbox or (self.audited and task.privacy == "PUBLIC_TO_EVERYONE")
        ids = [7_300_000_000_000_000_000 + self._serial] if visible else []
        return _ok({"status": "PUBLISH_COMPLETE", "publicaly_available_post_id": ids})


def _ok(data: dict[str, object]) -> httpx.Response:
    return httpx.Response(
        200, json={"data": data, "error": {"code": "ok", "message": "", "log_id": "SIMULATED"}}
    )


def _oauth_error(status: int, error: str) -> httpx.Response:
    return httpx.Response(
        status,
        json={"error": error, "error_description": f"simulated {error}", "log_id": "SIMULATED"},
    )


def _content_range(value: str) -> tuple[int, int, int]:
    span, _, total = value.removeprefix("bytes ").partition("/")
    first, _, last = span.partition("-")
    return int(first), int(last), int(total)
