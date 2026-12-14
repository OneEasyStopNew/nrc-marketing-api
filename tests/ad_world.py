# Shared set-up for the ad tests (NRC-52, NRC-63, NRC-54): a fake Marketing API on the labelled
# simulator, a clock, and a tenant with a social set, its Facebook Pages and a connected ad
# account. Test modules can't import each other (test_runtime_imports), so it lives here.

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import httpx
from pydantic import SecretStr
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.core.config import AdSitePreset
from app.models import Membership, MembershipStudy, SocialSetAdAccount, StudySnapshot
from app.models.ad_runs import AdStep, BudgetType
from app.models.channel_accounts import AccountState
from app.models.enums import Language, RecruitmentStatus
from app.services.providers.meta_ads_api import (
    AdSetSpec,
    AdSpec,
    CampaignSpec,
    CreativeSpec,
    MetaAdsError,
    MetaStatus,
    SimulatedMetaAds,
)
from scripts.seed_demo import SYNTHETIC_FACTS
from tests.conftest import ALL_ROLES, AuthHeaders, Sessions, World, owner_session
from tests.publication_world import CIPHER, FakeGuard, FakeMedia, FakeMeta, Scene
from tests.social_world import API, Api, seed_social_world

AD_RUNS = f"{API}/ad-runs"
AD_TOKEN = "ad-token-SECRET-nrc52"  # noqa: S105  fake, sealed with the test key only
AD_ACCOUNT = "900000000000001"
SITE = AdSitePreset(
    # The label must equal a site of the study's facts (SYNTHETIC_FACTS["sites"]).
    label="Synthetic Staging Site",
    latitude=Decimal("25.819500"),
    longitude=Decimal("-80.355300"),
)


@dataclass
class Clock:
    now: datetime = field(default_factory=lambda: datetime.now(UTC))

    def __call__(self) -> datetime:
        return self.now


@dataclass
class FakeMetaAds(SimulatedMetaAds):
    """The Marketing API for the tests: errors[method] are raised in order; a method in
    lose_answer applies the call on 'Meta' and then loses the answer (maybe_applied)."""

    calls: list[str] = field(default_factory=list)
    errors: dict[str, list[MetaAdsError]] = field(default_factory=dict)
    lose_answer: set[str] = field(default_factory=set)
    tokens: set[str] = field(default_factory=set)

    @property
    def simulated(self) -> bool:
        return False

    async def _do(self, name: str, token: SecretStr, call: Callable[[], Any]) -> Any:
        self.calls.append(name)
        self.tokens.add(token.get_secret_value())
        if name in self.lose_answer:
            self.lose_answer.discard(name)
            await call()
            raise MetaAdsError("Meta answer lost (ReadTimeout)", maybe_applied=True)
        queue = self.errors.get(name)
        if queue:
            raise queue.pop(0)
        return await call()

    async def create_campaign(self, token: SecretStr, account_id: str, spec: CampaignSpec) -> str:
        result: str = await self._do(
            "create_campaign",
            token,
            lambda: SimulatedMetaAds.create_campaign(self, token, account_id, spec),
        )
        return result

    async def create_ad_set(self, token: SecretStr, account_id: str, spec: AdSetSpec) -> str:
        result: str = await self._do(
            "create_ad_set",
            token,
            lambda: SimulatedMetaAds.create_ad_set(self, token, account_id, spec),
        )
        return result

    async def create_creative(self, token: SecretStr, account_id: str, spec: CreativeSpec) -> str:
        result: str = await self._do(
            "create_creative",
            token,
            lambda: SimulatedMetaAds.create_creative(self, token, account_id, spec),
        )
        return result

    async def create_ad(self, token: SecretStr, account_id: str, spec: AdSpec) -> str:
        result: str = await self._do(
            "create_ad", token, lambda: SimulatedMetaAds.create_ad(self, token, account_id, spec)
        )
        return result

    async def set_status(self, token: SecretStr, object_id: str, status: MetaStatus) -> None:
        await self._do(
            f"set_status:{status}",
            token,
            lambda: SimulatedMetaAds.set_status(self, token, object_id, status),
        )

    async def set_budget(
        self, token: SecretStr, ad_set_id: str, budget_type: BudgetType, amount: int
    ) -> None:
        await self._do(
            "set_budget",
            token,
            lambda: SimulatedMetaAds.set_budget(self, token, ad_set_id, budget_type, amount),
        )

    def status_of(self, step: AdStep) -> list[str]:
        return [item.status for item in self.objects.values() if item.step is step]

    def spec_of(self, step: AdStep) -> Any:
        return next(item.spec for item in self.objects.values() if item.step is step)


@dataclass
class Ads:
    scene: Scene
    fake: FakeMetaAds
    clock: Clock
    set_id: str = ""
    ad_account_row: UUID = field(default_factory=uuid4)

    @property
    def client(self) -> httpx.AsyncClient:
        return self.scene.client

    @property
    def tenant(self) -> UUID:
        return self.scene.tenant

    def headers(self, sub: str = "publisher-a", **extra: str) -> dict[str, str]:
        return self.scene.auth(sub, self.tenant, **extra)

    async def settings(
        self,
        cap: int = 100_000,
        irb: str | None = "IRB-2026-0417",
        apply_url: str | None = None,
    ) -> dict[str, Any]:
        response = await self.put_settings(cap, irb, apply_url)
        assert response.status_code == 200, response.text
        saved: dict[str, Any] = response.json()
        return saved

    async def put_settings(
        self,
        cap: int = 100_000,
        irb: str | None = "IRB-2026-0417",
        apply_url: str | None = None,
    ) -> httpx.Response:
        # irb=None leaves the field out of the body, as the web does for a study without one.
        url = f"{API}/studies/{self.scene.world.a.study_id}/ad-settings"
        current = await self.client.get(url, headers=self.headers("admin-a"))
        extra = {"If-Match": current.headers["ETag"]} if current.status_code == 200 else {}
        body: dict[str, Any] = {"monthly_spend_cap": cap, "currency": "USD"}
        if irb is not None:
            body["irb_number"] = irb
        if apply_url is not None:
            body["apply_url"] = apply_url
        return await self.client.put(url, headers=self.headers("admin-a", **extra), json=body)

    async def published(self, *, image: bool = False) -> str:
        if image:
            asset = await self.scene.add_upload()
            publication = await self.scene.publish(content_type="image", asset_id=asset)
        else:
            publication = await self.scene.publish()
        assert await self.scene.run() == 1
        return str(publication["publication_id"])

    def body(self, publication_id: str, **changes: Any) -> dict[str, Any]:
        start = self.clock.now + timedelta(hours=2)
        return {
            "publication_id": publication_id,
            "audience": {"site_key": "doral", "radius_miles": 15, "age_min": 18, "age_max": 64},
            "budget_type": "DAILY",
            "budget_amount": 2000,
            "start_at": start.isoformat(),
            "end_at": (start + timedelta(days=7)).isoformat(),
            **changes,
        }

    async def create(
        self, publication_id: str, *, key: str | None = None, **changes: Any
    ) -> httpx.Response:
        return await self.client.post(
            AD_RUNS,
            headers=self.headers(**{"Idempotency-Key": key or uuid4().hex}),
            json=self.body(publication_id, **changes),
        )

    async def paused_run(self) -> dict[str, Any]:
        response = await self.create(await self.published())
        assert response.status_code == 201, response.text
        body: dict[str, Any] = response.json()
        assert body["state"] == "PAUSED", body
        return body

    async def command(
        self, run: dict[str, Any], action: str, sub: str, json: object | None = None
    ) -> httpx.Response:
        return await self.client.post(
            f"{AD_RUNS}/{run['ad_run_id']}/{action}",
            headers=self.headers(sub, **{"If-Match": f'"{run["version"]}"'}),
            json=json,
        )

    async def active_run(self) -> dict[str, Any]:
        run = await self.paused_run()
        response = await self.command(run, "activate", "reviewer-a")
        assert response.status_code == 200, response.text
        body: dict[str, Any] = response.json()
        return body

    async def read(self, run_id: str, sub: str = "publisher-a") -> dict[str, Any]:
        response = await self.client.get(f"{AD_RUNS}/{run_id}", headers=self.headers(sub))
        assert response.status_code == 200, response.text
        body: dict[str, Any] = response.json()
        return body

    async def events(self, run_id: str) -> list[dict[str, Any]]:
        response = await self.client.get(f"{AD_RUNS}/{run_id}/events", headers=self.headers())
        assert response.status_code == 200, response.text
        items: list[dict[str, Any]] = response.json()["items"]
        return items

    async def add_snapshot(self, version: int, **facts_changes: object) -> None:
        # The open study's next snapshot: the seeded facts with facts_changes applied.
        async with owner_session(self.scene.connection, self.tenant) as db:
            db.add(
                StudySnapshot(
                    tenant_id=self.tenant,
                    study_id=self.scene.world.a.study_id,
                    version=version,
                    title="[SYNTHETIC] Open study",
                    recruitment_status=RecruitmentStatus.RECRUITING,
                    language=Language.EN,
                    facts={**SYNTHETIC_FACTS, **facts_changes},
                    source_ref="synthetic:test-fixture",
                    approved_by="synthetic-fixture",
                    approved_at=datetime(2026, 12, 1, tzinfo=UTC),
                    is_synthetic=True,
                )
            )

    async def change_study_facts(self, patch: dict[str, Any], drop: tuple[str, ...] = ()) -> str:
        """Edit the facts of the study's only snapshot, which the publication's creative pins.

        Returns the snapshot id.
        """
        async with owner_session(self.scene.connection, self.tenant) as db:
            snapshot_id = await db.scalar(
                text(
                    "UPDATE study_snapshots SET facts = (facts - CAST(:drop AS text[])) "
                    "|| CAST(:patch AS jsonb) WHERE study_id = :study RETURNING id"
                ),
                {
                    "drop": list(drop),
                    "patch": json.dumps(patch),
                    "study": self.scene.world.a.study_id,
                },
            )
        return str(snapshot_id)

    async def change_copy(
        self,
        *,
        caption: str | None = None,
        headline: str | None = None,
        image_text: str | None = None,
    ) -> None:
        """Set the copy of the study's creative version (the one that is run)."""
        async with owner_session(self.scene.connection, self.tenant) as db:
            await db.execute(
                text(
                    "UPDATE creative_versions SET caption = COALESCE(:caption, caption), "
                    "headline = COALESCE(:headline, headline), "
                    "image_text = COALESCE(:image_text, image_text)"
                ),
                {"caption": caption, "headline": headline, "image_text": image_text},
            )

    async def run_count(self) -> int:
        async with owner_session(self.scene.connection, self.tenant) as db:
            return int(await db.scalar(text("SELECT count(*) FROM ad_runs")) or 0)

    async def close_study(self) -> None:
        async with owner_session(self.scene.connection, self.tenant) as db:
            db.add(
                StudySnapshot(
                    tenant_id=self.tenant,
                    study_id=self.scene.world.a.study_id,
                    version=2,
                    title="[SYNTHETIC] Open study",
                    recruitment_status=RecruitmentStatus.CLOSED,
                    language=Language.EN,
                    facts={},
                    source_ref="synthetic:test-fixture",
                    approved_by="synthetic-fixture",
                    approved_at=datetime(2026, 12, 1, tzinfo=UTC),
                    is_synthetic=True,
                )
            )


async def build_ads(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    connection: AsyncConnection,
    world: World,
    sessions: Sessions,
    guard: FakeGuard,
    fake_ads: FakeMetaAds,
    clock: Clock,
) -> Ads:
    scene = Scene(client, auth, connection, world, sessions, guard, FakeMeta(), FakeMedia())
    scene.social = await seed_social_world(connection, world)
    tenant = world.a.tenant_id
    # lead-a may both publish and approve: the two-person rule must still stop them. solo-a
    # holds every role, so acts alone once one-person mode is on (NRC-65).
    async with owner_session(connection, tenant) as db:
        db.add(Membership(tenant_id=tenant, user_sub="lead-a", roles=["publisher", "reviewer"]))
        db.add(Membership(tenant_id=tenant, user_sub="solo-a", roles=ALL_ROLES))
        await db.flush()
        db.add_all(
            MembershipStudy(tenant_id=tenant, user_sub=sub, study_id=world.a.study_id)
            for sub in ("lead-a", "solo-a")
        )
    api = Api(client, auth, tenant)
    set_id, _ = await api.team(
        "Brand North",
        [scene.social.a_fb, scene.social.a_fb2],
        ["publisher-a", "reviewer-a", "lead-a", "solo-a"],
        "publish",
    )
    scene.set_id = set_id
    for account in (scene.social.a_fb, scene.social.a_fb2):
        await scene.seal_token(account)
    built = Ads(scene, fake_ads, clock, set_id)
    async with owner_session(connection, tenant) as db:
        db.add(
            SocialSetAdAccount(
                id=built.ad_account_row,
                tenant_id=tenant,
                social_set_id=UUID(set_id),
                ad_account_id=AD_ACCOUNT,
                name="[SYNTHETIC] NRC Sandbox",
                currency="USD",
                timezone_name="America/New_York",
                account_status=1,
                disable_reason=0,
                spend_cap=None,
                amount_spent=0,
                state=AccountState.CONNECTED,
                granted_scopes=["ads_management", "ads_read"],
                missing_permissions=[],
                token_encrypted=CIPHER.encrypt(
                    AD_TOKEN, context=f"meta-ad-account:{tenant}:{built.ad_account_row}"
                ),
                connected_by="admin-a",
                connected_at=datetime(2026, 12, 4, tzinfo=UTC),
            )
        )
    await built.settings()
    return built
