"""A SIMULATED Instagram publisher for local and demo use (PUBLISHING_MODE=simulator).

Nothing leaves the process: containers and posts live in memory for the worker's lifetime. Ids
start with 9100 followed by zeros and permalinks point at the reserved .invalid domain, so a
simulated post can never be mistaken for a real one. Settings refuse this mode outside
APP_ENV=local or demo.
"""

import itertools
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Final

from pydantic import SecretStr

from app.services.providers.instagram_publisher import (
    VIDEO_KINDS,
    ContainerKind,
    ContainerPhase,
    ContainerStatus,
    PublishingQuota,
    PublishReceipt,
)
from app.services.providers.meta_publisher import FailureKind, MetaPublishError, PostStatus

SIMULATED_PERMALINK_BASE: Final = "https://simulated-instagram.invalid/p"
# Status polls a simulated video container (Reel, carousel video, video Story) reports
# IN_PROGRESS before FINISHED (images and carousels: none).
_VIDEO_POLLS: Final = 1
_CAROUSEL_ITEMS: Final = frozenset({ContainerKind.CAROUSEL_IMAGE, ContainerKind.CAROUSEL_VIDEO})
_MAX_CAROUSEL_ITEMS: Final = 20
_QUOTA_TOTAL: Final = 50
_QUOTA_WINDOW_SECONDS: Final = 86_400


@dataclass
class _Container:
    ig_user_id: str
    # None for a carousel container.
    kind: ContainerKind | None
    polls_left: int
    phase: ContainerPhase = ContainerPhase.IN_PROGRESS
    media_id: str | None = None
    children: tuple[str, ...] = ()


@dataclass
class SimulatedInstagramPublisher:
    """In-memory stand-in for the Instagram Graph API with the same outcomes as the live one."""

    containers: dict[str, _Container] = field(default_factory=dict)
    # IG media id -> owning IG user id; a media object exists only once published.
    media: dict[str, str] = field(default_factory=dict)
    published_today: dict[str, int] = field(default_factory=dict)
    quota_total: int = _QUOTA_TOTAL
    _ids: itertools.count[int] = field(default_factory=lambda: itertools.count(1))

    @property
    def simulated(self) -> bool:
        return True

    def _next_id(self) -> str:
        return f"9100000000{next(self._ids):06d}"

    async def create_container(
        self,
        ig_user_id: str,
        token: SecretStr,
        kind: ContainerKind,
        media_url: str,
        caption: str | None,
    ) -> str:
        container_id = self._next_id()
        polls = _VIDEO_POLLS if kind in VIDEO_KINDS else 0
        self.containers[container_id] = _Container(ig_user_id, kind, polls)
        return container_id

    async def create_carousel(
        self,
        ig_user_id: str,
        token: SecretStr,
        children: Sequence[str],
        caption: str | None,
    ) -> str:
        # Like Instagram: every child must be this account's finished carousel item.
        items = [self.containers.get(child) for child in children]
        usable = all(
            item is not None
            and item.ig_user_id == ig_user_id
            and item.kind in _CAROUSEL_ITEMS
            and item.phase is ContainerPhase.FINISHED
            for item in items
        )
        if not usable or not 0 < len(items) <= _MAX_CAROUSEL_ITEMS:
            raise MetaPublishError(
                FailureKind.REJECTED, "Unusable simulated carousel items.", code=100
            )
        container_id = self._next_id()
        self.containers[container_id] = _Container(ig_user_id, None, 0, children=tuple(children))
        return container_id

    async def container_status(self, container_id: str, token: SecretStr) -> ContainerStatus:
        container = self.containers.get(container_id)
        if container is None:
            raise MetaPublishError(
                FailureKind.REJECTED, "Unknown simulated container.", code=24, subcode=2207008
            )
        if container.phase is ContainerPhase.IN_PROGRESS:
            if container.polls_left > 0:
                container.polls_left -= 1
            else:
                container.phase = ContainerPhase.FINISHED
        return ContainerStatus(phase=container.phase, error_subcode=None, trace_id="simulated")

    async def publishing_quota(self, ig_user_id: str, token: SecretStr) -> PublishingQuota:
        return PublishingQuota(
            used=self.published_today.get(ig_user_id, 0),
            total=self.quota_total,
            window_seconds=_QUOTA_WINDOW_SECONDS,
            trace_id="simulated",
        )

    async def publish_container(
        self, ig_user_id: str, token: SecretStr, container_id: str
    ) -> PublishReceipt:
        container = self.containers.get(container_id)
        if container is None or container.ig_user_id != ig_user_id:
            raise MetaPublishError(
                FailureKind.REJECTED, "Unknown simulated container.", code=24, subcode=2207008
            )
        if container.kind in _CAROUSEL_ITEMS:
            # An item is published only through its carousel.
            raise MetaPublishError(
                FailureKind.REJECTED, "A carousel item cannot be published alone.", code=100
            )
        if container.phase is not ContainerPhase.FINISHED:
            raise MetaPublishError(
                FailureKind.RETRYABLE, "Media not ready.", code=9007, subcode=2207027
            )
        if self.published_today.get(ig_user_id, 0) >= self.quota_total:
            raise MetaPublishError(
                FailureKind.THROTTLED, "Daily limit reached.", code=9, subcode=2207042
            )
        media_id = self._next_id()
        container.phase = ContainerPhase.PUBLISHED
        container.media_id = media_id
        self.media[media_id] = ig_user_id
        self.published_today[ig_user_id] = self.published_today.get(ig_user_id, 0) + 1
        return PublishReceipt(media_id=media_id, trace_id="simulated")

    async def media_status(self, ig_user_id: str, media_id: str, token: SecretStr) -> PostStatus:
        owner = self.media.get(media_id)
        if owner is None or owner != ig_user_id:
            raise MetaPublishError(FailureKind.REJECTED, "Unknown simulated media.", code=100)
        return PostStatus(
            is_published=True,
            permalink_url=f"{SIMULATED_PERMALINK_BASE}/{media_id}",
            trace_id="simulated",
        )
