"""Publication dispatch in the connector worker (NRC-14): the "publication.dispatch" handler and
the schedule reconciler.

Each dispatch event names a publication, its current attempt and the schedule version it was
written for; an event whose version or attempt is no longer current is suppressed, so a
reschedule, cancel or retry can never be undone by an old event. Delivery steps:

1. Due and not paused (global PUBLISHING_PAUSED or the tenant's pause), not missed, the account
   not backing off or over its daily cap: QUEUED/SCHEDULED -> VALIDATING, committed.
2. One transaction: NRC-12's approval guard first (it locks the creative and the study until
   this commits), then the publication row lock and version guard, NRC-31's check_dispatch,
   the content and media checks and the Page token; then VALIDATING -> SUBMITTING, committed.
3. The Meta call. Accepted: PROCESSING with Meta's ids, then confirmed by lookup to PUBLISHED
   (permalink only from Meta's answer). Certainly refused: BLOCKED, FAILED, or back to QUEUED
   with per-account backoff. Maybe accepted: UNKNOWN, reconciled by the recorded ids; with no
   id it waits for a person. Nothing is ever sent twice blindly.

Instagram (NRC-15) is a second channel on the same records: in SUBMITTING the worker creates a
media container and commits its id, polls it until FINISHED (the publication stays SUBMITTING,
state_code INSTAGRAM_CONTAINER_IN_PROGRESS), reads the account's publishing quota, runs the
approval guard again on a fresh clock (a refusal is BLOCKED, nothing published), commits
publish_requested_at and only then calls media_publish. A Facebook Reel likewise re-checks the
approval after its upload and before finish_reel. A restart before that mark re-checks
everything and goes on with the recorded container; after it, the outcome is looked up by the
container, never published again.

NRC-32 puts carousels, Stories and Facebook multi-photo posts and Page Stories on the same
"staged" path: every preparatory provider id (carousel item containers, the carousel container,
unpublished photos, a Story's video id) is committed before the next call, a restart resumes with
the recorded ids, and the call that makes the post visible is sent only after the approval is
checked again on a fresh clock and publish_requested_at is committed. A failure while preparing
(an item refused, an item container in ERROR) publishes nothing: the visible call is never
reached.

The database is the schedule authority: the outbox row's available_at is the timer, and
repair_schedules() re-creates the dispatch event of any due publication that lost it. In AWS,
EventBridge Scheduler would only nudge the worker at dispatch_at (see docs/publications.md).
"""

import json
import logging
import secrets
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from types import MappingProxyType
from typing import TYPE_CHECKING, Final, Protocol
from uuid import UUID

import httpx
from pydantic import SecretStr
from sqlalchemy import func, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm.attributes import set_committed_value

from app.core.config import Settings
from app.core.crypto import TokenCipher, TokenDecryptError
from app.core.request_context import request_id_var
from app.db.session import bind_tenant
from app.models import (
    Asset,
    ChannelAccount,
    ClientCreativeVersion,
    CreativeVersion,
    OutboxEvent,
    Publication,
    PublicationAccountBackoff,
    PublicationAttempt,
)
from app.models.channel_accounts import AccountChannel
from app.models.enums import Channel, CreativeKind, ExecutionState, JobStage, PostFormat
from app.models.publications import STATE_MESSAGE_MAX_CHARS, PublicationState
from app.schemas.assets import AssetOrigin
from app.schemas.channel_capabilities import ContentType, Network
from app.schemas.social_access import DispatchAuthorization
from app.services import dispatch_gate, jobs
from app.services.approval_placement import sends_link
from app.services.channel_accounts import decrypt_account_token
from app.services.creative_owners import owner_of
from app.services.providers.instagram_publisher import (
    CONTAINER_GONE,
    DAILY_LIMIT_SUBCODE,
    ContainerKind,
    ContainerPhase,
    ContainerStatus,
    HttpInstagramPublisher,
    InstagramPublisher,
)
from app.services.providers.instagram_publisher_simulator import SimulatedInstagramPublisher
from app.services.providers.meta_publisher import (
    FailureKind,
    HttpMetaPublisher,
    MetaOutcomeUnknownError,
    MetaPublisher,
    MetaPublishError,
    PostReceipt,
    ReelPhase,
)
from app.services.providers.meta_publisher_simulator import SimulatedMetaPublisher
from app.services.publication_approval import (
    APPROVAL_GUARD_WIRED,
    ApprovalGuard,
    build_approval_guard,
)
from app.services.publication_checks import (
    MESSAGES,
    BlockReason,
    ContentTarget,
    MediaObject,
    PublicationBlockedError,
    PublishContent,
    blocked,
    check_content,
)
from app.services.publications import (
    IN_FLIGHT,
    PUBLICATION_EVENT,
    WAITING,
    check_approval,
    dispatch_event,
    has_provider_id,
    media_ids,
    publication_placement,
    tenant_paused,
)
from app.services.storage import ObjectStorage, StorageError
from app.workers.common import WorkerConfigError, backoff_seconds, lease_seconds
from app.workers.publication_steps import (
    STEP_CHANNELS,
    StepContent,
    StepResult,
    StepSender,
    TargetRefusedError,
    TargetUnavailableError,
    build_step_senders,
)
from app.workers.publication_steps import Step as StepKind

if TYPE_CHECKING:
    from app.workers.connector import LeasedEvent, Step

logger = logging.getLogger(__name__)

# state_code while a publication waits without failing (the UI shows why).
PUBLISHING_PAUSED: Final = "PUBLISHING_PAUSED"
ACCOUNT_BACKOFF: Final = "ACCOUNT_BACKOFF"
ACCOUNT_DAILY_LIMIT: Final = "ACCOUNT_DAILY_LIMIT"
PROVIDER_RETRY: Final = "PROVIDER_RETRY"
# state_code of FAILED and UNKNOWN outcomes.
PROVIDER_REJECTED: Final = "PROVIDER_REJECTED"
PROVIDER_RETRIES_EXHAUSTED: Final = "PROVIDER_RETRIES_EXHAUSTED"
PROVIDER_PROCESSING_FAILED: Final = "PROVIDER_PROCESSING_FAILED"
UPLOAD_INCOMPLETE: Final = "PROVIDER_UPLOAD_INCOMPLETE"
OUTCOME_UNKNOWN: Final = "PROVIDER_OUTCOME_UNKNOWN"
SUBMIT_INTERRUPTED: Final = "SUBMIT_INTERRUPTED"
PROCESSING_TIMEOUT: Final = "PROCESSING_TIMEOUT"
CONFIRMATION_UNAVAILABLE: Final = "CONFIRMATION_UNAVAILABLE"
# Instagram (NRC-15). While the container is processing the publication stays SUBMITTING with
# this code; nothing is visible yet.
CONTAINER_IN_PROGRESS: Final = "INSTAGRAM_CONTAINER_IN_PROGRESS"
# FAILED codes: the container can never be published, and nothing was.
CONTAINER_EXPIRED: Final = "INSTAGRAM_CONTAINER_EXPIRED"
CONTAINER_TIMEOUT: Final = "INSTAGRAM_CONTAINER_TIMEOUT"
# Waits: Instagram's own publishing quota for the account is used up.
PROVIDER_DAILY_LIMIT: Final = "PROVIDER_DAILY_LIMIT"
# NRC-32: a carousel item container in ERROR (details.position says which); nothing was published.
CAROUSEL_ITEM_FAILED: Final = "INSTAGRAM_CAROUSEL_ITEM_FAILED"
# Meta's guidance: poll a container about once a minute.
CONTAINER_POLL_SECONDS: Final = 60.0
# Facebook content sent in steps, with a publish mark before the visible call (NRC-32).
_FACEBOOK_STAGED: Final = frozenset({ContentType.MULTI_IMAGE, ContentType.STORY})
# Facebook video posts whose status is read from the video id: a Reel and a feed video (NRC-9).
_FACEBOOK_VIDEOS: Final = frozenset({ContentType.SHORT_VIDEO, ContentType.VIDEO})
# Step-publisher posts that carry images: one, or an approved list in order (NRC-34/36).
_STEP_IMAGE_TYPES: Final = frozenset({ContentType.IMAGE, ContentType.MULTI_IMAGE})
_DAY_SECONDS: Final = 86_400
# state_code of a PUBLISHED publication whose send went to the simulator.
SIMULATED: Final = "SIMULATED"
SIMULATED_MESSAGE: Final = (
    "SIMULATED: PUBLISHING_MODE=simulator (demo fallback). Nothing was posted to Facebook or "
    "Instagram; the post id and link are not real."
)
_DAY: Final = timedelta(hours=24)
_MAX_BACKOFF_EXPONENT: Final = 20
_RECONCILE_BATCH: Final = 100
# Step publishers make one provider write per call; this many calls per delivery, then the event
# comes back (the lease is renewed after every stored step).
_MAX_STEPS_PER_DELIVERY: Final = 12
# Why a step publisher refused or could not confirm (state_code), besides the Meta codes above.
ACCOUNT_NOT_PUBLISHABLE: Final = "ACCOUNT_NOT_PUBLISHABLE"
_NEEDS_DISPATCH = text(
    "SELECT publication_id, tenant_id FROM publications_needing_dispatch(:batch)"
)
_jitter = secrets.SystemRandom()


class MediaLinks(Protocol):
    # Signs a short-lived URL Meta can fetch the approved file from (ObjectStorage).

    @property
    def bucket(self) -> str: ...

    async def presigned_get(
        self, key: str, *, version_id: str | None = None, expires_in: int
    ) -> str: ...


@dataclass(frozen=True, slots=True)
class Publishing:
    # What dispatch needs besides the session; built once per worker by build_publishing.

    # None: PUBLISHING_MODE=off, every due publication is BLOCKED (PUBLISHING_DISABLED).
    publisher: MetaPublisher | None
    # The Instagram client; None exactly when publisher is None.
    instagram: InstagramPublisher | None
    # NRC-12's guard; None (a build without it): every dispatch is BLOCKED
    # (APPROVAL_GUARD_UNAVAILABLE).
    guard: ApprovalGuard | None
    cipher: TokenCipher | None
    media: MediaLinks | None
    # The time the approval is re-checked at right before the call that makes a post visible
    # (_recheck_approval). Not step.now: container processing and uploads take a while.
    clock: Callable[[], datetime] = lambda: datetime.now(UTC)
    # Threads, LinkedIn and X (NRC-34/36/71), see app/workers/publication_steps.py. A network
    # with no sender here is BLOCKED with PUBLISHING_DISABLED.
    steps: Mapping[AccountChannel, StepSender] = field(default_factory=lambda: MappingProxyType({}))


@dataclass(frozen=True, slots=True)
class _EventIds:
    publication_id: UUID
    attempt_id: UUID
    schedule_version: int


def _event_ids(payload: Mapping[str, object]) -> _EventIds | None:
    try:
        version = payload["schedule_version"]
        if not isinstance(version, int):
            return None
        return _EventIds(
            UUID(str(payload["publication_id"])), UUID(str(payload["attempt_id"])), version
        )
    except KeyError, ValueError:
        return None


def _metric(
    name: str,
    value: int,
    publication: Publication,
    attempt: PublicationAttempt,
    *,
    level: int = logging.INFO,
) -> None:
    # One log line per metric, ids and numbers only; the log pipeline turns these into metrics.
    logger.log(
        level,
        "publication metric=%s value=%s publication=%s attempt=%s tenant=%s account=%s "
        "state=%s correlation_id=%s",
        name,
        value,
        publication.id,
        attempt.id,
        publication.tenant_id,
        publication.channel_account_id,
        publication.state.value,
        publication.correlation_id,
    )


def _ms(delta: timedelta) -> int:
    return max(0, int(delta.total_seconds() * 1000))


def _message(error: PublicationBlockedError) -> str:
    # Details are codes and ids (stale reasons, availability); kept on the record for the UI.
    if not error.details:
        return error.message[:STATE_MESSAGE_MAX_CHARS]
    details = json.dumps(error.details, sort_keys=True, allow_nan=False)
    return f"{error.message} {details}"[:STATE_MESSAGE_MAX_CHARS]


async def _move(
    db: AsyncSession,
    publication: Publication,
    to: PublicationState,
    *,
    allowed_from: frozenset[PublicationState],
    code: str | None = None,
    message: str | None = None,
    **values: object,
) -> bool:
    # Guarded transition: only from allowed_from, and only while the schedule version and
    # attempt are still the ones this event was for (a cancel or retry in between wins).
    version = await db.scalar(
        update(Publication)
        .where(
            Publication.tenant_id == publication.tenant_id,
            Publication.id == publication.id,
            Publication.state.in_(allowed_from),
            Publication.schedule_version == publication.schedule_version,
            Publication.current_attempt_id == publication.current_attempt_id,
        )
        .values(
            state=to,
            state_code=code,
            state_message=message,
            version=Publication.version + 1,
            updated_at=func.now(),
            **values,
        )
        .returning(Publication.version)
        .execution_options(synchronize_session=False)
    )
    if version is None:
        return False
    set_committed_value(publication, "state", to)
    set_committed_value(publication, "version", version)
    logger.info(
        "publication state changed publication=%s tenant=%s state=%s code=%s",
        publication.id,
        publication.tenant_id,
        to.value,
        code,
    )
    return True


async def _update_attempt(db: AsyncSession, attempt: PublicationAttempt, **values: object) -> None:
    await db.execute(
        update(PublicationAttempt)
        .where(
            PublicationAttempt.tenant_id == attempt.tenant_id,
            PublicationAttempt.id == attempt.id,
        )
        .values(updated_at=func.now(), **values)
        .execution_options(synchronize_session=False)
    )
    for name, value in values.items():
        set_committed_value(attempt, name, value)


async def _job(
    db: AsyncSession, attempt: PublicationAttempt, to: ExecutionState, **values: object
) -> None:
    # The carrier job follows the attempt coarsely; a finished job never changes again.
    await jobs.transition(
        db, attempt.job_id, allowed_from=jobs.NON_TERMINAL_STATES, to=to, **values
    )


class PublicationDispatchHandler:
    # The EventHandler for "publication.dispatch" events (registered in the connector).

    def __init__(self, publishing: Publishing) -> None:
        self._p = publishing

    async def handle(self, db: AsyncSession, event: LeasedEvent, step: Step) -> float | None:
        ids = _event_ids(event.payload)
        if ids is None:
            logger.error(
                "publication event malformed event=%s tenant=%s", event.id, event.tenant_id
            )
            return None
        publication = await _load(db, event.tenant_id, ids.publication_id)
        if publication is None:
            return None
        # The creating request's id, so every log line of this delivery can be correlated.
        token = request_id_var.set(publication.correlation_id)
        try:
            return await self._step(db, publication, ids, step)
        finally:
            request_id_var.reset(token)

    async def _step(
        self, db: AsyncSession, publication: Publication, ids: _EventIds, step: Step
    ) -> float | None:
        attempt = await db.scalar(
            select(PublicationAttempt)
            .where(
                PublicationAttempt.tenant_id == publication.tenant_id,
                PublicationAttempt.id == ids.attempt_id,
            )
            .execution_options(populate_existing=True)
        )
        if (
            attempt is None
            or publication.current_attempt_id != attempt.id
            or publication.schedule_version != ids.schedule_version
        ):
            logger.info(
                "publication event suppressed (superseded) publication=%s tenant=%s "
                "event_schedule_version=%s current_schedule_version=%s",
                publication.id,
                publication.tenant_id,
                ids.schedule_version,
                publication.schedule_version,
            )
            return None
        match publication.state:
            case PublicationState.QUEUED | PublicationState.SCHEDULED:
                return await self._begin(db, publication, attempt, step)
            case PublicationState.VALIDATING:
                return await self._validate_and_submit(db, publication, attempt, step)
            case PublicationState.SUBMITTING if _not_yet_published(publication, attempt):
                # A staged send before its publish mark (container processing, or a restart):
                # nothing can be visible, so it goes on with the recorded ids.
                return await self._resume_staged(db, publication, attempt, step)
            case PublicationState.SUBMITTING:
                # A worker stopped after committing SUBMITTING: Meta may have the post.
                return await self._unknown(
                    db,
                    publication,
                    attempt,
                    SUBMIT_INTERRUPTED,
                    "Sending was interrupted; Meta may have the post.",
                    None,
                    step,
                )
            case PublicationState.PROCESSING | PublicationState.UNKNOWN:
                return await self._lookup(db, publication, attempt, step)
            case _:
                # PUBLISHED, FAILED, BLOCKED, CANCELLED: nothing left to do.
                return None

    async def _begin(
        self, db: AsyncSession, publication: Publication, attempt: PublicationAttempt, step: Step
    ) -> float | None:
        settings = step.settings
        if publication.dispatch_at > step.now:
            # Early (a clock difference, or rescheduled later): come back when due.
            return (publication.dispatch_at - step.now).total_seconds()
        if settings.publishing_paused or await tenant_paused(db, publication.tenant_id):
            await _note_waiting(db, publication, PUBLISHING_PAUSED)
            return settings.publication_pause_recheck_seconds
        late = step.now - publication.dispatch_at
        if late > timedelta(seconds=settings.publication_missed_window_seconds):
            error = blocked(BlockReason.SCHEDULE_MISSED, late_seconds=int(late.total_seconds()))
            await self._finish(db, publication, attempt, PublicationState.BLOCKED, error, step)
            return None
        wait = await _account_wait(db, publication, step)
        if wait is not None:
            code, seconds = wait
            await _note_waiting(db, publication, code)
            return seconds
        if not await _move(db, publication, PublicationState.VALIDATING, allowed_from=WAITING):
            return None
        await _update_attempt(
            db, attempt, state=PublicationState.VALIDATING, validating_at=step.now
        )
        await _job(db, attempt, ExecutionState.RUNNING)
        await db.commit()
        return await self._validate_and_submit(db, publication, attempt, step)

    async def _validate_and_submit(
        self, db: AsyncSession, publication: Publication, attempt: PublicationAttempt, step: Step
    ) -> float | None:
        if self._p.guard is None:
            error = blocked(BlockReason.APPROVAL_GUARD_UNAVAILABLE)
            await self._finish(db, publication, attempt, PublicationState.BLOCKED, error, step)
            return None
        # The approved media in order (a read; the guard is still the first write).
        approved = await media_ids(db, publication)
        try:
            # The guard is the first write of this transaction (the placement is a read): it may
            # commit its own evidence when it refuses. The approval must cover this account.
            placement = await publication_placement(
                db, publication.tenant_id, publication, publication.channel
            )
            await check_approval(
                db,
                self._p.guard,
                publication.tenant_id,
                publication,
                placement,
                step.now,
                approved,
            )
        except PublicationBlockedError as error:
            await self._finish(db, publication, attempt, PublicationState.BLOCKED, error, step)
            return None
        locked = await db.scalar(
            select(Publication)
            .where(Publication.tenant_id == publication.tenant_id, Publication.id == publication.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if (
            locked is None
            or locked.state is not PublicationState.VALIDATING
            or locked.schedule_version != publication.schedule_version
        ):
            return None
        if step.settings.publishing_paused or await tenant_paused(db, locked.tenant_id):
            back = PublicationState.QUEUED if locked.publish_now else PublicationState.SCHEDULED
            if await _move(
                db,
                locked,
                back,
                allowed_from=frozenset({PublicationState.VALIDATING}),
                code=PUBLISHING_PAUSED,
            ):
                await _update_attempt(db, attempt, state=back)
            return step.settings.publication_pause_recheck_seconds
        # NRC-31's publish gate next: who may publish to this account, its state and capability.
        decision = await dispatch_gate.check_dispatch(
            db,
            DispatchAuthorization.model_validate(locked.dispatch_authorization),
            publication_ref=str(locked.id),
        )
        if decision.reason is not None:
            refusal = PublicationBlockedError(
                decision.reason.value, dispatch_gate.MESSAGES[decision.reason], decision.details
            )
            await self._finish(db, locked, attempt, PublicationState.BLOCKED, refusal, step)
            return None
        if locked.channel in STEP_CHANNELS:
            return await self._submit_steps(db, locked, attempt, approved, step)
        try:
            ready = await self._ready(db, locked, approved, step)
        except PublicationBlockedError as error:
            await self._finish(db, locked, attempt, PublicationState.BLOCKED, error, step)
            return None
        except StorageError:
            # Signing the media URL failed: retry later, nothing was sent. The gate's history
            # entry is kept; the next try records another.
            return backoff_seconds(step.event_attempts, step.settings)
        # The lag is measured once per attempt (an Instagram resume passes here again).
        first_submit = attempt.due_to_submit_ms is None
        lag = _ms(step.now - locked.dispatch_at) if first_submit else attempt.due_to_submit_ms
        client = ready.instagram if locked.channel is AccountChannel.INSTAGRAM else None
        simulated = ready.publisher.simulated if client is None else client.simulated
        if not await _move(
            db,
            locked,
            PublicationState.SUBMITTING,
            allowed_from=frozenset({PublicationState.VALIDATING}),
            simulated=simulated,
        ):
            return None
        await _update_attempt(
            db,
            attempt,
            state=PublicationState.SUBMITTING,
            submitted_at=step.now,
            due_to_submit_ms=lag,
            simulated=simulated,
        )
        if simulated:
            logger.warning(
                "publication SIMULATED (PUBLISHING_MODE=simulator, demo fallback): nothing is "
                "sent to %s publication=%s tenant=%s account=%s",
                "Instagram" if client is not None else "Facebook",
                locked.id,
                locked.tenant_id,
                locked.channel_account_id,
            )
        await _job(db, attempt, ExecutionState.RUNNING, stage=JobStage.SUBMITTING)
        if first_submit and lag is not None:
            _metric("publication.due_to_submit_lag_ms", lag, locked, attempt)
        # Committed before the call: after a crash this attempt is reconciled, never resent.
        await db.commit()
        await step.heartbeat(db)
        return await self._submit(db, locked, attempt, ready, step)

    async def _ready(
        self,
        db: AsyncSession,
        publication: Publication,
        asset_ids: tuple[UUID, ...],
        step: Step,
    ) -> _Ready:
        # Re-read everything the post depends on, every media item included; raises
        # PublicationBlockedError.
        publisher, instagram = self._p.publisher, self._p.instagram
        owner = owner_of(publication)
        if publisher is None or (
            publication.channel is AccountChannel.INSTAGRAM and instagram is None
        ):
            raise blocked(BlockReason.PUBLISHING_DISABLED)
        content = await check_content(
            db,
            ContentTarget(
                publication.tenant_id,
                owner.creative_id,
                owner.version,
                publication.content_type,
                asset_ids,
                Network(publication.channel.value),
                owner.kind,
            ),
            step.now,
        )
        account = await _account(db, publication)
        if account is None:
            raise blocked(BlockReason.ACCOUNT_TOKEN_MISSING)
        token = self._token(account)
        media_urls = tuple([await self._media_url(item, step.settings) for item in content.items])
        return _Ready(
            publisher,
            instagram,
            account.page_id,
            account.provider_account_id,
            token,
            content,
            media_urls,
        )

    def _token(self, account: ChannelAccount | None) -> SecretStr:
        if account is None or self._p.cipher is None:
            raise blocked(BlockReason.ACCOUNT_TOKEN_MISSING)
        try:
            return decrypt_account_token(self._p.cipher, account)
        except TokenDecryptError:
            raise blocked(BlockReason.ACCOUNT_TOKEN_MISSING) from None

    async def _media_url(self, media: MediaObject, settings: Settings) -> str:
        storage = self._p.media
        if storage is None or storage.bucket != media.bucket:
            raise blocked(BlockReason.MEDIA_STORAGE_UNAVAILABLE)
        # Short-lived and secret: passed to Meta only, never stored or logged.
        return await storage.presigned_get(
            media.key, version_id=media.version_id, expires_in=settings.asset_url_ttl_seconds
        )

    async def _submit(
        self,
        db: AsyncSession,
        publication: Publication,
        attempt: PublicationAttempt,
        ready: _Ready,
        step: Step,
    ) -> float | None:
        try:
            if publication.channel is AccountChannel.INSTAGRAM:
                sent = await self._send_instagram(db, publication, attempt, ready, step)
                if not isinstance(sent, PostReceipt):
                    return sent.delay
                receipt = sent
            else:
                receipt = await self._send_facebook(db, publication, attempt, ready, step)
        except MetaOutcomeUnknownError as error:
            return await self._unknown(
                db, publication, attempt, OUTCOME_UNKNOWN, error.message, error.trace_id, step
            )
        except MetaPublishError as error:
            if _staged(publication):
                return await self._staged_refused(db, publication, attempt, error, step)
            return await self._refused(db, publication, attempt, error, step)
        except PublicationBlockedError as error:
            await self._finish(db, publication, attempt, PublicationState.BLOCKED, error, step)
            return None
        return await self._accepted(db, publication, attempt, receipt, step)

    async def _send_facebook(
        self,
        db: AsyncSession,
        publication: Publication,
        attempt: PublicationAttempt,
        ready: _Ready,
        step: Step,
    ) -> PostReceipt:
        publisher = ready.publisher
        match publication.content_type:
            case ContentType.TEXT:
                return await publisher.publish_text(
                    ready.page_id, ready.token, ready.content.caption or ""
                )
            case ContentType.IMAGE:
                return await publisher.publish_photo(
                    ready.page_id, ready.token, ready.media_url or "", ready.content.caption
                )
            case ContentType.SHORT_VIDEO:
                return await self._send_reel(db, publication, attempt, ready, step)
            case ContentType.VIDEO:
                # One call makes it visible and returns only the video id, so a lost answer
                # has no id to look up and waits for a person, like a lost text post.
                return await publisher.publish_video(
                    ready.page_id, ready.token, ready.media_url or "", ready.content.caption
                )
            case ContentType.MULTI_IMAGE:
                return await self._send_multi_photo(db, publication, attempt, ready, step)
            case ContentType.STORY:
                return await self._send_page_story(db, publication, attempt, ready, step)
            case _:
                raise blocked(BlockReason.CHANNEL_NOT_SUPPORTED)

    async def _send_reel(
        self,
        db: AsyncSession,
        publication: Publication,
        attempt: PublicationAttempt,
        ready: _Ready,
        step: Step,
    ) -> PostReceipt:
        video_id = attempt.provider_media_id
        if video_id is None:
            video_id = await ready.publisher.start_reel(ready.page_id, ready.token)
            await _update_attempt(db, attempt, provider_media_id=video_id)
            # Recorded before anything can become visible, so any later doubt is looked up.
            await db.commit()
            await step.heartbeat(db)
        await ready.publisher.upload_reel(video_id, ready.token, ready.media_url or "")
        await step.heartbeat(db)
        # finish_reel is what makes the Reel visible; the upload may have taken a while.
        await self._recheck_approval(db, publication)
        return await ready.publisher.finish_reel(
            ready.page_id, ready.token, video_id, ready.content.caption
        )

    async def _send_multi_photo(
        self,
        db: AsyncSession,
        publication: Publication,
        attempt: PublicationAttempt,
        ready: _Ready,
        step: Step,
    ) -> PostReceipt:
        # Facebook multi-photo post: each photo uploaded unpublished (its id committed before the
        # next upload), the approval again, the publish mark committed, then the one /feed post
        # that shows them.
        photos = list(attempt.provider_child_ids or ())
        for url in ready.media_urls[len(photos) :]:
            photo_id = await ready.publisher.upload_unpublished_photo(
                ready.page_id, ready.token, url
            )
            photos.append(photo_id)
            await _record_children(db, attempt, photos, step)
        await self._approve_then_mark(db, publication, attempt, step)
        return await ready.publisher.publish_multi_photo(
            ready.page_id, ready.token, photos, ready.content.caption
        )

    async def _send_page_story(
        self,
        db: AsyncSession,
        publication: Publication,
        attempt: PublicationAttempt,
        ready: _Ready,
        step: Step,
    ) -> PostReceipt:
        # Facebook Page Story: an unpublished photo, or a video upload session and its file,
        # recorded first; then the approval again and the publish mark; then photo_stories or the
        # video finish.
        publisher, media = ready.publisher, ready.content.media
        if media is None:
            raise blocked(BlockReason.MEDIA_NOT_FOUND)
        video = _is_video(media)
        media_id = attempt.provider_media_id
        if media_id is None:
            if video:
                media_id = await publisher.start_video_story(ready.page_id, ready.token)
            else:
                media_id = await publisher.upload_unpublished_photo(
                    ready.page_id, ready.token, ready.media_urls[0]
                )
            await _update_attempt(db, attempt, provider_media_id=media_id)
            # Recorded before anything can become visible, so any later doubt is looked up.
            await db.commit()
            await step.heartbeat(db)
        if video:
            # The same hosted-file upload to rupload as a Reel.
            await publisher.upload_reel(media_id, ready.token, ready.media_urls[0])
            await step.heartbeat(db)
        await self._approve_then_mark(db, publication, attempt, step)
        if video:
            return await publisher.finish_video_story(ready.page_id, ready.token, media_id)
        return await publisher.publish_photo_story(ready.page_id, ready.token, media_id)

    async def _send_instagram(
        self,
        db: AsyncSession,
        publication: Publication,
        attempt: PublicationAttempt,
        ready: _Ready,
        step: Step,
    ) -> PostReceipt | _Handled:
        # Container, status, quota, the approval again, then media_publish. Only media_publish
        # can make the post visible, and it is sent only after publish_requested_at is committed.
        instagram = ready.instagram
        if instagram is None:
            raise blocked(BlockReason.PUBLISHING_DISABLED)
        container_id = attempt.provider_container_id
        if container_id is None:
            if publication.content_type is ContentType.MULTI_IMAGE:
                made = await self._make_carousel(db, publication, attempt, instagram, ready, step)
                if isinstance(made, _Handled):
                    return made
                container_id = made
            else:
                container_id = await instagram.create_container(
                    ready.account_ref,
                    ready.token,
                    _container_kind(publication.content_type, ready.content.media),
                    ready.media_urls[0],
                    ready.content.caption,
                )
                await _record_container(db, publication, attempt, container_id, step)
        status = await instagram.container_status(container_id, ready.token)
        match status.phase:
            case ContainerPhase.IN_PROGRESS:
                return _Handled(await self._container_wait(db, publication, attempt, step))
            case ContainerPhase.ERROR:
                failure = PublicationBlockedError(
                    PROVIDER_PROCESSING_FAILED,
                    status.message,
                    {"meta_subcode": status.error_subcode},
                )
                await self._finish(db, publication, attempt, PublicationState.FAILED, failure, step)
                return _Handled(None)
            case ContainerPhase.EXPIRED:
                # Never published (that is what expired means): drop it and make a new one. A
                # carousel's items are as old, so they are made again too.
                await _update_attempt(
                    db, attempt, provider_container_id=None, provider_child_ids=None
                )
                await db.commit()
                return _Handled(step.settings.publication_poll_seconds)
            case ContainerPhase.PUBLISHED:
                # Instagram already published this container (an earlier answer was lost).
                # Never publish it again: confirm it by lookup instead.
                return PostReceipt(post_id=None, media_id=None, trace_id=status.trace_id)
            case ContainerPhase.FINISHED:
                pass
        quota = await instagram.publishing_quota(ready.account_ref, ready.token)
        if quota.exhausted:
            return _Handled(
                await self._quota_hold(db, publication, attempt, quota.window_seconds, step)
            )
        await self._approve_then_mark(db, publication, attempt, step)
        published = await instagram.publish_container(ready.account_ref, ready.token, container_id)
        return PostReceipt(post_id=published.media_id, media_id=None, trace_id=published.trace_id)

    async def _make_carousel(
        self,
        db: AsyncSession,
        publication: Publication,
        attempt: PublicationAttempt,
        instagram: InstagramPublisher,
        ready: _Ready,
        step: Step,
    ) -> str | _Handled:
        # The item containers in the approved order (each id committed before the next call),
        # all FINISHED, then the CAROUSEL container. Nothing here can be visible.
        children = list(attempt.provider_child_ids or ())
        for item, url in zip(
            ready.content.items[len(children) :], ready.media_urls[len(children) :], strict=True
        ):
            kind = ContainerKind.CAROUSEL_VIDEO if _is_video(item) else ContainerKind.CAROUSEL_IMAGE
            children.append(
                await instagram.create_container(ready.account_ref, ready.token, kind, url, None)
            )
            await _record_children(db, attempt, children, step)
        for position, child in enumerate(children):
            status = await instagram.container_status(child, ready.token)
            match status.phase:
                case ContainerPhase.FINISHED:
                    continue
                case ContainerPhase.IN_PROGRESS:
                    return _Handled(await self._container_wait(db, publication, attempt, step))
                case ContainerPhase.EXPIRED:
                    # Unused for 24 h: nothing was published. Make every item again.
                    await _update_attempt(db, attempt, provider_child_ids=None)
                    await db.commit()
                    return _Handled(step.settings.publication_poll_seconds)
                case ContainerPhase.ERROR | ContainerPhase.PUBLISHED:
                    # ERROR: Instagram refused the item. PUBLISHED cannot happen to an item
                    # (only its carousel is published), so it is not trusted either.
                    await self._item_failed(db, publication, attempt, position, status, step)
                    return _Handled(None)
        container_id = await instagram.create_carousel(
            ready.account_ref, ready.token, children, ready.content.caption
        )
        await _record_container(db, publication, attempt, container_id, step)
        return container_id

    async def _item_failed(
        self,
        db: AsyncSession,
        publication: Publication,
        attempt: PublicationAttempt,
        position: int,
        status: ContainerStatus,
        step: Step,
    ) -> None:
        # One item failed: the carousel is never created, so nothing is published.
        failure = PublicationBlockedError(
            CAROUSEL_ITEM_FAILED,
            f"Carousel item {position + 1}: {status.message} Nothing was published.",
            {"position": position, "meta_subcode": status.error_subcode},
        )
        await self._finish(db, publication, attempt, PublicationState.FAILED, failure, step)

    async def _recheck_approval(self, db: AsyncSession, publication: Publication) -> None:
        """Run NRC-12's guard again, on a fresh clock, right before the call (or the publish
        mark) that can make the post visible. The guard then holds the creative and study locks
        until the caller's next commit, so the approval cannot change in between.

        Raises:
            PublicationBlockedError: the guard's code (e.g. APPROVAL_NOT_FRESH); _submit ends the
                publication BLOCKED and nothing is sent.
        """
        guard = self._p.guard
        if guard is None:
            raise blocked(BlockReason.APPROVAL_GUARD_UNAVAILABLE)
        # Ends the transaction (the lease renewal) so the guard is its first write again; the
        # approved media and the placement are reads. The approval must still cover this account.
        await db.commit()
        approved = await media_ids(db, publication)
        placement = await publication_placement(
            db, publication.tenant_id, publication, publication.channel
        )
        await check_approval(
            db, guard, publication.tenant_id, publication, placement, self._p.clock(), approved
        )

    async def _approve_then_mark(
        self, db: AsyncSession, publication: Publication, attempt: PublicationAttempt, step: Step
    ) -> None:
        # Every staged path (Instagram posts, carousels and Stories; Facebook multi-photo posts
        # and Page Stories) re-checks the approval after its preparatory calls and only then commits
        # the publish mark. A refusal raises before the mark, so nothing is sent.
        await self._recheck_approval(db, publication)
        await _mark_publish_requested(db, attempt, step)

    async def _resume_staged(
        self, db: AsyncSession, publication: Publication, attempt: PublicationAttempt, step: Step
    ) -> float | None:
        # SUBMITTING, before the publish mark: Instagram is processing a container, or the
        # worker stopped while preparing. Nothing can be visible yet.
        if await self._still_processing(db, publication, attempt):
            return await self._container_wait(db, publication, attempt, step)
        # Check everything again (approval, gate, content, token), then go on with the
        # recorded ids: a change since they were created still blocks the post.
        if not await _move(
            db,
            publication,
            PublicationState.VALIDATING,
            allowed_from=frozenset({PublicationState.SUBMITTING}),
        ):
            return None
        await _update_attempt(db, attempt, state=PublicationState.VALIDATING)
        await db.commit()
        logger.info(
            "publication resumed publication=%s tenant=%s container=%s items=%s",
            publication.id,
            publication.tenant_id,
            attempt.provider_container_id,
            len(attempt.provider_child_ids or ()),
        )
        return await self._validate_and_submit(db, publication, attempt, step)

    async def _still_processing(
        self, db: AsyncSession, publication: Publication, attempt: PublicationAttempt
    ) -> bool:
        # Whether Instagram is still processing the recorded container (or, before the
        # carousel container exists, one of its recorded items).
        instagram = self._p.instagram
        if publication.channel is not AccountChannel.INSTAGRAM or instagram is None:
            return False
        pending = (
            [attempt.provider_container_id]
            if attempt.provider_container_id is not None
            else list(attempt.provider_child_ids or ())
        )
        if not pending:
            return False
        try:
            token = self._token(await _account(db, publication))
            for container_id in pending:
                status = await instagram.container_status(container_id, token)
                if status.phase is ContainerPhase.IN_PROGRESS:
                    return True
        except PublicationBlockedError, MetaPublishError, MetaOutcomeUnknownError:
            # The full checks say why (token, account, publishing switched off).
            return False
        return False

    async def _container_wait(
        self, db: AsyncSession, publication: Publication, attempt: PublicationAttempt, step: Step
    ) -> float | None:
        started = attempt.submitted_at or step.now
        timeout = timedelta(seconds=step.settings.publication_processing_timeout_seconds)
        if step.now - started > timeout:
            failure = PublicationBlockedError(
                CONTAINER_TIMEOUT,
                "Instagram did not finish processing the media in time; nothing was published. "
                "Retry to make a new container.",
            )
            await self._finish(db, publication, attempt, PublicationState.FAILED, failure, step)
            return None
        if publication.state_code != CONTAINER_IN_PROGRESS:
            await _move(
                db,
                publication,
                PublicationState.SUBMITTING,
                allowed_from=frozenset({PublicationState.SUBMITTING}),
                code=CONTAINER_IN_PROGRESS,
            )
            set_committed_value(publication, "state_code", CONTAINER_IN_PROGRESS)
        return max(step.settings.publication_poll_seconds, CONTAINER_POLL_SECONDS)

    async def _quota_hold(
        self,
        db: AsyncSession,
        publication: Publication,
        attempt: PublicationAttempt,
        window_seconds: int,
        step: Step,
    ) -> float | None:
        # Instagram's publishing quota is used up: nothing was published. Hold the account
        # (other accounts go on) and wait; the recorded container is reused if still valid.
        hold = float(
            min(
                step.settings.publication_account_backoff_max_seconds,
                window_seconds or _DAY_SECONDS,
            )
        )
        until = step.now + timedelta(seconds=hold)
        await db.execute(
            pg_insert(PublicationAccountBackoff)
            .values(
                tenant_id=publication.tenant_id,
                channel_account_id=publication.channel_account_id,
                blocked_until=until,
                consecutive_failures=0,
                last_error_code=PROVIDER_DAILY_LIMIT,
            )
            .on_conflict_do_update(
                index_elements=[
                    PublicationAccountBackoff.tenant_id,
                    PublicationAccountBackoff.channel_account_id,
                ],
                set_={
                    "blocked_until": until,
                    "last_error_code": PROVIDER_DAILY_LIMIT,
                    "updated_at": func.now(),
                },
            )
        )
        await _update_attempt(db, attempt, publish_requested_at=None)
        if not await _move(
            db,
            publication,
            PublicationState.QUEUED,
            allowed_from=frozenset({PublicationState.SUBMITTING}),
            code=PROVIDER_DAILY_LIMIT,
            message="Instagram's daily publishing limit for this account is used up; it waits.",
        ):
            return None
        await _update_attempt(db, attempt, state=PublicationState.QUEUED)
        logger.warning(
            "instagram publishing quota used up publication=%s tenant=%s account=%s seconds=%.0f",
            publication.id,
            publication.tenant_id,
            publication.channel_account_id,
            hold,
        )
        return hold

    async def _staged_refused(
        self,
        db: AsyncSession,
        publication: Publication,
        attempt: PublicationAttempt,
        error: MetaPublishError,
        step: Step,
    ) -> float | None:
        # Meta certainly refused (a lost answer is MetaOutcomeUnknownError instead), so nothing
        # was published by this call: the publish mark is lifted, and an Instagram container
        # Instagram says is gone is dropped (with a carousel's items) so the next try makes new.
        changes: dict[str, object] = {}
        if attempt.publish_requested_at is not None:
            changes["publish_requested_at"] = None
        instagram = publication.channel is AccountChannel.INSTAGRAM
        if instagram and error.subcode in CONTAINER_GONE:
            changes["provider_container_id"] = None
            changes["provider_child_ids"] = None
        if changes:
            await _update_attempt(db, attempt, **changes)
        if instagram and error.subcode == DAILY_LIMIT_SUBCODE:
            await _update_attempt(db, attempt, provider_trace_id=error.trace_id)
            return await self._quota_hold(db, publication, attempt, _DAY_SECONDS, step)
        return await self._refused(db, publication, attempt, error, step)

    async def _accepted(
        self,
        db: AsyncSession,
        publication: Publication,
        attempt: PublicationAttempt,
        receipt: PostReceipt,
        step: Step,
    ) -> float | None:
        media_id = receipt.media_id or attempt.provider_media_id
        moved = await _move(
            db,
            publication,
            PublicationState.PROCESSING,
            allowed_from=frozenset({PublicationState.SUBMITTING}),
            provider_post_id=receipt.post_id,
            provider_media_id=media_id,
        )
        if not moved:
            return None
        await _update_attempt(
            db,
            attempt,
            state=PublicationState.PROCESSING,
            provider_post_id=receipt.post_id,
            provider_media_id=media_id,
            provider_trace_id=receipt.trace_id,
        )
        await _reset_backoff(db, publication)
        logger.info(
            "publication accepted by provider publication=%s tenant=%s post=%s media=%s trace=%s",
            publication.id,
            publication.tenant_id,
            receipt.post_id,
            media_id,
            receipt.trace_id,
        )
        await db.commit()
        return await self._lookup(db, publication, attempt, step)

    async def _refused(
        self,
        db: AsyncSession,
        publication: Publication,
        attempt: PublicationAttempt,
        error: MetaPublishError,
        step: Step,
    ) -> float | None:
        # Meta certainly created nothing for this request.
        logger.warning(
            "provider refused publication=%s tenant=%s kind=%s code=%s trace=%s",
            publication.id,
            publication.tenant_id,
            error.kind.value,
            error.code,
            error.trace_id,
        )
        await _update_attempt(db, attempt, provider_trace_id=error.trace_id)
        if error.kind is FailureKind.TOKEN_INVALID:
            failure = blocked(BlockReason.ACCOUNT_TOKEN_INVALID, meta_code=error.code)
            await self._finish(db, publication, attempt, PublicationState.BLOCKED, failure, step)
            return None
        if error.kind is FailureKind.PERMISSION:
            failure = blocked(BlockReason.ACCOUNT_PERMISSION_MISSING, meta_code=error.code)
            await self._finish(db, publication, attempt, PublicationState.BLOCKED, failure, step)
            return None
        if error.kind is FailureKind.REJECTED:
            details: dict[str, object] = {"meta_code": error.code}
            if error.subcode is not None:
                details["meta_subcode"] = error.subcode
            failure = PublicationBlockedError(PROVIDER_REJECTED, error.message, details)
            await self._finish(db, publication, attempt, PublicationState.FAILED, failure, step)
            return None
        tries = attempt.submit_tries + 1
        delay = await _backoff_account(db, publication, error, step)
        if tries >= step.settings.publication_max_submit_tries:
            failure = PublicationBlockedError(
                PROVIDER_RETRIES_EXHAUSTED, f"Meta refused {tries} times: {error.message}"
            )
            await self._finish(db, publication, attempt, PublicationState.FAILED, failure, step)
            return None
        # Back to waiting: allowed only because Meta certainly did not accept the request.
        if not await _move(
            db,
            publication,
            PublicationState.QUEUED,
            allowed_from=frozenset({PublicationState.SUBMITTING}),
            code=PROVIDER_RETRY,
            message=error.message[:STATE_MESSAGE_MAX_CHARS],
        ):
            return None
        await _update_attempt(
            db,
            attempt,
            state=PublicationState.QUEUED,
            submit_tries=tries,
            failure_code=error.kind.value,
        )
        return max(delay, backoff_seconds(tries, step.settings))

    async def _unknown(
        self,
        db: AsyncSession,
        publication: Publication,
        attempt: PublicationAttempt,
        code: str,
        message: str,
        trace_id: str | None,
        step: Step | None,
    ) -> float | None:
        # Meta may have the post: hold it as UNKNOWN. Never resend; look it up if an id is
        # recorded, else stop for a person (POST /publications/{id}/reconcile).
        moved = await _move(
            db,
            publication,
            PublicationState.UNKNOWN,
            allowed_from=frozenset(
                {
                    PublicationState.SUBMITTING,
                    PublicationState.PROCESSING,
                    PublicationState.UNKNOWN,
                }
            ),
            code=code,
            message=message[:STATE_MESSAGE_MAX_CHARS],
            unknown_since=func.coalesce(Publication.unknown_since, func.now()),
        )
        if not moved:
            return None
        await _update_attempt(
            db,
            attempt,
            state=PublicationState.UNKNOWN,
            failure_code=code,
            failure_message=message[:STATE_MESSAGE_MAX_CHARS],
            provider_trace_id=trace_id or attempt.provider_trace_id,
        )
        await _job(db, attempt, ExecutionState.RUNNING, stage=JobStage.RECONCILE)
        _metric("publication.outcome_unknown", 1, publication, attempt, level=logging.ERROR)
        if step is not None and has_provider_id(attempt):
            return step.settings.publication_poll_seconds
        logger.error(
            "publication needs operator review publication=%s tenant=%s code=%s",
            publication.id,
            publication.tenant_id,
            code,
        )
        return None

    async def _lookup(
        self, db: AsyncSession, publication: Publication, attempt: PublicationAttempt, step: Step
    ) -> float | None:
        # Confirm a PROCESSING post, or reconcile an UNKNOWN one, by its recorded ids only.
        unknown = publication.state is PublicationState.UNKNOWN
        if not has_provider_id(attempt):
            return None
        started = (publication.unknown_since if unknown else None) or attempt.submitted_at
        timeout = timedelta(seconds=step.settings.publication_processing_timeout_seconds)
        if started is not None and step.now - started > timeout:
            if unknown:
                logger.error(
                    "publication still unknown, stopped for review publication=%s tenant=%s",
                    publication.id,
                    publication.tenant_id,
                )
                return None
            return await self._unknown(
                db,
                publication,
                attempt,
                PROCESSING_TIMEOUT,
                "Meta has not confirmed the post in time.",
                None,
                step,
            )
        if publication.channel in STEP_CHANNELS:
            return await self._lookup_steps(db, publication, attempt, step)
        publisher, instagram = self._p.publisher, self._p.instagram
        account = await _account(db, publication)
        on_instagram = publication.channel is AccountChannel.INSTAGRAM
        try:
            if publisher is None or (on_instagram and instagram is None):
                raise blocked(BlockReason.PUBLISHING_DISABLED)
            token = self._token(account)
        except PublicationBlockedError as error:
            return await self._unknown(
                db, publication, attempt, CONFIRMATION_UNAVAILABLE, error.message, None, step
            )
        try:
            if instagram is not None and account is not None and on_instagram:
                return await self._check_instagram(
                    db, publication, attempt, instagram, account.provider_account_id, token, step
                )
            page_id = "" if account is None else account.page_id
            if publication.content_type is ContentType.STORY:
                return await self._check_page_story(
                    db, publication, attempt, publisher, page_id, token, step
                )
            return await self._check_provider(db, publication, attempt, publisher, token, step)
        except MetaPublishError as error:
            if error.kind in (FailureKind.RETRYABLE, FailureKind.THROTTLED):
                return step.settings.publication_poll_seconds
            return await self._unknown(
                db,
                publication,
                attempt,
                CONFIRMATION_UNAVAILABLE,
                error.message,
                error.trace_id,
                step,
            )
        except MetaOutcomeUnknownError:
            # Lookups create nothing; try again later.
            return step.settings.publication_poll_seconds

    async def _check_provider(
        self,
        db: AsyncSession,
        publication: Publication,
        attempt: PublicationAttempt,
        publisher: MetaPublisher,
        token: SecretStr,
        step: Step,
    ) -> float | None:
        source = _outcome_source(publication, attempt)
        if publication.content_type in _FACEBOOK_VIDEOS and attempt.provider_media_id:
            read_status = (
                publisher.video_status
                if publication.content_type is ContentType.VIDEO
                else publisher.reel_status
            )
            status = await read_status(attempt.provider_media_id, token)
            if status.phase is ReelPhase.FAILED:
                failure = PublicationBlockedError(
                    PROVIDER_PROCESSING_FAILED, "Meta could not process or publish the video."
                )
                await self._finish(db, publication, attempt, PublicationState.FAILED, failure, step)
                return None
            if status.phase is ReelPhase.UPLOAD_INCOMPLETE:
                if publication.state is PublicationState.UNKNOWN:
                    # The file never finished uploading, so nothing can have been published.
                    failure = PublicationBlockedError(
                        UPLOAD_INCOMPLETE, "Meta never received the whole video; not published."
                    )
                    await self._finish(
                        db, publication, attempt, PublicationState.FAILED, failure, step
                    )
                    return None
                return step.settings.publication_poll_seconds
            if status.phase is not ReelPhase.PUBLISHED:
                return step.settings.publication_poll_seconds
            permalink = await _permalink(publisher, attempt.provider_post_id, token)
            await self._published(db, publication, attempt, permalink, source, step)
            return None
        if attempt.provider_post_id is None:
            return None
        post = await publisher.post_status(attempt.provider_post_id, token)
        if not post.is_published:
            return step.settings.publication_poll_seconds
        await self._published(db, publication, attempt, post.permalink_url, source, step)
        return None

    async def _check_page_story(
        self,
        db: AsyncSession,
        publication: Publication,
        attempt: PublicationAttempt,
        publisher: MetaPublisher,
        page_id: str,
        token: SecretStr,
        step: Step,
    ) -> float | None:
        # Confirm a Facebook Page Story by the Page's Story list: its post id, or (after a lost
        # answer) the photo or video id recorded before the publish call.
        story = await publisher.story_status(
            page_id, token, post_id=attempt.provider_post_id, media_id=attempt.provider_media_id
        )
        if not story.is_published:
            return step.settings.publication_poll_seconds
        source = _outcome_source(publication, attempt)
        await self._published(db, publication, attempt, story.permalink_url, source, step)
        return None

    async def _check_instagram(
        self,
        db: AsyncSession,
        publication: Publication,
        attempt: PublicationAttempt,
        instagram: InstagramPublisher,
        ig_user_id: str,
        token: SecretStr,
        step: Step,
    ) -> float | None:
        # Confirm by the IG media id when media_publish answered, else by the container.
        source = _outcome_source(publication, attempt)
        if attempt.provider_post_id is not None:
            # An IG media object exists only once published (and must be this account's).
            media = await instagram.media_status(ig_user_id, attempt.provider_post_id, token)
            await self._published(db, publication, attempt, media.permalink_url, source, step)
            return None
        if attempt.provider_container_id is None:
            return None
        status = await instagram.container_status(attempt.provider_container_id, token)
        match status.phase:
            case ContainerPhase.PUBLISHED:
                # Published, but the answer with the media id was lost: no permalink to show.
                await self._published(db, publication, attempt, None, source, step)
                return None
            case ContainerPhase.ERROR:
                failure = PublicationBlockedError(
                    PROVIDER_PROCESSING_FAILED,
                    status.message,
                    {"meta_subcode": status.error_subcode},
                )
                await self._finish(db, publication, attempt, PublicationState.FAILED, failure, step)
                return None
            case ContainerPhase.EXPIRED:
                failure = PublicationBlockedError(
                    CONTAINER_EXPIRED,
                    "The Instagram container expired without being published; nothing was "
                    "published. Retry to send it again.",
                )
                await self._finish(db, publication, attempt, PublicationState.FAILED, failure, step)
                return None
            case ContainerPhase.IN_PROGRESS | ContainerPhase.FINISHED:
                # FINISHED after a lost publish answer is not proof of anything: keep asking
                # until the timeout, then a person decides (runbook). Never published again.
                return step.settings.publication_poll_seconds

    async def _published(
        self,
        db: AsyncSession,
        publication: Publication,
        attempt: PublicationAttempt,
        permalink: str | None,
        source: str,
        step: Step,
    ) -> None:
        # A simulated post is labelled on the record itself, not only in the logs.
        moved = await _move(
            db,
            publication,
            PublicationState.PUBLISHED,
            allowed_from=frozenset({PublicationState.PROCESSING, PublicationState.UNKNOWN}),
            code=SIMULATED if attempt.simulated else None,
            message=SIMULATED_MESSAGE if attempt.simulated else None,
            permalink_url=permalink,
            published_at=step.now,
            provider_post_id=attempt.provider_post_id,
            provider_media_id=attempt.provider_media_id,
            unknown_since=None,
        )
        if not moved:
            return
        await _update_attempt(
            db,
            attempt,
            state=PublicationState.PUBLISHED,
            finished_at=step.now,
            outcome_source=source,
            failure_code=None,
            failure_message=None,
        )
        await _job(db, attempt, ExecutionState.SUCCEEDED, stage=None)
        _metric(
            "publication.delivery_confirmed",
            _ms(step.now - publication.dispatch_at),
            publication,
            attempt,
        )

    async def _finish(
        self,
        db: AsyncSession,
        publication: Publication,
        attempt: PublicationAttempt,
        to: PublicationState,
        error: PublicationBlockedError,
        step: Step | None,
    ) -> None:
        # BLOCKED or FAILED: nothing (more) will be sent for this attempt.
        now = datetime.now(UTC) if step is None else step.now
        message = _message(error)
        moved = await _move(
            db,
            publication,
            to,
            allowed_from=frozenset({*IN_FLIGHT, PublicationState.UNKNOWN}),
            code=error.reason,
            message=message,
        )
        if not moved:
            return
        await _update_attempt(
            db,
            attempt,
            state=to,
            failure_code=error.reason,
            failure_message=message,
            finished_at=now,
        )
        await _job(db, attempt, ExecutionState.FAILED, failure_code=error.reason[:64])
        metric = "publication.blocked" if to is PublicationState.BLOCKED else "publication.failed"
        _metric(metric, 1, publication, attempt, level=logging.WARNING)

    # ---- Threads, LinkedIn and X (NRC-34/36/71): step publishers

    async def _submit_steps(
        self,
        db: AsyncSession,
        publication: Publication,
        attempt: PublicationAttempt,
        approved: tuple[UUID, ...],
        step: Step,
    ) -> float | None:
        # VALIDATING, everything checked: read the content, commit SUBMITTING, then drive the
        # network's step publisher with the attempt's stored progress (empty on a first send).
        sender = self._p.steps.get(publication.channel)
        try:
            if sender is None:
                raise blocked(BlockReason.PUBLISHING_DISABLED)
            if publication.content_type not in sender.content_types:
                # Not built for this network (an X image list): refused before any call.
                raise blocked(
                    BlockReason.MEDIA_TYPE_MISMATCH, content_type=publication.content_type.value
                )
            content = await self._step_content(db, publication, approved, sender, step)
        except PublicationBlockedError as error:
            await self._finish(db, publication, attempt, PublicationState.BLOCKED, error, step)
            return None
        except StorageError:
            return backoff_seconds(step.event_attempts, step.settings)
        first_submit = attempt.due_to_submit_ms is None
        lag = _ms(step.now - publication.dispatch_at) if first_submit else attempt.due_to_submit_ms
        if not await _move(
            db,
            publication,
            PublicationState.SUBMITTING,
            allowed_from=frozenset({PublicationState.VALIDATING}),
            simulated=sender.simulated,
        ):
            return None
        await _update_attempt(
            db,
            attempt,
            state=PublicationState.SUBMITTING,
            submitted_at=step.now,
            due_to_submit_ms=lag,
            simulated=sender.simulated,
        )
        await _job(db, attempt, ExecutionState.RUNNING, stage=JobStage.SUBMITTING)
        if first_submit and lag is not None:
            _metric("publication.due_to_submit_lag_ms", lag, publication, attempt)
        await db.commit()
        await step.heartbeat(db)
        return await self._run_steps(db, publication, attempt, sender, content, step)

    async def _step_content(
        self,
        db: AsyncSession,
        publication: Publication,
        approved: tuple[UUID, ...],
        sender: StepSender,
        step: Step,
    ) -> StepContent:
        # The full content checks on the account's network (caption limits counted its way).
        owner = owner_of(publication)
        checked = await check_content(
            db,
            ContentTarget(
                publication.tenant_id,
                owner.creative_id,
                owner.version,
                publication.content_type,
                approved,
                Network(publication.channel.value),
                owner.kind,
            ),
            step.now,
        )
        # The checked images in the approved order (none for a text post), signed when the
        # network fetches them.
        images = checked.items
        urls: tuple[str, ...] = ()
        if images and sender.needs_image_url:
            urls = tuple([await self._media_url(image, step.settings) for image in images])
        version = await _version_post(db, publication)
        return StepContent(
            content_type=publication.content_type,
            caption=checked.caption or "",
            images=images,
            image_urls=urls,
            image_urls_expire_at=None
            if not urls
            else step.now + timedelta(seconds=step.settings.asset_url_ttl_seconds),
            link=None if version is None else _post_link(publication, version),
        )

    async def _run_steps(
        self,
        db: AsyncSession,
        publication: Publication,
        attempt: PublicationAttempt,
        sender: StepSender,
        content: StepContent,
        step: Step,
    ) -> float | None:
        async def mark(progress: dict[str, object]) -> None:
            # The approval again on a fresh clock, then the mark: from this commit on the post
            # may be live, and this attempt is only reconciled.
            await self._recheck_approval(db, publication)
            await _update_attempt(
                db, attempt, provider_progress=progress, publish_requested_at=step.now
            )
            await db.commit()
            await step.heartbeat(db)

        for _ in range(_MAX_STEPS_PER_DELIVERY):
            try:
                result = await sender.advance(
                    db, publication, content, attempt.provider_progress, mark=mark
                )
            except PublicationBlockedError as error:
                # The approval no longer holds at the mark: nothing was sent.
                await self._finish(db, publication, attempt, PublicationState.BLOCKED, error, step)
                return None
            except TargetRefusedError as error:
                await _reload(db, publication, attempt)
                return await self._step_account_refused(db, publication, attempt, error, step)
            except TargetUnavailableError:
                await _reload(db, publication, attempt)
                return backoff_seconds(step.event_attempts, step.settings)
            await self._store_step(db, attempt, result, step)
            if result.step is not StepKind.CONTINUE:
                return await self._step_outcome(db, publication, attempt, result, step)
        return 0.0

    async def _store_step(
        self, db: AsyncSession, attempt: PublicationAttempt, result: StepResult, step: Step
    ) -> None:
        # Every progress is committed before the next provider call; the publish mark follows
        # the progress (Threads lifts it again when the container was not published).
        if result.progress == attempt.provider_progress:
            return
        requested_at = (attempt.publish_requested_at or step.now) if result.requested else None
        await _update_attempt(
            db, attempt, provider_progress=result.progress, publish_requested_at=requested_at
        )
        await db.commit()
        await step.heartbeat(db)

    async def _step_outcome(
        self,
        db: AsyncSession,
        publication: Publication,
        attempt: PublicationAttempt,
        result: StepResult,
        step: Step,
    ) -> float | None:
        network = publication.channel.value
        delay = (
            result.retry_after.total_seconds()
            if result.retry_after is not None
            else step.settings.publication_poll_seconds
        )
        match result.step:
            case StepKind.WAIT:
                return delay
            case StepKind.UNKNOWN:
                if publication.state is not PublicationState.UNKNOWN:
                    message = (
                        f"{network} may have the post ({result.error_code}); it is looked up, "
                        "never sent again."
                    )
                    await self._unknown(
                        db, publication, attempt, OUTCOME_UNKNOWN, message, None, step
                    )
                    await db.commit()
                if result.error_code == "needs_operator":
                    logger.error(
                        "publication needs operator review publication=%s tenant=%s network=%s",
                        publication.id,
                        publication.tenant_id,
                        network,
                    )
                    return None
                return delay
            case StepKind.PUBLISHED:
                await self._step_published(db, publication, attempt, result, step)
                return None
            case _:
                await self._step_failed(db, publication, attempt, result, step)
                return None

    async def _step_published(
        self,
        db: AsyncSession,
        publication: Publication,
        attempt: PublicationAttempt,
        result: StepResult,
        step: Step,
    ) -> None:
        if publication.state is PublicationState.SUBMITTING and not await _move(
            db,
            publication,
            PublicationState.PROCESSING,
            allowed_from=frozenset({PublicationState.SUBMITTING}),
            provider_post_id=result.post_id,
        ):
            return
        await _update_attempt(db, attempt, provider_post_id=result.post_id)
        source = _outcome_source(publication, attempt)
        await self._published(db, publication, attempt, result.permalink, source, step)
        await _reset_backoff(db, publication)
        await db.commit()

    async def _step_failed(
        self,
        db: AsyncSession,
        publication: Publication,
        attempt: PublicationAttempt,
        result: StepResult,
        step: Step,
    ) -> None:
        # The publisher only fails a post that cannot be live.
        network = publication.channel.value
        details = {"provider_code": result.error_code, **result.details}
        if result.reconnect_required:
            failure = PublicationBlockedError(
                BlockReason.ACCOUNT_TOKEN_INVALID.value,
                f"{network} no longer accepts the account's access. Reconnect the account.",
                details,
            )
            await self._finish(db, publication, attempt, PublicationState.BLOCKED, failure, step)
        else:
            code = (
                PROVIDER_RETRIES_EXHAUSTED
                if result.error_code == "retries_exhausted"
                else PROVIDER_REJECTED
            )
            failure = PublicationBlockedError(
                code, f"{network} did not publish the post ({result.error_code}).", details
            )
            await self._finish(db, publication, attempt, PublicationState.FAILED, failure, step)
        await db.commit()

    async def _step_account_refused(
        self,
        db: AsyncSession,
        publication: Publication,
        attempt: PublicationAttempt,
        error: TargetRefusedError,
        step: Step,
    ) -> float | None:
        # The account check right before a call refused: BLOCKED while nothing can be live,
        # otherwise the outcome stays unknown until the account can be asked again.
        network = publication.channel.value
        if attempt.publish_requested_at is None:
            failure = PublicationBlockedError(
                ACCOUNT_NOT_PUBLISHABLE,
                f"The {network} account cannot publish now. Check or reconnect it.",
                error.details,
            )
            await self._finish(db, publication, attempt, PublicationState.BLOCKED, failure, step)
            await db.commit()
            return None
        if publication.state is not PublicationState.UNKNOWN:
            await self._unknown(
                db,
                publication,
                attempt,
                CONFIRMATION_UNAVAILABLE,
                f"The {network} account cannot be asked about the post now.",
                None,
                step,
            )
            await db.commit()
        return step.settings.publication_poll_seconds

    async def _lookup_steps(
        self, db: AsyncSession, publication: Publication, attempt: PublicationAttempt, step: Step
    ) -> float | None:
        # UNKNOWN (or PROCESSING): the publisher reconciles from the stored progress; it never
        # sends again once the mark is stored.
        sender = self._p.steps.get(publication.channel)
        if sender is None:
            return await self._unknown(
                db,
                publication,
                attempt,
                CONFIRMATION_UNAVAILABLE,
                MESSAGES[BlockReason.PUBLISHING_DISABLED],
                None,
                step,
            )
        content = await _stored_content(db, publication, await media_ids(db, publication))
        if content.images and sender.needs_image_url:
            try:
                urls = tuple(
                    [await self._media_url(image, step.settings) for image in content.images]
                )
            except PublicationBlockedError, StorageError:
                return step.settings.publication_poll_seconds
            expires = step.now + timedelta(seconds=step.settings.asset_url_ttl_seconds)
            content = StepContent(
                content.content_type, content.caption, content.images, urls, expires, content.link
            )

        async def no_send(progress: dict[str, object]) -> None:
            # A reconcile never arms a send; a publisher that tries is refused.
            raise blocked(BlockReason.PUBLISHING_DISABLED)

        try:
            result = await sender.advance(
                db, publication, content, attempt.provider_progress, mark=no_send
            )
        except PublicationBlockedError, TargetRefusedError, TargetUnavailableError:
            await _reload(db, publication, attempt)
            return step.settings.publication_poll_seconds
        await self._store_step(db, attempt, result, step)
        if result.step is StepKind.CONTINUE:
            return 0.0
        return await self._step_outcome(db, publication, attempt, result, step)

    async def give_up(self, db: AsyncSession, event: LeasedEvent, code: str) -> None:
        ids = _event_ids(event.payload)
        publication = None if ids is None else await _load(db, event.tenant_id, ids.publication_id)
        if publication is None or ids is None or publication.current_attempt_id != ids.attempt_id:
            return
        attempt = await db.scalar(
            select(PublicationAttempt).where(
                PublicationAttempt.tenant_id == event.tenant_id,
                PublicationAttempt.id == ids.attempt_id,
            )
        )
        if attempt is None:
            return
        if _not_yet_published(publication, attempt):
            failure = PublicationBlockedError(
                code, "The worker gave up before publishing; nothing was published."
            )
            await self._finish(db, publication, attempt, PublicationState.FAILED, failure, None)
        elif publication.state in (PublicationState.SUBMITTING, PublicationState.PROCESSING):
            await self._unknown(
                db,
                publication,
                attempt,
                code,
                "The worker gave up while Meta may have the post.",
                None,
                None,
            )
        elif publication.state in IN_FLIGHT:
            failure = PublicationBlockedError(code, "The worker gave up before sending.")
            await self._finish(db, publication, attempt, PublicationState.FAILED, failure, None)


@dataclass(frozen=True, slots=True)
class _Ready:
    publisher: MetaPublisher
    instagram: InstagramPublisher | None
    page_id: str
    # Page id (Facebook) or Instagram user id: the account's own provider id.
    account_ref: str
    token: SecretStr
    content: PublishContent
    # A short-lived signed URL per media item, in item order (never stored or logged).
    media_urls: tuple[str, ...]

    @property
    def media_url(self) -> str | None:
        return self.media_urls[0] if self.media_urls else None


@dataclass(frozen=True, slots=True)
class _Handled:
    # The send step already settled what happens next: return this delay (None: done).
    delay: float | None


def _staged(publication: Publication) -> bool:
    # Sent in steps with a publish mark before the visible call: everything on Instagram,
    # Threads, LinkedIn and X, and Facebook multi-photo posts and Page Stories (NRC-32).
    return (
        publication.channel is AccountChannel.INSTAGRAM
        or publication.channel in STEP_CHANNELS
        or publication.content_type in _FACEBOOK_STAGED
    )


def _not_yet_published(publication: Publication, attempt: PublicationAttempt) -> bool:
    # A staged send, SUBMITTING, and the visible call never sent: nothing can be visible.
    return (
        _staged(publication)
        and publication.state is PublicationState.SUBMITTING
        and attempt.publish_requested_at is None
    )


def _is_video(media: MediaObject) -> bool:
    return media.mime_type.startswith("video/")


def _container_kind(content_type: ContentType, media: MediaObject | None) -> ContainerKind:
    # The single-container kinds; a carousel is made by _make_carousel.
    video = media is not None and _is_video(media)
    match content_type:
        case ContentType.SHORT_VIDEO | ContentType.VIDEO:
            # Instagram has no feed video type: a feed video is a Reel shared to the feed.
            return ContainerKind.REELS
        case ContentType.STORY:
            return ContainerKind.STORY_VIDEO if video else ContainerKind.STORY_IMAGE
        case _:
            return ContainerKind.IMAGE


async def _record_children(
    db: AsyncSession, attempt: PublicationAttempt, children: list[str], step: Step
) -> None:
    # Committed before the next provider call: a restart goes on from the recorded items.
    await _update_attempt(db, attempt, provider_child_ids=list(children))
    await db.commit()
    await step.heartbeat(db)


async def _record_container(
    db: AsyncSession,
    publication: Publication,
    attempt: PublicationAttempt,
    container_id: str,
    step: Step,
) -> None:
    await _update_attempt(db, attempt, provider_container_id=container_id)
    # Recorded before it is polled or published: a restart resumes with this container.
    await db.commit()
    await step.heartbeat(db)
    logger.info(
        "instagram container created publication=%s tenant=%s container=%s",
        publication.id,
        publication.tenant_id,
        container_id,
    )


async def _reload(db: AsyncSession, publication: Publication, attempt: PublicationAttempt) -> None:
    # An account check may roll back, which expires every loaded row: read them again.
    await db.refresh(publication)
    await db.refresh(attempt)


async def _stored_content(
    db: AsyncSession, publication: Publication, approved: tuple[UUID, ...]
) -> StepContent:
    # The approved caption and images as stored, in the approved order, without the scheduling
    # checks: a reconcile must still be able to find a post after the study closed or the version
    # changed. An image row that is gone is left out, as a single image was before.
    version = await _version_post(db, publication)
    wanted = approved if publication.content_type in _STEP_IMAGE_TYPES else ()
    found = {
        asset.id: asset
        for asset in await db.scalars(
            select(Asset).where(Asset.tenant_id == publication.tenant_id, Asset.id.in_(wanted))
        )
    }
    images = tuple(
        MediaObject(
            bucket=asset.bucket,
            key=asset.s3_key,
            version_id=asset.s3_version_id,
            mime_type=asset.mime_type,
            asset_id=asset.id,
            size_bytes=asset.size_bytes,
            checksum_sha256=asset.checksum_sha256,
            width_px=asset.width_px,
            height_px=asset.height_px,
            generated=asset.origin == AssetOrigin.GENERATED.value,
        )
        for asset_id in wanted
        if (asset := found.get(asset_id)) is not None
    )
    if version is None:
        return StepContent(publication.content_type, "", images)
    return StepContent(
        publication.content_type,
        version.caption or "",
        images,
        link=_post_link(publication, version),
    )


@dataclass(frozen=True, slots=True)
class _VersionPost:
    # The approved version's caption, link and post format.
    caption: str | None
    destination_url: str | None
    post_format: PostFormat


async def _version_post(db: AsyncSession, publication: Publication) -> _VersionPost | None:
    owner = owner_of(publication)
    if owner.kind is CreativeKind.CLIENT_CREATIVE:
        # A validation-only version carries no link.
        client = (
            await db.execute(
                select(ClientCreativeVersion.caption, ClientCreativeVersion.post_format).where(
                    ClientCreativeVersion.tenant_id == publication.tenant_id,
                    ClientCreativeVersion.creative_id == owner.creative_id,
                    ClientCreativeVersion.version == owner.version,
                )
            )
        ).one_or_none()
        return None if client is None else _VersionPost(client.caption, None, client.post_format)
    row = (
        await db.execute(
            select(
                CreativeVersion.caption,
                CreativeVersion.destination_url,
                CreativeVersion.post_format,
            ).where(
                CreativeVersion.tenant_id == publication.tenant_id,
                CreativeVersion.creative_id == owner.creative_id,
                CreativeVersion.version == owner.version,
            )
        )
    ).one_or_none()
    if row is None:
        return None
    return _VersionPost(row.caption, row.destination_url, row.post_format)


def _post_link(publication: Publication, version: _VersionPost) -> str | None:
    # The link a step post carries: the version's, where the network's text post takes it
    # (sends_link, Threads). The guard has compared it with the approved placement.
    if not sends_link(Channel(publication.channel.value), version.post_format):
        return None
    return version.destination_url


async def _mark_publish_requested(
    db: AsyncSession, attempt: PublicationAttempt, step: Step
) -> None:
    await _update_attempt(db, attempt, publish_requested_at=step.now)
    # From this commit on the post may be live: this attempt is reconciled, never resent.
    await db.commit()
    await step.heartbeat(db)


def _outcome_source(publication: Publication, attempt: PublicationAttempt) -> str:
    if publication.state is PublicationState.PROCESSING:
        return "submit"
    return "operator" if attempt.resolved_by else "lookup"


async def _load(db: AsyncSession, tenant_id: UUID, publication_id: UUID) -> Publication | None:
    publication: Publication | None = await db.scalar(
        select(Publication)
        .where(Publication.tenant_id == tenant_id, Publication.id == publication_id)
        .execution_options(populate_existing=True)
    )
    return publication


async def _account(db: AsyncSession, publication: Publication) -> ChannelAccount | None:
    account: ChannelAccount | None = await db.scalar(
        select(ChannelAccount).where(
            ChannelAccount.tenant_id == publication.tenant_id,
            ChannelAccount.id == publication.channel_account_id,
        )
    )
    return account


async def _permalink(publisher: MetaPublisher, post_id: str | None, token: SecretStr) -> str | None:
    # The reel is confirmed published; its permalink is shown only if Meta returns one.
    if post_id is None:
        return None
    try:
        post = await publisher.post_status(post_id, token)
    except MetaPublishError, MetaOutcomeUnknownError:
        return None
    return post.permalink_url if post.is_published else None


async def _note_waiting(db: AsyncSession, publication: Publication, code: str) -> None:
    # Why it still waits, shown to the UI; written once, not on every recheck.
    if publication.state_code == code:
        return
    await _move(db, publication, publication.state, allowed_from=WAITING, code=code)
    set_committed_value(publication, "state_code", code)


async def _account_wait(
    db: AsyncSession, publication: Publication, step: Step
) -> tuple[str, float] | None:
    blocked_until = await db.scalar(
        select(PublicationAccountBackoff.blocked_until).where(
            PublicationAccountBackoff.tenant_id == publication.tenant_id,
            PublicationAccountBackoff.channel_account_id == publication.channel_account_id,
        )
    )
    if blocked_until is not None and blocked_until > step.now:
        return ACCOUNT_BACKOFF, (blocked_until - step.now).total_seconds()
    sent = await db.scalar(
        select(func.count())
        .select_from(PublicationAttempt)
        .join(
            Publication,
            (Publication.tenant_id == PublicationAttempt.tenant_id)
            & (Publication.id == PublicationAttempt.publication_id),
        )
        .where(
            Publication.tenant_id == publication.tenant_id,
            Publication.channel_account_id == publication.channel_account_id,
            PublicationAttempt.submitted_at > step.now - _DAY,
        )
    )
    if (sent or 0) >= step.settings.publication_max_per_account_per_day:
        return ACCOUNT_DAILY_LIMIT, step.settings.publication_pause_recheck_seconds
    return None


async def _backoff_account(
    db: AsyncSession, publication: Publication, error: MetaPublishError, step: Step
) -> float:
    # Hold this account's dispatches for a while; other accounts keep going.
    failures = await db.scalar(
        pg_insert(PublicationAccountBackoff)
        .values(
            tenant_id=publication.tenant_id,
            channel_account_id=publication.channel_account_id,
            blocked_until=step.now,
            consecutive_failures=1,
            last_error_code=error.kind.value,
        )
        .on_conflict_do_update(
            index_elements=[
                PublicationAccountBackoff.tenant_id,
                PublicationAccountBackoff.channel_account_id,
            ],
            set_={
                "consecutive_failures": PublicationAccountBackoff.consecutive_failures + 1,
                "last_error_code": error.kind.value,
                "updated_at": func.now(),
            },
        )
        .returning(PublicationAccountBackoff.consecutive_failures)
    )
    settings = step.settings
    exponent = min(max((failures or 1) - 1, 0), _MAX_BACKOFF_EXPONENT)
    delay = min(
        settings.publication_account_backoff_max_seconds,
        settings.publication_account_backoff_base_seconds * 2.0**exponent,
    ) * _jitter.uniform(0.5, 1.0)
    await db.execute(
        update(PublicationAccountBackoff)
        .where(
            PublicationAccountBackoff.tenant_id == publication.tenant_id,
            PublicationAccountBackoff.channel_account_id == publication.channel_account_id,
        )
        .values(blocked_until=step.now + timedelta(seconds=delay))
        .execution_options(synchronize_session=False)
    )
    logger.warning(
        "publication account backing off tenant=%s account=%s failures=%s seconds=%.0f",
        publication.tenant_id,
        publication.channel_account_id,
        failures,
        delay,
    )
    return delay


async def _reset_backoff(db: AsyncSession, publication: Publication) -> None:
    await db.execute(
        update(PublicationAccountBackoff)
        .where(
            PublicationAccountBackoff.tenant_id == publication.tenant_id,
            PublicationAccountBackoff.channel_account_id == publication.channel_account_id,
            PublicationAccountBackoff.consecutive_failures > 0,
        )
        .values(consecutive_failures=0, updated_at=func.now())
        .execution_options(synchronize_session=False)
    )


async def repair_schedules(
    sessions: async_sessionmaker[AsyncSession], *, batch: int = _RECONCILE_BATCH
) -> int:
    """Re-create the dispatch event of every due publication that has none for its current
    schedule version (lost event, restore, a bug). Returns how many were repaired.

    The database decides what is due; this is the safety net under any external trigger
    (EventBridge Scheduler in AWS). Stale and cancelled schedules are not touched: the SQL
    function returns only in-flight publications, and the handler suppresses old versions.
    """
    async with sessions() as db:
        rows = (await db.execute(_NEEDS_DISPATCH, {"batch": batch})).all()
        await db.commit()
    repaired = 0
    for row in rows:
        async with sessions() as db:
            await bind_tenant(db, row.tenant_id)
            if await _repair_one(db, row.tenant_id, row.publication_id):
                repaired += 1
            await db.commit()
    return repaired


async def _repair_one(db: AsyncSession, tenant_id: UUID, publication_id: UUID) -> bool:
    publication = await db.scalar(
        select(Publication)
        .where(Publication.tenant_id == tenant_id, Publication.id == publication_id)
        .with_for_update(skip_locked=True)
        .execution_options(populate_existing=True)
    )
    if (
        publication is None
        or publication.state not in IN_FLIGHT
        or publication.current_attempt_id is None
    ):
        return False
    job_id = await db.scalar(
        select(PublicationAttempt.job_id).where(
            PublicationAttempt.tenant_id == publication.tenant_id,
            PublicationAttempt.id == publication.current_attempt_id,
        )
    )
    if job_id is None:
        return False
    pending = await db.scalar(
        select(OutboxEvent.id).where(
            OutboxEvent.tenant_id == publication.tenant_id,
            OutboxEvent.job_id == job_id,
            OutboxEvent.event_type == PUBLICATION_EVENT,
            OutboxEvent.processed_at.is_(None),
            OutboxEvent.payload["schedule_version"].as_integer() == publication.schedule_version,
        )
    )
    if pending is not None:
        return False
    db.add(
        dispatch_event(
            publication.tenant_id,
            job_id,
            publication.id,
            publication.current_attempt_id,
            publication.schedule_version,
            func.now(),
        )
    )
    logger.warning(
        "publication schedule repaired publication=%s tenant=%s state=%s schedule_version=%s",
        publication.id,
        publication.tenant_id,
        publication.state.value,
        publication.schedule_version,
    )
    return True


def check_live_publishing(settings: Settings, guard: ApprovalGuard | None) -> None:
    # PUBLISHING_MODE=live is the operational enablement; it refuses until it is safe.
    problems: list[str] = []
    if not APPROVAL_GUARD_WIRED or guard is None:
        problems.append("the approval guard (NRC-12) is not wired")
    if settings.meta_app_secret is None:
        problems.append("missing META_APP_SECRET")
    if settings.token_encryption_key is None:
        problems.append("missing TOKEN_ENCRYPTION_KEY")
    if not settings.aws_s3_bucket:
        problems.append("missing AWS_S3_BUCKET (image and video posts need storage)")
    if settings.publication_submit_timeout_seconds >= lease_seconds(settings):
        # The send must end inside the lease renewed just before it.
        problems.append("PUBLICATION_SUBMIT_TIMEOUT_SECONDS must be below WORKER_LEASE_SECONDS")
    if problems:
        raise WorkerConfigError(f"PUBLISHING_MODE=live refused: {'; '.join(problems)}")


def check_publishing_settings(settings: Settings) -> None:
    # At worker start, before anything is leased.
    if settings.publishing_mode == "live":
        check_live_publishing(settings, build_approval_guard())


def build_publishing(settings: Settings, http: httpx.AsyncClient) -> Publishing:
    guard = build_approval_guard()
    storage = ObjectStorage(settings) if settings.aws_s3_bucket else None
    publisher: MetaPublisher | None = None
    instagram: InstagramPublisher | None = None
    if settings.publishing_mode == "live":
        check_live_publishing(settings, guard)
        if settings.meta_app_secret is not None:
            publisher = HttpMetaPublisher(
                http,
                graph_base_url=str(settings.meta_graph_base_url),
                version=settings.meta_graph_version,
                app_secret=settings.meta_app_secret,
                submit_timeout=settings.publication_submit_timeout_seconds,
            )
            instagram = HttpInstagramPublisher(
                http,
                graph_base_url=str(settings.meta_graph_base_url),
                version=settings.meta_graph_version,
                app_secret=settings.meta_app_secret,
            )
    elif settings.publishing_mode == "simulator":
        logger.warning(
            "PUBLISHING_MODE=simulator (demo fallback): Facebook and Instagram posts are "
            "SIMULATED in this worker's memory and nothing reaches Facebook or Instagram; run one "
            "worker replica"
        )
        publisher = SimulatedMetaPublisher()
        instagram = SimulatedInstagramPublisher()
    return Publishing(
        publisher=publisher,
        instagram=instagram,
        guard=guard,
        cipher=TokenCipher(settings.token_encryption_key)
        if settings.token_encryption_key
        else None,
        media=storage,
        steps=build_step_senders(settings, http, storage),
    )
