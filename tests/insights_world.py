"""Shared setup for the NRC-45 post insights and social analytics tests.

Publications are inserted as rows in the states under test (nothing is sent), and Meta's insights
API is FakeInsights: scripted values and failures per post, with every call recorded. Tokens are
fake values sealed with the test key.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Final
from uuid import UUID, uuid4

import httpx
from pydantic import SecretStr
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession

from app.models import ChannelAccount, Creative, CreativeVersion, Publication
from app.models.channel_accounts import AccountChannel
from app.models.enums import Channel, Language, PostFormat
from app.models.publications import PublicationState
from app.schemas.channel_capabilities import ContentType
from app.services.post_insights import FACEBOOK_INSIGHTS_SCOPES, INSTAGRAM_INSIGHTS_SCOPES
from app.services.providers.meta_insights import InsightsFailure, MetaInsightsError
from tests.conftest import AuthHeaders, Sessions, World, owner_session
from tests.publication_world import MANIFEST, FakeGuard, FakeMedia, FakeMeta, Scene

API_VERSION: Final = "v27.0"
# Two days ago at 10:00 UTC: inside the collector's backfill window whenever the tests run.
PUBLISHED_AT: Final = datetime.now(UTC).replace(hour=10, minute=0, second=0, microsecond=0) - (
    timedelta(days=2)
)
FB_VALUES: Final = {
    "post_media_view": 1200,
    "post_total_media_view_unique": 800,
    "post_reactions_by_type_total": 45,
    "post_clicks": 30,
}
FB_FIELDS: Final = {"comments": 6, "shares": 3, "reactions": 45}
IG_VALUES: Final = {
    "views": 2500,
    "reach": 1900,
    "likes": 120,
    "comments": 14,
    "shares": 9,
    "saved": 21,
}


@dataclass
class FakeInsights:
    """Meta's insights API for the tests: per object id, the values it reports or the failure it
    raises. unsupported names metrics Meta refuses (#100) for that object."""

    values: dict[str, dict[str, int]] = field(default_factory=dict)
    fields: dict[str, dict[str, int]] = field(default_factory=dict)
    failures: dict[str, InsightsFailure] = field(default_factory=dict)
    unsupported: dict[str, set[str]] = field(default_factory=dict)
    calls: list[tuple[str, str, tuple[str, ...]]] = field(default_factory=list)
    tokens: list[str] = field(default_factory=list)

    @property
    def api_version(self) -> str:
        return API_VERSION

    def _answer(
        self, kind: str, object_id: str, token: SecretStr, metrics: Sequence[str]
    ) -> dict[str, int]:
        self.calls.append((kind, object_id, tuple(metrics)))
        self.tokens.append(token.get_secret_value())
        failure = self.failures.get(object_id)
        if failure is not None:
            raise MetaInsightsError(failure, f"scripted {failure.value}", code=100)
        refused = self.unsupported.get(object_id, set()) & set(metrics)
        if refused:
            raise MetaInsightsError(InsightsFailure.UNSUPPORTED, "unsupported metric", code=100)
        reported = self.values.get(object_id, {})
        return {name: reported[name] for name in metrics if name in reported}

    async def facebook_post_insights(
        self, post_id: str, token: SecretStr, metrics: Sequence[str]
    ) -> dict[str, int]:
        return self._answer("fb_insights", post_id, token, metrics)

    async def facebook_post_fields(self, post_id: str, token: SecretStr) -> dict[str, int]:
        self._answer("fb_fields", post_id, token, ())
        return dict(self.fields.get(post_id, {}))

    async def instagram_media_insights(
        self, media_id: str, token: SecretStr, metrics: Sequence[str]
    ) -> dict[str, int]:
        return self._answer("ig_insights", media_id, token, metrics)


async def build_scene(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    connection: AsyncConnection,
    world: World,
    sessions: Sessions,
) -> Scene:
    # Tenant A's Brand North accounts with sealed tokens; Pages and the Instagram account are
    # granted the insights permissions.
    scene = Scene(client, auth, connection, world, sessions, FakeGuard(), FakeMeta(), FakeMedia())
    await scene.build()
    assert scene.social is not None
    for account, scopes in (
        (scene.social.a_fb, FACEBOOK_INSIGHTS_SCOPES),
        (scene.social.a_fb2, FACEBOOK_INSIGHTS_SCOPES),
        (scene.social.a_ig, INSTAGRAM_INSIGHTS_SCOPES),
    ):
        await grant(connection, scene.tenant, account, scopes)
    return scene


async def grant(
    connection: AsyncConnection, tenant: UUID, account: UUID, scopes: Sequence[str]
) -> None:
    async with owner_session(connection, tenant) as db:
        await db.execute(
            update(ChannelAccount)
            .where(ChannelAccount.id == account)
            .values(granted_scopes=list(scopes))
        )


async def add_creative(
    connection: AsyncConnection, tenant: UUID, study: UUID, snapshot: UUID
) -> UUID:
    creative_id = uuid4()
    async with owner_session(connection, tenant) as db:
        db.add(
            Creative(
                id=creative_id,
                tenant_id=tenant,
                study_id=study,
                original_prompt="[SYNTHETIC] Invite adults to learn about the study.",
                current_version=1,
                created_by="creator-a",
            )
        )
        await db.flush()
        db.add(
            CreativeVersion(
                tenant_id=tenant,
                creative_id=creative_id,
                version=1,
                prompt="[SYNTHETIC] Invite adults to learn about the study.",
                study_snapshot_id=snapshot,
                language=Language.EN,
                channel=Channel.FACEBOOK,
                post_format=PostFormat.FEED_IMAGE,
                created_by="creator-a",
            )
        )
    return creative_id


async def add_publication(
    scene: Scene,
    creative: UUID,
    account: UUID,
    *,
    channel: AccountChannel = AccountChannel.FACEBOOK,
    state: PublicationState = PublicationState.PUBLISHED,
    provider_post_id: str | None = None,
    published_at: datetime | None = PUBLISHED_AT,
    simulated: bool = False,
    content_type: ContentType = ContentType.TEXT,
    asset: UUID | None = None,
) -> UUID:
    """One publication row of creative version 1 to the account; a new approval each time."""
    approval = await scene.approve(creative, 1, asset)
    publication_id = uuid4()
    created_at = (published_at or PUBLISHED_AT).replace(hour=8)
    values: Mapping[str, Any] = {
        "id": publication_id,
        "tenant_id": scene.tenant,
        "creative_id": creative,
        "creative_version": 1,
        "approval_id": approval,
        "approval_manifest_hash": MANIFEST,
        "channel_account_id": account,
        "channel": channel,
        "content_type": content_type,
        "asset_id": asset,
        "state": state,
        "publish_now": True,
        "dispatch_at": created_at,
        "capability_version": "test",
        "dispatch_authorization": {},
        "provider_post_id": provider_post_id,
        "simulated": simulated,
        "published_at": published_at if state is PublicationState.PUBLISHED else None,
        "correlation_id": "insights-test",
        "created_by": "publisher-a",
        "created_at": created_at,
        "updated_at": created_at,
    }

    async def add(db: AsyncSession) -> None:
        db.add(Publication(**values))

    await scene.owner(add)
    return publication_id
