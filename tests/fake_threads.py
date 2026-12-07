"""A simulated Threads API (NRC-34) behind httpx.MockTransport. No real network, ever.

It implements the endpoints app.services.threads_api calls, with the documented shapes:
OAuth code exchange, long-lived exchange and refresh, debug_token, /me, the publishing quota,
containers (with IN_PROGRESS -> FINISHED processing), threads_publish, posts and the recent-posts
list. Failures are injected per operation. Ids and tokens are synthetic.
"""

import itertools
from collections import deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Final
from urllib.parse import parse_qs

import httpx

APP_ID: Final = "987654321"
APP_SECRET: Final = "threads-app-secret-FAKE"  # noqa: S105 (fake)
USER_ID: Final = "17841401234567890"
CODE: Final = "good-code"
SHORT_TOKEN: Final = "th-short-SECRET-1"  # noqa: S105 (fake)
LONG_TOKEN: Final = "th-long-SECRET-1"  # noqa: S105 (fake)
REFRESHED_TOKEN: Final = "th-long-SECRET-2"  # noqa: S105 (fake)
SIXTY_DAYS: Final = 60 * 24 * 3600
BASE: Final = "https://graph.threads.com"
ALL_SCOPES: Final = frozenset({"threads_basic", "threads_content_publish"})

# A failure: an httpx exception to raise, a (status, json) answer, or "apply" then raise
# (the call is carried out but its answer is lost).
Failure = httpx.HTTPError | tuple[int, Mapping[str, object]] | tuple[str, httpx.HTTPError]


@dataclass
class Token:
    user_id: str
    valid: bool = True
    scopes: frozenset[str] = ALL_SCOPES
    expires_at: int = 0
    data_access_expires_at: int = 0


@dataclass
class Container:
    user_id: str
    form: dict[str, str]
    status: str = "IN_PROGRESS"
    polls_left: int = 1
    error_message: str | None = None
    media_id: str | None = None


@dataclass
class Post:
    id: str
    user_id: str
    media_type: str
    text: str | None
    timestamp: datetime


@dataclass
class FakeThreads:
    profile_user_id: str = USER_ID
    username: str = "synthetic.clinic"
    name: str = "Synthetic Clinic"
    # What the person grants on the consent screen.
    granted: frozenset[str] = ALL_SCOPES
    tokens: dict[str, Token] = field(default_factory=dict)
    containers: dict[str, Container] = field(default_factory=dict)
    posts: dict[str, Post] = field(default_factory=dict)
    quota_usage: int = 0
    quota_total: int = 250
    # Status polls a new container answers IN_PROGRESS before FINISHED.
    processing_polls: int = 1
    # Media URLs Threads cannot download (expired presigned links).
    dead_urls: set[str] = field(default_factory=set)
    failures: dict[str, deque[Failure]] = field(default_factory=dict)
    calls: list[tuple[str, str]] = field(default_factory=list)
    now: Callable[[], datetime] = field(default=lambda: datetime.now(UTC))
    _ids: itertools.count[int] = field(default_factory=lambda: itertools.count(18000000000000001))

    def __post_init__(self) -> None:
        self.tokens.setdefault(LONG_TOKEN, self._long(self.profile_user_id))

    def _long(self, user_id: str) -> Token:
        return Token(
            user_id=user_id,
            scopes=self.granted,
            expires_at=int(self.now().timestamp()) + SIXTY_DAYS,
        )

    def fail(self, operation: str, *failures: Failure) -> None:
        self.failures.setdefault(operation, deque()).extend(failures)

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    def published(self) -> list[Post]:
        return list(self.posts.values())

    # ---- dispatch

    def handle(self, request: httpx.Request) -> httpx.Response:
        params = {k: v for k, v in request.url.params.items()}
        if request.method == "POST":
            params |= {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
        path = request.url.path
        operation = self._operation(request.method, path)
        self.calls.append((operation, path))
        pending = self.failures.get(operation)
        failure = pending.popleft() if pending else None
        if isinstance(failure, httpx.HTTPError):
            raise failure
        if isinstance(failure, tuple) and isinstance(failure[0], int):
            status, body = failure
            return httpx.Response(status, json=body)
        response = self._route(operation, path, params)
        if isinstance(failure, tuple):
            # "apply": done, but the answer never arrives.
            raise failure[1]
        return response

    @staticmethod
    def _operation(method: str, path: str) -> str:
        parts = path.strip("/").split("/")
        if path == "/oauth/access_token":
            return "exchange"
        if path == "/access_token":
            return "long_lived"
        if path == "/refresh_access_token":
            return "refresh"
        tail = parts[-1]
        named = {
            "debug_token": "debug",
            "me": "profile",
            "threads_publishing_limit": "quota",
            "threads_publish": "publish",
        }
        if tail in named:
            return named[tail]
        if tail == "threads":
            return "create" if method == "POST" else "recent"
        return "status_or_post"

    def _route(self, operation: str, path: str, params: dict[str, str]) -> httpx.Response:
        handlers: dict[str, Callable[[str, dict[str, str]], httpx.Response]] = {
            "exchange": self._exchange,
            "long_lived": self._long_lived,
            "refresh": self._refresh,
            "debug": self._debug,
            "profile": self._profile,
            "quota": self._quota,
            "create": self._create,
            "publish": self._publish,
            "recent": self._recent,
            "status_or_post": self._object,
        }
        return handlers[operation](path, params)

    # ---- auth

    def _error(self, status: int, message: str, code: int) -> httpx.Response:
        return httpx.Response(status, json={"error": {"message": message, "code": code}})

    def _user(self, params: dict[str, str]) -> Token | None:
        token = self.tokens.get(params.get("access_token", ""))
        return token if token is not None and token.valid else None

    def _exchange(self, path: str, params: dict[str, str]) -> httpx.Response:
        if params.get("code") != CODE or params.get("client_secret") != APP_SECRET:
            return self._error(400, "Invalid verification code", 100)
        self.tokens[SHORT_TOKEN] = Token(user_id=self.profile_user_id)
        return httpx.Response(
            200,
            json={
                "access_token": SHORT_TOKEN,
                "token_type": "bearer",
                "user_id": int(self.profile_user_id),
            },
        )

    def _long_lived(self, path: str, params: dict[str, str]) -> httpx.Response:
        if self._user(params) is None or params.get("grant_type") != "th_exchange_token":
            return self._error(400, "Invalid OAuth access token", 190)
        self.tokens[LONG_TOKEN] = self._long(self.profile_user_id)
        return httpx.Response(
            200,
            json={"access_token": LONG_TOKEN, "token_type": "bearer", "expires_in": SIXTY_DAYS},
        )

    def _refresh(self, path: str, params: dict[str, str]) -> httpx.Response:
        user = self._user(params)
        if user is None or params.get("grant_type") != "th_refresh_token":
            return self._error(400, "Invalid OAuth access token", 190)
        self.tokens[REFRESHED_TOKEN] = self._long(user.user_id)
        return httpx.Response(
            200,
            json={
                "access_token": REFRESHED_TOKEN,
                "token_type": "bearer",
                "expires_in": SIXTY_DAYS,
            },
        )

    def _debug(self, path: str, params: dict[str, str]) -> httpx.Response:
        if params.get("access_token") != f"TH|{APP_ID}|{APP_SECRET}":
            return self._error(400, "Invalid app token", 190)
        token = self.tokens.get(params.get("input_token", ""))
        if token is None:
            return httpx.Response(200, json={"data": {"is_valid": False, "scopes": []}})
        return httpx.Response(
            200,
            json={
                "data": {
                    "type": "USER",
                    "application": "Synthetic app",
                    "is_valid": token.valid,
                    "expires_at": token.expires_at,
                    "data_access_expires_at": token.data_access_expires_at,
                    "scopes": sorted(token.scopes),
                    "user_id": token.user_id,
                }
            },
        )

    def _profile(self, path: str, params: dict[str, str]) -> httpx.Response:
        user = self._user(params)
        if user is None:
            return self._error(400, "Invalid OAuth access token", 190)
        return httpx.Response(
            200, json={"id": user.user_id, "username": self.username, "name": self.name}
        )

    # ---- publishing

    def _quota(self, path: str, params: dict[str, str]) -> httpx.Response:
        if self._user(params) is None:
            return self._error(400, "Invalid OAuth access token", 190)
        return httpx.Response(
            200,
            json={
                "data": [
                    {
                        "quota_usage": self.quota_usage,
                        "config": {"quota_total": self.quota_total, "quota_duration": 86400},
                    }
                ]
            },
        )

    def _create(self, path: str, params: dict[str, str]) -> httpx.Response:
        user = self._user(params)
        if user is None:
            return self._error(400, "Invalid OAuth access token", 190)
        if "threads_content_publish" not in user.scopes:
            return self._error(403, "Application does not have permission", 10)
        form = {k: v for k, v in params.items() if k != "access_token"}
        media_type = form.get("media_type")
        if media_type == "CAROUSEL":
            children = form.get("children", "").split(",")
            if not 2 <= len(children) <= 20 or any(c not in self.containers for c in children):
                return self._error(400, "Invalid children", 100)
        if form.get("is_carousel_item") == "true" and form.get("is_made_with_ai") == "true":
            return self._error(400, "is_made_with_ai is not allowed on carousel items", 100)
        if media_type == "TEXT" and not form.get("text"):
            return self._error(400, "Text is required", 100)
        if form.get("image_url") in self.dead_urls:
            return self._error(400, "Media download has failed", 100)
        container = Container(user_id=user.user_id, form=form, polls_left=self.processing_polls)
        if form.get("video_url") in self.dead_urls:
            container.status, container.polls_left = "ERROR", 0
            container.error_message = "FAILED_DOWNLOADING_VIDEO"
        container_id = str(next(self._ids))
        self.containers[container_id] = container
        return httpx.Response(200, json={"id": container_id})

    def _publish(self, path: str, params: dict[str, str]) -> httpx.Response:
        user = self._user(params)
        if user is None:
            return self._error(400, "Invalid OAuth access token", 190)
        container = self.containers.get(params.get("creation_id", ""))
        if container is None or container.user_id != user.user_id:
            return self._error(400, "Invalid creation_id", 100)
        if container.status != "FINISHED":
            # A container is single-use: publishing it again (or too early) is refused.
            return self._error(400, f"Container is {container.status}", 100)
        if self.quota_usage >= self.quota_total:
            return self._error(400, "Publishing limit reached", 4)
        media_id = str(next(self._ids))
        container.status, container.media_id = "PUBLISHED", media_id
        self.quota_usage += 1
        kind = {"TEXT": "TEXT_POST", "CAROUSEL": "CAROUSEL_ALBUM"}.get(
            container.form["media_type"], container.form["media_type"]
        )
        self.posts[media_id] = Post(
            id=media_id,
            user_id=user.user_id,
            media_type=kind,
            text=container.form.get("text"),
            timestamp=self.now(),
        )
        return httpx.Response(200, json={"id": media_id})

    def _object(self, path: str, params: dict[str, str]) -> httpx.Response:
        if self._user(params) is None:
            return self._error(400, "Invalid OAuth access token", 190)
        object_id = path.strip("/").split("/")[-1]
        container = self.containers.get(object_id)
        if container is not None:
            if container.status == "IN_PROGRESS":
                if container.polls_left > 0:
                    container.polls_left -= 1
                else:
                    container.status = "FINISHED"
            body: dict[str, object] = {"id": object_id, "status": container.status}
            if container.error_message:
                body["error_message"] = container.error_message
            return httpx.Response(200, json=body)
        post = self.posts.get(object_id)
        if post is None:
            return self._error(400, "Unsupported get request", 100)
        return httpx.Response(200, json=self._post_body(post))

    def _recent(self, path: str, params: dict[str, str]) -> httpx.Response:
        user = self._user(params)
        if user is None:
            return self._error(400, "Invalid OAuth access token", 190)
        since = datetime.fromtimestamp(int(params.get("since", "0")), UTC)
        items = [
            self._post_body(post)
            for post in self.posts.values()
            if post.user_id == user.user_id and post.timestamp >= since
        ]
        return httpx.Response(200, json={"data": items, "paging": {"cursors": {}}})

    @staticmethod
    def _post_body(post: Post) -> dict[str, object]:
        return {
            "id": post.id,
            "media_type": post.media_type,
            "permalink": f"https://www.threads.com/@synthetic.clinic/post/{post.id[-6:]}",
            "shortcode": post.id[-6:],
            # Threads' own timestamp format: no colon in the offset.
            "timestamp": post.timestamp.strftime("%Y-%m-%dT%H:%M:%S+0000"),
            "text": post.text,
        }


def advance_clock(start: datetime) -> tuple[Callable[[], datetime], Callable[[timedelta], None]]:
    """A controllable clock: (now, move_forward)."""
    current = [start]

    def now() -> datetime:
        return current[0]

    def move(by: timedelta) -> None:
        current[0] = current[0] + by

    return now, move
