"""Publishing one approved post to TikTok (NRC-35): the step machine the scheduler drives.

The publication scheduler (NRC-14) owns timing, retries across restarts and the publication
record. It loads a target (``tiktok_accounts.load_publish_target``), calls
``TikTokPublisher.advance()`` and stores the returned ``progress`` (plain JSON,
``progress.model_dump(mode="json")``) before it calls again:

    checks (post, creator options, scopes) -> init (Direct Post, inbox upload or photo)
    -> [video file: upload the chunks] -> poll status -> PUBLISHED / PRIVATE_ONLY /
       ACTION_REQUIRED -> USER_COMPLETED / FAILED

Why this cannot post twice:
- ``save`` (the scheduler's durable write) is awaited with ``init_requested=True`` before every
  init, and with the publish_id before any chunk is sent. A progress that comes back with
  ``init_requested`` and no publish_id means a worker died inside init: a pulled post may be live
  and TikTok has no lookup without a publish_id, so it stays UNKNOWN (needs_operator) and is
  never sent again. A file upload is restarted instead: TikTok cannot publish an upload that
  never received its last chunk.
- With a publish_id, every unclear answer is reconciled through the status endpoint.
- Terminal stages answer duplicate commands from the stored progress without calling TikTok.

What counts: only PUBLISHED is an API-published post. PRIVATE_ONLY (an unaudited app, or the
creator chose "only me") and the inbox hand-off (ACTION_REQUIRED, then USER_COMPLETED once the
creator posts it in TikTok) are reported as such and never as published.

Approved content is bound by ``TikTokPost.fingerprint()`` (text, settings, media identities and
digests; not the short-lived media links or the consent record). Nothing here changes a post:
a privacy level the creator does not offer, or any other mismatch, is refused, never adjusted.
"""

import asyncio
import hashlib
import json
import logging
import secrets
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Annotated, Final, Protocol
from urllib.parse import urlsplit

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, HttpUrl

from app.models.tiktok import PrivacyLevel
from app.services.channel_capabilities.tiktok import (
    MAX_PHOTOS,
    MAX_VIDEO_BYTES,
    PHOTO_DESCRIPTION_MAX_CHARS,
    PHOTO_TITLE_MAX_CHARS,
    VIDEO_MIME_TYPES,
    VIDEO_TITLE_MAX_CHARS,
)
from app.services.tiktok_accounts import TikTokPublishTarget, offered_privacy
from app.services.tiktok_api import (
    SCOPE_PUBLISH,
    SCOPE_UPLOAD,
    FileUploadSource,
    InitResult,
    PhotoInit,
    PhotoPostInfo,
    PhotoSource,
    PullVideoSource,
    TikTokApi,
    TikTokApiError,
    VideoPostInfo,
)

logger = logging.getLogger(__name__)

MIB: Final = 1024 * 1024
# Media transfer guide: chunks of 5-64 MB (the last up to 128 MB), at most 1,000 of them. 10 MiB
# keeps one chunk in memory small and a 4 GB file well under 1,000 chunks.
MIN_CHUNK_BYTES: Final = 5 * MIB
CHUNK_BYTES: Final = 10 * MIB
# The upload URL and a pull both time out one hour after init. Deadlines are UTC wall time on
# purpose: they are stored in the progress and checked by whichever worker resumes it.
UPLOAD_WINDOW: Final = timedelta(hours=1)
WINDOW_SLACK: Final = timedelta(minutes=5)
FIRST_CHECK_AFTER: Final = timedelta(seconds=30)
# Status reads are limited to 30 a minute per user token.
POLL_INTERVAL: Final = timedelta(seconds=30)
# Longer than any documented TikTok step (pull 1 h); past it a person has to look.
MAX_PROCESSING: Final = timedelta(hours=3)
# How often to look again while the creator has not finished the inbox draft.
INBOX_POLL: Final = timedelta(hours=1)
# Pulled links must outlive TikTok's one-hour download window.
MIN_MEDIA_URL_VALIDITY: Final = UPLOAD_WINDOW + WINDOW_SLACK
# Bounded retries (PY-133).
MAX_TRANSIENT_FAILURES: Final = 5
MAX_RESTARTS: Final = 2
RETRY_BASE: Final = timedelta(seconds=30)
RETRY_CAP: Final = timedelta(minutes=15)
THROTTLE_RETRY: Final = timedelta(minutes=1)
QUOTA_RETRY: Final = timedelta(hours=1)
RECONCILE_RETRY: Final = timedelta(minutes=5)

# init errors that mean "this creator or app cannot post now", worth trying again later.
_QUOTA_CODES: Final = frozenset(
    {"spam_risk_too_many_posts", "reached_active_user_cap", "spam_risk_too_many_pending_share"}
)
# init errors that are about the post or the account, with a stable code for the scheduler.
_REJECTION_CODES: Final = {
    "unaudited_client_can_only_post_to_private_accounts": "account_must_be_private",
    "privacy_level_option_mismatch": "post_not_allowed",
    "url_ownership_unverified": "media_url_unverified",
    "spam_risk_user_banned_from_posting": "creator_banned",
    "app_version_check_failed": "tiktok_app_too_old",
}
# Status fail_reason values (get-video-status reference).
_PULL_FAILURES: Final = frozenset({"video_pull_failed", "photo_pull_failed"})
_MEDIA_FAILURES: Final = frozenset(
    {
        "file_format_check_failed",
        "duration_check_failed",
        "frame_rate_check_failed",
        "picture_size_check_failed",
    }
)


class TikTokMediaType(StrEnum):
    VIDEO = "VIDEO"
    PHOTO = "PHOTO"


class PostMode(StrEnum):
    # DIRECT_POST publishes to the profile (video.publish). MEDIA_UPLOAD sends a draft to the
    # creator's TikTok inbox to finish there (video.upload): a hand-off, never "published".
    DIRECT_POST = "DIRECT_POST"
    MEDIA_UPLOAD = "MEDIA_UPLOAD"


class TikTokMedia(BaseModel):
    """One approved image or video. ``url`` is for pulls; a video file comes to advance()."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    # Stable identity of the approved media (e.g. asset id). Part of the fingerprint.
    media_ref: str = Field(min_length=1, max_length=200)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    size_bytes: int = Field(gt=0, le=MAX_VIDEO_BYTES)
    url: HttpUrl | None = None
    url_expires_at: AwareDatetime | None = None


class CreatorConsent(BaseModel):
    """What the person who scheduled the post agreed to on TikTok's post screen."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    confirmed_by: str = Field(min_length=1, max_length=128)
    confirmed_at: AwareDatetime
    # "By posting, you agree to TikTok's Music Usage Confirmation." Required for Direct Post.
    music_usage_confirmed: bool
    # Branded Content Policy, required when branded_content is on.
    branded_content_policy_confirmed: bool = False


class TikTokPost(BaseModel):
    """The exact post to publish. The scheduler builds it from the approved creative."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    media_type: TikTokMediaType
    mode: PostMode
    # Video caption, or photo title. Limits are checked in UTF-16 units by check_post().
    title: str | None = Field(default=None, max_length=VIDEO_TITLE_MAX_CHARS)
    description: str | None = Field(default=None, max_length=PHOTO_DESCRIPTION_MAX_CHARS)
    # No default: the user must pick one the creator offers (TikTok UX rule).
    privacy_level: PrivacyLevel | None = None
    # All off unless the user turned them on.
    allow_comment: bool = False
    allow_duet: bool = False
    allow_stitch: bool = False
    # Disclosures, set from the approval record, never inferred here.
    is_aigc: bool
    brand_organic: bool = False
    branded_content: bool = False
    auto_add_music: bool = False
    video_cover_timestamp_ms: int | None = Field(default=None, ge=0)
    video_duration_seconds: int | None = Field(default=None, gt=0)
    photo_cover_index: int = Field(default=0, ge=0)
    media: tuple[TikTokMedia, ...] = Field(min_length=1, max_length=MAX_PHOTOS)
    consent: CreatorConsent

    def fingerprint(self) -> str:
        """SHA-256 of what was approved: everything but the media links and the consent."""
        payload = self.model_dump(
            mode="json",
            exclude={"consent": True, "media": {"__all__": {"url", "url_expires_at"}}},
        )
        canonical = json.dumps(payload, sort_keys=True, ensure_ascii=False, allow_nan=False)
        return hashlib.sha256(canonical.encode()).hexdigest()


class VideoFile(Protocol):
    """The approved video's bytes, read in ranges (e.g. from S3). Only for file uploads."""

    @property
    def size(self) -> int: ...

    @property
    def content_type(self) -> str: ...

    async def read(self, offset: int, length: int) -> bytes: ...


def utf16_length(text: str) -> int:
    # TikTok counts "UTF-16 runes".
    return len(text.encode("utf-16-le")) // 2


def check_post(
    post: TikTokPost, *, verified_url_prefixes: tuple[str, ...], now: datetime | None = None
) -> list[str]:
    """What stops this post from going to TikTok as approved; empty when nothing does.

    Run it after any channel adaptation and again right before dispatch (advance() does).
    """
    problems: list[str] = []
    video = post.media_type is TikTokMediaType.VIDEO
    direct = post.mode is PostMode.DIRECT_POST
    title_max = VIDEO_TITLE_MAX_CHARS if video else PHOTO_TITLE_MAX_CHARS
    if post.title is not None and utf16_length(post.title) > title_max:
        problems.append("TITLE_TOO_LONG")
    if post.description is not None and (
        video or utf16_length(post.description) > PHOTO_DESCRIPTION_MAX_CHARS
    ):
        problems.append("DESCRIPTION_NOT_ALLOWED" if video else "DESCRIPTION_TOO_LONG")
    problems.extend(_settings_problems(post, video=video, direct=direct))
    problems.extend(_media_problems(post, video=video))
    pulled = [item for item in post.media if item.url is not None]
    if any(not _verified(str(item.url), verified_url_prefixes) for item in pulled):
        problems.append("MEDIA_URL_NOT_VERIFIED")
    if now is not None and any(_expiring(item, now) for item in pulled):
        problems.append("MEDIA_URL_EXPIRING")
    return problems


def _settings_problems(post: TikTokPost, *, video: bool, direct: bool) -> list[str]:
    problems: list[str] = []
    if direct:
        if post.privacy_level is None:
            problems.append("PRIVACY_REQUIRED")
        if not post.consent.music_usage_confirmed:
            problems.append("MUSIC_CONSENT_MISSING")
    elif post.privacy_level is not None or post.allow_comment or post.auto_add_music:
        # The creator sets these in TikTok for an inbox draft; sending them would be ignored.
        problems.append("SETTING_NOT_SENT_FOR_UPLOAD")
    if post.branded_content:
        if post.privacy_level is PrivacyLevel.SELF_ONLY:
            problems.append("BRANDED_CONTENT_PRIVATE")
        if not post.consent.branded_content_policy_confirmed:
            problems.append("BRANDED_CONSENT_MISSING")
    if (post.brand_organic or post.branded_content) and not direct:
        problems.append("SETTING_NOT_SENT_FOR_UPLOAD")
    if not video and (post.allow_duet or post.allow_stitch or post.video_cover_timestamp_ms):
        problems.append("VIDEO_SETTING_ON_PHOTO")
    if video and (post.auto_add_music or post.photo_cover_index):
        problems.append("PHOTO_SETTING_ON_VIDEO")
    if video and not direct and (post.allow_duet or post.allow_stitch or post.is_aigc):
        problems.append("SETTING_NOT_SENT_FOR_UPLOAD")
    return sorted(set(problems))


def _media_problems(post: TikTokPost, *, video: bool) -> list[str]:
    if video:
        problems = [] if len(post.media) == 1 else ["MEDIA_COUNT"]
        if post.video_duration_seconds is None:
            problems.append("VIDEO_DURATION_REQUIRED")
        return problems
    problems = []
    if any(item.url is None for item in post.media):
        # TikTok pulls photos; there is no photo file upload.
        problems.append("PHOTO_URL_REQUIRED")
    if post.photo_cover_index >= len(post.media):
        problems.append("COVER_INDEX")
    return problems


def _verified(url: str, prefixes: tuple[str, ...]) -> bool:
    parts = urlsplit(url)
    return parts.scheme == "https" and not parts.username and url.startswith(prefixes)


def _expiring(item: TikTokMedia, now: datetime) -> bool:
    return item.url_expires_at is not None and item.url_expires_at - now < MIN_MEDIA_URL_VALIDITY


def check_creator(post: TikTokPost, target: TikTokPublishTarget) -> list[str]:
    """What the creator's current options (creator_info, read for this send) refuse."""
    granted = target.granted_scopes
    if post.mode is PostMode.MEDIA_UPLOAD:
        return [] if SCOPE_UPLOAD in granted else ["SCOPE_MISSING"]
    if SCOPE_PUBLISH not in granted:
        return ["SCOPE_MISSING"]
    creator = target.creator
    if creator is None:
        return ["CREATOR_INFO_MISSING"]
    problems: list[str] = []
    if creator.posting_blocked_reason is not None:
        problems.append("CREATOR_CANNOT_POST")
    options = creator.privacy_level_options
    if not target.audited and PrivacyLevel.PUBLIC_TO_EVERYONE.value in options:
        problems.append("ACCOUNT_MUST_BE_PRIVATE")
    if post.privacy_level not in offered_privacy(options, audited=target.audited):
        problems.append("PRIVACY_NOT_OFFERED")
    if post.allow_comment and creator.comment_disabled:
        problems.append("COMMENT_DISABLED_BY_CREATOR")
    if post.media_type is TikTokMediaType.VIDEO:
        if post.allow_duet and creator.duet_disabled:
            problems.append("DUET_DISABLED_BY_CREATOR")
        if post.allow_stitch and creator.stitch_disabled:
            problems.append("STITCH_DISABLED_BY_CREATOR")
        limit = creator.max_video_post_duration_sec
        if limit is not None and (post.video_duration_seconds or 0) > limit:
            problems.append("VIDEO_TOO_LONG_FOR_CREATOR")
    return problems


def plan_chunks(size: int) -> tuple[int, int]:
    """(chunk_size, chunk_count) per the media transfer guide; the last chunk takes the rest."""
    if size <= CHUNK_BYTES:
        return size, 1
    return CHUNK_BYTES, size // CHUNK_BYTES


class PublishStage(StrEnum):
    NOT_STARTED = "not_started"
    PROCESSING = "processing"
    # Init may have happened but its answer (the publish_id) was lost: a person has to look.
    RECONCILING = "reconciling"
    # The draft is in the creator's TikTok inbox.
    AWAITING_USER = "awaiting_user"
    PUBLISHED = "published"
    PRIVATE_ONLY = "private_only"
    USER_COMPLETED = "user_completed"
    FAILED = "failed"


class StepOutcome(StrEnum):
    # Call advance() again now.
    CONTINUE = "CONTINUE"
    # TikTok is processing: call again after retry_after.
    WAIT = "WAIT"
    # Nothing was published; a transient failure, throttling or a quota. Call again later.
    RETRY_LATER = "RETRY_LATER"
    # Media links are about to expire or TikTok could not pull them. Sign fresh links for the
    # same media and call again with them (same fingerprint).
    MEDIA_EXPIRED = "MEDIA_EXPIRED"
    # The post may be live. Never start a new publication for it.
    UNKNOWN = "UNKNOWN"
    # The draft waits in the creator's TikTok inbox; call again after retry_after to see if
    # they posted it. Never counted as published.
    ACTION_REQUIRED = "ACTION_REQUIRED"
    PUBLISHED = "PUBLISHED"
    # Posted, but only the creator can see it. Not a published post.
    PRIVATE_ONLY = "PRIVATE_ONLY"
    # The creator posted the inbox draft themselves. Not an API-published post.
    USER_COMPLETED = "USER_COMPLETED"
    FAILED = "FAILED"


PublishId = Annotated[str, Field(pattern=r"^\S{1,64}$")]
PostId = Annotated[str, Field(pattern=r"^[0-9]{1,32}$")]
_TERMINAL: Final = {
    PublishStage.PUBLISHED: StepOutcome.PUBLISHED,
    PublishStage.PRIVATE_ONLY: StepOutcome.PRIVATE_ONLY,
    PublishStage.USER_COMPLETED: StepOutcome.USER_COMPLETED,
}


class TikTokPublishProgress(BaseModel):
    """Everything advance() needs to resume after a restart. Store it after every call."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    stage: PublishStage = PublishStage.NOT_STARTED
    content_fingerprint: str | None = None
    # Saved (write-ahead) before init: a worker dying inside init leaves this behind.
    init_requested: bool = False
    file_upload: bool = False
    publish_id: PublishId | None = None
    sent_at: AwareDatetime | None = None
    # The app's audit status when the post was sent decides PUBLISHED vs PRIVATE_ONLY.
    sent_audited: bool | None = None
    post_ids: tuple[PostId, ...] = ()
    completed_at: AwareDatetime | None = None
    # Earlier attempts TikTok said cannot publish (failed, or an upload never finished).
    abandoned_publish_ids: tuple[PublishId, ...] = ()
    transient_failures: int = 0
    restarts: int = 0
    error_code: str | None = None

    @property
    def counts_as_published(self) -> bool:
        """Only a Direct Post TikTok completed while visible beyond the creator."""
        return self.stage is PublishStage.PUBLISHED


@dataclass(frozen=True, slots=True)
class PublishStep:
    outcome: StepOutcome
    progress: TikTokPublishProgress
    retry_after: timedelta | None = None
    error_code: str | None = None
    # Problem codes from the checks, or TikTok's error code / fail_reason.
    details: dict[str, object] = field(default_factory=dict)
    # The account's access or permission is gone: mark it (mark_access_lost) and reconnect.
    reconnect_required: bool = False


SaveProgress = Callable[[TikTokPublishProgress], Awaitable[None]]


def _utc_now() -> datetime:
    return datetime.now(UTC)


class TikTokPublisher:
    """Stateless apart from its collaborators; one instance can serve every publication."""

    def __init__(
        self,
        api: TikTokApi,
        *,
        verified_url_prefixes: tuple[str, ...],
        clock: Callable[[], datetime] = _utc_now,
        jitter: Callable[[int], int] = secrets.randbelow,
    ) -> None:
        self._api = api
        self._prefixes = verified_url_prefixes
        self._clock = clock
        self._jitter = jitter

    async def advance(
        self,
        target: TikTokPublishTarget,
        post: TikTokPost,
        progress: TikTokPublishProgress,
        *,
        save: SaveProgress,
        video: VideoFile | None = None,
    ) -> PublishStep:
        """Make the next step of one publication.

        Args:
            target: from load_publish_target(), loaded right before this call.
            post: the approved post; its fingerprint must match the progress.
            progress: the last stored progress (a fresh one to start).
            save: durably stores a progress before TikTok is asked to create anything.
            video: the file, for a video without a pull URL.
        """
        terminal = _TERMINAL.get(progress.stage)
        if terminal is not None:
            # A duplicate command or event: report the stored result, send nothing.
            return PublishStep(terminal, progress)
        if progress.stage is PublishStage.FAILED:
            return PublishStep(StepOutcome.FAILED, progress, error_code=progress.error_code)
        if progress.stage is PublishStage.RECONCILING:
            return self._unknown(progress, progress.error_code or "needs_operator")
        fingerprint = post.fingerprint()
        if progress.content_fingerprint not in (None, fingerprint):
            if progress.publish_id is not None:
                # Already sent: a change now cannot stop it. Keep following the sent one.
                return self._unknown(progress, "content_changed_after_send")
            return _failed(progress, "content_changed")
        progress = progress.model_copy(update={"content_fingerprint": fingerprint})
        if progress.publish_id is not None:
            return await self._poll(target, post, progress)
        if progress.init_requested:
            if progress.file_upload:
                # Init may have run, but no chunk was sent: that task can never publish.
                return self._restart(progress, "init_interrupted", StepOutcome.CONTINUE)
            return self._unknown(
                progress.model_copy(update={"stage": PublishStage.RECONCILING}), "needs_operator"
            )
        return await self._start(target, post, progress, save=save, video=video)

    async def lookup(self, target: TikTokPublishTarget, publish_id: str) -> tuple[str, ...]:
        """Post ids TikTok shows for a publish now (they appear after moderation; analytics)."""
        return (await self._api.fetch_status(target.access_token, publish_id)).post_ids

    # ---- sending

    async def _start(
        self,
        target: TikTokPublishTarget,
        post: TikTokPost,
        progress: TikTokPublishProgress,
        *,
        save: SaveProgress,
        video: VideoFile | None,
    ) -> PublishStep:
        now = self._clock()
        problems = check_post(post, verified_url_prefixes=self._prefixes)
        problems += check_creator(post, target)
        if problems == ["CREATOR_CANNOT_POST"]:
            return PublishStep(
                StepOutcome.RETRY_LATER,
                progress,
                retry_after=self._backoff(QUOTA_RETRY),
                error_code="creator_cannot_post_now",
            )
        if problems:
            reconnect = "SCOPE_MISSING" in problems
            return _failed(
                progress, "post_not_allowed", details={"problems": problems}, reconnect=reconnect
            )
        pulled = [item for item in post.media if item.url is not None]
        if any(_expiring(item, now) for item in pulled):
            return PublishStep(StepOutcome.MEDIA_EXPIRED, progress, error_code="media_url_expiring")
        file_upload = post.media_type is TikTokMediaType.VIDEO and not pulled
        if file_upload:
            refusal = _file_problem(post, video)
            if refusal is not None:
                return _failed(progress, "post_not_allowed", details={"problems": [refusal]})
        progress = progress.model_copy(
            update={
                "init_requested": True,
                "file_upload": file_upload,
                "sent_audited": target.audited,
            }
        )
        await save(progress)
        try:
            result = await self._init(target, post, video if file_upload else None)
        except TikTokApiError as exc:
            return self._on_init_error(progress, exc)
        progress = progress.model_copy(
            update={
                "stage": PublishStage.PROCESSING,
                "init_requested": False,
                "publish_id": result.publish_id,
                "sent_at": now,
                "transient_failures": 0,
            }
        )
        if not file_upload:
            return PublishStep(StepOutcome.WAIT, progress, retry_after=FIRST_CHECK_AFTER)
        if video is None or result.upload_url is None:
            # TikTok answered a file upload without an upload URL: the task cannot complete.
            return self._restart(progress, "upload_url_missing", StepOutcome.RETRY_LATER)
        # The publish_id is stored before any byte goes out.
        await save(progress)
        return await self._upload(post, progress, video, result.upload_url)

    async def _init(
        self, target: TikTokPublishTarget, post: TikTokPost, video: VideoFile | None
    ) -> InitResult:
        token = target.access_token
        if post.media_type is TikTokMediaType.PHOTO:
            return await self._api.init_photo(token, _photo_request(post))
        source: FileUploadSource | PullVideoSource
        if video is not None:
            chunk, count = plan_chunks(video.size)
            source = FileUploadSource(
                video_size=video.size, chunk_size=chunk, total_chunk_count=count
            )
        else:
            source = PullVideoSource(video_url=str(post.media[0].url))
        if post.mode is PostMode.MEDIA_UPLOAD:
            return await self._api.init_inbox_video(token, source)
        return await self._api.init_direct_video(token, _video_info(post), source)

    async def _upload(
        self,
        post: TikTokPost,
        progress: TikTokPublishProgress,
        video: VideoFile,
        upload_url: str,
    ) -> PublishStep:
        # One call sends every chunk: the upload URL is a bearer capability and is not stored.
        chunk, count = plan_chunks(video.size)
        digest = hashlib.sha256()
        for index in range(count):
            offset = index * chunk
            final = index == count - 1
            length = video.size - offset if final else chunk
            data = await video.read(offset, length)
            if len(data) != length:
                return self._restart(progress, "media_read_failed", StepOutcome.RETRY_LATER)
            await asyncio.to_thread(digest.update, data)
            if final and digest.hexdigest() != post.media[0].sha256:
                # Never send the last chunk of bytes that were not approved; without it TikTok
                # cannot publish the task.
                return _failed(progress, "content_changed", provider_says_not_live=True)
            try:
                await self._api.upload_chunk(
                    upload_url,
                    data,
                    first_byte=offset,
                    total_bytes=video.size,
                    content_type=video.content_type,
                )
            except TikTokApiError as exc:
                if final and exc.maybe_accepted:
                    # TikTok may have everything: the status endpoint will say.
                    return PublishStep(StepOutcome.WAIT, progress, retry_after=FIRST_CHECK_AFTER)
                # The file is incomplete at TikTok, so this task can never publish.
                outcome = StepOutcome.RETRY_LATER if exc.transient else StepOutcome.CONTINUE
                return self._restart(progress, exc.code or "upload_failed", outcome)
        return PublishStep(StepOutcome.WAIT, progress, retry_after=FIRST_CHECK_AFTER)

    def _on_init_error(self, progress: TikTokPublishProgress, exc: TikTokApiError) -> PublishStep:
        details: dict[str, object] = {"tiktok_code": exc.code, "http_status": exc.http_status}
        if exc.maybe_accepted:
            if progress.file_upload:
                return self._restart(progress, "init_unconfirmed", StepOutcome.RETRY_LATER)
            # A pulled post may be live and TikTok has no lookup without a publish_id.
            logger.warning("tiktok init answer lost: code=%r", exc.code)
            return self._unknown(
                progress.model_copy(update={"stage": PublishStage.RECONCILING}),
                "needs_operator",
                details=details,
            )
        # A clear answer: TikTok created nothing.
        progress = progress.model_copy(update={"init_requested": False})
        if exc.token_invalid:
            return _failed(progress, "access_revoked", details=details, reconnect=True)
        if exc.scope_missing:
            return _failed(progress, "permission_missing", details=details, reconnect=True)
        if exc.code in _QUOTA_CODES:
            return PublishStep(
                StepOutcome.RETRY_LATER,
                progress,
                retry_after=self._backoff(QUOTA_RETRY),
                error_code="quota_exhausted",
                details=details,
            )
        rejection = _REJECTION_CODES.get(exc.code or "")
        if rejection is not None:
            return _failed(progress, rejection, details=details)
        if not exc.transient:
            return _failed(progress, "tiktok_rejected", details=details)
        return self._retry_later(progress, exc, details)

    # ---- following a sent post

    async def _poll(
        self, target: TikTokPublishTarget, post: TikTokPost, progress: TikTokPublishProgress
    ) -> PublishStep:
        if progress.publish_id is None:
            raise ValueError("polling needs a publish_id")
        now = self._clock()
        try:
            status = await self._api.fetch_status(target.access_token, progress.publish_id)
        except TikTokApiError as exc:
            if exc.code in ("invalid_publish_id", "token_not_authorized_for_specified_publish_id"):
                return self._unknown(progress, "needs_operator", details={"tiktok_code": exc.code})
            # The post may be live whatever went wrong here: never a failure.
            return self._unknown(
                progress,
                "reconcile_pending",
                details={"tiktok_code": exc.code},
                reconnect=exc.token_invalid or exc.scope_missing,
            )
        sent_at = progress.sent_at or now
        match status.status:
            case "PROCESSING_UPLOAD":
                if now - sent_at > UPLOAD_WINDOW + WINDOW_SLACK:
                    # The upload URL is dead and the file incomplete: this task cannot publish.
                    return self._restart(progress, "upload_incomplete", StepOutcome.CONTINUE)
                return self._wait(progress, now, sent_at)
            case "PROCESSING_DOWNLOAD":
                return self._wait(progress, now, sent_at)
            case "SEND_TO_USER_INBOX":
                return PublishStep(
                    StepOutcome.ACTION_REQUIRED,
                    progress.model_copy(update={"stage": PublishStage.AWAITING_USER}),
                    retry_after=INBOX_POLL,
                    error_code="creator_must_finish_in_tiktok",
                )
            case "PUBLISH_COMPLETE":
                return self._complete(post, progress, status.post_ids, now)
            case "FAILED":
                return self._provider_failed(progress, status.fail_reason)
            case _:
                return self._unknown(
                    progress, "unexpected_status", details={"tiktok_status": status.status}
                )

    def _wait(
        self, progress: TikTokPublishProgress, now: datetime, sent_at: datetime
    ) -> PublishStep:
        if now - sent_at > MAX_PROCESSING:
            return self._unknown(progress, "processing_timeout")
        return PublishStep(StepOutcome.WAIT, progress, retry_after=POLL_INTERVAL)

    def _complete(
        self,
        post: TikTokPost,
        progress: TikTokPublishProgress,
        post_ids: tuple[str, ...],
        now: datetime,
    ) -> PublishStep:
        update: dict[str, object] = {
            "post_ids": post_ids,
            "completed_at": now,
            "error_code": None,
            "transient_failures": 0,
        }
        if post.mode is PostMode.MEDIA_UPLOAD:
            stage, outcome = PublishStage.USER_COMPLETED, StepOutcome.USER_COMPLETED
        elif not progress.sent_audited or post.privacy_level is PrivacyLevel.SELF_ONLY:
            # Unaudited apps' posts are private whatever was asked: never a published post.
            stage, outcome = PublishStage.PRIVATE_ONLY, StepOutcome.PRIVATE_ONLY
        else:
            stage, outcome = PublishStage.PUBLISHED, StepOutcome.PUBLISHED
        return PublishStep(outcome, progress.model_copy(update={"stage": stage, **update}))

    def _provider_failed(self, progress: TikTokPublishProgress, reason: str | None) -> PublishStep:
        # TikTok says this publish failed: nothing of it is live.
        details: dict[str, object] = {"fail_reason": reason}
        if reason in _PULL_FAILURES:
            return self._restart(progress, "media_unavailable", StepOutcome.MEDIA_EXPIRED)
        if reason == "internal":
            return self._restart(progress, "tiktok_internal", StepOutcome.RETRY_LATER)
        if reason == "spam_risk_too_many_posts":
            return self._restart(progress, "quota_exhausted", StepOutcome.RETRY_LATER)
        if reason == "auth_removed":
            return _failed(
                progress,
                "access_revoked",
                details=details,
                reconnect=True,
                provider_says_not_live=True,
            )
        code = "media_rejected" if reason in _MEDIA_FAILURES else "tiktok_rejected"
        return _failed(progress, code, details=details, provider_says_not_live=True)

    # ---- outcomes

    def _unknown(
        self,
        progress: TikTokPublishProgress,
        code: str,
        *,
        details: dict[str, object] | None = None,
        reconnect: bool = False,
    ) -> PublishStep:
        return PublishStep(
            StepOutcome.UNKNOWN,
            progress.model_copy(update={"error_code": code}),
            retry_after=self._backoff(RECONCILE_RETRY),
            error_code=code,
            details=details or {},
            reconnect_required=reconnect,
        )

    def _restart(
        self, progress: TikTokPublishProgress, code: str, outcome: StepOutcome
    ) -> PublishStep:
        # Only called when nothing of this post can go live, so starting over cannot duplicate.
        abandoned = progress.abandoned_publish_ids
        if progress.publish_id is not None:
            abandoned = (*abandoned, progress.publish_id)
        if progress.restarts >= MAX_RESTARTS:
            return _failed(
                progress.model_copy(
                    update={
                        "publish_id": None,
                        "init_requested": False,
                        "abandoned_publish_ids": abandoned,
                    }
                ),
                code,
            )
        fresh = TikTokPublishProgress(
            content_fingerprint=progress.content_fingerprint,
            restarts=progress.restarts + 1,
            abandoned_publish_ids=abandoned,
            error_code=code,
        )
        retry = self._backoff(RETRY_BASE) if outcome is StepOutcome.RETRY_LATER else None
        return PublishStep(outcome, fresh, retry_after=retry, error_code=code)

    def _retry_later(
        self, progress: TikTokPublishProgress, exc: TikTokApiError, details: dict[str, object]
    ) -> PublishStep:
        failures = progress.transient_failures + 1
        if failures > MAX_TRANSIENT_FAILURES:
            return _failed(progress, "retries_exhausted", details=details)
        base = (
            THROTTLE_RETRY if exc.rate_limited else min(RETRY_BASE * 2 ** (failures - 1), RETRY_CAP)
        )
        return PublishStep(
            StepOutcome.RETRY_LATER,
            progress.model_copy(update={"transient_failures": failures}),
            retry_after=self._backoff(base),
            error_code="throttled" if exc.rate_limited else "tiktok_unavailable",
            details=details,
        )

    def _backoff(self, base: timedelta) -> timedelta:
        # Up to 20% jitter so many publications do not come back in the same second.
        spread = int(base.total_seconds()) // 5
        return base + timedelta(seconds=self._jitter(spread + 1))


def _failed(
    progress: TikTokPublishProgress,
    code: str,
    *,
    details: dict[str, object] | None = None,
    reconnect: bool = False,
    provider_says_not_live: bool = False,
) -> PublishStep:
    if (
        progress.stage is PublishStage.RECONCILING
        or progress.init_requested
        or (progress.publish_id is not None and not provider_says_not_live)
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


def _file_problem(post: TikTokPost, video: VideoFile | None) -> str | None:
    if video is None:
        return "VIDEO_FILE_REQUIRED"
    if video.content_type not in VIDEO_MIME_TYPES:
        return "VIDEO_TYPE"
    if video.size != post.media[0].size_bytes:
        return "VIDEO_SIZE_CHANGED"
    return None


def _video_info(post: TikTokPost) -> VideoPostInfo:
    if post.privacy_level is None:
        raise ValueError("a Direct Post needs a privacy level (check_post refuses it)")
    return VideoPostInfo(
        title=post.title,
        privacy_level=post.privacy_level.value,
        disable_duet=not post.allow_duet,
        disable_comment=not post.allow_comment,
        disable_stitch=not post.allow_stitch,
        video_cover_timestamp_ms=post.video_cover_timestamp_ms,
        brand_content_toggle=post.branded_content,
        brand_organic_toggle=post.brand_organic,
        is_aigc=post.is_aigc,
    )


def _photo_request(post: TikTokPost) -> PhotoInit:
    direct = post.mode is PostMode.DIRECT_POST
    info = PhotoPostInfo(title=post.title, description=post.description)
    if direct:
        if post.privacy_level is None:
            raise ValueError("a Direct Post needs a privacy level (check_post refuses it)")
        info = info.model_copy(
            update={
                "privacy_level": post.privacy_level.value,
                "disable_comment": not post.allow_comment,
                "auto_add_music": post.auto_add_music,
                "brand_content_toggle": post.branded_content,
                "brand_organic_toggle": post.brand_organic,
            }
        )
    return PhotoInit(
        post_info=info,
        source_info=PhotoSource(
            photo_cover_index=post.photo_cover_index,
            photo_images=[str(item.url) for item in post.media],
        ),
        post_mode=post.mode.value,
        is_aigc=post.is_aigc,
    )
