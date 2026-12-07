"""Publishing one approved post to Threads (NRC-34): the step machine the scheduler drives.

The publication scheduler (NRC-14) owns timing, retries across restarts and the publication
record. It calls ``ThreadsPublisher.advance()`` and stores the returned ``progress`` (plain JSON,
``progress.model_dump(mode="json")``) before it calls again. Each call makes at most one Threads
write, so every provider id is persisted before the next stage starts:

    quota check -> carousel item containers (one per call) -> post container
    -> wait until FINISHED -> threads_publish -> permalink

Why this cannot publish twice:
- A container is single-use. The publish call is always made with the stored container id and
  only after Threads says that container is FINISHED; a container already PUBLISHED is never
  published again, it is reconciled.
- A lost answer to threads_publish (timeout, 5xx) returns UNKNOWN. The next call asks Threads for
  the container status instead of publishing blindly.
- Creating a container is safe to repeat: an unpublished container is never visible and expires
  after 24 hours.

Approved content is bound by ``ThreadsPost.fingerprint()`` (text, media identities, labels; not
the short-lived media URLs). A progress started for one fingerprint refuses any other post, and
the text is never shortened or changed here: a post over a limit is refused.
"""

import hashlib
import json
import logging
import re
import secrets
import unicodedata
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Annotated, Final
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, HttpUrl, SecretStr

from app.services.channel_capabilities.threads import (
    CAROUSEL_MAX_ITEMS,
    CAROUSEL_MIN_ITEMS,
    TEXT_MAX_CHARS,
)
from app.services.threads_api import (
    ContainerRequest,
    ContainerState,
    ContainerStatus,
    ThreadsApi,
    ThreadsApiError,
    ThreadsMediaType,
    ThreadsPostInfo,
)

logger = logging.getLogger(__name__)

# Per-post limits from the Threads publishing reference (the registry record keeps the rest).
MAX_LINKS: Final = 5
ALT_TEXT_MAX_CHARS: Final = 1000
TOPIC_TAG_MAX_CHARS: Final = 50

# Threads' guidance: wait about 30 seconds after creating a container, then check its status
# about once a minute for no more than five minutes. These deadlines are measured in UTC wall
# time on purpose: they are stored in the progress and checked by whichever worker resumes it,
# so a process-local monotonic clock cannot carry them.
FIRST_CHECK_AFTER: Final = timedelta(seconds=30)
POLL_INTERVAL: Final = timedelta(seconds=60)
MAX_PROCESSING: Final = timedelta(minutes=5)
# Containers expire after 24 hours; start again a little before that.
CONTAINER_MAX_AGE: Final = timedelta(hours=23)
# Threads fetches media from the URL, for video during processing: the link has to outlive it.
MIN_MEDIA_URL_VALIDITY: Final = timedelta(minutes=10)
# Bounded retries (PY-133): transient failures in a row, and fresh starts after an expired
# container or a failed media download.
MAX_TRANSIENT_FAILURES: Final = 5
MAX_RESTARTS: Final = 2
RETRY_BASE: Final = timedelta(seconds=30)
RETRY_CAP: Final = timedelta(minutes=15)
THROTTLE_RETRY: Final = timedelta(minutes=15)
QUOTA_RETRY: Final = timedelta(hours=1)
RECONCILE_RETRY: Final = timedelta(minutes=5)
# How far before the first container the reconcile search starts (clock skew).
RECONCILE_SLACK: Final = timedelta(minutes=2)

# Threads counts an emoji as its UTF-8 bytes. These are the code points that make up emoji.
_EMOJI_CATEGORIES: Final = frozenset({"So", "Sk"})
_EMOJI_JOINERS: Final = frozenset({"‍", "️", "⃣"})
_LINK: Final = re.compile(r"(?:https?://|www\.)[^\s]+", re.IGNORECASE | re.ASCII)
_TOPIC_TAG_FORBIDDEN: Final = frozenset(".&")
_VIDEO_DOWNLOAD_ERRORS: Final = frozenset({"FAILED_DOWNLOADING_VIDEO"})
# What Threads reports as media_type on a published post, per container type.
_PUBLISHED_TYPE: Final = {
    ThreadsMediaType.TEXT: "TEXT_POST",
    ThreadsMediaType.IMAGE: "IMAGE",
    ThreadsMediaType.VIDEO: "VIDEO",
    ThreadsMediaType.CAROUSEL: "CAROUSEL_ALBUM",
}


class ThreadsMediaKind(StrEnum):
    IMAGE = "IMAGE"
    VIDEO = "VIDEO"


class ReplyControl(StrEnum):
    EVERYONE = "everyone"
    ACCOUNTS_YOU_FOLLOW = "accounts_you_follow"
    MENTIONED_ONLY = "mentioned_only"
    FOLLOWERS_ONLY = "followers_only"


class ThreadsMedia(BaseModel):
    """One approved image or video, reachable by Threads at ``url`` (e.g. a presigned link)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: ThreadsMediaKind
    # Stable identity of the approved media (e.g. asset id and SHA-256). Part of the fingerprint.
    media_ref: str = Field(min_length=1, max_length=200)
    url: HttpUrl
    url_expires_at: AwareDatetime | None = None
    alt_text: str | None = Field(default=None, max_length=ALT_TEXT_MAX_CHARS)


class ThreadsPost(BaseModel):
    """The exact content to publish. The scheduler builds it from the approved creative."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    media_type: ThreadsMediaType
    text: str | None = Field(default=None, max_length=10_000)
    media: tuple[ThreadsMedia, ...] = Field(default=(), max_length=CAROUSEL_MAX_ITEMS)
    # Kept exactly as approved (a URL type would normalise it, e.g. add a trailing slash).
    link_attachment: str | None = Field(default=None, max_length=2000, pattern=r"^https?://\S+$")
    topic_tag: str | None = Field(default=None, max_length=TOPIC_TAG_MAX_CHARS)
    # Threads' "AI info" label. Set from the approval record, never inferred here.
    made_with_ai: bool = False
    reply_control: ReplyControl | None = None

    def fingerprint(self) -> str:
        """SHA-256 of what was approved: everything except the media links and their expiry."""
        payload = self.model_dump(
            mode="json", exclude={"media": {"__all__": {"url", "url_expires_at"}}}
        )
        canonical = json.dumps(payload, sort_keys=True, ensure_ascii=False, allow_nan=False)
        return hashlib.sha256(canonical.encode()).hexdigest()


def threads_text_length(text: str) -> int:
    """Length as Threads counts it: one per character, UTF-8 bytes for emoji code points."""
    return sum(
        len(char.encode())
        if char in _EMOJI_JOINERS or unicodedata.category(char) in _EMOJI_CATEGORIES
        else 1
        for char in text
    )


def _links(post: ThreadsPost) -> set[str]:
    found = {match.rstrip(".,;:!?)").lower() for match in _LINK.findall(post.text or "")}
    if post.link_attachment is not None:
        found.add(post.link_attachment.lower())
    return {link.rstrip("/") for link in found}


def check_post(post: ThreadsPost, *, now: datetime | None = None) -> list[str]:
    """What stops this post from being published to Threads; empty when nothing does.

    Run it after any channel adaptation and again right before dispatch. Codes: TEXT_REQUIRED,
    TEXT_TOO_LONG, TOO_MANY_LINKS, MEDIA_COUNT, MEDIA_KIND, LINK_ATTACHMENT_TEXT_ONLY,
    TOPIC_TAG_INVALID, MEDIA_URL_NOT_HTTPS, MEDIA_URL_EXPIRING.
    """
    problems: list[str] = []
    text = post.text or ""
    if post.media_type is ThreadsMediaType.TEXT and not text.strip():
        problems.append("TEXT_REQUIRED")
    if threads_text_length(text) > TEXT_MAX_CHARS:
        problems.append("TEXT_TOO_LONG")
    if len(_links(post)) > MAX_LINKS:
        problems.append("TOO_MANY_LINKS")
    if post.link_attachment is not None and post.media_type is not ThreadsMediaType.TEXT:
        problems.append("LINK_ATTACHMENT_TEXT_ONLY")
    if post.topic_tag is not None and (
        not post.topic_tag.strip() or _TOPIC_TAG_FORBIDDEN & set(post.topic_tag)
    ):
        problems.append("TOPIC_TAG_INVALID")
    problems.extend(_media_problems(post))
    if any(item.url.scheme != "https" for item in post.media):
        problems.append("MEDIA_URL_NOT_HTTPS")
    if now is not None and any(_expiring(item, now) for item in post.media):
        problems.append("MEDIA_URL_EXPIRING")
    return problems


def _media_problems(post: ThreadsPost) -> list[str]:
    count = len(post.media)
    match post.media_type:
        case ThreadsMediaType.TEXT:
            return [] if count == 0 else ["MEDIA_COUNT"]
        case ThreadsMediaType.IMAGE | ThreadsMediaType.VIDEO:
            if count != 1:
                return ["MEDIA_COUNT"]
            return [] if post.media[0].kind.value == post.media_type.value else ["MEDIA_KIND"]
        case ThreadsMediaType.CAROUSEL:
            return [] if CAROUSEL_MIN_ITEMS <= count <= CAROUSEL_MAX_ITEMS else ["MEDIA_COUNT"]
        case _:
            raise ValueError(f"unknown Threads media type {post.media_type!r}")


def _expiring(item: ThreadsMedia, now: datetime) -> bool:
    return item.url_expires_at is not None and item.url_expires_at - now < MIN_MEDIA_URL_VALIDITY


class PublishStage(StrEnum):
    NOT_STARTED = "not_started"
    CREATING_ITEMS = "creating_items"
    PROCESSING = "processing"
    RECONCILING = "reconciling"
    PUBLISHED = "published"
    FAILED = "failed"


class StepOutcome(StrEnum):
    # Call advance() again now.
    CONTINUE = "CONTINUE"
    # Threads is processing: call again after retry_after.
    WAIT = "WAIT"
    # Nothing was published; a transient failure or quota. Call again after retry_after.
    RETRY_LATER = "RETRY_LATER"
    # Media links are about to expire or Threads could not download them. Sign fresh links for
    # the same media and call again with them (same fingerprint).
    MEDIA_EXPIRED = "MEDIA_EXPIRED"
    # The post may already be live. Call again after retry_after to reconcile; never start a new
    # publication for it. Stays UNKNOWN with error_code needs_operator if it cannot be confirmed.
    UNKNOWN = "UNKNOWN"
    PUBLISHED = "PUBLISHED"
    FAILED = "FAILED"


ThreadsId = Annotated[str, Field(pattern=r"^[0-9]{1,64}$")]


class ThreadsPublishProgress(BaseModel):
    """Everything advance() needs to resume after a restart. Store it after every call."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    stage: PublishStage = PublishStage.NOT_STARTED
    content_fingerprint: str | None = None
    item_container_ids: tuple[ThreadsId, ...] = ()
    container_id: ThreadsId | None = None
    first_created_at: AwareDatetime | None = None
    # Set (and stored by the scheduler) before threads_publish is called, so a worker that dies
    # inside that call comes back knowing the post may be live.
    publish_requested: bool = False
    last_created_at: AwareDatetime | None = None
    media_id: ThreadsId | None = None
    permalink: str | None = None
    published_at: AwareDatetime | None = None
    transient_failures: int = 0
    restarts: int = 0
    error_code: str | None = None


@dataclass(frozen=True, slots=True)
class ThreadsPublishTarget:
    """A Threads account checked as publishable right now (see threads_accounts)."""

    tenant_id: UUID
    account_id: UUID
    threads_user_id: str
    access_token: SecretStr


@dataclass(frozen=True, slots=True)
class PublishStep:
    outcome: StepOutcome
    progress: ThreadsPublishProgress
    retry_after: timedelta | None = None
    error_code: str | None = None
    # Problem codes from check_post(), or Threads' error code/subcode.
    details: dict[str, object] = field(default_factory=dict)
    # The account's access or permission is gone: mark it and ask an admin to reconnect.
    reconnect_required: bool = False


def _utc_now() -> datetime:
    return datetime.now(UTC)


class ThreadsPublisher:
    """Stateless apart from its collaborators; one instance can serve every publication."""

    def __init__(
        self,
        api: ThreadsApi,
        *,
        clock: Callable[[], datetime] = _utc_now,
        jitter: Callable[[int], int] = secrets.randbelow,
    ) -> None:
        self._api = api
        self._clock = clock
        self._jitter = jitter

    async def advance(
        self, target: ThreadsPublishTarget, post: ThreadsPost, progress: ThreadsPublishProgress
    ) -> PublishStep:
        """Make the next step of one publication. At most one Threads write per call."""
        if progress.stage is PublishStage.PUBLISHED:
            # A duplicate command or event: report the stored result, send nothing.
            return PublishStep(StepOutcome.PUBLISHED, progress)
        if progress.stage is PublishStage.FAILED:
            return PublishStep(StepOutcome.FAILED, progress, error_code=progress.error_code)
        fingerprint = post.fingerprint()
        if progress.content_fingerprint not in (None, fingerprint):
            return _failed(progress, "content_changed")
        problems = check_post(post)
        if problems:
            return _failed(progress, "post_not_allowed", details={"problems": problems})
        progress = progress.model_copy(update={"content_fingerprint": fingerprint})
        if progress.stage is PublishStage.RECONCILING or progress.container_id is not None:
            return await self._finish(target, post, progress)
        return await self._create(target, post, progress)

    async def lookup(self, target: ThreadsPublishTarget, media_id: str) -> ThreadsPostInfo:
        """Current id, permalink and type of a published post (status lookup for the UI)."""
        return await self._api.get_post(target.access_token, media_id)

    # ---- creating containers

    async def _create(
        self, target: ThreadsPublishTarget, post: ThreadsPost, progress: ThreadsPublishProgress
    ) -> PublishStep:
        now = self._clock()
        if progress.first_created_at is not None and now - progress.first_created_at > (
            CONTAINER_MAX_AGE
        ):
            return self._restart(progress, "container_expired", StepOutcome.CONTINUE)
        if not progress.item_container_ids:
            # Before anything exists: is today's publishing quota left?
            try:
                quota = await self._api.publishing_quota(
                    target.access_token, target.threads_user_id
                )
            except ThreadsApiError as exc:
                return self._on_error(progress, exc)
            if quota.usage >= quota.total:
                return PublishStep(
                    StepOutcome.RETRY_LATER,
                    progress,
                    retry_after=QUOTA_RETRY,
                    error_code="quota_exhausted",
                    details={"usage": quota.usage, "total": quota.total},
                )
        if post.media_type is ThreadsMediaType.CAROUSEL:
            if len(progress.item_container_ids) < len(post.media):
                return await self._create_item(target, post, progress, now)
            waiting = await self._items_ready(target, progress, now)
            if waiting is not None:
                return waiting
        elif any(_expiring(item, now) for item in post.media):
            return PublishStep(StepOutcome.MEDIA_EXPIRED, progress, error_code="media_url_expiring")
        request = _post_request(post, progress.item_container_ids)
        try:
            container_id = await self._api.create_container(
                target.access_token, target.threads_user_id, request
            )
        except ThreadsApiError as exc:
            # A lost answer may have left an orphan container: harmless, it never publishes.
            return self._on_error(progress, exc)
        progress = progress.model_copy(
            update={
                "stage": PublishStage.PROCESSING,
                "container_id": container_id,
                "first_created_at": progress.first_created_at or now,
                "last_created_at": now,
                "transient_failures": 0,
            }
        )
        return PublishStep(StepOutcome.WAIT, progress, retry_after=FIRST_CHECK_AFTER)

    async def _create_item(
        self,
        target: ThreadsPublishTarget,
        post: ThreadsPost,
        progress: ThreadsPublishProgress,
        now: datetime,
    ) -> PublishStep:
        item = post.media[len(progress.item_container_ids)]
        if _expiring(item, now):
            return PublishStep(StepOutcome.MEDIA_EXPIRED, progress, error_code="media_url_expiring")
        try:
            item_id = await self._api.create_container(
                target.access_token, target.threads_user_id, _item_request(item)
            )
        except ThreadsApiError as exc:
            return self._on_error(progress, exc)
        progress = progress.model_copy(
            update={
                "stage": PublishStage.CREATING_ITEMS,
                "item_container_ids": (*progress.item_container_ids, item_id),
                "first_created_at": progress.first_created_at or now,
                "last_created_at": now,
                "transient_failures": 0,
            }
        )
        return PublishStep(StepOutcome.CONTINUE, progress)

    async def _items_ready(
        self, target: ThreadsPublishTarget, progress: ThreadsPublishProgress, now: datetime
    ) -> PublishStep | None:
        # Read-only checks, at most 20; the carousel container needs every item FINISHED.
        states: list[ContainerState] = []
        for item_id in progress.item_container_ids:
            try:
                states.append(await self._api.container_status(target.access_token, item_id))
            except ThreadsApiError as exc:
                return self._on_error(progress, exc)
        return self._waiting(progress, states, now)

    # ---- waiting, publishing, reconciling

    async def _finish(
        self, target: ThreadsPublishTarget, post: ThreadsPost, progress: ThreadsPublishProgress
    ) -> PublishStep:
        if progress.container_id is None:
            raise ValueError("a reconciling publication must have a container id")
        now = self._clock()
        try:
            state = await self._api.container_status(target.access_token, progress.container_id)
        except ThreadsApiError as exc:
            if progress.publish_requested:
                # The post may be live: no failure, whatever the reason.
                return self._unknown(progress, "reconcile_pending", reconnect=exc.token_invalid)
            return self._on_error(progress, exc)
        if state.status is ContainerStatus.PUBLISHED:
            return await self._reconcile(target, post, progress)
        # Not published (yet): whatever was attempted before did not go live.
        progress = progress.model_copy(update={"stage": PublishStage.PROCESSING})
        if state.status is ContainerStatus.FINISHED:
            if not progress.publish_requested:
                return PublishStep(
                    StepOutcome.CONTINUE, progress.model_copy(update={"publish_requested": True})
                )
            return await self._publish(target, progress, now)
        # Still processing, failed or expired: a publish asked for earlier did not happen.
        progress = progress.model_copy(update={"publish_requested": False})
        waiting = self._waiting(progress, [state], now)
        if waiting is None:  # pragma: no cover - FINISHED and PUBLISHED are handled above
            raise ValueError(f"unexpected container status {state.status!r}")
        return waiting

    def _waiting(
        self, progress: ThreadsPublishProgress, states: Sequence[ContainerState], now: datetime
    ) -> PublishStep | None:
        """None when every container is FINISHED; otherwise the step to return."""
        for state in states:
            if state.status is ContainerStatus.ERROR:
                if state.error_message in _VIDEO_DOWNLOAD_ERRORS:
                    return self._restart(progress, "media_unavailable", StepOutcome.MEDIA_EXPIRED)
                return _failed(
                    progress, "media_rejected", details={"threads_error": state.error_message}
                )
            if state.status in (ContainerStatus.EXPIRED, ContainerStatus.PUBLISHED):
                # An item expired, or was used elsewhere: nothing of this post is live.
                return self._restart(progress, "container_expired", StepOutcome.CONTINUE)
        if all(state.status is ContainerStatus.FINISHED for state in states):
            return None
        started = progress.last_created_at or now
        if now - started > MAX_PROCESSING:
            return _failed(progress, "processing_timeout")
        return PublishStep(StepOutcome.WAIT, progress, retry_after=POLL_INTERVAL)

    async def _publish(
        self, target: ThreadsPublishTarget, progress: ThreadsPublishProgress, now: datetime
    ) -> PublishStep:
        if progress.container_id is None:
            raise ValueError("publishing needs a container id")
        try:
            media_id = await self._api.publish(
                target.access_token, target.threads_user_id, progress.container_id
            )
        except ThreadsApiError as exc:
            if exc.ambiguous:
                # Threads may have published. Never call publish blind: reconcile first.
                logger.warning(
                    "threads publish answer lost: account=%s code=%s", target.account_id, exc.code
                )
                return self._unknown(
                    progress.model_copy(update={"stage": PublishStage.RECONCILING}),
                    "publish_unconfirmed",
                )
            # A clear refusal: nothing was published.
            return self._on_error(progress.model_copy(update={"publish_requested": False}), exc)
        progress = progress.model_copy(
            update={
                "stage": PublishStage.PUBLISHED,
                "media_id": media_id,
                "published_at": now,
                "transient_failures": 0,
                "error_code": None,
            }
        )
        return PublishStep(StepOutcome.PUBLISHED, await self._with_permalink(target, progress))

    async def _with_permalink(
        self, target: ThreadsPublishTarget, progress: ThreadsPublishProgress
    ) -> ThreadsPublishProgress:
        if progress.media_id is None:
            raise ValueError("a permalink needs a media id")
        try:
            info = await self._api.get_post(target.access_token, progress.media_id)
        except ThreadsApiError as exc:
            # The post is live either way; lookup() can fetch the permalink later.
            logger.warning(
                "threads permalink lookup failed: account=%s code=%s", target.account_id, exc.code
            )
            return progress
        return progress.model_copy(update={"permalink": info.permalink})

    async def _reconcile(
        self, target: ThreadsPublishTarget, post: ThreadsPost, progress: ThreadsPublishProgress
    ) -> PublishStep:
        """The container is PUBLISHED but the media id was lost: find the post it became."""
        progress = progress.model_copy(update={"stage": PublishStage.RECONCILING})
        since = (progress.first_created_at or self._clock()) - RECONCILE_SLACK
        try:
            posts = await self._api.recent_posts(
                target.access_token, target.threads_user_id, since=since
            )
        except ThreadsApiError:
            return self._unknown(progress, "reconcile_pending")
        expected = _PUBLISHED_TYPE[post.media_type]
        matches = [
            item
            for item in posts
            if item.media_type == expected and (item.text or "") == (post.text or "")
        ]
        if len(matches) != 1:
            # Zero or several candidates: a person has to look. Never publish again.
            return self._unknown(progress, "needs_operator", details={"candidates": len(matches)})
        match = matches[0]
        return PublishStep(
            StepOutcome.PUBLISHED,
            progress.model_copy(
                update={
                    "stage": PublishStage.PUBLISHED,
                    "media_id": match.id,
                    "permalink": match.permalink,
                    "published_at": match.timestamp or self._clock(),
                    "error_code": None,
                }
            ),
        )

    # ---- outcomes

    def _unknown(
        self,
        progress: ThreadsPublishProgress,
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

    def _restart(
        self, progress: ThreadsPublishProgress, code: str, outcome: StepOutcome
    ) -> PublishStep:
        # Only called when nothing of this post is live, so starting over cannot duplicate it.
        if progress.restarts >= MAX_RESTARTS:
            return _failed(progress, code)
        fresh = ThreadsPublishProgress(
            content_fingerprint=progress.content_fingerprint,
            restarts=progress.restarts + 1,
            error_code=code,
        )
        return PublishStep(outcome, fresh, error_code=code)

    def _on_error(self, progress: ThreadsPublishProgress, exc: ThreadsApiError) -> PublishStep:
        """A failed call that published nothing (creation, a read, or a clear publish refusal)."""
        details: dict[str, object] = {"threads_code": exc.code, "threads_subcode": exc.subcode}
        if exc.token_invalid:
            return _failed(progress, "access_revoked", details=details, reconnect=True)
        if exc.permission_denied:
            return _failed(progress, "permission_missing", details=details, reconnect=True)
        if not exc.transient:
            return _failed(progress, "threads_rejected", details=details)
        failures = progress.transient_failures + 1
        if failures > MAX_TRANSIENT_FAILURES:
            return _failed(progress, "retries_exhausted", details=details)
        base = THROTTLE_RETRY if exc.throttled else min(RETRY_BASE * 2 ** (failures - 1), RETRY_CAP)
        return PublishStep(
            StepOutcome.RETRY_LATER,
            progress.model_copy(update={"transient_failures": failures}),
            retry_after=self._backoff(base),
            error_code="throttled" if exc.throttled else "threads_unavailable",
            details=details,
        )

    def _backoff(self, base: timedelta) -> timedelta:
        # Up to 20% jitter so many publications do not come back in the same second.
        spread = int(base.total_seconds()) // 5
        return base + timedelta(seconds=self._jitter(spread + 1))


def _failed(
    progress: ThreadsPublishProgress,
    code: str,
    *,
    details: dict[str, object] | None = None,
    reconnect: bool = False,
) -> PublishStep:
    if (
        progress.media_id is not None
        or progress.publish_requested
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


def _item_request(item: ThreadsMedia) -> ContainerRequest:
    url = str(item.url)
    return ContainerRequest(
        media_type=ThreadsMediaType(item.kind.value),
        image_url=url if item.kind is ThreadsMediaKind.IMAGE else None,
        video_url=url if item.kind is ThreadsMediaKind.VIDEO else None,
        is_carousel_item=True,
        alt_text=item.alt_text,
    )


def _post_request(post: ThreadsPost, children: tuple[str, ...]) -> ContainerRequest:
    single = (
        post.media[0]
        if post.media_type in (ThreadsMediaType.IMAGE, ThreadsMediaType.VIDEO)
        else None
    )
    url = str(single.url) if single is not None else None
    return ContainerRequest(
        media_type=post.media_type,
        text=post.text,
        image_url=url if post.media_type is ThreadsMediaType.IMAGE else None,
        video_url=url if post.media_type is ThreadsMediaType.VIDEO else None,
        children=children,
        alt_text=single.alt_text if single is not None else None,
        link_attachment=post.link_attachment,
        topic_tag=post.topic_tag,
        reply_control=post.reply_control.value if post.reply_control is not None else None,
        is_made_with_ai=post.made_with_ai,
    )
