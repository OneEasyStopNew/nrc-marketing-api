"""Publishing one approved post to LinkedIn (NRC-36): the step machine the scheduler drives.

The publication scheduler (NRC-14) owns timing, retries across restarts, the publication record
and the publish gate (app/services/dispatch_gate.py). Right before dispatch it calls
``publish_target()`` (the account is checked with LinkedIn again), then
``LinkedInPublisher.advance()`` and stores the returned ``progress``
(``progress.model_dump(mode="json")``) before it calls again. Each call makes at most one
LinkedIn write, so every LinkedIn identifier (image/video URN, part ETags, post URN) is stored
before the next stage starts:

    image or video upload (initialize -> PUT file or one PUT per 4 MB part -> finalize video)
    -> wait until every asset is AVAILABLE -> arm -> POST /rest/posts -> PUBLISHED

Why this cannot publish twice:
- The post is created only from an armed progress (``submit_requested_at`` stored first). A
  progress that is still armed after ``ARM_WINDOW`` came back from a crash or a lost answer:
  it is reconciled (the Page's newest posts are read) before anything is sent.
- A lost answer to the create call (timeout after sending, 5xx, 409, or no post id) returns
  UNKNOWN and is reconciled the same way. Member posts cannot be read back (r_member_social is
  closed), so an unclear member submit stays UNKNOWN with ``needs_operator``; it is never sent
  again automatically.
- Uploads are safe to repeat: an uploaded asset no post uses is never visible.

Approved content is bound by ``LinkedInPost.fingerprint()``. A progress started for one
fingerprint refuses any other post; the text is sent as approved (only escaped for LinkedIn's
"little" format), never shortened.
"""

import hashlib
import json
import logging
import re
import secrets
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Final, Protocol
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, SecretStr
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.crypto import TokenDecryptError
from app.core.errors import AccountNotPublishableError, DependencyUnavailableError, NotFoundError
from app.models import ChannelAccount
from app.models.channel_accounts import AccountChannel, AccountState
from app.schemas.channel_capabilities import ContentType
from app.schemas.linkedin import LinkedInAccountKind
from app.services.channel_accounts import PUBLISHABLE
from app.services.channel_capabilities import format_rule
from app.services.channel_capabilities.linkedin import (
    IMAGE_TYPES,
    MAX_IMAGE_PIXELS,
    MULTI_IMAGE_MAX,
    MULTI_IMAGE_MIN,
    RECORD,
    VIDEO_MAX_BYTES,
    VIDEO_MAX_SECONDS,
    VIDEO_MIN_BYTES,
    VIDEO_MIN_SECONDS,
    VIDEO_TYPES,
)
from app.services.linkedin_accounts import (
    AccessLostError,
    LinkedInConfig,
    StoredTokens,
    account_context,
    account_kind,
    best_role,
    derive_state,
    fresh_tokens,
    mark_lost,
    organization_id,
    required_missing,
)
from app.services.linkedin_api import (
    LinkedInApi,
    LinkedInError,
    MediaStatus,
    MediaUpload,
    PostRecord,
    UploadExpiredError,
    VideoPart,
    VideoUpload,
)

logger = logging.getLogger(__name__)

ALT_TEXT_MAX_CHARS: Final = 4086
# A bound on what this API accepts, not a LinkedIn limit (LinkedIn does not state one).
TEXT_MAX_CHARS: Final = 10_000
VIDEO_TITLE_MAX_CHARS: Final = 400
# Timing. These deadlines are UTC wall time on purpose: they live in the stored progress and are
# checked by whichever worker resumes it, so a process-local monotonic clock cannot carry them.
FIRST_CHECK_AFTER: Final = timedelta(seconds=10)
POLL_INTERVAL: Final = timedelta(seconds=30)
MAX_IMAGE_PROCESSING: Final = timedelta(minutes=10)
MAX_VIDEO_PROCESSING: Final = timedelta(minutes=60)
# Member tokens cannot read assets back; give LinkedIn this long before posting them.
MEMBER_MEDIA_SETTLE: Final = timedelta(seconds=60)
# An armed submit older than this was interrupted: reconcile before sending. The scheduler's
# lease must be longer than this (NRC-14).
ARM_WINDOW: Final = timedelta(minutes=2)
# Bounded retries (PY-133).
MAX_TRANSIENT_FAILURES: Final = 5
MAX_RESTARTS: Final = 2
MAX_RECONCILES: Final = 6
RETRY_BASE: Final = timedelta(seconds=30)
RETRY_CAP: Final = timedelta(minutes=15)
# LinkedIn's limits are per 24 hours and a 429 may carry no Retry-After.
THROTTLE_RETRY: Final = timedelta(minutes=30)
RECONCILE_RETRY: Final = timedelta(minutes=5)
# LinkedIn's createdAt and our clock can differ a little.
RECONCILE_SLACK: Final = timedelta(minutes=2)
RECONCILE_WINDOW: Final = 50

# LinkedIn's "little" text format reserves these; each must be backslash-escaped.
_RESERVED: Final = frozenset("|{}@[]()<>#\\*_~")
# A hashtag LinkedIn renders: "#" then letters or digits. Kept as is; other "#" are escaped.
_HASHTAG: Final = re.compile(r"#[^\W_]+")
# LinkedIn returns hashtags as {hashtag|\#|tag}; the sign may also be FULLWIDTH NUMBER SIGN.
_FULLWIDTH_HASH: Final = chr(0xFF03)
_HASHTAG_TEMPLATE: Final = re.compile(r"\{hashtag\|\\?[#" + _FULLWIDTH_HASH + r"]\|([^}]*)\}")
_ESCAPED: Final = re.compile(r"\\(.)", re.DOTALL)
_BUILT_TYPES: Final = frozenset(
    {ContentType.TEXT, ContentType.IMAGE, ContentType.MULTI_IMAGE, ContentType.VIDEO}
)


def escape_commentary(text: str) -> str:
    """Escape LinkedIn's reserved characters, keeping "#word" hashtags as hashtags."""
    parts: list[str] = []
    position = 0
    for match in _HASHTAG.finditer(text):
        parts.append(_escape(text[position : match.start()]))
        parts.append(match.group())
        position = match.end()
    parts.append(_escape(text[position:]))
    return "".join(parts)


def _escape(text: str) -> str:
    return "".join(f"\\{char}" if char in _RESERVED else char for char in text)


def plain_commentary(little: str) -> str:
    """LinkedIn's stored commentary back to plain text, for comparing posts."""
    text = _HASHTAG_TEMPLATE.sub(lambda match: f"#{match.group(1)}", little)
    return _ESCAPED.sub(lambda match: match.group(1), text)


class LinkedInMediaKind(StrEnum):
    IMAGE = "IMAGE"
    VIDEO = "VIDEO"


class LinkedInMedia(BaseModel):
    """One approved image or video. Its bytes come from the scheduler's MediaReader."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: LinkedInMediaKind
    # Stable identity of the approved media (e.g. asset id and SHA-256). Part of the fingerprint.
    media_ref: str = Field(min_length=1, max_length=200)
    mime_type: str = Field(max_length=100)
    size_bytes: int = Field(gt=0, le=5_000_000_000)
    width: int | None = Field(default=None, gt=0)
    height: int | None = Field(default=None, gt=0)
    duration_seconds: int | None = Field(default=None, ge=0)
    alt_text: str | None = Field(default=None, max_length=ALT_TEXT_MAX_CHARS)


class LinkedInPost(BaseModel):
    """The exact content to publish. The scheduler builds it from the approved creative."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    content_type: ContentType
    text: str = Field(default="", max_length=TEXT_MAX_CHARS)
    media: tuple[LinkedInMedia, ...] = Field(default=(), max_length=MULTI_IMAGE_MAX)
    title: str | None = Field(default=None, max_length=VIDEO_TITLE_MAX_CHARS)

    def fingerprint(self) -> str:
        """SHA-256 of what was approved."""
        canonical = json.dumps(
            self.model_dump(mode="json"), sort_keys=True, ensure_ascii=False, allow_nan=False
        )
        return hashlib.sha256(canonical.encode()).hexdigest()


def check_post(post: LinkedInPost) -> list[str]:
    """What stops this post from being published to LinkedIn; empty when nothing does.

    Run it after any channel adaptation and again right before dispatch. Codes:
    CONTENT_TYPE_NOT_BUILT, TEXT_REQUIRED, MEDIA_COUNT, MEDIA_KIND, MEDIA_TYPE, IMAGE_TOO_LARGE,
    VIDEO_SIZE, VIDEO_DURATION.
    """
    rule = format_rule(RECORD, post.content_type)
    if post.content_type not in _BUILT_TYPES or rule is None or not rule.enabled:
        return ["CONTENT_TYPE_NOT_BUILT"]
    problems: list[str] = []
    if post.content_type is ContentType.TEXT and not post.text.strip():
        problems.append("TEXT_REQUIRED")
    wanted = {
        ContentType.TEXT: (0, 0, None),
        ContentType.IMAGE: (1, 1, LinkedInMediaKind.IMAGE),
        ContentType.MULTI_IMAGE: (MULTI_IMAGE_MIN, MULTI_IMAGE_MAX, LinkedInMediaKind.IMAGE),
        ContentType.VIDEO: (1, 1, LinkedInMediaKind.VIDEO),
    }[post.content_type]
    low, high, kind = wanted
    if not low <= len(post.media) <= high:
        problems.append("MEDIA_COUNT")
    for item in post.media:
        if item.kind is not kind:
            problems.append("MEDIA_KIND")
        problems.extend(_media_problems(item))
    return sorted(set(problems))


def _media_problems(item: LinkedInMedia) -> list[str]:
    if item.kind is LinkedInMediaKind.IMAGE:
        problems = [] if item.mime_type in IMAGE_TYPES else ["MEDIA_TYPE"]
        if item.width and item.height and item.width * item.height >= MAX_IMAGE_PIXELS:
            problems.append("IMAGE_TOO_LARGE")
        return problems
    problems = [] if item.mime_type in VIDEO_TYPES else ["MEDIA_TYPE"]
    if not VIDEO_MIN_BYTES <= item.size_bytes <= VIDEO_MAX_BYTES:
        problems.append("VIDEO_SIZE")
    if item.duration_seconds is not None and not (
        VIDEO_MIN_SECONDS <= item.duration_seconds <= VIDEO_MAX_SECONDS
    ):
        problems.append("VIDEO_DURATION")
    return problems


def build_post_body(
    author: str, post: LinkedInPost, media_urns: Sequence[str]
) -> dict[str, object]:
    """The Posts API body for an organic post (sources in app/services/linkedin_api.py)."""
    body: dict[str, object] = {
        "author": author,
        "commentary": escape_commentary(post.text),
        "visibility": "PUBLIC",
        "distribution": {
            "feedDistribution": "MAIN_FEED",
            "targetEntities": [],
            "thirdPartyDistributionChannels": [],
        },
        "lifecycleState": "PUBLISHED",
        "isReshareDisabledByAuthor": False,
    }
    items: list[dict[str, object]] = []
    for item, urn in zip(post.media, media_urns, strict=True):
        entry: dict[str, object] = {"id": urn}
        if item.alt_text:
            entry["altText"] = item.alt_text
        items.append(entry)
    if post.content_type is ContentType.MULTI_IMAGE:
        body["content"] = {"multiImage": {"images": items}}
    elif post.content_type is ContentType.VIDEO and post.title:
        body["content"] = {"media": {**items[0], "title": post.title}}
    elif items:
        body["content"] = {"media": items[0]}
    return body


class MediaReader(Protocol):
    """Reads approved media bytes (e.g. from the media bucket). Supplied by the scheduler."""

    async def read(self, media: LinkedInMedia, first_byte: int, last_byte: int) -> bytes:
        """Bytes first_byte..last_byte (inclusive) of the file."""
        ...


# ---- progress


class PublishStage(StrEnum):
    NOT_STARTED = "not_started"
    UPLOADING = "uploading"
    PROCESSING = "processing"
    SUBMITTING = "submitting"
    RECONCILING = "reconciling"
    PUBLISHED = "published"
    FAILED = "failed"


class StepOutcome(StrEnum):
    # Call advance() again now.
    CONTINUE = "CONTINUE"
    # LinkedIn is processing media: call again after retry_after.
    WAIT = "WAIT"
    # Nothing was published; a transient failure or throttling. Call again after retry_after.
    RETRY_LATER = "RETRY_LATER"
    # The post may already be live. Call again after retry_after to reconcile; never start a new
    # publication for it. error_code needs_operator: a person has to look.
    UNKNOWN = "UNKNOWN"
    PUBLISHED = "PUBLISHED"
    FAILED = "FAILED"


class PartState(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    first_byte: int = Field(ge=0)
    last_byte: int = Field(ge=0)
    # Signed upload link from LinkedIn (no token); valid until the upload's expires_at.
    upload_url: str = Field(repr=False)


class MediaProgress(BaseModel):
    """One asset's upload. Stored before its bytes are sent."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    urn: str = Field(pattern=r"^urn:li:(image|video):[A-Za-z0-9_-]{1,128}$")
    expires_at: AwareDatetime | None = None
    upload_url: str | None = Field(default=None, repr=False)
    upload_token: str | None = Field(default=None, repr=False)
    parts: tuple[PartState, ...] = ()
    part_ids: tuple[str, ...] = ()
    uploaded: bool = False

    @property
    def is_video(self) -> bool:
        return self.urn.startswith("urn:li:video:")


class LinkedInPublishProgress(BaseModel):
    """Everything advance() needs to resume after a restart. Store it after every call."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    stage: PublishStage = PublishStage.NOT_STARTED
    content_fingerprint: str | None = None
    media: tuple[MediaProgress, ...] = ()
    uploads_done_at: AwareDatetime | None = None
    # Stored before the create call: a worker that dies inside it comes back knowing the post
    # may be live.
    submit_requested_at: AwareDatetime | None = None
    post_urn: str | None = None
    published_at: AwareDatetime | None = None
    transient_failures: int = 0
    restarts: int = 0
    reconciles: int = 0
    error_code: str | None = None


@dataclass(frozen=True, slots=True)
class LinkedInPublishTarget:
    """A LinkedIn account checked as publishable right now (see publish_target())."""

    tenant_id: UUID
    account_id: UUID
    author_urn: str
    access_token: SecretStr = field(repr=False)
    # Page posts can be read back (status, reconcile); member posts cannot.
    readable: bool


@dataclass(frozen=True, slots=True)
class PublishStep:
    outcome: StepOutcome
    progress: LinkedInPublishProgress
    retry_after: timedelta | None = None
    error_code: str | None = None
    # Problem codes from check_post(), or LinkedIn's status and error code.
    details: dict[str, object] = field(default_factory=dict)
    # The account's access or permission is gone: run the account check and ask an admin.
    reconnect_required: bool = False


def _utc_now() -> datetime:
    return datetime.now(UTC)


class LinkedInPublisher:
    """Stateless apart from its collaborators; one instance can serve every publication."""

    def __init__(
        self,
        api: LinkedInApi,
        media: MediaReader,
        *,
        clock: Callable[[], datetime] = _utc_now,
        jitter: Callable[[int], int] = secrets.randbelow,
    ) -> None:
        self._api = api
        self._media = media
        self._clock = clock
        self._jitter = jitter

    async def advance(
        self,
        target: LinkedInPublishTarget,
        post: LinkedInPost,
        progress: LinkedInPublishProgress,
    ) -> PublishStep:
        """Make the next step of one publication. At most one LinkedIn write per call."""
        if progress.stage is PublishStage.PUBLISHED:
            # A duplicate command or event: report the stored result, send nothing.
            return PublishStep(StepOutcome.PUBLISHED, progress)
        if progress.stage is PublishStage.FAILED:
            return PublishStep(StepOutcome.FAILED, progress, error_code=progress.error_code)
        fingerprint = post.fingerprint()
        live = (
            progress.submit_requested_at is not None or progress.stage is PublishStage.RECONCILING
        )
        if progress.content_fingerprint not in (None, fingerprint):
            if live:
                # The old content may already be live: a person decides, nothing is sent.
                return self._unknown(
                    progress, "needs_operator", details={"reason": "content_changed"}
                )
            return _failed(progress, "content_changed")
        problems = check_post(post)
        if problems:
            if live:
                return self._unknown(progress, "needs_operator", details={"problems": problems})
            return _failed(progress, "post_not_allowed", details={"problems": problems})
        progress = progress.model_copy(update={"content_fingerprint": fingerprint})
        if progress.submit_requested_at is not None or progress.stage is PublishStage.RECONCILING:
            return await self._submit(target, post, progress)
        if progress.uploads_done_at is None:
            return await self._upload(target, post, progress)
        return await self._wait_for_media(target, progress)

    async def lookup(self, target: LinkedInPublishTarget, post_urn: str) -> PostRecord | None:
        """The post as LinkedIn has it now; None where it cannot be read (member posts)."""
        if not target.readable:
            return None
        return await self._api.get_post(target.access_token, post_urn)

    # ---- uploads

    async def _upload(
        self, target: LinkedInPublishTarget, post: LinkedInPost, progress: LinkedInPublishProgress
    ) -> PublishStep:
        index = next(
            (i for i, item in enumerate(progress.media) if not item.uploaded), len(progress.media)
        )
        if index == len(post.media):
            done = progress.model_copy(
                update={"stage": PublishStage.PROCESSING, "uploads_done_at": self._clock()}
            )
            if not post.media:
                return PublishStep(StepOutcome.CONTINUE, done)
            return PublishStep(StepOutcome.WAIT, done, retry_after=FIRST_CHECK_AFTER)
        item = post.media[index]
        if index == len(progress.media):
            return await self._initialize(target, item, progress, index)
        state = progress.media[index]
        now = self._clock()
        if state.expires_at is not None and state.expires_at <= now:
            return self._reinitialize(progress, index, "upload_url_expired")
        try:
            state = await self._send_bytes(target, item, state)
        except UploadExpiredError:
            return self._reinitialize(progress, index, "upload_url_expired")
        except LinkedInError as exc:
            return self._on_error(progress, exc)
        return PublishStep(StepOutcome.CONTINUE, _with_media(progress, index, state, reset=True))

    async def _initialize(
        self,
        target: LinkedInPublishTarget,
        item: LinkedInMedia,
        progress: LinkedInPublishProgress,
        index: int,
    ) -> PublishStep:
        try:
            if item.kind is LinkedInMediaKind.IMAGE:
                upload = await self._api.initialize_image_upload(
                    target.access_token, target.author_urn
                )
                state = _image_state(upload)
            else:
                video = await self._api.initialize_video_upload(
                    target.access_token, target.author_urn, item.size_bytes
                )
                state = _video_state(video)
        except LinkedInError as exc:
            # A lost answer leaves an orphan asset at most: never visible without a post.
            return self._on_error(progress, exc)
        progress = progress.model_copy(
            update={
                "stage": PublishStage.UPLOADING,
                "media": (*progress.media[:index], state),
                "transient_failures": 0,
            }
        )
        return PublishStep(StepOutcome.CONTINUE, progress)

    async def _send_bytes(
        self, target: LinkedInPublishTarget, item: LinkedInMedia, state: MediaProgress
    ) -> MediaProgress:
        if not state.is_video:
            if state.upload_url is None:
                raise ValueError("an image upload needs its upload URL")
            data = await self._media.read(item, 0, item.size_bytes - 1)
            upload = MediaUpload(state.urn, state.upload_url, state.expires_at)
            await self._api.upload_file(target.access_token, upload, data)
            return state.model_copy(update={"uploaded": True})
        if len(state.part_ids) < len(state.parts):
            part = state.parts[len(state.part_ids)]
            chunk = await self._media.read(item, part.first_byte, part.last_byte)
            etag = await self._api.upload_video_part(
                VideoPart(part.first_byte, part.last_byte, part.upload_url), chunk
            )
            return state.model_copy(update={"part_ids": (*state.part_ids, etag)})
        await self._api.finalize_video_upload(
            target.access_token, _video_upload(state), list(state.part_ids)
        )
        return state.model_copy(update={"uploaded": True})

    # ---- waiting for media

    async def _wait_for_media(
        self, target: LinkedInPublishTarget, progress: LinkedInPublishProgress
    ) -> PublishStep:
        now = self._clock()
        started = progress.uploads_done_at or now
        statuses: list[MediaStatus] = []
        # Read-only checks, at most 20 (bounded fan-out, one at a time).
        for state in progress.media:
            try:
                statuses.append(
                    (await self._api.media_state(target.access_token, state.urn)).status
                )
            except LinkedInError as exc:
                return self._on_error(progress, exc)
        if MediaStatus.PROCESSING_FAILED in statuses:
            return _failed(progress, "media_rejected")
        if MediaStatus.WAITING_UPLOAD in statuses:
            # LinkedIn did not keep the file: upload everything again (nothing is live).
            return self._restart(progress, "media_not_received")
        if MediaStatus.UNKNOWN in statuses and target.readable:
            # A Page token may read its own assets: a refusal means the Page access is gone.
            return _failed(progress, "permission_missing", reconnect=True)
        settled = all(
            status is MediaStatus.AVAILABLE
            or (status is MediaStatus.UNKNOWN and now - started >= MEMBER_MEDIA_SETTLE)
            for status in statuses
        )
        if settled:
            armed = progress.model_copy(
                update={"stage": PublishStage.SUBMITTING, "submit_requested_at": now}
            )
            return PublishStep(StepOutcome.CONTINUE, armed)
        limit = (
            MAX_VIDEO_PROCESSING
            if any(state.is_video for state in progress.media)
            else MAX_IMAGE_PROCESSING
        )
        if now - started > limit:
            return _failed(progress, "processing_timeout")
        return PublishStep(StepOutcome.WAIT, progress, retry_after=POLL_INTERVAL)

    # ---- submit and reconcile

    async def _submit(
        self, target: LinkedInPublishTarget, post: LinkedInPost, progress: LinkedInPublishProgress
    ) -> PublishStep:
        now = self._clock()
        requested = progress.submit_requested_at or now
        if progress.stage is PublishStage.RECONCILING or now - requested > ARM_WINDOW:
            found = await self._reconcile(target, post, progress)
            if found is not None:
                return found
            # Confirmed not live: send it now, armed afresh.
            progress = progress.model_copy(
                update={"stage": PublishStage.SUBMITTING, "submit_requested_at": now}
            )
        body = build_post_body(target.author_urn, post, [state.urn for state in progress.media])
        try:
            urn = await self._api.create_post(target.access_token, body)
        except LinkedInError as exc:
            if _ambiguous(exc):
                logger.warning(
                    "linkedin post answer lost: account=%s status=%s", target.account_id, exc.status
                )
                return self._unknown(
                    progress.model_copy(update={"stage": PublishStage.RECONCILING}),
                    "submit_unconfirmed",
                    details={"status": exc.status},
                )
            # LinkedIn did not take it: nothing is live, the arm is cleared.
            return self._on_error(
                progress.model_copy(
                    update={"stage": PublishStage.PROCESSING, "submit_requested_at": None}
                ),
                exc,
            )
        return PublishStep(
            StepOutcome.PUBLISHED,
            progress.model_copy(
                update={
                    "stage": PublishStage.PUBLISHED,
                    "post_urn": urn,
                    "published_at": now,
                    "transient_failures": 0,
                    "error_code": None,
                }
            ),
        )

    async def _reconcile(
        self, target: LinkedInPublishTarget, post: LinkedInPost, progress: LinkedInPublishProgress
    ) -> PublishStep | None:
        """A step when the post is found or cannot be ruled out; None when it is surely not live."""
        progress = progress.model_copy(update={"stage": PublishStage.RECONCILING})
        if not target.readable:
            return self._unknown(progress, "needs_operator", details={"reason": "member_post"})
        if progress.reconciles >= MAX_RECONCILES:
            return self._unknown(progress, "needs_operator", details={"reason": "unconfirmed"})
        progress = progress.model_copy(update={"reconciles": progress.reconciles + 1})
        try:
            posts = await self._api.recent_posts(
                target.access_token, target.author_urn, RECONCILE_WINDOW
            )
        except LinkedInError:
            return self._unknown(progress, "reconcile_pending")
        since = (progress.submit_requested_at or self._clock()) - RECONCILE_SLACK
        media = tuple(state.urn for state in progress.media)
        matches = [
            item
            for item in posts
            if item.created_at is not None and item.created_at >= since and _same(item, post, media)
        ]
        if len(matches) == 1:
            match = matches[0]
            return PublishStep(
                StepOutcome.PUBLISHED,
                progress.model_copy(
                    update={
                        "stage": PublishStage.PUBLISHED,
                        "post_urn": match.urn,
                        "published_at": match.created_at,
                        "error_code": None,
                    }
                ),
            )
        if matches:
            return self._unknown(progress, "needs_operator", details={"candidates": len(matches)})
        # Not found. Only trust that when the listing reaches back past the submit.
        oldest = min((item.created_at for item in posts if item.created_at), default=None)
        if len(posts) < RECONCILE_WINDOW or (oldest is not None and oldest < since):
            return None
        return self._unknown(progress, "reconcile_pending")

    # ---- outcomes

    def _unknown(
        self,
        progress: LinkedInPublishProgress,
        code: str,
        *,
        details: dict[str, object] | None = None,
    ) -> PublishStep:
        return PublishStep(
            StepOutcome.UNKNOWN,
            progress.model_copy(update={"stage": PublishStage.RECONCILING, "error_code": code}),
            retry_after=self._backoff(RECONCILE_RETRY),
            error_code=code,
            details=details or {},
        )

    def _reinitialize(
        self, progress: LinkedInPublishProgress, index: int, code: str
    ) -> PublishStep:
        # The upload link expired: drop that asset and initialize a new one (nothing is live).
        if progress.restarts >= MAX_RESTARTS:
            return _failed(progress, code)
        fresh = progress.model_copy(
            update={
                "media": progress.media[:index],
                "restarts": progress.restarts + 1,
                "error_code": code,
            }
        )
        return PublishStep(StepOutcome.CONTINUE, fresh, error_code=code)

    def _restart(self, progress: LinkedInPublishProgress, code: str) -> PublishStep:
        # Only called when nothing of this post is live, so starting over cannot duplicate it.
        if progress.restarts >= MAX_RESTARTS:
            return _failed(progress, code)
        fresh = LinkedInPublishProgress(
            content_fingerprint=progress.content_fingerprint,
            restarts=progress.restarts + 1,
            error_code=code,
        )
        return PublishStep(StepOutcome.CONTINUE, fresh, error_code=code)

    def _on_error(self, progress: LinkedInPublishProgress, exc: LinkedInError) -> PublishStep:
        """A failed call that published nothing (an upload, a read, or a clear refusal)."""
        details: dict[str, object] = {"status": exc.status, "linkedin_code": exc.code}
        if exc.token_invalid:
            return _failed(progress, "access_revoked", details=details, reconnect=True)
        if exc.status == 403:
            return _failed(progress, "permission_missing", details=details, reconnect=True)
        if not exc.transient:
            return _failed(progress, "linkedin_rejected", details=details)
        failures = progress.transient_failures + 1
        if failures > MAX_TRANSIENT_FAILURES:
            return _failed(progress, "retries_exhausted", details=details)
        if exc.rate_limited:
            base = (
                timedelta(seconds=exc.retry_after)
                if exc.retry_after is not None
                else THROTTLE_RETRY
            )
        else:
            base = min(RETRY_BASE * 2 ** (failures - 1), RETRY_CAP)
        return PublishStep(
            StepOutcome.RETRY_LATER,
            progress.model_copy(update={"transient_failures": failures}),
            retry_after=self._backoff(base),
            error_code="throttled" if exc.rate_limited else "linkedin_unavailable",
            details=details,
        )

    def _backoff(self, base: timedelta) -> timedelta:
        # Up to 20% jitter so many publications do not come back in the same second.
        spread = int(base.total_seconds()) // 5
        return base + timedelta(seconds=self._jitter(spread + 1))


def _ambiguous(exc: LinkedInError) -> bool:
    # Sent, and no clear answer: timeout after sending, LinkedIn-side failure, a write conflict,
    # or accepted without a post id. The post may exist.
    if not exc.sent:
        return False
    return exc.status is None or exc.status >= 500 or exc.status < 300 or exc.status == 409


def _same(item: PostRecord, post: LinkedInPost, media: tuple[str, ...]) -> bool:
    if media:
        # Media URNs belong to this upload only: a post carrying them is ours.
        return item.media_ids == media
    return not item.media_ids and plain_commentary(item.commentary) == post.text


def _failed(
    progress: LinkedInPublishProgress,
    code: str,
    *,
    details: dict[str, object] | None = None,
    reconnect: bool = False,
) -> PublishStep:
    if (
        progress.post_urn is not None
        or progress.submit_requested_at is not None
        or progress.stage is PublishStage.RECONCILING
    ):
        # Never mark a possibly-live post FAILED: the scheduler would be free to send it again.
        raise ValueError("a publication that may be live cannot fail")
    return PublishStep(
        StepOutcome.FAILED,
        progress.model_copy(update={"stage": PublishStage.FAILED, "error_code": code}),
        error_code=code,
        details=details or {},
        reconnect_required=reconnect,
    )


def _with_media(
    progress: LinkedInPublishProgress, index: int, state: MediaProgress, *, reset: bool
) -> LinkedInPublishProgress:
    media = (*progress.media[:index], state, *progress.media[index + 1 :])
    update: dict[str, object] = {"media": media}
    if reset:
        update["transient_failures"] = 0
    return progress.model_copy(update=update)


def _image_state(upload: MediaUpload) -> MediaProgress:
    return MediaProgress(urn=upload.urn, expires_at=upload.expires_at, upload_url=upload.upload_url)


def _video_state(upload: VideoUpload) -> MediaProgress:
    return MediaProgress(
        urn=upload.urn,
        expires_at=upload.expires_at,
        upload_token=upload.upload_token,
        parts=tuple(
            PartState(first_byte=p.first_byte, last_byte=p.last_byte, upload_url=p.upload_url)
            for p in upload.parts
        ),
    )


def _video_upload(state: MediaProgress) -> VideoUpload:
    return VideoUpload(
        urn=state.urn,
        upload_token=state.upload_token or "",
        parts=tuple(VideoPart(p.first_byte, p.last_byte, p.upload_url) for p in state.parts),
        expires_at=state.expires_at,
    )


# ---- the account, checked right before dispatch


def _not_publishable(account: ChannelAccount) -> AccountNotPublishableError:
    return AccountNotPublishableError(
        details={"state": account.state.value, "reason": account.state_reason}
    )


async def publish_target(
    db: AsyncSession,
    tenant_id: UUID,
    config: LinkedInConfig,
    api: LinkedInApi,
    account_id: UUID,
) -> LinkedInPublishTarget:
    """Check the account with LinkedIn right before dispatch and return what posting needs.

    Call it after ``dispatch_gate.check_dispatch`` allowed the publication. The session must be
    bound to tenant_id (RLS); the query also filters by it, so another tenant's account id is a
    NotFoundError. A refreshed token, or a state change found here (revoked, permission or Page
    role gone), is committed before this returns or raises.

    Raises:
        NotFoundError: not a LinkedIn account of this tenant.
        AccountNotPublishableError: the account cannot publish now (details.state says why).
        DependencyUnavailableError: LinkedIn did not answer; try again later.
    """
    account = await db.scalar(
        select(ChannelAccount)
        .where(
            ChannelAccount.tenant_id == tenant_id,
            ChannelAccount.id == account_id,
            ChannelAccount.channel == AccountChannel.LINKEDIN,
        )
        .with_for_update()
    )
    if account is None:
        raise NotFoundError("Account not found.")
    if account.state not in PUBLISHABLE or account.token_encrypted is None:
        await db.rollback()
        raise _not_publishable(account)

    context = account_context(account.tenant_id, account.id)
    kind = account_kind(account.provider_account_id)
    now = datetime.now(UTC)
    try:
        tokens = StoredTokens.unseal(config.cipher, account.token_encrypted, context=context)
        tokens, changed = await fresh_tokens(api, tokens, now)
        status = await api.introspect(tokens.access_token)
        roles = (
            await api.organization_roles(tokens.access_token)
            if status.active and kind is LinkedInAccountKind.ORGANIZATION
            else []
        )
    except (TokenDecryptError, AccessLostError) as exc:
        mark_lost(account, exc.state if isinstance(exc, AccessLostError) else AccountState.REVOKED)
        await db.commit()
        raise _not_publishable(account) from None
    except LinkedInError as exc:
        await db.rollback()
        logger.warning(
            "linkedin pre-dispatch check failed: status=%s code=%r", exc.status, exc.code
        )
        raise DependencyUnavailableError("LinkedIn did not answer; try again later.") from None

    if changed:
        account.token_encrypted = tokens.seal(config.cipher, context=context)
        account.token_expires_at = tokens.usable_until
    if not status.active:
        mark_lost(
            account, AccountState.EXPIRED if status.status == "expired" else AccountState.REVOKED
        )
    else:
        org_id = organization_id(account.provider_account_id)
        role = best_role(item.role for item in roles if item.organization_id == org_id)
        missing = required_missing(kind, status.scopes, role)
        account.state, account.state_reason = derive_state(missing, config.mode)
        account.missing_permissions = missing
        account.last_checked_at = now
        account.updated_at = now
    await db.commit()
    if account.state not in PUBLISHABLE:
        raise _not_publishable(account)
    return LinkedInPublishTarget(
        tenant_id=account.tenant_id,
        account_id=account.id,
        author_urn=account.provider_account_id,
        access_token=tokens.access_token,
        readable=kind is LinkedInAccountKind.ORGANIZATION,
    )
