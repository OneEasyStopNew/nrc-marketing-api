"""Threads, LinkedIn and X in the publication worker (NRC-34, NRC-36, NRC-71).

Their publishers are step machines (app/services/threads_publishing.py, linkedin_publishing.py,
x_publishing.py): each call makes at most one provider write and returns a progress the worker
stores (publication_attempts.provider_progress) before the next call. This module adapts them to
one shape, StepSender, so the worker drives all three the same way:

- advance() loads the account's publish target right before the call (a token refresh or a
  state change found there is committed by the account service), builds the exact post from the
  approved content and makes one step.
- mark() is the worker's: it re-checks the approval on a fresh clock and commits the progress
  with publish_requested_at before the call that can make the post visible. X calls it itself;
  for Threads and LinkedIn the adapter calls it when a step arms the publish (publish_requested,
  submit_requested_at) and before the next call sends it. From then on the attempt is only ever
  reconciled by the publisher, never sent again.

TikTok is not here: its photo publisher needs a privacy level the creator offers and their
consent per post, which publications do not carry yet.
"""

import hashlib
import logging
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from types import MappingProxyType
from typing import Final, Protocol
from uuid import uuid4

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.errors import AccountNotPublishableError, DependencyUnavailableError, NotFoundError
from app.models import Publication
from app.models.channel_accounts import AccountChannel
from app.schemas.channel_capabilities import ContentType
from app.services import threads_accounts, x_accounts
from app.services import threads_publishing as threads
from app.services import x_publishing as x
from app.services.linkedin_accounts import LinkedInConfig, linkedin_config
from app.services.linkedin_api import HttpLinkedInApi, LinkedInApi
from app.services.linkedin_publishing import (
    LinkedInMedia,
    LinkedInMediaKind,
    LinkedInPost,
    LinkedInPublisher,
    LinkedInPublishProgress,
    publish_target,
)
from app.services.linkedin_publishing import StepOutcome as LinkedInOutcome
from app.services.publication_checks import MediaObject
from app.services.storage import StorageError
from app.services.threads_accounts import ThreadsConfig, threads_config
from app.services.threads_api import HttpThreadsApi, ThreadsApi, ThreadsMediaType
from app.services.x_accounts import XConfig, x_config
from app.services.x_api import HttpXApi, XApi

logger = logging.getLogger(__name__)

# Progress is plain JSON in publication_attempts.provider_progress.
Progress = dict[str, object]
# The worker's mark: re-check the approval, then commit the progress with publish_requested_at.
# Raises PublicationBlockedError when the approval no longer holds: then nothing is sent.
Mark = Callable[[Progress], Awaitable[None]]


class Step(StrEnum):
    # Make the next step now.
    CONTINUE = "CONTINUE"
    # Nothing is published yet: processing, a transient failure, throttling or expiring media
    # links. Come back after retry_after.
    WAIT = "WAIT"
    # The post may be live: reconcile after retry_after, never send again.
    UNKNOWN = "UNKNOWN"
    PUBLISHED = "PUBLISHED"
    # Nothing was published and nothing will be for this attempt.
    FAILED = "FAILED"


@dataclass(frozen=True, slots=True)
class StepResult:
    step: Step
    progress: Progress
    # Whether the progress says the post may be live (the publish was armed or sent).
    requested: bool
    retry_after: timedelta | None = None
    error_code: str | None = None
    details: Mapping[str, object] = field(default_factory=dict)
    # The network refused the account's access: the publication is BLOCKED, not FAILED.
    reconnect_required: bool = False
    post_id: str | None = None
    permalink: str | None = None


@dataclass(frozen=True, slots=True)
class StepContent:
    """The approved post: the caption, and the one image of an image post."""

    content_type: ContentType
    caption: str
    image: MediaObject | None
    # A signed link to the image (Threads fetches it); None when not needed or not signed.
    image_url: str | None = None
    image_url_expires_at: datetime | None = None


class TargetRefusedError(Exception):
    """The account cannot publish now (state, permission, token). details say why."""

    def __init__(self, details: Mapping[str, object]) -> None:
        super().__init__("account not publishable")
        self.details = dict(details)


class TargetUnavailableError(Exception):
    """The network did not answer the account check; try again later."""


class MediaBytes(Protocol):
    """Reads the approved file (ObjectStorage.read)."""

    async def read(self, key: str, *, version_id: str | None = None) -> bytes: ...


class StepSender(Protocol):
    @property
    def simulated(self) -> bool: ...

    @property
    def needs_image_url(self) -> bool: ...

    async def advance(
        self,
        db: AsyncSession,
        publication: Publication,
        content: StepContent,
        progress: Progress | None,
        *,
        mark: Mark,
    ) -> StepResult: ...


async def _target[T](load: Awaitable[T]) -> T:
    # The account services' refusals in the worker's terms.
    try:
        return await load
    except (AccountNotPublishableError, NotFoundError) as error:
        raise TargetRefusedError(getattr(error, "details", None) or {}) from None
    except DependencyUnavailableError:
        raise TargetUnavailableError() from None


def _media_ref(image: MediaObject) -> str:
    # The approved asset: its id and SHA-256, so other bytes under the same id are another post.
    return f"{image.asset_id}:{image.checksum_sha256}"


# ---- X


@dataclass(frozen=True, slots=True)
class _StoredImage:
    storage: MediaBytes | None
    image: MediaObject

    async def read(self) -> bytes:
        if self.storage is None:
            raise x.MediaUnavailableError()
        try:
            return await self.storage.read(self.image.key, version_id=self.image.version_id)
        except StorageError:
            raise x.MediaUnavailableError() from None


@dataclass(frozen=True, slots=True)
class XSender:
    config: XConfig
    api: XApi
    storage: MediaBytes | None
    simulated: bool = False
    needs_image_url: bool = False

    async def advance(
        self,
        db: AsyncSession,
        publication: Publication,
        content: StepContent,
        progress: Progress | None,
        *,
        mark: Mark,
    ) -> StepResult:
        target = await _target(
            x_accounts.load_publish_target(
                db, publication.tenant_id, publication.channel_account_id, self.config, self.api
            )
        )
        image = content.image
        post = x.XPost(
            text=content.caption,
            image=None
            if image is None
            else x.XImage(
                media_ref=_media_ref(image),
                mime_type=image.mime_type,
                size_bytes=image.size_bytes or 0,
                sha256=image.checksum_sha256 or "",
            ),
        )

        async def stored(requested: x.XPublishProgress) -> None:
            await mark(requested.model_dump(mode="json"))

        done = await x.XPublisher(self.api).advance(
            target,
            post,
            x.XPublishProgress.model_validate(progress or {}),
            image=None if image is None else _StoredImage(self.storage, image),
            mark=stored,
        )
        if done.reconnect_required:
            await x_accounts.mark_access_lost(db, publication.tenant_id, target.account_id)
        return StepResult(
            step=_X_STEPS[done.outcome],
            progress=done.progress.model_dump(mode="json"),
            requested=done.progress.post_requested,
            retry_after=done.retry_after,
            error_code=done.error_code,
            details=done.details,
            reconnect_required=done.reconnect_required,
            post_id=done.progress.post_id,
        )


_X_STEPS: Final[Mapping[x.StepOutcome, Step]] = MappingProxyType(
    {
        x.StepOutcome.CONTINUE: Step.CONTINUE,
        x.StepOutcome.RETRY_LATER: Step.WAIT,
        x.StepOutcome.MEDIA_UNAVAILABLE: Step.WAIT,
        x.StepOutcome.UNKNOWN: Step.UNKNOWN,
        x.StepOutcome.PUBLISHED: Step.PUBLISHED,
        x.StepOutcome.FAILED: Step.FAILED,
    }
)


# ---- Threads


@dataclass(frozen=True, slots=True)
class ThreadsSender:
    config: ThreadsConfig
    api: ThreadsApi
    simulated: bool = False
    needs_image_url: bool = True

    async def advance(
        self,
        db: AsyncSession,
        publication: Publication,
        content: StepContent,
        progress: Progress | None,
        *,
        mark: Mark,
    ) -> StepResult:
        target = await _target(
            threads_accounts.load_publish_target(
                db, publication.tenant_id, publication.channel_account_id, self.config, self.api
            )
        )
        image = content.image
        media: tuple[threads.ThreadsMedia, ...] = ()
        if image is not None:
            if content.image_url is None:
                raise ValueError("a Threads image post needs a signed image link")
            media = (
                threads.ThreadsMedia(
                    kind=threads.ThreadsMediaKind.IMAGE,
                    media_ref=_media_ref(image),
                    url=content.image_url,
                    url_expires_at=content.image_url_expires_at,
                ),
            )
        post = threads.ThreadsPost(
            media_type=ThreadsMediaType.IMAGE if image is not None else ThreadsMediaType.TEXT,
            text=content.caption,
            media=media,
            # Threads' "AI info" label, from the stored asset: a generated image is labelled.
            made_with_ai=image is not None and image.generated,
        )
        before = threads.ThreadsPublishProgress.model_validate(progress or {})
        done = await threads.ThreadsPublisher(self.api).advance(target, post, before)
        after = done.progress
        if after.publish_requested and not before.publish_requested:
            # Armed: threads_publish is the next call. The approval again, then the mark.
            await mark(after.model_dump(mode="json"))
        if done.reconnect_required:
            await threads_accounts.mark_access_lost(db, publication.tenant_id, target.account_id)
        return StepResult(
            step=_THREADS_STEPS[done.outcome],
            progress=after.model_dump(mode="json"),
            requested=after.publish_requested or after.media_id is not None,
            retry_after=done.retry_after,
            error_code=done.error_code,
            details=done.details,
            reconnect_required=done.reconnect_required,
            post_id=after.media_id,
            permalink=after.permalink,
        )


_THREADS_STEPS: Final[Mapping[threads.StepOutcome, Step]] = MappingProxyType(
    {
        threads.StepOutcome.CONTINUE: Step.CONTINUE,
        threads.StepOutcome.WAIT: Step.WAIT,
        threads.StepOutcome.RETRY_LATER: Step.WAIT,
        threads.StepOutcome.MEDIA_EXPIRED: Step.WAIT,
        threads.StepOutcome.UNKNOWN: Step.UNKNOWN,
        threads.StepOutcome.PUBLISHED: Step.PUBLISHED,
        threads.StepOutcome.FAILED: Step.FAILED,
    }
)


# ---- LinkedIn


@dataclass(frozen=True, slots=True)
class _LinkedInReader:
    storage: MediaBytes | None
    image: MediaObject | None

    async def read(self, media: LinkedInMedia, first_byte: int, last_byte: int) -> bytes:
        # One approved image per post: the whole file is small (LinkedIn takes it in one PUT).
        if self.storage is None or self.image is None:
            raise StorageError()
        data = await self.storage.read(self.image.key, version_id=self.image.version_id)
        return data[first_byte : last_byte + 1]


@dataclass(frozen=True, slots=True)
class LinkedInSender:
    config: LinkedInConfig
    api: LinkedInApi
    storage: MediaBytes | None
    simulated: bool = False
    needs_image_url: bool = False

    async def advance(
        self,
        db: AsyncSession,
        publication: Publication,
        content: StepContent,
        progress: Progress | None,
        *,
        mark: Mark,
    ) -> StepResult:
        target = await _target(
            publish_target(
                db, publication.tenant_id, self.config, self.api, publication.channel_account_id
            )
        )
        image = content.image
        post = LinkedInPost(
            content_type=content.content_type,
            text=content.caption,
            media=()
            if image is None
            else (
                LinkedInMedia(
                    kind=LinkedInMediaKind.IMAGE,
                    media_ref=_media_ref(image),
                    mime_type=image.mime_type,
                    size_bytes=image.size_bytes or 1,
                    width=image.width_px,
                    height=image.height_px,
                ),
            ),
        )
        before = LinkedInPublishProgress.model_validate(progress or {})
        publisher = LinkedInPublisher(self.api, _LinkedInReader(self.storage, image))
        try:
            done = await publisher.advance(target, post, before)
        except StorageError:
            # The approved image could not be read: nothing was sent, try again later.
            return StepResult(
                step=Step.WAIT,
                progress=before.model_dump(mode="json"),
                requested=before.submit_requested_at is not None,
                error_code="media_unavailable",
            )
        after = done.progress
        if after.submit_requested_at is not None and before.submit_requested_at is None:
            # Armed: the create call is next. The approval again, then the mark.
            await mark(after.model_dump(mode="json"))
        return StepResult(
            step=_LINKEDIN_STEPS[done.outcome],
            progress=after.model_dump(mode="json"),
            requested=after.submit_requested_at is not None or after.post_urn is not None,
            retry_after=done.retry_after,
            error_code=done.error_code,
            details=done.details,
            reconnect_required=done.reconnect_required,
            post_id=after.post_urn,
        )


_LINKEDIN_STEPS: Final[Mapping[LinkedInOutcome, Step]] = MappingProxyType(
    {
        LinkedInOutcome.CONTINUE: Step.CONTINUE,
        LinkedInOutcome.WAIT: Step.WAIT,
        LinkedInOutcome.RETRY_LATER: Step.WAIT,
        LinkedInOutcome.UNKNOWN: Step.UNKNOWN,
        LinkedInOutcome.PUBLISHED: Step.PUBLISHED,
        LinkedInOutcome.FAILED: Step.FAILED,
    }
)


# ---- the labelled simulator (PUBLISHING_MODE=simulator)


@dataclass(frozen=True, slots=True)
class SimulatedSender:
    """Publishes nothing: marks, then reports a SIMULATED post (the demo fallback)."""

    network: AccountChannel
    simulated: bool = True
    needs_image_url: bool = False

    async def advance(
        self,
        db: AsyncSession,
        publication: Publication,
        content: StepContent,
        progress: Progress | None,
        *,
        mark: Mark,
    ) -> StepResult:
        stored = dict(progress or {})
        post_id = stored.get("post_id")
        if not isinstance(post_id, str):
            stored = {"simulated": True, "requested_at": datetime.now(UTC).isoformat()}
            await mark(stored)
            post_id = f"simulated-{self.network.value}-{uuid4().hex}"
            stored = {**stored, "post_id": post_id}
        digest = hashlib.sha256(content.caption.encode()).hexdigest()
        logger.warning(
            "publication SIMULATED (PUBLISHING_MODE=simulator): nothing is sent to %s "
            "publication=%s tenant=%s caption_sha256=%s",
            self.network.value,
            publication.id,
            publication.tenant_id,
            digest,
        )
        return StepResult(step=Step.PUBLISHED, progress=stored, requested=True, post_id=post_id)


STEP_CHANNELS: Final = frozenset(
    {AccountChannel.THREADS, AccountChannel.LINKEDIN, AccountChannel.X}
)


def build_step_senders(
    settings: Settings, http: httpx.AsyncClient, storage: MediaBytes | None
) -> Mapping[AccountChannel, StepSender]:
    """The senders this worker has: live ones for each network whose settings are all present
    (PUBLISHING_MODE=live), the labelled simulator for all three (simulator), none (off). A
    network without a sender is BLOCKED with PUBLISHING_DISABLED."""
    if settings.publishing_mode == "simulator":
        return MappingProxyType({channel: SimulatedSender(channel) for channel in STEP_CHANNELS})
    if settings.publishing_mode != "live":
        return MappingProxyType({})
    senders: dict[AccountChannel, StepSender] = {}
    x_settings = x_config(settings)
    if x_settings is not None and settings.x_client_secret is not None:
        api = HttpXApi(
            http,
            api_base_url=str(settings.x_api_base_url),
            client_id=x_settings.client_id,
            client_secret=settings.x_client_secret,
        )
        senders[AccountChannel.X] = XSender(x_settings, api, storage)
    threads_settings = threads_config(settings)
    if threads_settings is not None and settings.threads_app_secret is not None:
        threads_api = HttpThreadsApi(
            http,
            base_url=str(settings.threads_api_base_url),
            version=settings.threads_api_version,
            app_id=threads_settings.app_id,
            app_secret=settings.threads_app_secret,
        )
        senders[AccountChannel.THREADS] = ThreadsSender(threads_settings, threads_api)
    linkedin_settings = linkedin_config(settings)
    if linkedin_settings is not None and settings.linkedin_client_secret is not None:
        linkedin_api = HttpLinkedInApi(
            http,
            api_base_url=str(settings.linkedin_api_base_url),
            oauth_base_url=str(settings.linkedin_oauth_base_url),
            version=settings.linkedin_api_version,
            client_id=linkedin_settings.client_id,
            client_secret=settings.linkedin_client_secret,
        )
        senders[AccountChannel.LINKEDIN] = LinkedInSender(linkedin_settings, linkedin_api, storage)
    return MappingProxyType(senders)
