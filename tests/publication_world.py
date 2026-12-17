"""Shared setup for the NRC-14 (Facebook), NRC-15 (Instagram) and NRC-32 (carousels, Stories,
multi-photo posts) publication tests.

Meta is faked (FakeMeta and FakeInstagram, SIMULATED publishers with scripted failures); nothing
calls the Graph API. The NRC-12 approval guard is faked too (FakeGuard) where a test is about
something else, with the real guard's call shape: it commits before refusing, as NRC-12's does.
Approvals are still real rows (publications have a foreign key to them). Tokens are fake values
sealed with a
test key.
"""

import base64
from collections.abc import Callable, Coroutine, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, Final
from uuid import UUID, uuid4

import httpx
from pydantic import SecretStr
from sqlalchemy import func, select, text, update
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession

from app.core.config import Settings, get_settings
from app.core.crypto import TokenCipher
from app.core.errors import AppError, ApprovalNotFreshError, NotFoundError
from app.db.session import bind_tenant
from app.models import (
    Approval,
    Asset,
    ChannelAccount,
    CreativeVersion,
    MediaUpload,
    OutboxEvent,
    Publication,
    PublicationAttempt,
)
from app.models.enums import (
    ApprovalDecision,
    Channel,
    CreativeKind,
    IdentifiablePerson,
    PostFormat,
    UploadPurpose,
    UploadState,
)
from app.schemas.assets import AssetOrigin
from app.services.approval_placement import DispatchPlacement
from app.services.providers.instagram_publisher import (
    ContainerKind,
    ContainerPhase,
    ContainerStatus,
    PublishingQuota,
    PublishReceipt,
)
from app.services.providers.instagram_publisher_simulator import SimulatedInstagramPublisher
from app.services.providers.meta_publisher import (
    PostReceipt,
    PostStatus,
    ReelPhase,
    ReelStatus,
)
from app.services.providers.meta_publisher_simulator import SimulatedMetaPublisher
from app.services.publications import PUBLICATION_EVENT
from app.services.video_probe import INSPECTOR_NAME
from app.workers.connector import run_once
from app.workers.publications import PublicationDispatchHandler, Publishing
from tests.conftest import (
    BUCKET,
    AuthHeaders,
    Sessions,
    World,
    bind_test_tenant,
    owner_session,
    store_validations,
)
from tests.social_world import API, Api, SocialWorld, seed_social_world

# What the media worker's probe records for a 15-second H.264 clip with sound (NRC-3 videos).
_VIDEO_FACTS: Final[dict[str, object]] = {
    "duration_ms": 15_000,
    "frame_rate": Decimal("30.000"),
    "container": "mp4",
    "video_codec": "h264",
    "audio_codec": "aac",
    "has_audio": True,
    "inspector": INSPECTOR_NAME,
    "inspector_version": "7.1",
}

PUBLICATIONS = f"{API}/publications"
KEY = "k1:" + base64.b64encode(b"1" * 32).decode()
CIPHER = TokenCipher(SecretStr(KEY))
PAGE_TOKEN = "page-token-SECRET-nrc14"  # noqa: S105  fake, sealed with the test key only
MANIFEST = "4c1f" + "0" * 60
CAPTION = "Adults with high blood pressure may be able to join a research study near you."


class Succeeds(Exception):
    """In a fake's errors list: this call goes through (so a later call can be made to fail)."""


OK = Succeeds()


@dataclass(frozen=True, slots=True)
class Clearance:
    approval_id: UUID
    creative_id: UUID
    creative_version: int
    manifest_sha256: str
    # Every approved media item in order (NRC-32's carousels have several).
    asset_ids: tuple[UUID, ...]
    placement: DispatchPlacement
    # The approved manifest's post format (feed or Story).
    post_format: PostFormat = PostFormat.FEED_IMAGE
    creative_kind: CreativeKind = CreativeKind.CREATIVE


@dataclass
class FakeGuard:
    """NRC-12's assert_dispatch_allowed, faked for tests about something else: same arguments,
    same refusal behaviour. tests/test_publication_approval_e2e.py runs the real guard."""

    approvals: dict[UUID, Clearance] = field(default_factory=dict)
    calls: list[UUID] = field(default_factory=list)
    placements: list[DispatchPlacement] = field(default_factory=list)
    # The clock each call was made with (None: the caller passed none).
    seen_now: list[datetime | None] = field(default_factory=list)
    refusal: AppError | None = None
    # Approvals stop being fresh at this time, as NRC-12's do when they expire.
    expires_at: datetime | None = None
    # The placement it reports as approved; None: the one it was asked about (as NRC-12's guard
    # does when it clears).
    cleared_placement: DispatchPlacement | None = None

    def allow(
        self,
        approval_id: UUID,
        creative_id: UUID,
        version: int,
        asset_id: UUID | None,
        *,
        asset_ids: Sequence[UUID] | None = None,
        post_format: PostFormat = PostFormat.FEED_IMAGE,
    ) -> None:
        # One image or video (asset_id), or several in order (asset_ids).
        items = tuple(asset_ids) if asset_ids is not None else ((asset_id,) if asset_id else ())
        # The placement is filled in per call (see cleared_placement).
        unplaced = DispatchPlacement(Channel.FACEBOOK, None)
        self.approvals[approval_id] = Clearance(
            approval_id, creative_id, version, MANIFEST, items, unplaced, post_format
        )

    async def __call__(
        self,
        db: AsyncSession,
        tenant_id: UUID,
        approval_id: UUID,
        *,
        placement: DispatchPlacement,
        now: datetime | None = None,
    ) -> Clearance:
        self.calls.append(approval_id)
        self.placements.append(placement)
        self.seen_now.append(now)
        refusal = self.refusal
        expired = self.expires_at is not None and now is not None and now >= self.expires_at
        if refusal is None and expired:
            approval = str(approval_id)
            refusal = ApprovalNotFreshError(
                details={"approval_id": approval, "stale_reasons": ["APPROVAL_EXPIRED"]}
            )
        if refusal is not None:
            # NRC-12 records its evidence and commits before raising.
            await db.commit()
            raise refusal
        clearance = self.approvals.get(approval_id)
        if clearance is None:
            raise NotFoundError("Approval not found.")
        return replace(clearance, placement=self.cleared_placement or placement)


@dataclass
class FakeMeta(SimulatedMetaPublisher):
    """Meta for the tests, with scripted failures: errors[method] are raised in order, after the
    call is recorded (and, with lose_answer, after the simulated post was created). It stands
    in for the live Graph API, so it does not report itself as the simulator."""

    calls: list[str] = field(default_factory=list)
    errors: dict[str, list[Exception]] = field(default_factory=dict)
    # Methods whose next call creates the post and then loses Meta's answer.
    lose_answer: set[str] = field(default_factory=set)
    reel_status_override: ReelPhase | None = None
    seen_urls: list[str] = field(default_factory=list)
    seen_text: list[str | None] = field(default_factory=list)

    def _scripted(self, name: str) -> None:
        self.calls.append(name)
        queue = self.errors.get(name)
        if queue:
            error = queue.pop(0)
            if not isinstance(error, Succeeds):
                raise error

    async def publish_text(self, page_id: str, token: SecretStr, message: str) -> PostReceipt:
        assert token.get_secret_value() == PAGE_TOKEN
        self.seen_text.append(message)
        if "publish_text" in self.lose_answer:
            # Meta created the post, then the answer was lost (the scripted error says how).
            self.lose_answer.discard("publish_text")
            await super().publish_text(page_id, token, message)
        self._scripted("publish_text")
        return await super().publish_text(page_id, token, message)

    async def publish_photo(
        self, page_id: str, token: SecretStr, image_url: str, caption: str | None
    ) -> PostReceipt:
        self.seen_urls.append(image_url)
        self.seen_text.append(caption)
        self._scripted("publish_photo")
        return await super().publish_photo(page_id, token, image_url, caption)

    async def start_reel(self, page_id: str, token: SecretStr) -> str:
        self._scripted("start_reel")
        return await super().start_reel(page_id, token)

    async def upload_reel(self, video_id: str, token: SecretStr, file_url: str) -> None:
        self.seen_urls.append(file_url)
        self._scripted("upload_reel")
        await super().upload_reel(video_id, token, file_url)

    async def finish_reel(
        self, page_id: str, token: SecretStr, video_id: str, description: str | None
    ) -> PostReceipt:
        if "finish_reel" in self.lose_answer:
            self.lose_answer.discard("finish_reel")
            receipt = await super().finish_reel(page_id, token, video_id, description)
            self._scripted("finish_reel")
            return receipt
        self._scripted("finish_reel")
        return await super().finish_reel(page_id, token, video_id, description)

    async def reel_status(self, video_id: str, token: SecretStr) -> ReelStatus:
        self._scripted("reel_status")
        if self.reel_status_override is not None:
            return ReelStatus(phase=self.reel_status_override, trace_id="simulated")
        return await super().reel_status(video_id, token)

    async def publish_video(
        self, page_id: str, token: SecretStr, file_url: str, description: str | None
    ) -> PostReceipt:
        self.seen_urls.append(file_url)
        self.seen_text.append(description)
        return await self._visible(
            "publish_video",
            lambda: super(FakeMeta, self).publish_video(page_id, token, file_url, description),
        )

    async def video_status(self, video_id: str, token: SecretStr) -> ReelStatus:
        self._scripted("video_status")
        if self.reel_status_override is not None:
            return ReelStatus(phase=self.reel_status_override, trace_id="simulated")
        return await super().video_status(video_id, token)

    async def post_status(self, post_id: str, token: SecretStr) -> PostStatus:
        self._scripted("post_status")
        return await super().post_status(post_id, token)

    async def upload_unpublished_photo(self, page_id: str, token: SecretStr, image_url: str) -> str:
        assert token.get_secret_value() == PAGE_TOKEN
        self.seen_urls.append(image_url)
        self._scripted("upload_unpublished_photo")
        return await super().upload_unpublished_photo(page_id, token, image_url)

    async def publish_multi_photo(
        self, page_id: str, token: SecretStr, photo_ids: Sequence[str], message: str | None
    ) -> PostReceipt:
        self.seen_text.append(message)
        return await self._visible(
            "publish_multi_photo",
            lambda: super(FakeMeta, self).publish_multi_photo(page_id, token, photo_ids, message),
        )

    async def publish_photo_story(
        self, page_id: str, token: SecretStr, photo_id: str
    ) -> PostReceipt:
        return await self._visible(
            "publish_photo_story",
            lambda: super(FakeMeta, self).publish_photo_story(page_id, token, photo_id),
        )

    async def start_video_story(self, page_id: str, token: SecretStr) -> str:
        self._scripted("start_video_story")
        return await super().start_video_story(page_id, token)

    async def finish_video_story(
        self, page_id: str, token: SecretStr, video_id: str
    ) -> PostReceipt:
        return await self._visible(
            "finish_video_story",
            lambda: super(FakeMeta, self).finish_video_story(page_id, token, video_id),
        )

    async def story_status(
        self, page_id: str, token: SecretStr, *, post_id: str | None, media_id: str | None
    ) -> PostStatus:
        self._scripted("story_status")
        return await super().story_status(page_id, token, post_id=post_id, media_id=media_id)

    async def _visible(
        self, name: str, call: Callable[[], Coroutine[Any, Any, PostReceipt]]
    ) -> PostReceipt:
        # A call that can make the post visible; with lose_answer it is made, then its answer
        # is lost (the scripted error says how).
        if name in self.lose_answer:
            self.lose_answer.discard(name)
            await call()
        self._scripted(name)
        return await call()

    @property
    def simulated(self) -> bool:
        return False

    def sends(self) -> int:
        # Calls that can make something visible on the Page.
        return sum(
            self.calls.count(name)
            for name in (
                "publish_text",
                "publish_photo",
                "finish_reel",
                "publish_video",
                "publish_multi_photo",
                "publish_photo_story",
                "finish_video_story",
            )
        )

    def published(self) -> int:
        # Posts and Stories that really exist in the simulated Page (multi-photo and Stories).
        return len(self.albums) + len(self.stories)


@dataclass
class FakeInstagram(SimulatedInstagramPublisher):
    """SIMULATED Instagram with scripted failures, like FakeMeta: errors[method] are raised in
    order after the call is recorded; with lose_answer, media_publish publishes and then the
    answer is lost."""

    calls: list[str] = field(default_factory=list)
    errors: dict[str, list[Exception]] = field(default_factory=dict)
    lose_answer: set[str] = field(default_factory=set)
    # Status every container reports instead of the simulated one (ERROR, EXPIRED, ...).
    status_override: ContainerStatus | None = None
    # The same for one container id only.
    status_by_container: dict[str, ContainerStatus] = field(default_factory=dict)
    seen_children: list[tuple[str, ...]] = field(default_factory=list)
    seen_urls: list[str] = field(default_factory=list)
    seen_captions: list[str | None] = field(default_factory=list)
    seen_kinds: list[ContainerKind] = field(default_factory=list)

    def _scripted(self, name: str) -> None:
        self.calls.append(name)
        queue = self.errors.get(name)
        if queue:
            error = queue.pop(0)
            if not isinstance(error, Succeeds):
                raise error

    async def create_container(
        self,
        ig_user_id: str,
        token: SecretStr,
        kind: ContainerKind,
        media_url: str,
        caption: str | None,
    ) -> str:
        assert token.get_secret_value() == PAGE_TOKEN
        self.seen_urls.append(media_url)
        self.seen_captions.append(caption)
        self.seen_kinds.append(kind)
        self._scripted("create_container")
        return await super().create_container(ig_user_id, token, kind, media_url, caption)

    async def create_carousel(
        self,
        ig_user_id: str,
        token: SecretStr,
        children: Sequence[str],
        caption: str | None,
    ) -> str:
        assert token.get_secret_value() == PAGE_TOKEN
        self.seen_children.append(tuple(children))
        self.seen_captions.append(caption)
        self._scripted("create_carousel")
        return await super().create_carousel(ig_user_id, token, children, caption)

    async def container_status(self, container_id: str, token: SecretStr) -> ContainerStatus:
        self._scripted("container_status")
        override = self.status_by_container.get(container_id, self.status_override)
        if override is not None:
            return override
        return await super().container_status(container_id, token)

    async def publishing_quota(self, ig_user_id: str, token: SecretStr) -> PublishingQuota:
        self._scripted("publishing_quota")
        return await super().publishing_quota(ig_user_id, token)

    async def publish_container(
        self, ig_user_id: str, token: SecretStr, container_id: str
    ) -> PublishReceipt:
        if "publish_container" in self.lose_answer:
            # Instagram publishes it, then the answer is lost (the scripted error says how).
            self.lose_answer.discard("publish_container")
            self.calls.append("publish_container")
            await super().publish_container(ig_user_id, token, container_id)
            queue = self.errors["publish_container"]
            raise queue.pop(0)
        self._scripted("publish_container")
        return await super().publish_container(ig_user_id, token, container_id)

    async def media_status(self, ig_user_id: str, media_id: str, token: SecretStr) -> PostStatus:
        self._scripted("media_status")
        return await super().media_status(ig_user_id, media_id, token)

    def sends(self) -> int:
        # media_publish calls: the only call that can make something visible on Instagram.
        return self.calls.count("publish_container")

    def published(self) -> int:
        return sum(1 for c in self.containers.values() if c.phase is ContainerPhase.PUBLISHED)


@dataclass
class FakeMedia:
    bucket: str = BUCKET
    signed: list[str] = field(default_factory=list)

    async def presigned_get(
        self, key: str, *, version_id: str | None = None, expires_in: int
    ) -> str:
        self.signed.append(key)
        return f"https://media.example.test/{key}?X-Amz-Signature=SECRET"


@dataclass
class Scene:
    client: httpx.AsyncClient
    auth: AuthHeaders
    connection: AsyncConnection
    world: World
    sessions: Sessions
    guard: FakeGuard
    meta: FakeMeta
    media: FakeMedia
    social: SocialWorld | None = None
    set_id: str = ""
    instagram: FakeInstagram = field(default_factory=FakeInstagram)

    @property
    def tenant(self) -> UUID:
        return self.world.a.tenant_id

    def headers(self, sub: str = "publisher-a", **extra: str) -> dict[str, str]:
        return self.auth(sub, self.tenant, **extra)

    @property
    def account(self) -> UUID:
        assert self.social is not None
        return self.social.a_fb

    @property
    def ig_account(self) -> UUID:
        assert self.social is not None
        return self.social.a_ig

    async def build(self) -> None:
        self.social = await seed_social_world(self.connection, self.world)
        api = Api(self.client, self.auth, self.tenant)
        accounts = [self.social.a_fb, self.social.a_fb2, self.social.a_ig]
        self.set_id, _ = await api.team("Brand North", accounts, ["publisher-a"], "publish")
        for account in accounts:
            await self.seal_token(account)

    async def seal_token(self, account: UUID) -> None:
        async with owner_session(self.connection, self.tenant) as db:
            await db.execute(
                update(ChannelAccount)
                .where(ChannelAccount.id == account)
                .values(
                    token_encrypted=CIPHER.encrypt(
                        PAGE_TOKEN, context=f"channel-account:{self.tenant}:{account}"
                    )
                )
            )

    async def approve(
        self,
        creative_id: UUID,
        version: int = 1,
        asset_id: UUID | None = None,
        *,
        asset_ids: Sequence[UUID] | None = None,
    ) -> UUID:
        """A recorded APPROVE decision (publications reference approvals by foreign key) that
        the fake guard clears for the creative's post format, as a real manifest binds it. Its
        manifest is a placeholder: only the real guard reads it."""
        approval_id = uuid4()
        async with owner_session(self.connection, self.tenant) as db:
            post_format = await db.scalar(
                select(CreativeVersion.post_format).where(
                    CreativeVersion.creative_id == creative_id, CreativeVersion.version == version
                )
            )
            assert post_format is not None, "approve() needs an existing creative version"
            sequence = await db.scalar(
                select(func.coalesce(func.max(Approval.sequence), 0) + 1).where(
                    Approval.creative_id == creative_id
                )
            )
            db.add(
                Approval(
                    id=approval_id,
                    tenant_id=self.tenant,
                    creative_id=creative_id,
                    creative_version=version,
                    sequence=sequence,
                    decision=ApprovalDecision.APPROVE,
                    manifest={},
                    manifest_schema="test-placeholder",
                    manifest_sha256=MANIFEST,
                    approver_sub="reviewer-a",
                    approver_roles=["reviewer"],
                    reason=None,
                    adjudications=[],
                    permission_policy={},
                    expires_at=datetime(2099, 1, 1, tzinfo=UTC),
                )
            )
        self.guard.allow(
            approval_id,
            creative_id,
            version,
            asset_id,
            asset_ids=asset_ids,
            post_format=post_format,
        )
        return approval_id

    async def creative(
        self,
        *,
        caption: str | None = CAPTION,
        channel: str = "facebook",
        post_format: str | None = None,
        study_id: UUID | None = None,
    ) -> UUID:
        # Written by creator-a, brief validated against the active policy (the NRC-7 gate). A
        # Facebook text post by default, as body() sends (NRC-14); Instagram has no text posts.
        if post_format is None:
            post_format = "text" if channel == "facebook" else "feed_image"
        body: dict[str, object] = {
            "study_id": str(study_id or self.world.a.study_id),
            "prompt": "Invite adults with high blood pressure to learn about the study.",
            "language": "en",
            "channel": channel,
            "post_format": post_format,
        }
        if caption is not None:
            body["caption"] = caption
        created = await self.client.post(
            f"{API}/creatives",
            headers=self.auth("creator-a", self.tenant, **{"Idempotency-Key": uuid4().hex}),
            json=body,
        )
        assert created.status_code == 201, created.text
        creative_id = UUID(created.json()["id"])
        validated = await self.client.post(
            f"{API}/validations",
            headers=self.auth("creator-a", self.tenant, **{"Idempotency-Key": uuid4().hex}),
            json={"creative_id": str(creative_id), "creative_version": 1, "input_kind": "brief"},
        )
        assert validated.status_code == 202, validated.text
        # Validation is a worker job (NRC-7): one pass stores the run the dispatch checks read.
        await store_validations(self.sessions)
        return creative_id

    def body(
        self,
        creative_id: UUID,
        approval_id: UUID,
        *,
        content_type: str = "text",
        asset_id: UUID | None = None,
        account: UUID | None = None,
        schedule: dict[str, object] | None = None,
        asset_ids: Sequence[UUID] | None = None,
    ) -> dict[str, object]:
        body: dict[str, object] = {
            "creative_id": str(creative_id),
            "creative_version": 1,
            "approval_id": str(approval_id),
            "approval_manifest_hash": MANIFEST,
            "channel_account_id": str(account or self.account),
            "content_type": content_type,
            **(schedule or {"publish_now": True}),
        }
        if asset_id is not None:
            body["asset_id"] = str(asset_id)
        if asset_ids is not None:
            body["asset_ids"] = [str(asset) for asset in asset_ids]
        return body

    async def post(
        self, body: dict[str, object], *, sub: str = "publisher-a", key: str | None = None
    ) -> httpx.Response:
        return await self.client.post(
            PUBLICATIONS,
            headers=self.headers(sub, **{"Idempotency-Key": key or uuid4().hex}),
            json=body,
        )

    async def publish(
        self,
        *,
        content_type: str = "text",
        asset_id: UUID | None = None,
        account: UUID | None = None,
        schedule: dict[str, object] | None = None,
        creative_id: UUID | None = None,
        asset_ids: Sequence[UUID] | None = None,
    ) -> dict[str, Any]:
        # A text post is a text-format version (NRC-14), a Story a story_image one (NRC-32);
        # any other content type a feed_image one.
        post_format = {"text": "text", "story": "story_image"}.get(content_type, "feed_image")
        creative = creative_id or await self.creative(post_format=post_format)
        approval = await self.approve(creative, 1, asset_id, asset_ids=asset_ids)
        response = await self.post(
            self.body(
                creative,
                approval,
                content_type=content_type,
                asset_id=asset_id,
                account=account,
                schedule=schedule,
                asset_ids=asset_ids,
            )
        )
        assert response.status_code == 202, response.text
        result: dict[str, Any] = response.json()
        return result

    def publishing(self, **changes: object) -> Publishing:
        values: dict[str, object] = {
            "publisher": self.meta,
            "instagram": self.instagram,
            "guard": self.guard,
            "cipher": CIPHER,
            "media": self.media,
            **changes,
        }
        return Publishing(**values)  # type: ignore[arg-type]  # test override of chosen fields

    async def run(
        self,
        *,
        now: datetime | None = None,
        settings: Settings | None = None,
        publishing: Publishing | None = None,
    ) -> int:
        handler = PublicationDispatchHandler(publishing or self.publishing())
        return await run_once(
            self.sessions,
            {},
            None,
            settings or get_settings(),
            now=now,
            event_handlers={PUBLICATION_EVENT: handler},
        )

    async def load(self, publication_id: str | UUID) -> Publication:
        async with self.sessions() as db:
            await bind_tenant(db, self.tenant)
            publication = await db.get(Publication, UUID(str(publication_id)))
            assert publication is not None
            return publication

    async def attempts(self, publication_id: str | UUID) -> list[PublicationAttempt]:
        async with self.sessions() as db:
            await bind_tenant(db, self.tenant)
            return list(
                await db.scalars(
                    select(PublicationAttempt)
                    .where(PublicationAttempt.publication_id == UUID(str(publication_id)))
                    .order_by(PublicationAttempt.number)
                )
            )

    async def owner(self, change: Callable[[AsyncSession], Any]) -> None:
        async with owner_session(self.connection, self.tenant) as db:
            await change(db)

    async def add_upload(
        self,
        *,
        mime_type: str = "image/png",
        person: IdentifiablePerson = IdentifiablePerson.YES,
        reference: str | None = "RELEASE-2026-0142",
        channels: list[str] | None = None,
        expires_at: datetime | None = None,
        size_bytes: int = 2048,
        width: int = 1080,
        height: int = 1920,
    ) -> UUID:
        """A READY upload and its asset in study A, with the given media authorization."""
        upload_id = uuid4()
        # A video row carries what the media worker's probe found (NRC-3, ck_assets_video_fields_
        # match_type); an image row has none of it.
        video = _VIDEO_FACTS if mime_type.startswith("video/") else {}
        extension = {"video/mp4": "mp4", "video/quicktime": "mov", "image/jpeg": "jpg"}.get(
            mime_type, "png"
        )
        key = f"uploads/2026/12/{upload_id}.{extension}"
        async with owner_session(self.connection, self.tenant) as db:
            db.add(
                MediaUpload(
                    id=upload_id,
                    tenant_id=self.tenant,
                    study_id=self.world.a.study_id,
                    purpose=UploadPurpose.CREATIVE_MEDIA,
                    state=UploadState.READY,
                    name="clinic-reel.mp4" if mime_type == "video/mp4" else "clinic.png",
                    declared_mime_type=mime_type,
                    declared_size_bytes=size_bytes,
                    declared_checksum_sha256="a" * 64,
                    bucket=BUCKET,
                    s3_key=key,
                    s3_version_id="v1",
                    upload_url_expires_at=datetime(2026, 12, 1, tzinfo=UTC),
                    mime_type=mime_type,
                    width_px=width,
                    height_px=height,
                    identifiable_person=person,
                    usage_authorization_ref=reference,
                    permitted_channels=["facebook"] if channels is None else channels,
                    authorization_expires_at=expires_at,
                    created_by="creator-a",
                    **video,
                )
            )
            await db.flush()
            db.add(
                Asset(
                    id=upload_id,
                    tenant_id=self.tenant,
                    study_id=self.world.a.study_id,
                    upload_id=upload_id,
                    name="clinic upload",
                    origin=AssetOrigin.UPLOADED.value,
                    bucket=BUCKET,
                    s3_key=key,
                    s3_version_id="v1",
                    mime_type=mime_type,
                    width_px=width,
                    height_px=height,
                    size_bytes=size_bytes,
                    checksum_sha256="a" * 64,
                    created_by="creator-a",
                    **video,
                )
            )
        return upload_id

    async def add_instagram_copy(
        self,
        creative_id: UUID,
        *,
        version: int = 1,
        size_bytes: int = 2048,
        width: int = 1080,
        height: int = 1350,
        **upload: Any,
    ) -> UUID:
        """A READY upload and its Instagram copy for the creative version, as POST
        /creatives/{id}/media leaves them (a JPEG under generated-images/). upload goes to
        add_upload (its media authorization)."""
        upload_id = await self.add_upload(**upload)
        copy_id = uuid4()
        async with owner_session(self.connection, self.tenant) as db:
            db.add(
                Asset(
                    id=copy_id,
                    tenant_id=self.tenant,
                    creative_id=creative_id,
                    creative_version=version,
                    study_id=self.world.a.study_id,
                    upload_id=upload_id,
                    name="clinic upload",
                    origin=AssetOrigin.CONVERTED.value,
                    bucket=BUCKET,
                    s3_key=f"generated-images/2026/12/{copy_id}.jpg",
                    s3_version_id="v1",
                    mime_type="image/jpeg",
                    width_px=width,
                    height_px=height,
                    size_bytes=size_bytes,
                    checksum_sha256="c" * 64,
                    created_by="creator-a",
                )
            )
        return copy_id


async def due_now(connection: AsyncConnection, world: World) -> None:
    """As if every pending dispatch event's time had come (the lease uses the database clock)."""
    await bind_test_tenant(connection, world.a.tenant_id)
    await connection.execute(
        update(OutboxEvent)
        .where(OutboxEvent.processed_at.is_(None))
        .values(available_at=func.clock_timestamp() - timedelta(seconds=1))
    )


async def expire_leases(connection: AsyncConnection, world: World) -> None:
    """As if the worker holding the leases had died."""
    await bind_test_tenant(connection, world.a.tenant_id)
    await connection.execute(
        text("UPDATE outbox_events SET leased_until = clock_timestamp() - interval '1 second'")
    )
