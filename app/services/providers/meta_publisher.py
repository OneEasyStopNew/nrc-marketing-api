"""Publishing to a Facebook Page through the Graph API (NRC-14; multi-photo posts and Page Stories
NRC-32). Worker-side only.

Endpoints (Graph API, pinned by META_GRAPH_VERSION; docs checked 1 Dec 2026, current v27.0):
- text: POST /{page-id}/feed (message) -> {id: "<page>_<post>"}
  https://developers.facebook.com/docs/pages-api/posts
- single image: POST /{page-id}/photos (url, caption) -> {id: photo id, post_id}
  https://developers.facebook.com/docs/graph-api/reference/page/photos/
- short video (Page Reel): POST /{page-id}/video_reels upload_phase=start -> {video_id};
  POST rupload.facebook.com/video-upload/{version}/{video-id} with the hosted file_url;
  POST /{page-id}/video_reels upload_phase=finish, video_state=PUBLISHED -> {success, post_id};
  GET /{video-id}?fields=status for processing and publish status.
  https://developers.facebook.com/docs/video-api/guides/reels-publishing
- feed video (NRC-9): POST /{page-id}/videos file_url (a hosted file), description,
  published=true -> {id: video id}; GET /{video-id}?fields=status for processing.
  https://developers.facebook.com/docs/graph-api/reference/page/videos/
- confirmation: GET /{post-id}?fields=id,permalink_url,is_published
  https://developers.facebook.com/docs/graph-api/reference/post
- multi-photo post (NRC-32, docs checked 2 Dec 2026, reference v27.0): each photo POST
  /{page-id}/photos url, published=false -> {id} (unpublished; Meta deletes it after 24 h if no
  post uses it); then POST /{page-id}/feed message, attached_media[n]={"media_fbid": id}
  -> {id: post id}. https://developers.facebook.com/docs/graph-api/reference/page/photos/
- Page Story (NRC-32): photo: an unpublished photo as above, then POST /{page-id}/photo_stories
  photo_id -> {success, post_id}; video: POST /{page-id}/video_stories upload_phase=start ->
  {video_id, upload_url}, the hosted file_url to rupload (as for Reels), then upload_phase=finish,
  video_id -> {success, post_id}. GET /{page-id}/stories lists post_id, status (PUBLISHED or
  ARCHIVED), media_id and url. https://developers.facebook.com/docs/page-stories-api

The Graph API has no idempotency key for Page posts. So the adapter separates three outcomes:
the request certainly did not create anything (MetaPublishError, safe to retry or to fail),
Meta may have created it (MetaOutcomeUnknownError: never resent, reconciled by recorded ids or
by a person), or it was accepted (a receipt with Meta's ids). Tokens travel in the
Authorization header with an appsecret_proof; no token, URL or Meta message body is logged.
"""

import hashlib
import hmac
import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Final, Protocol

import httpx
from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationError

from app.models.publications import GRAPH_ID_PATTERN as GRAPH_ID

RUPLOAD_BASE_URL: Final = "https://rupload.facebook.com"
_TRACE_HEADER: Final = "x-fb-trace-id"
# Meta error codes (https://developers.facebook.com/docs/graph-api/guides/error-handling).
_TOKEN_CODES: Final = frozenset({102, 190})
_THROTTLE_CODES: Final = frozenset({4, 17, 32, 368, 613, 80001})
# Unknown error / service temporarily unavailable: Meta may still have acted on a create.
AMBIGUOUS_CODES: Final = frozenset({1, 2})
_PERMISSION_CODES: Final = frozenset({10, *range(200, 300)})


class FailureKind(StrEnum):
    # Meta refused the request: nothing was published and resending the same will not help.
    REJECTED = "REJECTED"
    # Not accepted (connect failure, or Meta asked to retry): safe to send again later.
    RETRYABLE = "RETRYABLE"
    # Rate limited for the app, the Page or the user: back off this account.
    THROTTLED = "THROTTLED"
    # The Page token no longer works: the account must be checked or reconnected.
    TOKEN_INVALID = "TOKEN_INVALID"  # noqa: S105  failure kind, not a credential
    # The token lacks a permission or the person lost the Page task.
    PERMISSION = "PERMISSION"


class MetaPublishError(Exception):
    # Meta did not create anything for this request. message is safe to store (no token).

    def __init__(
        self,
        kind: FailureKind,
        message: str,
        *,
        code: int | None = None,
        subcode: int | None = None,
        trace_id: str | None = None,
    ) -> None:
        super().__init__(message)
        self.kind = kind
        self.message = message
        self.code = code
        self.subcode = subcode
        self.trace_id = trace_id


class MetaOutcomeUnknownError(Exception):
    # The request was sent but no reliable answer came back: Meta may have published it.

    def __init__(self, message: str, *, trace_id: str | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.trace_id = trace_id


@dataclass(frozen=True, slots=True)
class PostReceipt:
    # Ids Meta returned for an accepted request; post_id may be absent for a reel or a feed video.
    post_id: str | None
    media_id: str | None
    trace_id: str | None


@dataclass(frozen=True, slots=True)
class PostStatus:
    is_published: bool
    permalink_url: str | None
    trace_id: str | None


class ReelPhase(StrEnum):
    # Uploaded; Meta is processing it, or publishing it if the finish step reached Meta.
    IN_PROGRESS = "IN_PROGRESS"
    PUBLISHED = "PUBLISHED"
    # Meta reported an error while uploading, processing or publishing.
    FAILED = "FAILED"
    # The file never finished uploading, so it cannot have been published.
    UPLOAD_INCOMPLETE = "UPLOAD_INCOMPLETE"


@dataclass(frozen=True, slots=True)
class ReelStatus:
    phase: ReelPhase
    trace_id: str | None


class MetaPublisher(Protocol):
    # What the dispatch handler needs from Meta. Implementations: HttpMetaPublisher (live),
    # SimulatedMetaPublisher (local and demo), and the scripted fake in the tests.

    @property
    def simulated(self) -> bool: ...

    async def publish_text(self, page_id: str, token: SecretStr, message: str) -> PostReceipt: ...

    async def publish_photo(
        self, page_id: str, token: SecretStr, image_url: str, caption: str | None
    ) -> PostReceipt: ...

    async def start_reel(self, page_id: str, token: SecretStr) -> str: ...

    async def upload_reel(self, video_id: str, token: SecretStr, file_url: str) -> None: ...

    async def finish_reel(
        self, page_id: str, token: SecretStr, video_id: str, description: str | None
    ) -> PostReceipt: ...

    async def reel_status(self, video_id: str, token: SecretStr) -> ReelStatus: ...

    # NRC-9: a feed video (content type video) through the Page videos endpoint.
    async def publish_video(
        self, page_id: str, token: SecretStr, file_url: str, description: str | None
    ) -> PostReceipt: ...

    async def video_status(self, video_id: str, token: SecretStr) -> ReelStatus: ...

    async def post_status(self, post_id: str, token: SecretStr) -> PostStatus: ...

    # NRC-32: multi-photo posts and Page Stories.
    async def upload_unpublished_photo(
        self, page_id: str, token: SecretStr, image_url: str
    ) -> str: ...

    async def publish_multi_photo(
        self, page_id: str, token: SecretStr, photo_ids: Sequence[str], message: str | None
    ) -> PostReceipt: ...

    async def publish_photo_story(
        self, page_id: str, token: SecretStr, photo_id: str
    ) -> PostReceipt: ...

    async def start_video_story(self, page_id: str, token: SecretStr) -> str: ...

    async def finish_video_story(
        self, page_id: str, token: SecretStr, video_id: str
    ) -> PostReceipt: ...

    async def story_status(
        self, page_id: str, token: SecretStr, *, post_id: str | None, media_id: str | None
    ) -> PostStatus: ...


class GraphModel(BaseModel):
    # Meta adds fields over time; keep what we read, ignore the rest.
    model_config = ConfigDict(extra="ignore")


class ErrorDetails(GraphModel):
    message: str = ""
    code: int | None = None
    error_subcode: int | None = None
    is_transient: bool = False


class _ErrorBody(GraphModel):
    error: ErrorDetails | None = None


class _FeedBody(GraphModel):
    id: str = Field(pattern=GRAPH_ID)


class _PhotoBody(GraphModel):
    id: str = Field(pattern=GRAPH_ID)
    post_id: str = Field(pattern=GRAPH_ID)


class _ReelStartBody(GraphModel):
    video_id: str = Field(pattern=GRAPH_ID)


class _SuccessBody(GraphModel):
    success: bool = False
    post_id: str | None = Field(default=None, pattern=GRAPH_ID)


class _Phase(GraphModel):
    status: str | None = None
    publish_status: str | None = None


class _VideoStatus(GraphModel):
    video_status: str | None = None
    uploading_phase: _Phase = _Phase()
    processing_phase: _Phase = _Phase()
    publishing_phase: _Phase = _Phase()


class _VideoBody(GraphModel):
    status: _VideoStatus = _VideoStatus()


class _PostBody(GraphModel):
    id: str = Field(pattern=GRAPH_ID)
    permalink_url: str | None = Field(default=None, max_length=2048)
    is_published: bool = False


class _PhotoIdBody(GraphModel):
    id: str = Field(pattern=GRAPH_ID)


class _Story(GraphModel):
    # Other Stories of the Page are listed too: read loosely, compare with our ids only.
    post_id: str | None = Field(default=None, max_length=256)
    media_id: str | None = Field(default=None, max_length=256)
    status: str | None = Field(default=None, max_length=64)
    url: str | None = Field(default=None, max_length=2048)


class _StoriesBody(GraphModel):
    data: list[_Story] = Field(default_factory=list, max_length=1000)


_FAILED_VIDEO: Final = frozenset({"error", "upload_failed", "expired"})
# Page Story status values that mean it went live (archived Stories were live first).
_STORY_LIVE: Final = frozenset({"PUBLISHED", "ARCHIVED"})
# The reels guide shows "complete"; accept the longer spelling too.
_UPLOADED: Final = frozenset({"complete", "completed"})


def reel_phase(status: _VideoStatus) -> ReelPhase:
    phases = (status.uploading_phase, status.processing_phase, status.publishing_phase)
    if status.video_status in _FAILED_VIDEO or any(p.status == "error" for p in phases):
        return ReelPhase.FAILED
    if status.publishing_phase.publish_status == "published":
        return ReelPhase.PUBLISHED
    if status.uploading_phase.status not in _UPLOADED:
        return ReelPhase.UPLOAD_INCOMPLETE
    return ReelPhase.IN_PROGRESS


def video_phase(status: _VideoStatus) -> ReelPhase:
    # A feed video has no upload or publish phases of its own to read: failed when Meta says so,
    # published when video_status is ready (it is sent published=true), else still processing.
    # shortcut: "ready" is the documented Video status value, unchecked against a live Page; a
    # different value only leaves the post PROCESSING until a person resolves it.
    phases = (status.uploading_phase, status.processing_phase, status.publishing_phase)
    if status.video_status in _FAILED_VIDEO or any(p.status == "error" for p in phases):
        return ReelPhase.FAILED
    if status.video_status == "ready":
        return ReelPhase.PUBLISHED
    return ReelPhase.IN_PROGRESS


def classify(details: ErrorDetails) -> FailureKind:
    if details.code in _TOKEN_CODES:
        return FailureKind.TOKEN_INVALID
    if details.code in _PERMISSION_CODES:
        return FailureKind.PERMISSION
    if details.code in _THROTTLE_CODES:
        return FailureKind.THROTTLED
    if details.is_transient:
        return FailureKind.RETRYABLE
    return FailureKind.REJECTED


class GraphCaller:
    # One Graph API call with the outcome rules above; shared by the Facebook Page and the
    # Instagram adapters. Uses the worker's shared httpx client, whose timeout bounds every call.

    def __init__(
        self,
        http: httpx.AsyncClient,
        *,
        graph_base_url: str,
        version: str,
        app_secret: SecretStr,
        submit_timeout: float | None = None,
    ) -> None:
        self._http = http
        # Creates and uploads wait longer than lookups: Meta fetches and processes the media
        # before it answers, and a timeout after sending is an unknown outcome. Connecting keeps
        # the client's short timeout, so an unreachable Meta is still a quick, safe retry.
        self._submit_timeout = (
            http.timeout
            if submit_timeout is None
            else httpx.Timeout(submit_timeout, connect=http.timeout.connect)
        )
        self.version = version
        self.base = f"{graph_base_url.rstrip('/')}/{version}"
        self._app_secret = app_secret

    def _proof(self, token: SecretStr) -> str:
        # appsecret_proof: a stolen token alone cannot call the API as this app.
        secret = self._app_secret.get_secret_value().encode()
        return hmac.new(secret, token.get_secret_value().encode(), hashlib.sha256).hexdigest()

    async def call(
        self,
        method: str,
        url: str,
        token: SecretStr,
        *,
        creates: bool,
        params: dict[str, str] | None = None,
        data: dict[str, str] | None = None,
        headers: dict[str, str] | None = None,
        classifier: Callable[[ErrorDetails], FailureKind] = classify,
        messages: Mapping[int, str] | None = None,
        ambiguous_codes: frozenset[int] = AMBIGUOUS_CODES,
    ) -> tuple[dict[str, Any], str | None]:
        """One Graph call. `creates`: the request can publish something, so a lost answer is
        an unknown outcome rather than a retryable error. `classifier` sorts Meta's error,
        `messages` replaces Meta's text for known error subcodes, `ambiguous_codes` are error
        codes after which a create may still have happened."""
        request_headers = {"Authorization": f"Bearer {token.get_secret_value()}", **(headers or {})}
        query = {**(params or {}), "appsecret_proof": self._proof(token)}
        try:
            response = await self._http.request(
                method,
                url,
                params=query,
                data=data,
                headers=request_headers,
                timeout=self._submit_timeout if method == "POST" else self._http.timeout,
            )
        except httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout:
            # Nothing reached Meta.
            raise MetaPublishError(FailureKind.RETRYABLE, "Meta could not be reached.") from None
        except httpx.TransportError as exc:
            # Sent, then the connection failed or timed out: Meta may have acted on it.
            message = f"No answer from Meta ({type(exc).__name__})."
            if creates:
                raise MetaOutcomeUnknownError(message) from None
            raise MetaPublishError(FailureKind.RETRYABLE, message) from None
        trace_id = response.headers.get(_TRACE_HEADER)
        try:
            body = response.json()
        except ValueError:
            body = None
        if not isinstance(body, dict):
            message = f"Meta answered {response.status_code} without a JSON object."
            if creates and (response.is_success or response.is_server_error):
                raise MetaOutcomeUnknownError(message, trace_id=trace_id)
            raise MetaPublishError(FailureKind.RETRYABLE, message, trace_id=trace_id)
        error = parse_body(_ErrorBody, body, trace_id).error
        if error is not None or response.is_error:
            details = error or ErrorDetails()
            known = (
                None
                if details.error_subcode is None
                else (messages or {}).get(details.error_subcode)
            )
            message = (known or details.message or f"Meta answered {response.status_code}")[:300]
            if creates and (response.is_server_error or details.code in ambiguous_codes):
                raise MetaOutcomeUnknownError(message, trace_id=trace_id)
            kind = classifier(details)
            if response.is_server_error and kind is FailureKind.REJECTED:
                kind = FailureKind.RETRYABLE
            raise MetaPublishError(
                kind,
                message,
                code=details.code,
                subcode=details.error_subcode,
                trace_id=trace_id,
            )
        return body, trace_id


class HttpMetaPublisher:
    # The live Facebook Page adapter.

    def __init__(
        self,
        http: httpx.AsyncClient,
        *,
        graph_base_url: str,
        version: str,
        app_secret: SecretStr,
        rupload_base_url: str = RUPLOAD_BASE_URL,
        submit_timeout: float | None = None,
    ) -> None:
        self._graph = GraphCaller(
            http,
            graph_base_url=graph_base_url,
            version=version,
            app_secret=app_secret,
            submit_timeout=submit_timeout,
        )
        self._version = version
        self._base = self._graph.base
        self._rupload = rupload_base_url.rstrip("/")
        self._call = self._graph.call

    @property
    def simulated(self) -> bool:
        return False

    async def publish_text(self, page_id: str, token: SecretStr, message: str) -> PostReceipt:
        body, trace = await self._call(
            "POST",
            f"{self._base}/{page_id}/feed",
            token,
            creates=True,
            data={"message": message, "published": "true"},
        )
        post = parse_accepted(_FeedBody, body, trace)
        return PostReceipt(post_id=post.id, media_id=None, trace_id=trace)

    async def publish_photo(
        self, page_id: str, token: SecretStr, image_url: str, caption: str | None
    ) -> PostReceipt:
        data = {"url": image_url, "published": "true"}
        if caption:
            data["caption"] = caption
        body, trace = await self._call(
            "POST", f"{self._base}/{page_id}/photos", token, creates=True, data=data
        )
        photo = parse_accepted(_PhotoBody, body, trace)
        return PostReceipt(post_id=photo.post_id, media_id=photo.id, trace_id=trace)

    async def start_reel(self, page_id: str, token: SecretStr) -> str:
        # Creates only an empty upload session: nothing is visible until finish.
        body, trace = await self._call(
            "POST",
            f"{self._base}/{page_id}/video_reels",
            token,
            creates=False,
            data={"upload_phase": "start"},
        )
        return parse_body(_ReelStartBody, body, trace).video_id

    async def upload_reel(self, video_id: str, token: SecretStr, file_url: str) -> None:
        body, trace = await self._call(
            "POST",
            f"{self._rupload}/video-upload/{self._version}/{video_id}",
            token,
            creates=False,
            # The reels guide authenticates rupload with the OAuth scheme.
            headers={"Authorization": f"OAuth {token.get_secret_value()}", "file_url": file_url},
        )
        if not parse_body(_SuccessBody, body, trace).success:
            raise MetaPublishError(
                FailureKind.RETRYABLE, "Meta did not confirm the upload.", trace_id=trace
            )

    async def finish_reel(
        self, page_id: str, token: SecretStr, video_id: str, description: str | None
    ) -> PostReceipt:
        data = {"upload_phase": "finish", "video_id": video_id, "video_state": "PUBLISHED"}
        if description:
            data["description"] = description
        body, trace = await self._call(
            "POST", f"{self._base}/{page_id}/video_reels", token, creates=True, data=data
        )
        finished = parse_accepted(_SuccessBody, body, trace)
        if not finished.success:
            raise MetaOutcomeUnknownError("Meta did not confirm the reel.", trace_id=trace)
        return PostReceipt(post_id=finished.post_id, media_id=video_id, trace_id=trace)

    async def reel_status(self, video_id: str, token: SecretStr) -> ReelStatus:
        body, trace = await self._call(
            "GET", f"{self._base}/{video_id}", token, creates=False, params={"fields": "status"}
        )
        return ReelStatus(
            phase=reel_phase(parse_body(_VideoBody, body, trace).status), trace_id=trace
        )

    async def publish_video(
        self, page_id: str, token: SecretStr, file_url: str, description: str | None
    ) -> PostReceipt:
        # Meta fetches the hosted file itself; the answer is the video id, which is also what
        # video_status and a lost answer are looked up by (no post id is returned).
        data = {"file_url": file_url, "published": "true"}
        if description:
            data["description"] = description
        body, trace = await self._call(
            "POST", f"{self._base}/{page_id}/videos", token, creates=True, data=data
        )
        video = parse_accepted(_PhotoIdBody, body, trace)
        return PostReceipt(post_id=None, media_id=video.id, trace_id=trace)

    async def video_status(self, video_id: str, token: SecretStr) -> ReelStatus:
        body, trace = await self._call(
            "GET", f"{self._base}/{video_id}", token, creates=False, params={"fields": "status"}
        )
        return ReelStatus(
            phase=video_phase(parse_body(_VideoBody, body, trace).status), trace_id=trace
        )

    async def post_status(self, post_id: str, token: SecretStr) -> PostStatus:
        body, trace = await self._call(
            "GET",
            f"{self._base}/{post_id}",
            token,
            creates=False,
            params={"fields": "id,permalink_url,is_published"},
        )
        post = parse_body(_PostBody, body, trace)
        return PostStatus(
            is_published=post.is_published, permalink_url=post.permalink_url, trace_id=trace
        )

    async def upload_unpublished_photo(self, page_id: str, token: SecretStr, image_url: str) -> str:
        # Upload a photo nobody sees until a post or Story uses it; returns its id.
        # Not visible: a lost answer leaves at most an unused photo that Meta deletes in 24 h.
        body, trace = await self._call(
            "POST",
            f"{self._base}/{page_id}/photos",
            token,
            creates=False,
            data={"url": image_url, "published": "false"},
        )
        return parse_body(_PhotoIdBody, body, trace).id

    async def publish_multi_photo(
        self, page_id: str, token: SecretStr, photo_ids: Sequence[str], message: str | None
    ) -> PostReceipt:
        data = {
            f"attached_media[{index}]": json.dumps({"media_fbid": photo_id}, allow_nan=False)
            for index, photo_id in enumerate(photo_ids)
        }
        data["published"] = "true"
        if message:
            data["message"] = message
        body, trace = await self._call(
            "POST", f"{self._base}/{page_id}/feed", token, creates=True, data=data
        )
        post = parse_accepted(_FeedBody, body, trace)
        return PostReceipt(post_id=post.id, media_id=None, trace_id=trace)

    async def publish_photo_story(
        self, page_id: str, token: SecretStr, photo_id: str
    ) -> PostReceipt:
        body, trace = await self._call(
            "POST",
            f"{self._base}/{page_id}/photo_stories",
            token,
            creates=True,
            data={"photo_id": photo_id},
        )
        return _story_receipt(parse_accepted(_SuccessBody, body, trace), photo_id, trace)

    async def start_video_story(self, page_id: str, token: SecretStr) -> str:
        # An empty upload session, like a Reel's start: nothing is visible until finish. The
        # file goes up through upload_reel (the same rupload endpoint), never to a URL Meta
        # returns, so the token is only ever sent to rupload.facebook.com.
        body, trace = await self._call(
            "POST",
            f"{self._base}/{page_id}/video_stories",
            token,
            creates=False,
            data={"upload_phase": "start"},
        )
        return parse_body(_ReelStartBody, body, trace).video_id

    async def finish_video_story(
        self, page_id: str, token: SecretStr, video_id: str
    ) -> PostReceipt:
        body, trace = await self._call(
            "POST",
            f"{self._base}/{page_id}/video_stories",
            token,
            creates=True,
            data={"upload_phase": "finish", "video_id": video_id},
        )
        return _story_receipt(parse_accepted(_SuccessBody, body, trace), video_id, trace)

    async def story_status(
        self, page_id: str, token: SecretStr, *, post_id: str | None, media_id: str | None
    ) -> PostStatus:
        # Whether the Page lists this Story (by post id, or by its photo or video id).
        body, trace = await self._call(
            "GET", f"{self._base}/{page_id}/stories", token, creates=False
        )
        for story in parse_body(_StoriesBody, body, trace).data:
            ours = (post_id is not None and story.post_id == post_id) or (
                media_id is not None and story.media_id == media_id
            )
            if ours and (story.status or "").upper() in _STORY_LIVE:
                return PostStatus(is_published=True, permalink_url=story.url, trace_id=trace)
        return PostStatus(is_published=False, permalink_url=None, trace_id=trace)


def _story_receipt(finished: _SuccessBody, media_id: str, trace: str | None) -> PostReceipt:
    if not finished.success:
        raise MetaOutcomeUnknownError("Meta did not confirm the Story.", trace_id=trace)
    return PostReceipt(post_id=finished.post_id, media_id=media_id, trace_id=trace)


def parse_body[M: GraphModel](model: type[M], body: dict[str, Any], trace_id: str | None) -> M:
    try:
        return model.model_validate(body)
    except ValidationError:
        # The validation error can echo input values; keep only the shape's name.
        raise MetaPublishError(
            FailureKind.RETRYABLE,
            f"Meta answered with an unexpected {model.__name__}.",
            trace_id=trace_id,
        ) from None


def parse_accepted[M: GraphModel](model: type[M], body: dict[str, Any], trace_id: str | None) -> M:
    # A create that answered 200 but with an unreadable body may still have published.
    try:
        return model.model_validate(body)
    except ValidationError:
        raise MetaOutcomeUnknownError(
            f"Meta answered with an unexpected {model.__name__}.", trace_id=trace_id
        ) from None
