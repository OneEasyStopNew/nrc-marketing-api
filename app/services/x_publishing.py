"""Publishing one approved post to X (NRC-71): the step machine the scheduler drives.

The publication scheduler (NRC-14) owns timing, retries across restarts and the publication
record. It calls ``XPublisher.advance()`` and stores the returned ``progress`` (plain JSON,
``progress.model_dump(mode="json")``) before it calls again. Each call makes at most one X
write:

    (image) upload the image -> mark the post as requested -> POST /2/tweets -> published

Why this cannot post twice:
- X has no idempotency key for POST /2/tweets, so the post is sent only after the caller's
  ``mark`` callback has durably stored ``post_requested`` (the same rule as NRC-14's
  publish_requested_at). Any later call that finds it set without a post id never posts again:
  it reconciles by reading the account's recent posts, and a lost answer is UNKNOWN.
- An uploaded image is invisible until a post uses it and expires after 24 hours, so uploading
  again after a lost answer is safe.

Approved content is bound by ``XPost.fingerprint()`` (text, image identity and SHA-256). A progress
started for one fingerprint refuses any other post, and the text is never shortened or changed
here: a post over the limit is refused with TEXT_TOO_LONG.
"""

import hashlib
import html
import json
import logging
import re
import secrets
import unicodedata
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Annotated, Final, Literal, Protocol
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, SecretStr

from app.services.channel_capabilities.x import IMAGE_MAX_BYTES, TEXT_MAX_CHARS
from app.services.x_api import MEDIA_LIFETIME, XApi, XApiError, XPostInfo

logger = logging.getLogger(__name__)

# X's weighted length (twitter-text, config v3): these code point ranges count 1, every other
# code point counts 2, and each link counts 23 whatever its length. X counts an emoji sequence
# as 2 in total; counting each of its code points makes our count higher, never lower, so a
# post we accept is never refused by X for length.
_SINGLE_WEIGHT: Final = ((0, 4351), (8192, 8205), (8208, 8223), (8242, 8247))
LINK_WEIGHT: Final = 23
_LINK: Final = re.compile(r"https?://[^\s]+", re.IGNORECASE | re.ASCII)
# X returns post text with &, < and > escaped, links as t.co links and, for a post with media,
# a t.co link to the media at the end. Reconcile compares the text without any link.
_ANY_LINK: Final = re.compile(r"https?://\S+", re.IGNORECASE | re.ASCII)
_SPACES: Final = re.compile(r"\s+")

# Start a fresh upload a little before X forgets the image.
MEDIA_MAX_AGE: Final = MEDIA_LIFETIME - timedelta(hours=1)
# Bounded retries (PY-133): transient failures in a row, and fresh uploads after an expired one.
MAX_TRANSIENT_FAILURES: Final = 5
MAX_RESTARTS: Final = 2
RETRY_BASE: Final = timedelta(seconds=30)
RETRY_CAP: Final = timedelta(minutes=15)
THROTTLE_RETRY: Final = timedelta(minutes=15)
RECONCILE_RETRY: Final = timedelta(minutes=5)
# How far before the post was requested the reconcile search starts (clock skew).
RECONCILE_SLACK: Final = timedelta(minutes=2)
_DUPLICATE: Final = "duplicate"


class MediaUnavailableError(Exception):
    """The approved image cannot be read now (storage down or the object gone)."""


class ImageSource(Protocol):
    # The approved image's bytes, read when the upload step runs.
    async def read(self) -> bytes: ...


class XImage(BaseModel):
    """The approved image. Its bytes come from an ImageSource at upload time."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    # Stable identity of the approved media (e.g. the asset id). Part of the fingerprint.
    media_ref: str = Field(min_length=1, max_length=200)
    mime_type: Literal["image/jpeg", "image/png"]
    size_bytes: int = Field(ge=1)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class XPost(BaseModel):
    """The exact content to publish. The scheduler builds it from the approved creative."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    text: str = Field(max_length=10_000)
    image: XImage | None = None

    def fingerprint(self) -> str:
        """SHA-256 of what was approved."""
        canonical = json.dumps(
            self.model_dump(mode="json"), sort_keys=True, ensure_ascii=False, allow_nan=False
        )
        return hashlib.sha256(canonical.encode()).hexdigest()


def _weight(char: str) -> int:
    point = ord(char)
    return 1 if any(low <= point <= high for low, high in _SINGLE_WEIGHT) else 2


def x_text_length(text: str) -> int:
    """Length as X counts it for the 280 limit (weighted; see _SINGLE_WEIGHT)."""
    normalized = unicodedata.normalize("NFC", text)
    links = _LINK.findall(normalized)
    rest = _LINK.sub("", normalized)
    return len(links) * LINK_WEIGHT + sum(_weight(char) for char in rest)


def check_post(post: XPost) -> list[str]:
    """What stops this post from being published to X; empty when nothing does.

    Codes: TEXT_REQUIRED, TEXT_TOO_LONG, IMAGE_TOO_LARGE.
    """
    problems: list[str] = []
    if not post.text.strip():
        problems.append("TEXT_REQUIRED")
    if x_text_length(post.text) > TEXT_MAX_CHARS:
        problems.append("TEXT_TOO_LONG")
    if post.image is not None and post.image.size_bytes > IMAGE_MAX_BYTES:
        problems.append("IMAGE_TOO_LARGE")
    return problems


class PublishStage(StrEnum):
    NOT_STARTED = "not_started"
    UPLOADED = "uploaded"
    RECONCILING = "reconciling"
    PUBLISHED = "published"
    FAILED = "failed"


class StepOutcome(StrEnum):
    # Call advance() again now.
    CONTINUE = "CONTINUE"
    # Nothing was published; a transient failure. Call again after retry_after.
    RETRY_LATER = "RETRY_LATER"
    # The approved image could not be read; nothing was published. Call again later.
    MEDIA_UNAVAILABLE = "MEDIA_UNAVAILABLE"
    # The post may already be live. Call again after retry_after to reconcile; never start a new
    # publication for it. Stays UNKNOWN with error_code needs_operator if it cannot be confirmed.
    UNKNOWN = "UNKNOWN"
    PUBLISHED = "PUBLISHED"
    FAILED = "FAILED"


XId = Annotated[str, Field(pattern=r"^[0-9]{1,32}$")]


class XPublishProgress(BaseModel):
    """Everything advance() needs to resume after a restart. Store it after every call."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    stage: PublishStage = PublishStage.NOT_STARTED
    content_fingerprint: str | None = None
    media_id: XId | None = None
    media_uploaded_at: AwareDatetime | None = None
    # Stored through mark() before POST /2/tweets: from then on the post may be live.
    post_requested: bool = False
    post_requested_at: AwareDatetime | None = None
    post_id: XId | None = None
    published_at: AwareDatetime | None = None
    transient_failures: int = 0
    restarts: int = 0
    error_code: str | None = Field(default=None, max_length=64)


@dataclass(frozen=True, slots=True)
class XPublishTarget:
    """An X account checked as publishable right now (see x_accounts.load_publish_target)."""

    tenant_id: UUID
    account_id: UUID
    x_user_id: str
    access_token: SecretStr


@dataclass(frozen=True, slots=True)
class PublishStep:
    outcome: StepOutcome
    progress: XPublishProgress
    retry_after: timedelta | None = None
    error_code: str | None = None
    # Problem codes from check_post(), or X's status and reason.
    details: dict[str, object] = field(default_factory=dict)
    # The account's access or permission is gone: mark it and ask an admin to reconnect.
    reconnect_required: bool = False


# Durably stores a progress (the scheduler's commit) before the call that makes the post visible.
# It must raise if the progress was not stored; then nothing is sent.
SendMark = Callable[[XPublishProgress], Awaitable[None]]


def _utc_now() -> datetime:
    return datetime.now(UTC)


def comparable_text(text: str) -> str:
    """Post text without links, entities unescaped and spaces collapsed (for reconcile)."""
    unescaped = html.unescape(unicodedata.normalize("NFC", text))
    return _SPACES.sub(" ", _ANY_LINK.sub(" ", unescaped)).strip()


class XPublisher:
    """Stateless apart from its collaborators; one instance can serve every publication."""

    def __init__(
        self,
        api: XApi,
        *,
        clock: Callable[[], datetime] = _utc_now,
        jitter: Callable[[int], int] = secrets.randbelow,
    ) -> None:
        self._api = api
        self._clock = clock
        self._jitter = jitter

    async def advance(
        self,
        target: XPublishTarget,
        post: XPost,
        progress: XPublishProgress,
        *,
        image: ImageSource | None,
        mark: SendMark,
    ) -> PublishStep:
        """Make the next step of one publication. At most one X write per call."""
        if progress.stage is PublishStage.PUBLISHED:
            # A duplicate command or event: report the stored result, send nothing.
            return PublishStep(StepOutcome.PUBLISHED, progress)
        if progress.stage is PublishStage.FAILED:
            return PublishStep(StepOutcome.FAILED, progress, error_code=progress.error_code)
        if progress.post_requested:
            # The post may be live, whatever happened since: never send it again.
            return await self._reconcile(target, post, progress)
        fingerprint = post.fingerprint()
        if progress.content_fingerprint not in (None, fingerprint):
            return _failed(progress, "content_changed")
        problems = check_post(post)
        if problems:
            return _failed(progress, "post_not_allowed", details={"problems": problems})
        progress = progress.model_copy(update={"content_fingerprint": fingerprint})
        now = self._clock()
        if post.image is not None and (
            progress.media_id is None
            or progress.media_uploaded_at is None
            or now - progress.media_uploaded_at > MEDIA_MAX_AGE
        ):
            if progress.media_id is not None:
                return self._restart(progress, "media_expired")
            return await self._upload(target, post.image, progress, image, now)
        return await self._post(target, post, progress, mark, now)

    async def lookup(self, target: XPublishTarget, post_id: str) -> XPostInfo | None:
        """The published post as X has it now; None when X no longer has it (deleted)."""
        return await self._api.get_post(target.access_token, post_id)

    async def _upload(
        self,
        target: XPublishTarget,
        approved: XImage,
        progress: XPublishProgress,
        source: ImageSource | None,
        now: datetime,
    ) -> PublishStep:
        if source is None:
            raise ValueError("a post with an image needs an image source")
        try:
            data = await source.read()
        except MediaUnavailableError:
            return PublishStep(
                StepOutcome.MEDIA_UNAVAILABLE, progress, error_code="media_unavailable"
            )
        if len(data) != approved.size_bytes or hashlib.sha256(data).hexdigest() != approved.sha256:
            # Not the bytes that were approved: never post them.
            return _failed(progress, "media_changed")
        try:
            media_id = await self._api.upload_image(
                target.access_token, data, mime_type=approved.mime_type
            )
        except XApiError as exc:
            # A lost answer leaves an unused upload at most: invisible, and it expires.
            return self._on_error(progress, exc)
        progress = progress.model_copy(
            update={
                "stage": PublishStage.UPLOADED,
                "media_id": media_id,
                "media_uploaded_at": now,
                "transient_failures": 0,
            }
        )
        return PublishStep(StepOutcome.CONTINUE, progress)

    async def _post(
        self,
        target: XPublishTarget,
        post: XPost,
        progress: XPublishProgress,
        mark: SendMark,
        now: datetime,
    ) -> PublishStep:
        requested = progress.model_copy(
            update={"post_requested": True, "post_requested_at": now, "error_code": None}
        )
        # Raises when the mark was not stored: then nothing is sent.
        await mark(requested)
        media_ids = (progress.media_id,) if progress.media_id is not None else ()
        try:
            post_id = await self._api.create_post(
                target.access_token, post.text, media_ids=media_ids
            )
        except XApiError as exc:
            if exc.ambiguous:
                logger.warning(
                    "x post answer lost: account=%s status=%s", target.account_id, exc.status
                )
                return self._unknown(requested, "publish_unconfirmed")
            # A clear refusal (4xx, or never reached X): nothing was published.
            return self._on_error(progress, exc)
        published = requested.model_copy(
            update={
                "stage": PublishStage.PUBLISHED,
                "post_id": post_id,
                "published_at": now,
                "transient_failures": 0,
            }
        )
        return PublishStep(StepOutcome.PUBLISHED, published)

    async def _reconcile(
        self, target: XPublishTarget, post: XPost, progress: XPublishProgress
    ) -> PublishStep:
        """The post was requested but its id was lost: find the post it became."""
        if progress.post_id is not None:  # pragma: no cover - published progress returns early
            raise ValueError("a reconciling publication has no post id")
        since = (progress.post_requested_at or self._clock()) - RECONCILE_SLACK
        try:
            posts = await self._api.recent_posts(target.access_token, target.x_user_id, since=since)
        except XApiError as exc:
            return self._unknown(progress, "reconcile_pending", reconnect=exc.token_invalid)
        expected = comparable_text(post.text)
        matches = [item for item in posts if comparable_text(item.text) == expected]
        if len(matches) != 1:
            # Zero or several candidates: a person has to look. Never post again.
            return self._unknown(progress, "needs_operator", details={"candidates": len(matches)})
        match = matches[0]
        return PublishStep(
            StepOutcome.PUBLISHED,
            progress.model_copy(
                update={
                    "stage": PublishStage.PUBLISHED,
                    "post_id": match.id,
                    "published_at": match.created_at or self._clock(),
                    "error_code": None,
                }
            ),
        )

    # ---- outcomes

    def _unknown(
        self,
        progress: XPublishProgress,
        code: str,
        *,
        details: dict[str, object] | None = None,
        reconnect: bool = False,
    ) -> PublishStep:
        return PublishStep(
            StepOutcome.UNKNOWN,
            progress.model_copy(update={"stage": PublishStage.RECONCILING, "error_code": code}),
            retry_after=self._backoff(RECONCILE_RETRY),
            error_code=code,
            details=details or {},
            reconnect_required=reconnect,
        )

    def _restart(self, progress: XPublishProgress, code: str) -> PublishStep:
        # Only called before the post was requested, so starting over cannot duplicate it.
        if progress.restarts >= MAX_RESTARTS:
            return _failed(progress, code)
        fresh = XPublishProgress(
            content_fingerprint=progress.content_fingerprint,
            restarts=progress.restarts + 1,
            error_code=code,
        )
        return PublishStep(StepOutcome.CONTINUE, fresh, error_code=code)

    def _on_error(self, progress: XPublishProgress, exc: XApiError) -> PublishStep:
        """A failed call that published nothing (an upload, or a clear refusal of the post)."""
        details: dict[str, object] = {"x_status": exc.status, "x_reason": exc.reason}
        if exc.token_invalid:
            return _failed(progress, "access_revoked", details=details, reconnect=True)
        if exc.permission_denied:
            if _DUPLICATE in str(exc).lower():
                # X refuses the same text twice in a row from one account.
                return _failed(progress, "duplicate_content", details=details)
            return _failed(progress, "permission_missing", details=details, reconnect=True)
        if not exc.transient:
            return _failed(progress, "x_rejected", details=details)
        failures = progress.transient_failures + 1
        if failures > MAX_TRANSIENT_FAILURES:
            return _failed(progress, "retries_exhausted", details=details)
        base = THROTTLE_RETRY if exc.throttled else min(RETRY_BASE * 2 ** (failures - 1), RETRY_CAP)
        return PublishStep(
            StepOutcome.RETRY_LATER,
            progress.model_copy(update={"transient_failures": failures}),
            retry_after=self._backoff(base),
            error_code="throttled" if exc.throttled else "x_unavailable",
            details=details,
        )

    def _backoff(self, base: timedelta) -> timedelta:
        # Up to 20% jitter so many publications do not come back in the same second.
        spread = int(base.total_seconds()) // 5
        return base + timedelta(seconds=self._jitter(spread + 1))


def _failed(
    progress: XPublishProgress,
    code: str,
    *,
    details: dict[str, object] | None = None,
    reconnect: bool = False,
) -> PublishStep:
    if progress.post_requested or progress.post_id is not None:
        # Never mark a possibly-live post FAILED: the scheduler would be free to send it again.
        raise ValueError("a publication that may be live cannot fail")
    return PublishStep(
        StepOutcome.FAILED,
        progress.model_copy(update={"stage": PublishStage.FAILED, "error_code": code}),
        error_code=code,
        details=details or {},
        reconnect_required=reconnect,
    )
