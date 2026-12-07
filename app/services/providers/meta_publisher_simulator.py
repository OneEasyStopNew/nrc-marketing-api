"""A SIMULATED Facebook Page publisher for local and demo use (PUBLISHING_MODE=simulator).

Nothing leaves the process: posts live in memory for the worker's lifetime. Ids start with 9
followed by zeros, and permalinks point at the reserved .invalid domain, so a simulated post can
never be mistaken for a real one. Settings refuse this mode outside APP_ENV=local or demo.
"""

import itertools
from dataclasses import dataclass, field
from typing import Final

from pydantic import SecretStr

from app.services.providers.meta_publisher import (
    FailureKind,
    MetaPublishError,
    PostReceipt,
    PostStatus,
    ReelPhase,
    ReelStatus,
)

SIMULATED_PERMALINK_BASE: Final = "https://simulated-facebook.invalid/posts"
# Status polls a simulated reel reports as still in progress before it is published.
_REEL_POLLS: Final = 1


@dataclass
class SimulatedMetaPublisher:
    """In-memory stand-in for the Graph API with the same outcomes as HttpMetaPublisher."""

    posts: dict[str, bool] = field(default_factory=dict)
    reels: dict[str, int] = field(default_factory=dict)
    reel_posts: dict[str, str] = field(default_factory=dict)
    _ids: itertools.count[int] = field(default_factory=lambda: itertools.count(1))

    @property
    def simulated(self) -> bool:
        return True

    def _next_id(self) -> str:
        return f"9000000000{next(self._ids):06d}"

    def _new_post(self, page_id: str) -> str:
        post_id = f"{page_id}_{self._next_id()}"
        self.posts[post_id] = True
        return post_id

    async def publish_text(self, page_id: str, token: SecretStr, message: str) -> PostReceipt:
        return PostReceipt(post_id=self._new_post(page_id), media_id=None, trace_id="simulated")

    async def publish_photo(
        self, page_id: str, token: SecretStr, image_url: str, caption: str | None
    ) -> PostReceipt:
        return PostReceipt(
            post_id=self._new_post(page_id), media_id=self._next_id(), trace_id="simulated"
        )

    async def start_reel(self, page_id: str, token: SecretStr) -> str:
        video_id = self._next_id()
        self.reels[video_id] = -1
        return video_id

    async def upload_reel(self, video_id: str, token: SecretStr, file_url: str) -> None:
        if video_id not in self.reels:
            raise MetaPublishError(FailureKind.REJECTED, "Unknown simulated video.", code=100)
        self.reels[video_id] = 0

    async def finish_reel(
        self, page_id: str, token: SecretStr, video_id: str, description: str | None
    ) -> PostReceipt:
        if self.reels.get(video_id, -1) < 0:
            raise MetaPublishError(
                FailureKind.REJECTED, "The simulated upload is missing.", code=100
            )
        self.reels[video_id] = _REEL_POLLS
        post_id = self._new_post(page_id)
        self.posts[post_id] = False
        self.reel_posts[video_id] = post_id
        return PostReceipt(post_id=post_id, media_id=video_id, trace_id="simulated")

    async def reel_status(self, video_id: str, token: SecretStr) -> ReelStatus:
        polls = self.reels.get(video_id)
        if polls is None or polls < 0 or video_id not in self.reel_posts:
            return ReelStatus(phase=ReelPhase.UPLOAD_INCOMPLETE, trace_id="simulated")
        if polls > 0:
            self.reels[video_id] = polls - 1
            return ReelStatus(phase=ReelPhase.IN_PROGRESS, trace_id="simulated")
        self.posts[self.reel_posts[video_id]] = True
        return ReelStatus(phase=ReelPhase.PUBLISHED, trace_id="simulated")

    async def post_status(self, post_id: str, token: SecretStr) -> PostStatus:
        published = self.posts.get(post_id)
        if published is None:
            raise MetaPublishError(FailureKind.REJECTED, "Unknown simulated post.", code=100)
        return PostStatus(
            is_published=published,
            permalink_url=f"{SIMULATED_PERMALINK_BASE}/{post_id}" if published else None,
            trace_id="simulated",
        )
