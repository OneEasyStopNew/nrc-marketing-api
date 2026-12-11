"""A simulated X API v2 (NRC-71) behind httpx.MockTransport. No real network, ever.

It implements the endpoints app.services.x_api calls, with the documented shapes: the OAuth 2.0
token endpoint (code + PKCE verifier, refresh with rotation, HTTP Basic client auth), revoke,
/2/users/me, the simple media upload, POST /2/tweets, GET /2/tweets/{id} and a user's recent
posts. Failures are injected per operation. Ids and tokens are synthetic.
"""

import base64
import hashlib
import itertools
import json
from collections import deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Final
from urllib.parse import parse_qs

import httpx

CLIENT_ID: Final = "fake-x-client-id-0001"
CLIENT_SECRET: Final = "fake-x-client-secret"  # noqa: S105 (fake)
USER_ID: Final = "1700000000000000001"
USERNAME: Final = "synthetic_clinic"
CODE: Final = "good-code"
BASE: Final = "https://api.x.com"
ALL_SCOPES: Final = frozenset(
    {"tweet.read", "tweet.write", "users.read", "media.write", "offline.access"}
)

# A failure: an httpx exception to raise, a (status, json) answer, or ("apply", exception): the
# call is carried out but its answer is lost.
Failure = httpx.HTTPError | tuple[int, Mapping[str, object]] | tuple[str, httpx.HTTPError]


@dataclass
class Post:
    id: str
    user_id: str
    text: str
    media_ids: tuple[str, ...]
    created_at: datetime


@dataclass
class FakeX:
    user_id: str = USER_ID
    username: str = USERNAME
    name: str = "Synthetic Clinic"
    # What the person grants on X's consent screen.
    granted: frozenset[str] = ALL_SCOPES
    # Set from the authorization URL: the token call must carry the matching verifier.
    expected_challenge: str | None = None
    access_tokens: dict[str, str] = field(default_factory=dict)
    refresh_tokens: dict[str, str] = field(default_factory=dict)
    revoked: list[str] = field(default_factory=list)
    media: dict[str, bytes] = field(default_factory=dict)
    posts: dict[str, Post] = field(default_factory=dict)
    failures: dict[str, deque[Failure]] = field(default_factory=dict)
    calls: list[str] = field(default_factory=list)
    now: Callable[[], datetime] = field(default=lambda: datetime.now(UTC))
    _ids: itertools.count[int] = field(default_factory=lambda: itertools.count(1))

    def fail(self, operation: str, *failures: Failure) -> None:
        self.failures.setdefault(operation, deque()).extend(failures)

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    def issue_refresh_token(self) -> str:
        # A refresh token as if a login had already happened (for tests that seed an account).
        token = f"x-refresh-SECRET-{next(self._ids)}"
        self.refresh_tokens[token] = self.user_id
        return token

    # ---- dispatch

    def handle(self, request: httpx.Request) -> httpx.Response:
        operation = self._operation(request)
        self.calls.append(operation)
        pending = self.failures.get(operation)
        failure = pending.popleft() if pending else None
        if isinstance(failure, httpx.HTTPError):
            raise failure
        if isinstance(failure, tuple) and isinstance(failure[0], int):
            status, body = failure
            return httpx.Response(status, json=body)
        response = self._route(operation, request)
        if isinstance(failure, tuple) and isinstance(failure[1], httpx.HTTPError):
            # Done, but the answer never arrives.
            raise failure[1]
        return response

    @staticmethod
    def _operation(request: httpx.Request) -> str:
        path = request.url.path
        named = {
            "/2/oauth2/token": "token",
            "/2/oauth2/revoke": "revoke",
            "/2/users/me": "me",
            "/2/media/upload": "upload",
            "/2/tweets": "post",
        }
        if path in named:
            return named[path]
        if path.startswith("/2/tweets/"):
            return "get_post"
        if path.startswith("/2/users/") and path.endswith("/tweets"):
            return "recent"
        raise AssertionError(f"unexpected X call {request.method} {path}")

    def _route(self, operation: str, request: httpx.Request) -> httpx.Response:
        handlers: dict[str, Callable[[httpx.Request], httpx.Response]] = {
            "token": self._token,
            "revoke": self._revoke,
            "me": self._me,
            "upload": self._upload,
            "post": self._post,
            "get_post": self._get_post,
            "recent": self._recent,
        }
        return handlers[operation](request)

    # ---- OAuth

    @staticmethod
    def _oauth_error(error: str) -> httpx.Response:
        return httpx.Response(400, json={"error": error, "error_description": "Synthetic."})

    @staticmethod
    def _problem(status: int, title: str, detail: str) -> httpx.Response:
        return httpx.Response(
            status, json={"title": title, "detail": detail, "type": "about:blank", "status": status}
        )

    def _client_ok(self, request: httpx.Request) -> bool:
        expected = base64.b64encode(f"{CLIENT_ID}:{CLIENT_SECRET}".encode()).decode()
        header: str | None = request.headers.get("authorization")
        return header == f"Basic {expected}"

    def _form(self, request: httpx.Request) -> dict[str, str]:
        return {k: v[0] for k, v in parse_qs(request.content.decode()).items()}

    def _issue(self) -> httpx.Response:
        number = next(self._ids)
        access = f"x-access-SECRET-{number}"
        refresh = f"x-refresh-SECRET-{number}"
        self.access_tokens[access] = self.user_id
        self.refresh_tokens[refresh] = self.user_id
        body: dict[str, object] = {
            "token_type": "bearer",
            "expires_in": 7200,
            "access_token": access,
            "scope": " ".join(sorted(self.granted)),
        }
        if "offline.access" in self.granted:
            body["refresh_token"] = refresh
        return httpx.Response(200, json=body)

    def _token(self, request: httpx.Request) -> httpx.Response:
        if not self._client_ok(request):
            return self._oauth_error("unauthorized_client")
        form = self._form(request)
        if form.get("grant_type") == "authorization_code":
            verifier = form.get("code_verifier", "")
            digest = hashlib.sha256(verifier.encode()).digest()
            challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode()
            if form.get("code") != CODE or (
                self.expected_challenge is not None and challenge != self.expected_challenge
            ):
                return self._oauth_error("invalid_request")
            return self._issue()
        if form.get("grant_type") == "refresh_token":
            # Rotation: the old refresh token ends when it is used.
            if self.refresh_tokens.pop(form.get("refresh_token", ""), None) is None:
                return self._oauth_error("invalid_request")
            return self._issue()
        return self._oauth_error("unsupported_grant_type")

    def _revoke(self, request: httpx.Request) -> httpx.Response:
        if not self._client_ok(request):
            return self._oauth_error("unauthorized_client")
        token = self._form(request).get("token", "")
        self.refresh_tokens.pop(token, None)
        self.revoked.append(token)
        return httpx.Response(200, json={"revoked": True})

    # ---- API

    def _bearer(self, request: httpx.Request) -> str | None:
        token = request.headers.get("authorization", "").removeprefix("Bearer ")
        return self.access_tokens.get(token)

    def _unauthorized(self) -> httpx.Response:
        return self._problem(401, "Unauthorized", "Unauthorized")

    def _me(self, request: httpx.Request) -> httpx.Response:
        if self._bearer(request) is None:
            return self._unauthorized()
        return httpx.Response(
            200, json={"data": {"id": self.user_id, "username": self.username, "name": self.name}}
        )

    def _upload(self, request: httpx.Request) -> httpx.Response:
        if self._bearer(request) is None:
            return self._unauthorized()
        body = request.content
        if b'name="media_category"' not in body or b"tweet_image" not in body:
            return self._problem(400, "Invalid Request", "media_category is required")
        media_id = str(1880000000000000000 + next(self._ids))
        self.media[media_id] = body
        return httpx.Response(
            200,
            json={
                "data": {"id": media_id, "media_key": f"3_{media_id}", "expires_after_secs": 86400}
            },
        )

    def _post(self, request: httpx.Request) -> httpx.Response:
        user = self._bearer(request)
        if user is None:
            return self._unauthorized()
        payload = json.loads(request.content)
        text = payload["text"]
        media_ids = tuple(payload.get("media", {}).get("media_ids", []))
        if any(media_id not in self.media for media_id in media_ids):
            return self._problem(400, "Invalid Request", "Unknown media id")
        if any(post.text == text and post.user_id == user for post in self.posts.values()):
            return self._problem(
                403, "Forbidden", "You are not allowed to create a Tweet with duplicate content."
            )
        post_id = str(1990000000000000000 + next(self._ids))
        self.posts[post_id] = Post(post_id, user, text, media_ids, self.now())
        return httpx.Response(201, json={"data": {"id": post_id, "text": text}})

    def _shown(self, post: Post) -> dict[str, object]:
        # As X returns it: &, < and > escaped, and a t.co link to the media at the end.
        text = post.text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        if post.media_ids:
            text = f"{text} https://t.co/AbCdEf1234"
        return {"id": post.id, "text": text, "created_at": post.created_at.isoformat()}

    def _get_post(self, request: httpx.Request) -> httpx.Response:
        if self._bearer(request) is None:
            return self._unauthorized()
        post = self.posts.get(request.url.path.rsplit("/", 1)[-1])
        if post is None:
            return httpx.Response(200, json={"errors": [{"title": "Not Found Error"}]})
        return httpx.Response(200, json={"data": self._shown(post)})

    def _recent(self, request: httpx.Request) -> httpx.Response:
        if self._bearer(request) is None:
            return self._unauthorized()
        user_id = request.url.path.split("/")[3]
        since = datetime.fromisoformat(request.url.params["start_time"])
        found = [
            self._shown(post)
            for post in self.posts.values()
            if post.user_id == user_id and post.created_at >= since
        ]
        if not found:
            return httpx.Response(200, json={"meta": {"result_count": 0}})
        return httpx.Response(200, json={"data": found, "meta": {"result_count": len(found)}})
