"""Uploading one approved video to YouTube (NRC-37): the step machine the scheduler drives.

The publication scheduler (NRC-14) owns timing, retries across restarts and the publication
record. It calls ``YouTubePublisher.advance()`` and stores the returned ``progress`` (plain JSON,
``progress.model_dump(mode="json")``) before it calls again. Each call makes at most one YouTube
write, so every provider identifier is stored before the next stage starts:

    (long-upload check) -> start resumable session -> one chunk per call
    -> mark the last chunk -> last chunk -> videos.list until processed

Why this cannot upload a video twice:
- Only the last byte of a resumable session creates a video, and a session can create one video.
  A new session is started only while the last chunk has never been sent (``final_chunk_requested``
  is stored before it is), so a restarted session cannot duplicate a video.
- A lost answer to any chunk asks YouTube how much it stored (an empty PUT) before sending more.
  A lost answer to the last chunk, then an expired session, is UNKNOWN: the video may exist. It
  is never sent again from here; an operator checks the channel.

Approved content is bound by ``YouTubeVideo.fingerprint()`` (metadata, audience, disclosures,
privacy and the media's identity and SHA-256). A progress started for one fingerprint refuses any
other video. Nothing is shortened or changed here: a video over a limit is refused.

Privacy: the requested privacy is always sent (YouTube defaults to public since 2 Nov 2026) and
must be one the target allows (private only until the Google project passes YouTube's audit).
The privacy reported back by videos.list is what counts: a video asked to be public that YouTube
keeps private ends COMPLETED with ``status`` PRIVATE, never as a public post.
"""

import hashlib
import json
import logging
import secrets
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Annotated, Final, Protocol
from uuid import UUID

from pydantic import AfterValidator, AwareDatetime, BaseModel, ConfigDict, Field, SecretStr

from app.core.crypto import TokenCipher, TokenDecryptError
from app.services.channel_capabilities.youtube import (
    DESCRIPTION_MAX_BYTES,
    LONG_UPLOAD_SECONDS,
    MAX_DURATION_SECONDS,
    MAX_FILE_BYTES,
    SHORT_MAX_SECONDS,
    TAGS_MAX_CHARS,
    TITLE_MAX_CHARS,
)
from app.services.youtube_api import (
    ChunkResult,
    VideoInfo,
    YouTubeApi,
    YouTubeApiError,
)

logger = logging.getLogger(__name__)

# YouTube lists the video soon after the upload; processing can take hours for long videos.
# Deadlines are UTC wall time on purpose: they are stored in the progress and checked by
# whichever worker resumes it, so a process-local monotonic clock cannot carry them.
FIRST_CHECK_AFTER: Final = timedelta(seconds=30)
POLL_INTERVAL: Final = timedelta(minutes=1)
SLOW_POLL_INTERVAL: Final = timedelta(minutes=10)
SLOW_POLL_AFTER: Final = timedelta(minutes=30)
MAX_PROCESSING: Final = timedelta(hours=24)
NOT_LISTED_GRACE: Final = timedelta(minutes=10)
# Bounded retries (PY-133): transient failures in a row, and fresh sessions after an expired one.
MAX_TRANSIENT_FAILURES: Final = 5
MAX_RESTARTS: Final = 2
RETRY_BASE: Final = timedelta(seconds=30)
RETRY_CAP: Final = timedelta(minutes=15)
THROTTLE_RETRY: Final = timedelta(minutes=15)
# The upload bucket is daily (100 calls by default for the whole project).
QUOTA_RETRY: Final = timedelta(hours=1)
RECONCILE_RETRY: Final = timedelta(minutes=5)
_DAILY_QUOTA_REASONS: Final = frozenset({"quotaExceeded", "uploadLimitExceeded"})
# YouTube refuses "<" and ">" in titles and descriptions.
_FORBIDDEN_TEXT: Final = frozenset("<>")
_ROTATED: Final = frozenset({"clockwise", "counterClockwise"})


class YouTubeFormat(StrEnum):
    # Both are videos.insert uploads; YouTube itself classifies an eligible upload as a Short.
    VIDEO = "video"
    SHORT = "short"


class PrivacyStatus(StrEnum):
    PRIVATE = "private"
    UNLISTED = "unlisted"
    PUBLIC = "public"


class MediaUnavailableError(Exception):
    """The video bytes cannot be read now (e.g. an expired link). Never carries the link."""


class VideoSource(Protocol):
    """Reads the approved video's bytes, e.g. ranged GETs on its versioned S3 object."""

    async def read(self, offset: int, length: int) -> bytes:
        """Exactly ``length`` bytes from ``offset``, or MediaUnavailableError."""
        ...


def _display_text(value: str) -> str:
    # NFC, so the fingerprint and the length checks see the text YouTube will store.
    return unicodedata.normalize("NFC", value)


DisplayText = Annotated[str, AfterValidator(_display_text)]


class YouTubeMedia(BaseModel):
    """The validated video file (NRC-3/NRC-9 record), as approved."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    # Stable identity of the approved media (e.g. asset id and version).
    media_ref: str = Field(min_length=1, max_length=200)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    size_bytes: int = Field(ge=1)
    mime_type: str = Field(min_length=1, max_length=100)
    duration_ms: int = Field(ge=1)
    # Display size (after any rotation), used for the Shorts square-or-vertical rule.
    width: int = Field(ge=1)
    height: int = Field(ge=1)


class YouTubeVideo(BaseModel):
    """The exact upload. The scheduler builds it from the approved creative and its settings.

    privacy_status, made_for_kids, contains_synthetic_media and has_paid_product_placement have
    no defaults: each one is an explicit decision recorded with the approval.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    format: YouTubeFormat
    title: DisplayText = Field(max_length=1000)
    description: DisplayText = Field(default="", max_length=20_000)
    tags: tuple[DisplayText, ...] = Field(default=(), max_length=100)
    category_id: str | None = Field(default=None, pattern=r"^[0-9]{1,4}$")
    default_language: str | None = Field(
        default=None, max_length=35, pattern=r"^[A-Za-z]{2,3}(-[A-Za-z0-9]{1,8})*$"
    )
    privacy_status: PrivacyStatus
    made_for_kids: bool
    contains_synthetic_media: bool
    has_paid_product_placement: bool
    notify_subscribers: bool = False
    media: YouTubeMedia

    def fingerprint(self) -> str:
        """SHA-256 of everything approved, including the media's identity and hash."""
        canonical = json.dumps(
            self.model_dump(mode="json"), sort_keys=True, ensure_ascii=False, allow_nan=False
        )
        return hashlib.sha256(canonical.encode()).hexdigest()

    def resource(self) -> dict[str, object]:
        """The video resource for videos.insert. Every audience and disclosure flag is explicit."""
        snippet: dict[str, object] = {
            "title": self.title,
            "description": self.description,
            "tags": list(self.tags),
        }
        if self.category_id is not None:
            snippet["categoryId"] = self.category_id
        if self.default_language is not None:
            snippet["defaultLanguage"] = self.default_language
        return {
            "snippet": snippet,
            "status": {
                "privacyStatus": self.privacy_status.value,
                "selfDeclaredMadeForKids": self.made_for_kids,
                "containsSyntheticMedia": self.contains_synthetic_media,
            },
            "paidProductPlacementDetails": {
                "hasPaidProductPlacement": self.has_paid_product_placement
            },
        }


def tags_length(tags: tuple[str, ...]) -> int:
    """Length as YouTube counts it: commas count, a tag with a space counts its two quotes."""
    if not tags:
        return 0
    return sum(len(tag) + (2 if " " in tag else 0) for tag in tags) + len(tags) - 1


def check_video(video: YouTubeVideo, *, allowed_privacy: frozenset[PrivacyStatus]) -> list[str]:
    """What stops this video from being uploaded; empty when nothing does.

    Run it after any channel adaptation and again right before dispatch. Codes: TITLE_REQUIRED,
    TITLE_TOO_LONG, TITLE_INVALID_CHARACTERS, DESCRIPTION_TOO_LONG,
    DESCRIPTION_INVALID_CHARACTERS, TAGS_TOO_LONG, MEDIA_TYPE, FILE_TOO_LARGE, VIDEO_TOO_LONG,
    SHORT_TOO_LONG, SHORT_NOT_VERTICAL, PRIVACY_NOT_ALLOWED.
    """
    problems: list[str] = []
    if not video.title.strip():
        problems.append("TITLE_REQUIRED")
    if len(video.title) > TITLE_MAX_CHARS:
        problems.append("TITLE_TOO_LONG")
    if _FORBIDDEN_TEXT & set(video.title):
        problems.append("TITLE_INVALID_CHARACTERS")
    if len(video.description.encode()) > DESCRIPTION_MAX_BYTES:
        problems.append("DESCRIPTION_TOO_LONG")
    if _FORBIDDEN_TEXT & set(video.description):
        problems.append("DESCRIPTION_INVALID_CHARACTERS")
    if tags_length(video.tags) > TAGS_MAX_CHARS:
        problems.append("TAGS_TOO_LONG")
    problems.extend(_media_problems(video))
    if video.privacy_status not in allowed_privacy:
        problems.append("PRIVACY_NOT_ALLOWED")
    return problems


def _media_problems(video: YouTubeVideo) -> list[str]:
    media = video.media
    problems: list[str] = []
    mime = media.mime_type.lower()
    if not (mime.startswith("video/") or mime == "application/octet-stream"):
        problems.append("MEDIA_TYPE")
    if media.size_bytes > MAX_FILE_BYTES:
        problems.append("FILE_TOO_LARGE")
    if media.duration_ms > MAX_DURATION_SECONDS * 1000:
        problems.append("VIDEO_TOO_LONG")
    if video.format is YouTubeFormat.SHORT:
        if media.duration_ms > SHORT_MAX_SECONDS * 1000:
            problems.append("SHORT_TOO_LONG")
        if media.width > media.height:
            problems.append("SHORT_NOT_VERTICAL")
    return problems


def short_eligible(info: VideoInfo) -> bool | None:
    """Within YouTube's Shorts rules by what YouTube measured; None when it has not said yet."""
    if info.duration_ms is None or info.width is None or info.height is None:
        return None
    width, height = info.width, info.height
    if info.rotation in _ROTATED:
        width, height = height, width
    return info.duration_ms <= SHORT_MAX_SECONDS * 1000 and width <= height


class UploadStage(StrEnum):
    NOT_STARTED = "not_started"
    UPLOADING = "uploading"
    # The last chunk's answer was lost: asking YouTube before anything else.
    RECONCILING = "reconciling"
    PROCESSING = "processing"
    COMPLETED = "completed"
    # A video exists on YouTube but YouTube rejected it or could not process it. Not visible.
    REJECTED = "rejected"
    # Nothing was created on YouTube.
    FAILED = "failed"


class VideoStatus(StrEnum):
    """What the UI shows. Only PUBLIC means a publicly visible post."""

    NOT_SENT = "NOT_SENT"
    UPLOADING = "UPLOADING"
    UPLOADED = "UPLOADED"
    PROCESSING = "PROCESSING"
    PRIVATE = "PRIVATE"
    UNLISTED = "UNLISTED"
    PUBLIC = "PUBLIC"
    REJECTED = "REJECTED"
    FAILED = "FAILED"
    UNKNOWN = "UNKNOWN"


class StepOutcome(StrEnum):
    # Call advance() again now.
    CONTINUE = "CONTINUE"
    # YouTube is processing the video: call again after retry_after.
    WAIT = "WAIT"
    # Nothing new was created; a transient failure, throttling or quota. Call again later.
    RETRY_LATER = "RETRY_LATER"
    # The video bytes could not be read. Provide a fresh source for the same media and call again.
    MEDIA_UNAVAILABLE = "MEDIA_UNAVAILABLE"
    # The video may exist. Call again after retry_after to reconcile; never start a new upload
    # for it. Stays UNKNOWN with error_code needs_operator if it cannot be confirmed.
    UNKNOWN = "UNKNOWN"
    # Processed. progress.status says PRIVATE, UNLISTED or PUBLIC as YouTube reports it.
    COMPLETED = "COMPLETED"
    REJECTED = "REJECTED"
    FAILED = "FAILED"


VideoId = Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{6,32}$")]


class YouTubeUploadProgress(BaseModel):
    """Everything advance() needs to resume after a restart. Store it after every call.

    The resumable session URI is stored encrypted (bound to tenant, account and content): with
    an access token it can finish the upload.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    stage: UploadStage = UploadStage.NOT_STARTED
    content_fingerprint: str | None = None
    session_uri_encrypted: str | None = None
    session_started_at: AwareDatetime | None = None
    bytes_confirmed: int = Field(default=0, ge=0)
    # Stored before the last chunk is sent: from then on a lost answer may mean the video exists.
    final_chunk_requested: bool = False
    # A chunk's answer was lost: ask YouTube what it stored before sending more.
    status_check_needed: bool = False
    video_id: VideoId | None = None
    uploaded_at: AwareDatetime | None = None
    upload_status: str | None = Field(default=None, max_length=32)
    privacy_status: PrivacyStatus | None = None
    processing_status: str | None = Field(default=None, max_length=32)
    rejection_reason: str | None = Field(default=None, max_length=64)
    short_eligible: bool | None = None
    duration_ms: int | None = None
    last_checked_at: AwareDatetime | None = None
    transient_failures: int = 0
    restarts: int = 0
    error_code: str | None = Field(default=None, max_length=64)

    @property
    def status(self) -> VideoStatus:
        if self.stage is UploadStage.COMPLETED and self.privacy_status is not None:
            return VideoStatus(self.privacy_status.value.upper())
        if self.stage is UploadStage.PROCESSING:
            return VideoStatus.UPLOADED if self.last_checked_at is None else VideoStatus.PROCESSING
        return {
            UploadStage.NOT_STARTED: VideoStatus.NOT_SENT,
            UploadStage.UPLOADING: VideoStatus.UPLOADING,
            UploadStage.RECONCILING: VideoStatus.UNKNOWN,
            UploadStage.REJECTED: VideoStatus.REJECTED,
            UploadStage.FAILED: VideoStatus.FAILED,
        }.get(self.stage, VideoStatus.UNKNOWN)

    @property
    def is_public(self) -> bool:
        return self.status is VideoStatus.PUBLIC


@dataclass(frozen=True, slots=True)
class YouTubePublishTarget:
    """A YouTube channel checked as publishable right now (youtube_accounts.load_publish_target).

    Reuse it while access_expires_at is ahead; load a new one after that or after RETRY_LATER
    with error_code access_token_rejected.
    """

    tenant_id: UUID
    account_id: UUID
    channel_id: str
    access_token: SecretStr
    access_expires_at: datetime
    allowed_privacy: frozenset[PrivacyStatus]


@dataclass(frozen=True, slots=True)
class UploadStep:
    outcome: StepOutcome
    progress: YouTubeUploadProgress
    retry_after: timedelta | None = None
    error_code: str | None = None
    # Problem codes from check_video(), or YouTube's error reason.
    details: dict[str, object] = field(default_factory=dict)


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _session_context(target: YouTubePublishTarget, fingerprint: str) -> str:
    return f"youtube-upload:{target.tenant_id}:{target.account_id}:{fingerprint}"


class YouTubePublisher:
    """Stateless apart from its collaborators; one instance can serve every publication."""

    def __init__(
        self,
        api: YouTubeApi,
        cipher: TokenCipher,
        *,
        chunk_bytes: int,
        clock: Callable[[], datetime] = _utc_now,
        jitter: Callable[[int], int] = secrets.randbelow,
    ) -> None:
        self._api = api
        self._cipher = cipher
        self._chunk_bytes = chunk_bytes
        self._clock = clock
        self._jitter = jitter

    async def advance(
        self,
        target: YouTubePublishTarget,
        video: YouTubeVideo,
        progress: YouTubeUploadProgress,
        source: VideoSource,
    ) -> UploadStep:
        """Make the next step of one upload. At most one YouTube write per call."""
        match progress.stage:
            case UploadStage.COMPLETED:
                # A duplicate command or event: report the stored result, send nothing.
                return UploadStep(StepOutcome.COMPLETED, progress)
            case UploadStage.REJECTED:
                return UploadStep(StepOutcome.REJECTED, progress, error_code=progress.error_code)
            case UploadStage.FAILED:
                return UploadStep(StepOutcome.FAILED, progress, error_code=progress.error_code)
            case _:
                pass
        fingerprint = video.fingerprint()
        if progress.content_fingerprint not in (None, fingerprint):
            if _may_exist(progress):
                # Whatever was sent stays as sent; a person decides what to do with it.
                return self._unknown(progress, "content_changed_after_upload")
            return _failed(progress, "content_changed")
        if progress.stage is UploadStage.PROCESSING:
            return await self._confirm(target, video, progress)
        if progress.stage is UploadStage.RECONCILING:
            return await self._reconcile(target, video, progress)
        if not progress.final_chunk_requested:
            problems = check_video(video, allowed_privacy=target.allowed_privacy)
            if problems:
                return _failed(progress, "video_not_allowed", details={"problems": problems})
        progress = progress.model_copy(update={"content_fingerprint": fingerprint})
        if progress.stage is UploadStage.NOT_STARTED or progress.session_uri_encrypted is None:
            return await self._start(target, video, progress)
        return await self._send(target, video, progress, source)

    async def lookup(self, target: YouTubePublishTarget, video_id: str) -> VideoInfo | None:
        """Current status and privacy of an uploaded video (1 quota unit)."""
        return await self._api.get_video(target.access_token, video_id)

    # ---- starting a session

    async def _start(
        self, target: YouTubePublishTarget, video: YouTubeVideo, progress: YouTubeUploadProgress
    ) -> UploadStep:
        if video.media.duration_ms > LONG_UPLOAD_SECONDS * 1000:
            refused = await self._long_uploads_refused(target, progress)
            if refused is not None:
                return refused
        try:
            session = await self._api.start_upload(
                target.access_token,
                video.resource(),
                size_bytes=video.media.size_bytes,
                mime_type=video.media.mime_type,
                notify_subscribers=video.notify_subscribers,
            )
        except YouTubeApiError as exc:
            # Starting a session creates no video: any failure here is safe to retry.
            return self._on_error(progress, exc)
        fingerprint = video.fingerprint()
        progress = progress.model_copy(
            update={
                "stage": UploadStage.UPLOADING,
                "session_uri_encrypted": self._cipher.encrypt(
                    session.get_secret_value(), context=_session_context(target, fingerprint)
                ),
                "session_started_at": self._clock(),
                "bytes_confirmed": 0,
                "final_chunk_requested": False,
                "status_check_needed": False,
                "transient_failures": 0,
            }
        )
        return UploadStep(StepOutcome.CONTINUE, progress)

    async def _long_uploads_refused(
        self, target: YouTubePublishTarget, progress: YouTubeUploadProgress
    ) -> UploadStep | None:
        try:
            channels = await self._api.my_channels(target.access_token)
        except YouTubeApiError as exc:
            return self._on_error(progress, exc)
        channel = next((c for c in channels if c.id == target.channel_id), None)
        status = channel.long_uploads_status if channel is not None else None
        if status == "allowed":
            return None
        return _failed(progress, "long_upload_not_allowed", details={"long_uploads_status": status})

    # ---- sending chunks

    def _session(
        self, target: YouTubePublishTarget, progress: YouTubeUploadProgress
    ) -> SecretStr | None:
        if progress.session_uri_encrypted is None or progress.content_fingerprint is None:
            return None
        try:
            return SecretStr(
                self._cipher.decrypt(
                    progress.session_uri_encrypted,
                    context=_session_context(target, progress.content_fingerprint),
                )
            )
        except TokenDecryptError:
            return None

    async def _send(
        self,
        target: YouTubePublishTarget,
        video: YouTubeVideo,
        progress: YouTubeUploadProgress,
        source: VideoSource,
    ) -> UploadStep:
        session = self._session(target, progress)
        if session is None:
            # Another key, account or content: this session cannot be used.
            return self._session_lost(progress, "session_unreadable")
        total = video.media.size_bytes
        if progress.status_check_needed:
            try:
                answer = await self._api.upload_status(target.access_token, session, total=total)
            except YouTubeApiError as exc:
                return self._chunk_error(progress, exc, last=False)
            return self._after_chunk(progress, answer, total)
        offset = progress.bytes_confirmed
        length = min(self._chunk_bytes, total - offset)
        last = offset + length >= total
        if last and not progress.final_chunk_requested:
            # Stored by the scheduler before the bytes that may create the video are sent.
            return UploadStep(
                StepOutcome.CONTINUE, progress.model_copy(update={"final_chunk_requested": True})
            )
        try:
            data = await source.read(offset, length)
        except MediaUnavailableError:
            return UploadStep(
                StepOutcome.MEDIA_UNAVAILABLE, progress, error_code="media_unavailable"
            )
        if len(data) != length:
            return UploadStep(
                StepOutcome.MEDIA_UNAVAILABLE, progress, error_code="media_short_read"
            )
        try:
            answer = await self._api.upload_chunk(
                target.access_token, session, data, offset=offset, total=total
            )
        except YouTubeApiError as exc:
            return self._chunk_error(progress, exc, last=last)
        return self._after_chunk(progress, answer, total)

    def _after_chunk(
        self, progress: YouTubeUploadProgress, answer: ChunkResult, total: int
    ) -> UploadStep:
        if answer.complete:
            return self._uploaded(progress, answer)
        stored = min(answer.next_offset, total)
        return UploadStep(
            StepOutcome.CONTINUE,
            progress.model_copy(
                update={
                    "stage": UploadStage.UPLOADING,
                    "bytes_confirmed": stored,
                    # YouTube does not have the end yet, so no video exists: the flag can drop.
                    "final_chunk_requested": progress.final_chunk_requested and stored >= total,
                    "status_check_needed": False,
                    "transient_failures": 0,
                    "error_code": None,
                }
            ),
        )

    def _uploaded(self, progress: YouTubeUploadProgress, answer: ChunkResult) -> UploadStep:
        privacy = _privacy(answer.privacy_status)
        progress = progress.model_copy(
            update={
                "stage": UploadStage.PROCESSING,
                "video_id": answer.video_id,
                "uploaded_at": self._clock(),
                "upload_status": answer.upload_status,
                "privacy_status": privacy,
                "session_uri_encrypted": None,
                "status_check_needed": False,
                "transient_failures": 0,
                "error_code": None,
            }
        )
        return UploadStep(StepOutcome.WAIT, progress, retry_after=FIRST_CHECK_AFTER)

    def _chunk_error(
        self, progress: YouTubeUploadProgress, exc: YouTubeApiError, *, last: bool
    ) -> UploadStep:
        if exc.status == 404:
            return self._session_lost(progress, "session_expired")
        # Whatever happened, ask YouTube what it stored before sending more bytes.
        progress = progress.model_copy(update={"status_check_needed": True})
        if not (last or progress.final_chunk_requested):
            return self._on_error(progress, exc)
        if exc.throttled or exc.token_invalid:
            # Refused before it was processed (quota, rate limit, access token): no video.
            return self._on_error(progress, exc)
        # A lost or unexpected answer to the last bytes: the video may exist.
        logger.warning(
            "youtube last chunk unconfirmed: status=%s reason=%s", exc.status, exc.reason
        )
        return self._unknown(
            progress.model_copy(update={"stage": UploadStage.RECONCILING}), "upload_unconfirmed"
        )

    def _session_lost(self, progress: YouTubeUploadProgress, code: str) -> UploadStep:
        if progress.final_chunk_requested:
            # The last bytes may have created the video before the session went away.
            return self._unknown(
                progress.model_copy(
                    update={"stage": UploadStage.RECONCILING, "session_uri_encrypted": None}
                ),
                "needs_operator",
                details={"reason": code},
            )
        return self._restart(progress, code)

    # ---- reconciling a lost last answer

    async def _reconcile(
        self, target: YouTubePublishTarget, video: YouTubeVideo, progress: YouTubeUploadProgress
    ) -> UploadStep:
        session = self._session(target, progress)
        if session is None:
            return self._unknown(progress, "needs_operator")
        total = video.media.size_bytes
        try:
            answer = await self._api.upload_status(target.access_token, session, total=total)
        except YouTubeApiError as exc:
            if exc.status == 404:
                return self._unknown(
                    progress.model_copy(update={"session_uri_encrypted": None}),
                    "needs_operator",
                    details={"reason": "session_expired"},
                )
            return self._unknown(progress, "reconcile_pending")
        return self._after_chunk(progress, answer, total)

    # ---- confirming with videos.list

    async def _confirm(
        self, target: YouTubePublishTarget, video: YouTubeVideo, progress: YouTubeUploadProgress
    ) -> UploadStep:
        if progress.video_id is None:
            raise ValueError("a processing upload must have a video id")
        now = self._clock()
        try:
            info = await self._api.get_video(target.access_token, progress.video_id)
        except YouTubeApiError as exc:
            # A read: the video exists either way, so this never fails the upload.
            failures = progress.transient_failures + 1
            if failures > MAX_TRANSIENT_FAILURES:
                return self._unknown(progress, "status_unconfirmed")
            return UploadStep(
                StepOutcome.RETRY_LATER,
                progress.model_copy(update={"transient_failures": failures}),
                retry_after=self._backoff(min(RETRY_BASE * 2 ** (failures - 1), RETRY_CAP)),
                error_code="youtube_unavailable",
                details={"youtube_reason": exc.reason, "status": exc.status},
            )
        uploaded_at = progress.uploaded_at or now
        if info is None:
            if now - uploaded_at < NOT_LISTED_GRACE:
                return UploadStep(StepOutcome.WAIT, progress, retry_after=POLL_INTERVAL)
            return self._unknown(progress, "video_not_found")
        progress = progress.model_copy(
            update={
                "upload_status": info.upload_status,
                "privacy_status": _privacy(info.privacy_status),
                "processing_status": info.processing_status,
                "duration_ms": info.duration_ms or progress.duration_ms,
                "short_eligible": short_eligible(info)
                if video.format is YouTubeFormat.SHORT
                else None,
                "last_checked_at": now,
                "transient_failures": 0,
            }
        )
        return self._from_status(progress, info, now - uploaded_at)

    def _from_status(
        self, progress: YouTubeUploadProgress, info: VideoInfo, elapsed: timedelta
    ) -> UploadStep:
        match info.upload_status:
            case "processed":
                if progress.privacy_status is None:
                    return self._unknown(progress, "unexpected_privacy")
                return UploadStep(
                    StepOutcome.COMPLETED,
                    progress.model_copy(
                        update={"stage": UploadStage.COMPLETED, "error_code": None}
                    ),
                )
            case "uploaded":
                if info.processing_status in ("failed", "terminated"):
                    return _rejected(
                        progress, info.processing_failure_reason or "processing_failed"
                    )
                if elapsed > MAX_PROCESSING:
                    return self._unknown(progress, "processing_timeout")
                interval = SLOW_POLL_INTERVAL if elapsed > SLOW_POLL_AFTER else POLL_INTERVAL
                return UploadStep(StepOutcome.WAIT, progress, retry_after=interval)
            case "rejected":
                return _rejected(progress, info.rejection_reason or "rejected")
            case "failed":
                return _rejected(progress, info.failure_reason or "failed")
            case "deleted":
                return _rejected(progress, "deleted")
            case _:
                return self._unknown(progress, "unexpected_status")

    # ---- outcomes

    def _unknown(
        self,
        progress: YouTubeUploadProgress,
        code: str,
        *,
        details: dict[str, object] | None = None,
    ) -> UploadStep:
        stage = progress.stage
        if stage not in (UploadStage.PROCESSING, UploadStage.RECONCILING):
            stage = UploadStage.RECONCILING
        return UploadStep(
            StepOutcome.UNKNOWN,
            progress.model_copy(update={"stage": stage, "error_code": code}),
            retry_after=self._backoff(RECONCILE_RETRY),
            error_code=code,
            details=details or {},
        )

    def _restart(self, progress: YouTubeUploadProgress, code: str) -> UploadStep:
        # Only called while the last chunk was never sent, so no video can exist.
        if progress.restarts >= MAX_RESTARTS:
            return _failed(progress, code)
        fresh = YouTubeUploadProgress(
            content_fingerprint=progress.content_fingerprint,
            restarts=progress.restarts + 1,
            error_code=code,
        )
        return UploadStep(StepOutcome.CONTINUE, fresh, error_code=code)

    def _on_error(self, progress: YouTubeUploadProgress, exc: YouTubeApiError) -> UploadStep:
        """A failed call that created nothing (session start, a read, or a refused chunk)."""
        details: dict[str, object] = {"youtube_reason": exc.reason, "status": exc.status}
        if exc.reason in _DAILY_QUOTA_REASONS:
            return UploadStep(
                StepOutcome.RETRY_LATER,
                progress,
                retry_after=self._backoff(QUOTA_RETRY),
                error_code="quota_exhausted",
                details=details,
            )
        if exc.token_invalid:
            # The scheduler loads a fresh target (load_publish_target refreshes the access token
            # and marks the account if Google refuses the refresh token).
            return self._transient(progress, "access_token_rejected", details, RETRY_BASE)
        if exc.throttled:
            return self._transient(progress, "throttled", details, THROTTLE_RETRY)
        if not exc.retryable:
            return _failed(progress, "youtube_rejected", details=details)
        failures = progress.transient_failures + 1
        return self._transient(
            progress,
            "youtube_unavailable",
            details,
            min(RETRY_BASE * 2 ** (failures - 1), RETRY_CAP),
        )

    def _transient(
        self,
        progress: YouTubeUploadProgress,
        code: str,
        details: dict[str, object],
        base: timedelta,
    ) -> UploadStep:
        failures = progress.transient_failures + 1
        if failures > MAX_TRANSIENT_FAILURES:
            if _may_exist(progress):
                return self._unknown(progress, "retries_exhausted", details=details)
            return _failed(progress, "retries_exhausted", details=details)
        return UploadStep(
            StepOutcome.RETRY_LATER,
            progress.model_copy(update={"transient_failures": failures}),
            retry_after=self._backoff(base),
            error_code=code,
            details=details,
        )

    def _backoff(self, base: timedelta) -> timedelta:
        # Up to 20% jitter so many uploads do not come back in the same second.
        spread = int(base.total_seconds()) // 5
        return base + timedelta(seconds=self._jitter(spread + 1))


def _may_exist(progress: YouTubeUploadProgress) -> bool:
    return (
        progress.video_id is not None
        or progress.final_chunk_requested
        or progress.stage in (UploadStage.RECONCILING, UploadStage.PROCESSING)
    )


def _failed(
    progress: YouTubeUploadProgress, code: str, *, details: dict[str, object] | None = None
) -> UploadStep:
    if _may_exist(progress):
        # Never mark a possibly-created video FAILED: the scheduler would be free to send it again.
        raise ValueError("an upload whose video may exist cannot fail")
    return UploadStep(
        StepOutcome.FAILED,
        progress.model_copy(
            update={"stage": UploadStage.FAILED, "error_code": code, "session_uri_encrypted": None}
        ),
        error_code=code,
        details=details or {},
    )


def _rejected(progress: YouTubeUploadProgress, reason: str) -> UploadStep:
    reason = reason[:64]
    return UploadStep(
        StepOutcome.REJECTED,
        progress.model_copy(
            update={
                "stage": UploadStage.REJECTED,
                "rejection_reason": reason,
                "error_code": "youtube_rejected_video",
            }
        ),
        error_code="youtube_rejected_video",
        details={"reason": reason},
    )


def _privacy(value: str | None) -> PrivacyStatus | None:
    try:
        return PrivacyStatus(value) if value is not None else None
    except ValueError:
        return None
