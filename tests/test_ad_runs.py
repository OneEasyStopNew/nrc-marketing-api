# Running a published Page post as a Meta ad (NRC-52). The Marketing API is a fake built on the
# labelled simulator (FakeMetaAds, with scripted refusals and lost answers) and NRC-12's guard
# is NRC-14's FakeGuard; nothing calls the network or can spend.

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy import select, text, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection

from app.api.routes.ad_runs import get_ads_runtime
from app.api.routes.publications import get_approval_guard
from app.core.config import AdSitePreset, Settings, get_settings
from app.core.errors import ApprovalNotFreshError
from app.db.session import bind_tenant
from app.models import (
    AdDailyMetric,
    AdRun,
    AdRunEvent,
    Membership,
    MembershipStudy,
    SocialSetAdAccount,
    StudySnapshot,
)
from app.models.ad_runs import AdOperation, AdRunState, AdStep, BudgetType, PauseReason
from app.models.ad_spend import MetricLevel
from app.models.channel_accounts import AccountState
from app.models.enums import Language, RecruitmentStatus
from app.services import ad_runs
from app.services.ad_audience import build_audience_policy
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
from tests.conftest import (
    ALL_ROLES,
    AuthHeaders,
    Sessions,
    World,
    owner_session,
    set_one_person_mode,
    worker_sessions,
)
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
class LabelledSimulator(FakeMetaAds):
    """Staging's ADS_MODE=simulator: the same in-memory objects as SimulatedMetaAds, labelled
    simulated (FakeMetaAds stands in for live Meta, so it says it isn't)."""

    @property
    def simulated(self) -> bool:
        return True


@pytest.fixture
def guard() -> FakeGuard:
    return FakeGuard()


@pytest.fixture
def ads_mode() -> str:
    # "live" for the fake Meta; a test parametrizes "simulator" for the labelled simulator.
    return "live"


@pytest.fixture
def fake_ads(ads_mode: str) -> FakeMetaAds:
    return LabelledSimulator() if ads_mode == "simulator" else FakeMetaAds()


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def ads_settings(ads_mode: str) -> Settings:
    return get_settings().model_copy(
        update={
            "ads_mode": ads_mode,
            "ads_site_presets": {"doral": SITE},
            "ads_apply_hosts": ("apply.example.org",),
        }
    )


@pytest.fixture
def link_media() -> FakeMedia:
    return FakeMedia()


@pytest.fixture
def runtime(
    fake_ads: FakeMetaAds,
    guard: FakeGuard,
    clock: Clock,
    ads_settings: Settings,
    link_media: FakeMedia,
) -> ad_runs.AdsRuntime:
    return ad_runs.AdsRuntime(
        api=fake_ads,
        cipher=CIPHER,
        settings=ads_settings,
        audience=build_audience_policy(ads_settings),
        guard=guard,
        clock=clock,
        media=link_media,
    )


@pytest.fixture
def app_overrides(
    guard: FakeGuard, runtime: ad_runs.AdsRuntime, ads_settings: Settings
) -> dict[Callable[..., object], Callable[..., object]]:
    return {
        get_approval_guard: lambda: guard,
        get_ads_runtime: lambda: runtime,
        get_settings: lambda: ads_settings,
    }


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


@pytest.fixture
async def ads(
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


def _actions(events: list[dict[str, Any]]) -> list[str]:
    return [event["action"] for event in events]


# ---- Create


async def test_a_published_post_becomes_a_paused_campaign_ad_set_creative_and_ad(
    ads: Ads,
) -> None:
    publication_id = await ads.published()
    key = uuid4().hex

    response = await ads.create(publication_id, key=key)

    assert response.status_code == 201, response.text
    run = response.json()
    assert run["state"] == "PAUSED"
    assert run["simulated"] is False
    assert response.headers["ETag"] == f'"{run["version"]}"'
    post_id = next(iter(ads.scene.meta.posts))
    assert run["meta"]["object_story_id"] == post_id
    assert all(run["meta"][name] for name in ("campaign_id", "ad_set_id", "creative_id", "ad_id"))
    # Everything on Meta is PAUSED; nothing delivers until a second person activates it.
    for step in AdStep:
        assert ads.fake.status_of(step) == ["PAUSED"]
    assert ads.fake.tokens == {AD_TOKEN}
    # A post without a link can only be promoted for engagement (docs/ads.md).
    assert ads.fake.spec_of(AdStep.CAMPAIGN).objective == "OUTCOME_ENGAGEMENT"
    ad_set = ads.fake.spec_of(AdStep.AD_SET)
    assert ad_set.budget_type is BudgetType.DAILY
    assert ad_set.budget_amount == 2000
    assert ad_set.targeting() == {
        "geo_locations": {
            "custom_locations": [
                {
                    "latitude": 25.8195,
                    "longitude": -80.3553,
                    "radius": 15,
                    "distance_unit": "mile",
                }
            ]
        },
        "age_min": 18,
        "age_max": 64,
        "targeting_automation": {"advantage_audience": 0},
    }
    assert ads.fake.spec_of(AdStep.CREATIVE).object_story_id == post_id
    assert ads.fake.spec_of(AdStep.CREATIVE).url_tags is None
    events = await ads.events(run["ad_run_id"])
    assert _actions(events) == ["CREATE_REQUESTED"] + ["META_OBJECT_CREATED"] * 4 + [
        "CREATED_PAUSED"
    ]
    assert events[0]["actor"] == "publisher-a"
    assert events[0]["details"]["irb_number"] == "IRB-2026-0417"

    replay = await ads.create(publication_id, key=key)

    assert replay.status_code == 201
    assert replay.headers["Idempotent-Replayed"] == "true"
    assert replay.json()["ad_run_id"] == run["ad_run_id"]
    assert ads.fake.calls.count("create_campaign") == 1


async def test_one_ad_run_per_post_and_other_tenants_get_404(ads: Ads) -> None:
    run = await ads.paused_run()

    again = await ads.create(run["publication_id"])
    other = await ads.client.get(
        f"{AD_RUNS}/{run['ad_run_id']}",
        headers=ads.scene.auth("admin-b", ads.scene.world.b.tenant_id),
    )

    assert again.status_code == 409
    assert again.json()["code"] == "AD_RUN_EXISTS"
    assert other.status_code == 404
    assert ads.fake.calls.count("create_campaign") == 1


async def test_a_post_that_is_not_published_yet_is_refused(ads: Ads) -> None:
    publication = await ads.scene.publish()  # QUEUED: the worker has not sent it

    response = await ads.create(str(publication["publication_id"]))

    assert response.status_code == 409
    assert response.json()["details"]["reason"] == "POST_NOT_PUBLISHED"
    assert ads.fake.calls == []


async def test_a_stale_approval_is_refused_before_anything_is_sent(
    ads: Ads, guard: FakeGuard
) -> None:
    publication_id = await ads.published()
    guard.refusal = ApprovalNotFreshError(details={"stale_reasons": ["POLICY_CHANGED"]})

    response = await ads.create(publication_id)

    assert response.status_code == 409
    body = response.json()
    assert body["code"] == "AD_NOT_ALLOWED"
    assert body["details"]["reason"] == "APPROVAL_NOT_FRESH"
    assert body["details"]["stale_reasons"] == ["POLICY_CHANGED"]
    assert ads.fake.calls == []


async def test_the_study_needs_a_spend_cap_and_must_be_recruiting(
    ads: Ads, connection: AsyncConnection
) -> None:
    publication_id = await ads.published()
    async with owner_session(connection, ads.tenant) as db:
        await db.execute(text("DELETE FROM study_ad_settings"))

    missing = await ads.create(publication_id)
    await ads.settings()
    await ads.close_study()
    closed = await ads.create(publication_id)

    assert missing.status_code == 409
    assert missing.json()["code"] == "AD_NOT_ALLOWED"
    assert missing.json()["details"]["reason"] == "SPEND_CAP_MISSING"
    assert missing.json()["message"] == "Set the study's monthly ad spend cap before advertising."
    assert closed.json()["details"]["reason"] == "STUDY_NOT_RECRUITING"
    assert closed.json()["details"]["recruitment"] == "closed"
    assert ads.fake.calls == []


async def test_an_internal_draft_study_cannot_advertise_until_its_wording_is_approved(
    ads: Ads,
) -> None:
    # NRC-72 option B: a study whose latest snapshot lost its approved claims and disclosures
    # (an imported internal draft) is refused before anything reaches Meta.
    publication_id = await ads.published()
    await ads.add_snapshot(
        2,
        approved_claims=[],
        approved_claim_records=[],
        required_disclosures=[],
        required_disclosure_records=[],
    )

    refused = await ads.create(publication_id)
    calls_while_draft = list(ads.fake.calls)
    await ads.add_snapshot(3)
    allowed = await ads.create(publication_id)

    assert refused.status_code == 409, refused.text
    assert refused.json()["code"] == "AD_NOT_ALLOWED"
    assert refused.json()["details"]["reason"] == "STUDY_NOT_READY"
    assert refused.json()["details"]["missing"] == ["approved_claims", "required_disclosures"]
    assert calls_while_draft == []
    assert allowed.status_code == 201, allowed.text


@pytest.mark.parametrize(
    ("changes", "field"),
    [
        ({"budget_amount": 100}, "budget_amount"),
        ({"budget_amount": 60_000}, "budget_amount"),
        ({"budget_type": "LIFETIME", "budget_amount": 600_000}, "budget_amount"),
        ({"campaign_code": "SPRING-DORAL-01"}, "campaign_code"),
    ],
)
async def test_budgets_out_of_bounds_and_a_code_without_a_link_are_refused(
    ads: Ads, changes: dict[str, Any], field: str
) -> None:
    response = await ads.create(await ads.published(), **changes)

    assert response.status_code == 422, response.text
    assert response.json()["code"] == "AD_INPUT_INVALID"
    assert response.json()["details"]["field"] == field
    assert ads.fake.calls == []


async def test_an_unknown_site_is_refused_with_the_rule(ads: Ads) -> None:
    response = await ads.create(
        await ads.published(),
        audience={"site_key": "tamarac", "radius_miles": 10, "age_min": 21, "age_max": 60},
    )

    assert response.status_code == 409
    assert response.json()["details"] == {
        "reason": "AUDIENCE_NOT_ALLOWED",
        "rule": "SITE_PRESET_UNKNOWN",
        "evidence": {"site_key": "tamarac", "known_site_keys": ["doral"]},
    }


async def test_ages_wider_than_the_studys_pinned_range_are_refused_and_nothing_is_created(
    ads: Ads,
) -> None:
    await ads.change_study_facts({"min_age": 30, "max_age": 50})
    publication_id = await ads.published()

    response = await ads.create(publication_id)

    assert response.status_code == 409
    details = response.json()["details"]
    assert details["reason"] == "AUDIENCE_NOT_ALLOWED"
    assert details["rule"] == "AGE_OUTSIDE_STUDY"
    assert details["evidence"] == {
        "age_min": 18,
        "age_max": 64,
        "study_min_age": 30,
        "study_max_age": 50,
        "allowed_min": 30,
        "allowed_max": 50,
        "meta_min": 18,
        "meta_max": 65,
    }
    assert ads.fake.calls == []
    assert await ads.run_count() == 0

    # The same post, inside the range: the stored run and the ad set carry the requested ages.
    audience = {"site_key": "doral", "radius_miles": 15, "age_min": 30, "age_max": 50}
    created = await ads.create(publication_id, audience=audience)
    assert created.status_code == 201, created.text
    assert (created.json()["audience"]["age_min"], created.json()["audience"]["age_max"]) == (
        30,
        50,
    )


async def test_a_study_without_ages_is_refused_with_its_snapshot(ads: Ads) -> None:
    snapshot_id = await ads.change_study_facts({}, drop=("min_age", "max_age"))

    response = await ads.create(await ads.published())

    assert response.status_code == 409
    details = response.json()["details"]
    assert details["rule"] == "STUDY_AGE_RANGE_MISSING"
    assert details["evidence"] == {
        "study_id": str(ads.scene.world.a.study_id),
        "snapshot_id": snapshot_id,
    }
    assert ads.fake.calls == []
    assert await ads.run_count() == 0


async def test_a_site_that_is_not_one_of_the_studys_sites_is_refused(ads: Ads) -> None:
    await ads.change_study_facts({"sites": ["Miami Bird Rd"]})

    response = await ads.create(await ads.published())

    assert response.status_code == 409
    details = response.json()["details"]
    assert details["rule"] == "SITE_NOT_IN_STUDY"
    assert details["evidence"] == {
        "site_key": "doral",
        "site_label": "Synthetic Staging Site",
        "study_sites": ["Miami Bird Rd"],
    }
    assert ads.fake.calls == []
    assert await ads.run_count() == 0


async def test_copy_that_asks_the_viewers_condition_is_refused_and_nothing_is_created(
    ads: Ads,
) -> None:
    publication_id = await ads.published()
    await ads.change_copy(caption="Do you have high blood pressure? Join a research study.")

    response = await ads.create(publication_id)

    assert response.status_code == 409
    body = response.json()
    assert body["code"] == "AD_NOT_ALLOWED"
    assert body["details"] == {
        "reason": "AD_COPY_NOT_ALLOWED",
        "rule": "AD_COPY_PERSONAL_ATTRIBUTE",
        "evidence": {
            "field": "caption",
            "excerpt": "Do you have high blood pressure",
            "explanation": "Asks or states the viewer's health condition.",
            "policy_rule": "CH-01",
        },
    }
    assert ads.fake.calls == []
    assert await ads.run_count() == 0


async def test_payment_emphasis_in_the_headline_is_refused_with_the_policy_rule(
    ads: Ads,
) -> None:
    publication_id = await ads.published()
    await ads.change_copy(headline="Earn $500 for taking part")

    response = await ads.create(publication_id)

    assert response.status_code == 409
    details = response.json()["details"]
    assert (details["reason"], details["rule"]) == (
        "AD_COPY_NOT_ALLOWED",
        "AD_COPY_PAYMENT_EMPHASIS",
    )
    assert details["evidence"]["field"] == "headline"
    assert details["evidence"]["policy_rule"] == "REC-06"
    assert ads.fake.calls == []
    assert await ads.run_count() == 0


async def test_text_on_the_image_is_checked_like_the_caption(ads: Ads) -> None:
    publication_id = await ads.published()
    await ads.change_copy(image_text="Do you have high blood pressure?")

    response = await ads.create(publication_id)

    assert response.status_code == 409
    details = response.json()["details"]
    assert (details["reason"], details["rule"]) == (
        "AD_COPY_NOT_ALLOWED",
        "AD_COPY_PERSONAL_ATTRIBUTE",
    )
    assert details["evidence"]["field"] == "image_text"
    assert ads.fake.calls == []
    assert await ads.run_count() == 0

    # Payment on the image is refused too, and named as the image's text.
    await ads.change_copy(image_text="$500 for joining")
    paid = await ads.create(publication_id)
    assert paid.json()["details"]["rule"] == "AD_COPY_PAYMENT_EMPHASIS"
    assert paid.json()["details"]["evidence"]["field"] == "image_text"


# api#109 (Vishnu): one refusal, the same stop on create, activate and resume. For activate and
# resume the run exists first and the copy or the study facts change afterwards, which is a run
# made before the rule applied. Built from code points: written out, they are invisible in a diff.
ZERO_WIDTH_SPACE = chr(0x200B)
FULLWIDTH_DOLLAR = chr(0xFF04)
FULLWIDTH_FIVE = chr(0xFF15)


@dataclass(frozen=True, slots=True)
class Refusal:
    change: Callable[[Ads], Any]
    reason: str
    rule: str
    # The copy field the evidence names; None for an audience rule.
    field: str | None


REFUSALS = {
    "personal attribute behind a zero-width space": Refusal(
        lambda ads: ads.change_copy(caption=f"Do you have high blood pre{ZERO_WIDTH_SPACE}ssure?"),
        "AD_COPY_NOT_ALLOWED",
        "AD_COPY_PERSONAL_ATTRIBUTE",
        "caption",
    ),
    "payment in full-width characters": Refusal(
        lambda ads: ads.change_copy(headline=f"Earn {FULLWIDTH_DOLLAR}{FULLWIDTH_FIVE}00 a visit"),
        "AD_COPY_NOT_ALLOWED",
        "AD_COPY_PAYMENT_EMPHASIS",
        "headline",
    ),
    "personal attribute on the image": Refusal(
        lambda ads: ads.change_copy(image_text="Do you have high blood pressure?"),
        "AD_COPY_NOT_ALLOWED",
        "AD_COPY_PERSONAL_ATTRIBUTE",
        "image_text",
    ),
    "ages outside the study": Refusal(
        lambda ads: ads.change_study_facts({"min_age": 30, "max_age": 50}),
        "AUDIENCE_NOT_ALLOWED",
        "AGE_OUTSIDE_STUDY",
        None,
    ),
    "site not in the study": Refusal(
        lambda ads: ads.change_study_facts({"sites": ["Miami Bird Rd"]}),
        "AUDIENCE_NOT_ALLOWED",
        "SITE_NOT_IN_STUDY",
        None,
    ),
}


@pytest.mark.parametrize("action", ["create", "activate", "resume"])
@pytest.mark.parametrize("refusal", list(REFUSALS.values()), ids=list(REFUSALS))
async def test_a_refusal_stops_create_activate_and_resume_the_same_way(
    ads: Ads, action: str, refusal: Refusal
) -> None:
    run: dict[str, Any] | None = None
    if action == "create":
        publication_id = await ads.published()
        await refusal.change(ads)
        sent: list[str] = []
        response = await ads.create(publication_id)
    elif action == "activate":
        run = await ads.paused_run()
        await refusal.change(ads)
        sent = list(ads.fake.calls)
        response = await ads.command(run, "activate", "reviewer-a")
    else:
        active = await ads.active_run()
        paused = await ads.client.post(
            f"{AD_RUNS}/{active['ad_run_id']}/pause", headers=ads.headers("publisher-a")
        )
        assert paused.status_code == 200, paused.text
        run = paused.json()
        await refusal.change(ads)
        sent = list(ads.fake.calls)
        response = await ads.command(run, "resume", "reviewer-a")

    assert response.status_code == 409, response.text
    body = response.json()
    assert body["code"] == "AD_NOT_ALLOWED"
    assert (body["details"]["reason"], body["details"]["rule"]) == (refusal.reason, refusal.rule)
    if refusal.field is not None:
        assert body["details"]["evidence"]["field"] == refusal.field
    # Nothing went to Meta, and nothing stored changed.
    assert ads.fake.calls == sent
    if run is None:
        assert await ads.run_count() == 0
    else:
        assert await ads.read(run["ad_run_id"]) == run
        assert run["state"] == "PAUSED"
        if action == "resume":
            assert ads.fake.status_of(AdStep.CAMPAIGN) == ["PAUSED"]


async def test_activating_a_run_whose_copy_would_no_longer_pass_is_refused(ads: Ads) -> None:
    # A run made before the copy check existed: its approved copy fails today's rules.
    run = await ads.paused_run()
    sent = list(ads.fake.calls)
    await ads.change_copy(caption="Do you have high blood pressure? Join a research study.")

    response = await ads.command(run, "activate", "reviewer-a")

    assert response.status_code == 409
    details = response.json()["details"]
    assert (details["reason"], details["rule"]) == (
        "AD_COPY_NOT_ALLOWED",
        "AD_COPY_PERSONAL_ATTRIBUTE",
    )
    assert ads.fake.calls == sent
    assert (await ads.read(run["ad_run_id"]))["state"] == "PAUSED"


async def test_activating_a_run_with_ages_outside_the_studys_range_is_refused(ads: Ads) -> None:
    # A run made under NRC-52's preset policy, which never looked at the study's ages.
    run = await ads.paused_run()
    sent = list(ads.fake.calls)
    await ads.change_study_facts({"min_age": 30, "max_age": 50})

    response = await ads.command(run, "activate", "reviewer-a")

    assert response.status_code == 409
    details = response.json()["details"]
    assert (details["reason"], details["rule"]) == ("AUDIENCE_NOT_ALLOWED", "AGE_OUTSIDE_STUDY")
    assert ads.fake.calls == sent
    assert (await ads.read(run["ad_run_id"]))["state"] == "PAUSED"


async def test_resuming_a_run_whose_site_is_no_longer_one_of_the_studys_is_refused(
    ads: Ads,
) -> None:
    run = await ads.active_run()
    paused = await ads.client.post(
        f"{AD_RUNS}/{run['ad_run_id']}/pause", headers=ads.headers("publisher-a")
    )
    assert paused.status_code == 200, paused.text
    sent = list(ads.fake.calls)
    await ads.change_study_facts({"sites": ["Miami Bird Rd"]})

    response = await ads.command(paused.json(), "resume", "reviewer-a")

    assert response.status_code == 409
    assert response.json()["details"]["rule"] == "SITE_NOT_IN_STUDY"
    assert ads.fake.calls == sent
    assert ads.fake.status_of(AdStep.CAMPAIGN) == ["PAUSED"]
    assert (await ads.read(run["ad_run_id"]))["state"] == "PAUSED"


async def test_a_stale_approval_is_reported_before_the_copy_is_checked(
    ads: Ads, guard: FakeGuard
) -> None:
    publication_id = await ads.published()
    await ads.change_copy(caption="Do you have high blood pressure?")
    guard.refusal = ApprovalNotFreshError(details={"stale_reasons": ["POLICY_CHANGED"]})

    response = await ads.create(publication_id)

    assert response.json()["details"]["reason"] == "APPROVAL_NOT_FRESH"


async def test_activating_after_the_approval_went_stale_is_refused_and_sends_nothing(
    ads: Ads, guard: FakeGuard
) -> None:
    run = await ads.paused_run()
    sent = list(ads.fake.calls)
    guard.refusal = ApprovalNotFreshError(details={"stale_reasons": ["POLICY_CHANGED"]})

    response = await ads.command(run, "activate", "reviewer-a")

    assert response.status_code == 409
    assert response.json()["details"]["reason"] == "APPROVAL_NOT_FRESH"
    assert response.json()["details"]["stale_reasons"] == ["POLICY_CHANGED"]
    assert ads.fake.calls == sent
    assert (await ads.read(run["ad_run_id"]))["state"] == "PAUSED"


async def test_resuming_after_the_approval_went_stale_is_refused_and_stays_paused(
    ads: Ads, guard: FakeGuard
) -> None:
    run = await ads.active_run()
    paused = await ads.client.post(
        f"{AD_RUNS}/{run['ad_run_id']}/pause", headers=ads.headers("publisher-a")
    )
    assert paused.status_code == 200, paused.text
    sent = list(ads.fake.calls)
    guard.refusal = ApprovalNotFreshError(details={"stale_reasons": ["POLICY_CHANGED"]})

    response = await ads.command(paused.json(), "resume", "reviewer-a")

    assert response.status_code == 409
    assert response.json()["details"]["reason"] == "APPROVAL_NOT_FRESH"
    assert ads.fake.calls == sent
    # The campaign Meta holds is still the paused one: no status call went out.
    assert ads.fake.status_of(AdStep.CAMPAIGN) == ["PAUSED"]
    assert (await ads.read(run["ad_run_id"]))["state"] == "PAUSED"


async def test_a_replayed_create_does_not_run_the_audience_check_again(ads: Ads) -> None:
    publication_id = await ads.published()
    first = await ads.create(publication_id, key="same-key")
    assert first.status_code == 201, first.text
    # A study edit after the first answer must not change what the same key returns.
    await ads.change_study_facts({"min_age": 60, "max_age": 65})

    replay = await ads.create(publication_id, key="same-key")

    assert replay.status_code == 201, replay.text
    assert replay.headers["Idempotent-Replayed"] == "true"
    assert replay.json() == first.json()
    assert ads.fake.calls.count("create_campaign") == 1


async def test_a_budget_that_could_pass_the_monthly_cap_is_refused(ads: Ads) -> None:
    # $20/day for 7 days could reach (7 + 1) x 2000 x 1.25 = 20,000 cents in one month.
    await ads.settings(cap=19_999)
    refused = await ads.create(await ads.published())

    assert refused.status_code == 409
    details = refused.json()["details"]
    assert refused.json()["code"] == "SPEND_CAP_EXCEEDED"
    assert details["cap"] == 19_999
    assert details["committed"] == 0
    assert details["currency"] == "USD"
    assert details["committed"] + details["requested"] > details["cap"]
    assert ads.fake.calls == []


# ---- Activate, pause, resume


async def test_activation_needs_a_second_person_with_approval_decide(ads: Ads) -> None:
    run = await ads.paused_run()

    by_publisher = await ads.command(run, "activate", "publisher-a")
    lead_run_publication = await ads.published()
    lead_created = await ads.client.post(
        AD_RUNS,
        headers=ads.headers("lead-a", **{"Idempotency-Key": uuid4().hex}),
        json=ads.body(lead_run_publication, budget_amount=1000),
    )
    assert lead_created.status_code == 201, lead_created.text
    by_creator = await ads.command(lead_created.json(), "activate", "lead-a")
    no_if_match = await ads.client.post(
        f"{AD_RUNS}/{run['ad_run_id']}/activate", headers=ads.headers("reviewer-a")
    )
    activated = await ads.command(run, "activate", "reviewer-a")

    assert by_publisher.status_code == 403
    assert by_creator.status_code == 403
    assert by_creator.json()["code"] == "SECOND_PERSON_REQUIRED"
    assert no_if_match.status_code == 428
    assert activated.status_code == 200, activated.text
    body = activated.json()
    assert body["state"] == "ACTIVE"
    assert body["activated_by"] == "reviewer-a"
    assert body["activated_at"] is not None
    assert ads.fake.status_of(AdStep.CAMPAIGN).count("ACTIVE") == 1
    events = await ads.events(run["ad_run_id"])
    assert events[-1]["action"] == "ACTIVATED"
    assert events[-1]["actor"] == "reviewer-a"
    assert events[-1]["details"]["created_by"] == "publisher-a"


async def test_pause_and_resume_are_audited_and_resume_needs_a_second_person(ads: Ads) -> None:
    run = await ads.active_run()

    paused = await ads.client.post(
        f"{AD_RUNS}/{run['ad_run_id']}/pause", headers=ads.headers("publisher-a")
    )
    assert paused.status_code == 200, paused.text
    by_creator = await ads.command(paused.json(), "resume", "publisher-a")
    resumed = await ads.command(paused.json(), "resume", "reviewer-a")

    assert paused.json()["state"] == "PAUSED"
    assert paused.json()["pause_reason"] == "MANUAL"
    assert paused.json()["paused_by"] == "publisher-a"
    assert by_creator.status_code == 403
    assert resumed.status_code == 200, resumed.text
    assert resumed.json()["state"] == "ACTIVE"
    assert ads.fake.status_of(AdStep.CAMPAIGN) == ["ACTIVE"]
    assert _actions(await ads.events(run["ad_run_id"]))[-3:] == [
        "ACTIVATED",
        "PAUSED",
        "ACTIVATED",
    ]


async def test_a_pause_meta_refuses_keeps_the_ad_active_and_says_so(ads: Ads) -> None:
    run = await ads.active_run()
    ads.fake.errors["set_status:PAUSED"] = [MetaAdsError("Invalid parameter", code=100)]

    response = await ads.client.post(f"{AD_RUNS}/{run['ad_run_id']}/pause", headers=ads.headers())
    after = await ads.read(run["ad_run_id"])

    assert response.status_code == 502
    assert response.json()["code"] == "META_REFUSED"
    assert after["state"] == "ACTIVE"
    assert after["state_code"] == "META_REFUSED"
    assert after["pending_operation"] is None


# ---- Budget change


async def test_a_budget_change_waits_for_a_second_person_and_respects_the_cap(ads: Ads) -> None:
    run = await ads.active_run()

    requested = await ads.command(run, "budget-change", "publisher-a", {"budget_amount": 3000})
    assert requested.status_code == 200, requested.text
    assert requested.json()["pending_budget"]["budget_amount"] == 3000
    assert ads.fake.calls.count("set_budget") == 0
    by_publisher = await ads.command(requested.json(), "budget-change/approve", "publisher-a")
    approved = await ads.command(requested.json(), "budget-change/approve", "reviewer-a")
    over_cap = await ads.command(
        approved.json(), "budget-change", "publisher-a", {"budget_amount": 20_000}
    )

    assert by_publisher.status_code == 403
    assert approved.status_code == 200, approved.text
    assert approved.json()["budget_amount"] == 3000
    assert approved.json()["pending_budget"] is None
    ad_set = next(item for item in ads.fake.objects.values() if item.step is AdStep.AD_SET)
    assert ad_set.daily_budget == 3000
    assert over_cap.status_code == 409
    assert over_cap.json()["code"] == "SPEND_CAP_EXCEEDED"
    changed = [e for e in await ads.events(run["ad_run_id"]) if e["action"] == "BUDGET_CHANGED"]
    assert changed[0]["details"]["from"] == 2000
    assert changed[0]["details"]["to"] == 3000
    assert changed[0]["details"]["requested_by"] == "publisher-a"
    assert changed[0]["actor"] == "reviewer-a"


async def test_the_requester_cannot_approve_their_own_budget_change(ads: Ads) -> None:
    created = await ads.client.post(
        AD_RUNS,
        headers=ads.headers("lead-a", **{"Idempotency-Key": uuid4().hex}),
        json=ads.body(await ads.published()),
    )
    run = created.json()
    requested = await ads.command(run, "budget-change", "lead-a", {"budget_amount": 2500})

    own = await ads.command(requested.json(), "budget-change/approve", "lead-a")
    rejected = await ads.command(requested.json(), "budget-change/reject", "reviewer-a")

    assert own.status_code == 403
    assert own.json()["code"] == "SECOND_PERSON_REQUIRED"
    assert rejected.status_code == 200
    assert rejected.json()["pending_budget"] is None
    assert rejected.json()["budget_amount"] == 2000


# ---- One-person mode (NRC-65)


async def _own_run(ads: Ads, sub: str) -> dict[str, Any]:
    created = await ads.client.post(
        AD_RUNS,
        headers=ads.headers(sub, **{"Idempotency-Key": uuid4().hex}),
        json=ads.body(await ads.published()),
    )
    assert created.status_code == 201, created.text
    body: dict[str, Any] = created.json()
    return body


async def test_one_person_mode_lets_one_login_run_its_own_ad_end_to_end(ads: Ads) -> None:
    await set_one_person_mode(ads.scene.connection, ads.tenant)
    run = await _own_run(ads, "solo-a")

    activated = await ads.command(run, "activate", "solo-a")
    assert activated.status_code == 200, activated.text
    paused = await ads.client.post(
        f"{AD_RUNS}/{run['ad_run_id']}/pause", headers=ads.headers("solo-a")
    )
    assert paused.status_code == 200, paused.text
    resumed = await ads.command(paused.json(), "resume", "solo-a")
    assert resumed.status_code == 200, resumed.text
    requested = await ads.command(
        resumed.json(), "budget-change", "solo-a", {"budget_amount": 2500}
    )
    assert requested.status_code == 200, requested.text
    approved = await ads.command(requested.json(), "budget-change/approve", "solo-a")

    assert approved.status_code == 200, approved.text
    assert approved.json()["budget_amount"] == 2500
    assert activated.json()["activated_by"] == "solo-a"
    events = await ads.events(run["ad_run_id"])
    activations = [e for e in events if e["action"] == "ACTIVATED"]
    assert [(e["actor"], e["details"]["created_by"]) for e in activations] == [
        ("solo-a", "solo-a"),
        ("solo-a", "solo-a"),
    ]
    assert [e["details"]["one_person_mode"] for e in activations] == [True, True]
    (changed,) = [e for e in events if e["action"] == "BUDGET_CHANGED"]
    assert changed["details"]["requested_by"] == changed["details"]["approved_by"] == "solo-a"
    assert changed["details"]["one_person_mode"] is True


async def test_one_person_mode_still_needs_a_second_person_for_fewer_roles(ads: Ads) -> None:
    await set_one_person_mode(ads.scene.connection, ads.tenant)
    lead_run = await _own_run(ads, "lead-a")
    run = await ads.paused_run()

    own = await ads.command(lead_run, "activate", "lead-a")
    by_second = await ads.command(run, "activate", "reviewer-a")

    assert own.status_code == 403
    assert own.json()["code"] == "SECOND_PERSON_REQUIRED"
    assert by_second.status_code == 200, by_second.text
    activation = (await ads.events(run["ad_run_id"]))[-1]
    assert activation["action"] == "ACTIVATED"
    assert "one_person_mode" not in activation["details"]


async def test_without_one_person_mode_every_role_still_needs_a_second_person(
    ads: Ads,
) -> None:
    run = await _own_run(ads, "solo-a")
    requested = await ads.command(run, "budget-change", "solo-a", {"budget_amount": 2500})

    own_activation = await ads.command(run, "activate", "solo-a")
    own_budget = await ads.command(requested.json(), "budget-change/approve", "solo-a")

    assert own_activation.status_code == 403
    assert own_activation.json()["code"] == "SECOND_PERSON_REQUIRED"
    assert own_budget.status_code == 403
    assert own_budget.json()["code"] == "SECOND_PERSON_REQUIRED"


# ---- Emergency stop and auto-pause


async def test_the_emergency_stop_pauses_every_ad_and_blocks_activation(ads: Ads) -> None:
    active = await ads.active_run()
    waiting = await ads.paused_run()

    stopped = await ads.client.post(
        f"{API}/ad-controls/stop",
        headers=ads.headers("admin-a"),
        json={"reason": "Sponsor asked to halt all recruitment ads"},
    )
    activate = await ads.command(waiting, "activate", "reviewer-a")
    lifted = await ads.client.post(f"{API}/ad-controls/lift", headers=ads.headers("publisher-a"))
    after = await ads.read(active["ad_run_id"])

    assert stopped.status_code == 200, stopped.text
    body = stopped.json()
    assert body["stopped"] is True
    assert body["changed_by"] == "admin-a"
    assert body["pause_results"] == [
        {"ad_run_id": active["ad_run_id"], "paused": True, "error_code": None}
    ]
    assert activate.status_code == 409
    assert activate.json()["code"] == "ADS_STOPPED"
    assert lifted.json()["stopped"] is False
    # Lifting resumes nothing.
    assert after["state"] == "PAUSED"
    assert after["pause_reason"] == "EMERGENCY_STOP"
    assert ads.fake.status_of(AdStep.CAMPAIGN) == ["PAUSED", "PAUSED"]


@pytest.mark.parametrize("ads_mode", ["simulator"])
async def test_the_staging_rehearsal_on_the_simulator_is_labelled_simulated_end_to_end(
    ads: Ads, connection: AsyncConnection
) -> None:
    # The whole rehearsal in one process, as on staging's one API replica: create paused,
    # activate, pause, budget change, resume, stop-all. Nothing reaches Meta, and every run and
    # every audit row of a run says simulated.
    run = await ads.paused_run()
    activated = await ads.command(run, "activate", "reviewer-a")
    assert activated.status_code == 200, activated.text
    paused = await ads.command(activated.json(), "pause", "publisher-a")
    assert paused.status_code == 200, paused.text
    requested = await ads.command(
        paused.json(), "budget-change", "publisher-a", {"budget_amount": 3000}
    )
    assert requested.status_code == 200, requested.text
    approved = await ads.command(requested.json(), "budget-change/approve", "reviewer-a")
    assert approved.status_code == 200, approved.text
    resumed = await ads.command(approved.json(), "resume", "reviewer-a")
    assert resumed.status_code == 200, resumed.text
    stopped = await ads.client.post(
        f"{API}/ad-controls/stop",
        headers=ads.headers("admin-a"),
        json={"reason": "Staging rehearsal of the stop-all"},
    )

    assert stopped.status_code == 200, stopped.text
    assert stopped.json()["ads_mode"] == "simulator"
    assert stopped.json()["pause_results"] == [
        {"ad_run_id": run["ad_run_id"], "paused": True, "error_code": None}
    ]
    final = await ads.read(run["ad_run_id"])
    assert (final["state"], final["pause_reason"], final["budget_amount"]) == (
        "PAUSED",
        "EMERGENCY_STOP",
        3000,
    )
    # Every answer about the run said simulated, and so does every stored run.
    for body in (run, activated.json(), paused.json(), approved.json(), resumed.json(), final):
        assert body["simulated"] is True
    async with owner_session(connection, ads.tenant) as db:
        stored = (await db.scalars(select(AdRun.simulated))).all()
        rows = (await db.execute(select(AdRunEvent.action, AdRunEvent.details))).all()
    assert stored == [True]
    events = await ads.events(run["ad_run_id"])
    assert _actions(events) == [
        "CREATE_REQUESTED",
        *["META_OBJECT_CREATED"] * 4,
        "CREATED_PAUSED",
        "ACTIVATED",
        "PAUSED",
        "BUDGET_CHANGE_REQUESTED",
        "BUDGET_CHANGED",
        "ACTIVATED",
        "PAUSED",
    ]
    assert all(event["details"]["simulated"] is True for event in events)
    # The audit's only rows without a run are the tenant's own controls (settings, stop).
    assert {action for action, details in rows if "simulated" not in details} <= {
        "STUDY_AD_SETTINGS_CHANGED",
        "EMERGENCY_STOP",
    }
    # The simulator holds the objects: one of each, paused by the stop, at the new budget.
    assert isinstance(ads.fake, LabelledSimulator)
    assert ads.fake.status_of(AdStep.CAMPAIGN) == ["PAUSED"]
    ad_set = next(item for item in ads.fake.objects.values() if item.step is AdStep.AD_SET)
    assert ad_set.daily_budget == 3000


async def test_the_worker_pauses_ads_of_a_study_that_stopped_recruiting(
    ads: Ads, connection: AsyncConnection, runtime: ad_runs.AdsRuntime
) -> None:
    run = await ads.active_run()
    await ads.close_study()

    paused = await ad_runs.pause_due_runs(worker_sessions(connection), runtime)
    again = await ad_runs.pause_due_runs(worker_sessions(connection), runtime)

    assert (paused, again) == (1, 0)
    after = await ads.read(run["ad_run_id"])
    assert after["state"] == "PAUSED"
    assert after["pause_reason"] == "RECRUITMENT_ENDED"
    assert after["paused_by"] is None
    event = (await ads.events(run["ad_run_id"]))[-1]
    assert (event["action"], event["actor"]) == ("PAUSED", None)
    assert ads.fake.status_of(AdStep.CAMPAIGN) == ["PAUSED"]


# ---- Never twice on Meta


async def test_a_lost_create_answer_is_found_by_name_never_created_twice(ads: Ads) -> None:
    ads.fake.lose_answer.add("create_campaign")

    response = await ads.create(await ads.published())
    run = response.json()
    too_soon = await ads.client.post(
        f"{AD_RUNS}/{run['ad_run_id']}/reconcile", headers=ads.headers()
    )
    ads.clock.now += timedelta(minutes=5)
    reconciled = await ads.client.post(
        f"{AD_RUNS}/{run['ad_run_id']}/reconcile", headers=ads.headers()
    )

    assert response.status_code == 201
    assert run["state"] == "UNKNOWN"
    assert run["state_code"] == "OUTCOME_UNKNOWN"
    assert run["pending_step"] == "CAMPAIGN"
    assert too_soon.status_code == 409
    assert reconciled.status_code == 200, reconciled.text
    assert reconciled.json()["state"] == "PAUSED"
    assert ads.fake.count(AdStep.CAMPAIGN) == 1
    assert ads.fake.calls.count("create_campaign") == 1
    reconcile_event = next(
        e for e in await ads.events(run["ad_run_id"]) if e["action"] == "RECONCILED"
    )
    assert reconcile_event["details"]["found_meta_id"] == reconciled.json()["meta"]["campaign_id"]


async def test_a_lost_request_that_never_reached_meta_is_created_after_the_lookup(
    ads: Ads,
) -> None:
    ads.fake.errors["create_ad"] = [MetaAdsError("Meta answer lost", maybe_applied=True)]

    run = (await ads.create(await ads.published())).json()
    ads.clock.now += timedelta(minutes=5)
    reconciled = await ads.client.post(
        f"{AD_RUNS}/{run['ad_run_id']}/reconcile", headers=ads.headers()
    )

    assert run["state"] == "UNKNOWN"
    assert reconciled.json()["state"] == "PAUSED"
    assert ads.fake.count(AdStep.AD) == 1
    assert ads.fake.count(AdStep.CAMPAIGN) == 1


async def test_a_refused_step_fails_and_retry_continues_without_recreating(ads: Ads) -> None:
    ads.fake.errors["create_ad_set"] = [
        MetaAdsError("User request limit reached", code=17, subcode=2446079)
    ]

    failed = (await ads.create(await ads.published())).json()
    retried = await ads.command(failed, "retry", "publisher-a")

    assert failed["state"] == "FAILED"
    assert failed["state_code"] == "META_RATE_LIMITED"
    assert failed["meta"]["campaign_id"] is not None
    assert failed["meta"]["ad_set_id"] is None
    assert retried.status_code == 200, retried.text
    assert retried.json()["state"] == "PAUSED"
    assert ads.fake.count(AdStep.CAMPAIGN) == 1
    assert ads.fake.count(AdStep.AD_SET) == 1


async def test_a_crash_after_the_claim_is_reconciled_by_lookup(
    ads: Ads, connection: AsyncConnection
) -> None:
    # As if the process died after committing the claim and after Meta created the campaign.
    run = (await ads.create(await ads.published())).json()
    async with owner_session(connection, ads.tenant) as db:
        stored = await db.get(AdRun, UUID(run["ad_run_id"]))
        assert stored is not None
        stored.state = AdRunState.CREATING
        stored.meta_ad_id = None
        stored.pending_operation = AdOperation.CREATE
        stored.pending_step = AdStep.AD
        stored.pending_since = ads.clock.now

    early = await ads.client.post(f"{AD_RUNS}/{run['ad_run_id']}/reconcile", headers=ads.headers())
    ads.clock.now += timedelta(minutes=5)
    late = await ads.client.post(f"{AD_RUNS}/{run['ad_run_id']}/reconcile", headers=ads.headers())

    assert early.status_code == 409
    assert late.status_code == 200, late.text
    assert late.json()["state"] == "PAUSED"
    assert late.json()["meta"]["ad_id"] == run["meta"]["ad_id"]
    assert ads.fake.count(AdStep.AD) == 1


async def test_an_unconfirmed_activation_is_settled_from_the_campaign_status(ads: Ads) -> None:
    run = await ads.paused_run()
    ads.fake.lose_answer.add("set_status:ACTIVE")

    unknown = await ads.command(run, "activate", "reviewer-a")
    ads.clock.now += timedelta(minutes=5)
    reconciled = await ads.client.post(
        f"{AD_RUNS}/{run['ad_run_id']}/reconcile", headers=ads.headers()
    )

    assert unknown.status_code == 200
    assert unknown.json()["state"] == "UNKNOWN"
    assert unknown.json()["state_code"] == "ACTIVATION_UNCONFIRMED"
    # Only the ad (the first object) went ACTIVE: the campaign, the switch, stayed PAUSED.
    assert reconciled.json()["state"] == "PAUSED"
    assert reconciled.json()["activated_by"] is None


async def test_a_pause_during_an_activation_wins(
    ads: Ads, runtime: ad_runs.AdsRuntime, connection: AsyncConnection
) -> None:
    run = await ads.paused_run()
    sessions = worker_sessions(connection)

    async def pause_meanwhile(*_: object) -> None:
        async with sessions() as db:
            await bind_tenant(db, ads.tenant)
            await ad_runs.pause_run(
                db,
                runtime,
                ads.tenant,
                UUID(run["ad_run_id"]),
                actor=None,
                reason=PauseReason.EMERGENCY_STOP,
            )

    original = ads.fake.set_status
    calls = 0

    async def racing(token: SecretStr, object_id: str, status: MetaStatus) -> None:
        nonlocal calls
        calls += 1
        await original(token, object_id, status)
        if calls == 3:  # the campaign went ACTIVE; a stop lands before the API records it
            await pause_meanwhile()

    ads.fake.set_status = racing  # type: ignore[method-assign]  # inject the race

    response = await ads.command(run, "activate", "reviewer-a")

    assert response.status_code == 409
    after = await ads.read(run["ad_run_id"])
    assert after["state"] == "PAUSED"
    assert after["pause_reason"] == "EMERGENCY_STOP"
    assert ads.fake.status_of(AdStep.CAMPAIGN) == ["PAUSED"]


def _timeout() -> MetaAdsError:
    return MetaAdsError("Meta answer lost (ReadTimeout)", maybe_applied=True)


def _late_activation(
    ads: Ads,
    runtime: ad_runs.AdsRuntime,
    connection: AsyncConnection,
    run_id: str,
    *,
    confirm: bool,
    answer: MetaAdsError | None = None,
) -> None:
    # A person pauses once the ad and ad set are ACTIVE but before the campaign is, so the
    # campaign goes ACTIVE after the pause. confirm=False: Meta answers the re-pause with
    # answer, a timeout by default.
    sessions = worker_sessions(connection)
    original = ads.fake.set_status
    calls = 0

    async def racing(token: SecretStr, object_id: str, status: MetaStatus) -> None:
        nonlocal calls
        calls += 1
        if calls == 3:
            async with sessions() as db:
                await bind_tenant(db, ads.tenant)
                await ad_runs.pause_run(
                    db,
                    runtime,
                    ads.tenant,
                    UUID(run_id),
                    actor="publisher-a",
                    reason=PauseReason.MANUAL,
                )
            if not confirm:
                ads.fake.errors["set_status:PAUSED"] = [answer or _timeout()]
        await original(token, object_id, status)

    ads.fake.set_status = racing  # type: ignore[method-assign]  # inject the race


def _pauses(ads: Ads) -> int:
    return ads.fake.calls.count("set_status:PAUSED")


async def test_an_unconfirmed_re_pause_after_a_late_activation_is_retried_until_meta_confirms(
    ads: Ads, runtime: ad_runs.AdsRuntime, connection: AsyncConnection
) -> None:
    run = await ads.paused_run()
    _late_activation(ads, runtime, connection, run["ad_run_id"], confirm=False)
    sessions = worker_sessions(connection)

    response = await ads.command(run, "activate", "reviewer-a")
    pending = await ads.read(run["ad_run_id"])
    live_on_meta = ads.fake.status_of(AdStep.CAMPAIGN)
    sent = _pauses(ads)
    # Within ADS_IN_FLIGHT_GRACE_SECONDS the worker leaves the claim alone.
    too_soon = await ad_runs.pause_due_runs(sessions, runtime)
    sent_too_soon = _pauses(ads)
    ads.clock.now += timedelta(minutes=5)
    ads.fake.errors["set_status:PAUSED"] = [_timeout()]
    lost_again = await ad_runs.pause_due_runs(sessions, runtime)
    still_pending = await ads.read(run["ad_run_id"])
    ads.clock.now += timedelta(minutes=5)
    confirmed = await ad_runs.pause_due_runs(sessions, runtime)
    duplicate = await ad_runs.pause_due_runs(sessions, runtime)
    after = await ads.read(run["ad_run_id"])
    events = await ads.events(run["ad_run_id"])

    assert response.status_code == 409
    assert response.json()["details"]["state"] == "UNKNOWN"
    assert response.json()["details"]["state_code"] == "PAUSE_UNCONFIRMED"
    # Not PAUSED: the campaign went ACTIVE after the pause and Meta did not confirm the re-pause.
    assert live_on_meta == ["ACTIVE"]
    assert pending["state"] == "UNKNOWN"
    assert pending["state_code"] == "PAUSE_UNCONFIRMED"
    assert "may still be spending" in pending["state_message"]
    assert pending["pending_operation"] == "PAUSE"
    assert (too_soon, sent_too_soon) == (0, sent)
    assert lost_again == 0
    assert (still_pending["state"], still_pending["state_code"]) == ("UNKNOWN", "PAUSE_UNCONFIRMED")
    assert (confirmed, duplicate) == (1, 0)
    assert _pauses(ads) == sent + 2
    assert after["state"] == "PAUSED"
    assert after["state_code"] is None
    assert after["pending_operation"] is None
    assert after["pause_reason"] == "MANUAL"
    assert after["paused_by"] == "publisher-a"
    assert after["activated_by"] is None
    assert ads.fake.status_of(AdStep.CAMPAIGN) == ["PAUSED"]
    held = next(e for e in events if e["details"].get("cause") == "LATE_ACTIVATION")
    assert (held["action"], held["actor"]) == ("OUTCOME_UNKNOWN", "reviewer-a")
    assert held["details"]["code"] == "PAUSE_UNCONFIRMED"
    assert (events[-1]["action"], events[-1]["actor"]) == ("PAUSED", None)
    assert events[-1]["details"]["confirmed_after"] == "PAUSE_UNCONFIRMED"
    assert "ACTIVATED" not in _actions(events)


@pytest.mark.parametrize(
    ("refusal", "hint"),
    [
        (MetaAdsError("(#100) Invalid parameter", code=100), "Pause the campaign in Meta Ads"),
        (MetaAdsError("Error validating access token", code=190), "Reconnect the ad account"),
    ],
)
async def test_a_refused_re_pause_after_a_late_activation_stays_visible_for_an_operator(
    ads: Ads,
    runtime: ad_runs.AdsRuntime,
    connection: AsyncConnection,
    refusal: MetaAdsError,
    hint: str,
) -> None:
    run = await ads.paused_run()
    _late_activation(ads, runtime, connection, run["ad_run_id"], confirm=False, answer=refusal)
    sessions = worker_sessions(connection)

    response = await ads.command(run, "activate", "reviewer-a")
    held = await ads.read(run["ad_run_id"])
    sent = _pauses(ads)
    ads.clock.now += timedelta(minutes=5)
    swept = await ad_runs.pause_due_runs(sessions, runtime)
    sent_by_sweep = _pauses(ads)
    still_held = await ads.read(run["ad_run_id"])
    live_on_meta = ads.fake.status_of(AdStep.CAMPAIGN)
    # The operator pauses it in Ads Manager, then presses Pause again here.
    paused = await ads.client.post(f"{AD_RUNS}/{run['ad_run_id']}/pause", headers=ads.headers())
    events = await ads.events(run["ad_run_id"])

    assert response.status_code == 409
    assert response.json()["details"]["state_code"] == "PAUSE_REFUSED"
    assert (held["state"], held["state_code"]) == ("UNKNOWN", "PAUSE_REFUSED")
    assert held["may_be_spending"] is True
    assert held["operator_action"] == "PAUSE_IN_ADS_MANAGER"
    assert held["pending_operation"] is None
    assert "may still be spending" in held["state_message"]
    assert hint in held["state_message"]
    assert str(refusal) in held["state_message"]
    # A definitive refusal is not retried by the worker; it waits for a person.
    assert (swept, sent_by_sweep) == (0, sent)
    assert still_held == held
    assert live_on_meta == ["ACTIVE"]
    assert paused.status_code == 200, paused.text
    assert paused.json()["state"] == "PAUSED"
    assert paused.json()["may_be_spending"] is False
    assert paused.json()["operator_action"] is None
    refused = next(e for e in events if e["action"] == "META_REFUSED")
    assert refused["details"]["cause"] == "LATE_ACTIVATION"
    assert refused["details"]["code"] == "PAUSE_REFUSED"
    assert refused["details"]["meta_code"] == refusal.code
    assert refused["details"]["operator_action"] == "PAUSE_IN_ADS_MANAGER"
    assert events[-1]["action"] == "PAUSED"
    assert events[-1]["details"]["confirmed_after"] == "PAUSE_REFUSED"


async def test_an_unconfirmed_stop_is_retried_through_throttling_and_outages_until_refused(
    ads: Ads, runtime: ad_runs.AdsRuntime, connection: AsyncConnection
) -> None:
    run = await ads.paused_run()
    throttled = MetaAdsError("User request limit reached", code=17)
    _late_activation(ads, runtime, connection, run["ad_run_id"], confirm=False, answer=throttled)
    sessions = worker_sessions(connection)
    retryable = [
        MetaAdsError("Service temporarily unavailable", code=2),
        MetaAdsError("Meta not reachable (ConnectTimeout)"),
        MetaAdsError("Application request limit reached", code=4),
    ]

    response = await ads.command(run, "activate", "reviewer-a")
    first = await ads.read(run["ad_run_id"])
    retried = []
    for answer in retryable:
        ads.clock.now += timedelta(minutes=5)
        ads.fake.errors["set_status:PAUSED"] = [answer]
        swept = await ad_runs.pause_due_runs(sessions, runtime)
        retried.append((swept, await ads.read(run["ad_run_id"])))
    sent = _pauses(ads)
    ads.clock.now += timedelta(minutes=5)
    ads.fake.errors["set_status:PAUSED"] = [MetaAdsError("(#200) Permissions error", code=200)]
    refused_sweep = await ad_runs.pause_due_runs(sessions, runtime)
    refused = await ads.read(run["ad_run_id"])
    ads.clock.now += timedelta(minutes=5)
    after_refusal = await ad_runs.pause_due_runs(sessions, runtime)
    sent_after_refusal = _pauses(ads)

    assert response.status_code == 409
    assert response.json()["details"]["state_code"] == "PAUSE_UNCONFIRMED"
    assert (first["state"], first["state_code"]) == ("UNKNOWN", "PAUSE_UNCONFIRMED")
    assert first["pending_operation"] == "PAUSE"
    for swept, current in retried:
        assert swept == 0
        assert (current["state"], current["state_code"]) == ("UNKNOWN", "PAUSE_UNCONFIRMED")
        assert current["pending_operation"] == "PAUSE"
        assert current["may_be_spending"] is True
        assert current["operator_action"] is None
        assert "may still be spending" in current["state_message"]
    assert refused_sweep == 0
    assert (refused["state"], refused["state_code"]) == ("UNKNOWN", "PAUSE_REFUSED")
    assert refused["pending_operation"] is None
    assert refused["may_be_spending"] is True
    assert refused["operator_action"] == "PAUSE_IN_ADS_MANAGER"
    assert "Permissions error" in refused["state_message"]
    assert (after_refusal, sent_after_refusal) == (0, sent + 1)
    assert ads.fake.status_of(AdStep.CAMPAIGN) == ["ACTIVE"]


@pytest.mark.parametrize("ended", ["emergency_stop", "recruitment_ended"])
async def test_an_active_run_whose_sweep_stop_meta_refuses_waits_for_the_operator(
    ads: Ads, runtime: ad_runs.AdsRuntime, connection: AsyncConnection, ended: str
) -> None:
    # A delivering run: the sweep's stop is refused for good, so the run turns UNKNOWN with
    # PAUSE_REFUSED and later sweeps leave it to the operator instead of resending every time.
    refusal = MetaAdsError("(#200) Permissions error", code=200)
    run = await ads.active_run()
    # One refusal per stop sent: the stop-all and the first sweep, or only the first sweep.
    ads.fake.errors["set_status:PAUSED"] = [refusal] * (2 if ended == "emergency_stop" else 1)
    if ended == "emergency_stop":
        stopped = await ads.client.post(
            f"{API}/ad-controls/stop",
            headers=ads.headers("admin-a"),
            json={"reason": "Sponsor asked to halt all recruitment ads"},
        )
        assert stopped.status_code == 200, stopped.text
    else:
        await ads.close_study()
    swept = []
    for _ in range(3):
        ads.clock.now += timedelta(minutes=5)
        swept.append(await ad_runs.pause_due_runs(worker_sessions(connection), runtime))
    sent_by_sweeps = _pauses(ads)
    held = await ads.read(run["ad_run_id"])
    paused = await ads.client.post(f"{AD_RUNS}/{run['ad_run_id']}/pause", headers=ads.headers())

    assert swept == [0, 0, 0]
    # The stop-all sends once and the first sweep once; a closed study only the sweep.
    assert sent_by_sweeps == (2 if ended == "emergency_stop" else 1)
    assert (held["state"], held["state_code"]) == ("UNKNOWN", "PAUSE_REFUSED")
    assert held["may_be_spending"] is True
    assert held["operator_action"] == "PAUSE_IN_ADS_MANAGER"
    assert "Permissions error" in held["state_message"]
    assert paused.status_code == 200, paused.text
    assert paused.json()["state"] == "PAUSED"


@pytest.mark.parametrize("ended", ["emergency_stop", "recruitment_ended"])
async def test_a_refused_stop_is_not_sent_again_by_the_sweep_when_ads_must_stop(
    ads: Ads, runtime: ad_runs.AdsRuntime, connection: AsyncConnection, ended: str
) -> None:
    # The stop-all and ended-recruitment arms select runs that may still deliver. A stop Meta
    # refused for good waits for a person there too; only their Pause sends it again.
    refusal = MetaAdsError("(#200) Permissions error", code=200)
    run = await ads.paused_run()
    _late_activation(ads, runtime, connection, run["ad_run_id"], confirm=False, answer=refusal)
    await ads.command(run, "activate", "reviewer-a")
    if ended == "emergency_stop":
        ads.fake.errors["set_status:PAUSED"] = [refusal]
        stopped = await ads.client.post(
            f"{API}/ad-controls/stop",
            headers=ads.headers("admin-a"),
            json={"reason": "Sponsor asked to halt all recruitment ads"},
        )
        assert stopped.status_code == 200, stopped.text
    else:
        await ads.close_study()
    held = await ads.read(run["ad_run_id"])
    sent = _pauses(ads)

    swept = []
    for _ in range(2):
        ads.clock.now += timedelta(minutes=5)
        swept.append(await ad_runs.pause_due_runs(worker_sessions(connection), runtime))
    sent_by_sweeps = _pauses(ads)
    still_held = await ads.read(run["ad_run_id"])
    paused = await ads.client.post(f"{AD_RUNS}/{run['ad_run_id']}/pause", headers=ads.headers())

    assert (held["state"], held["state_code"]) == ("UNKNOWN", "PAUSE_REFUSED")
    assert (swept, sent_by_sweeps) == ([0, 0], sent)
    assert still_held == held
    assert paused.status_code == 200, paused.text
    assert paused.json()["state"] == "PAUSED"
    assert _pauses(ads) == sent + 1
    assert ads.fake.status_of(AdStep.CAMPAIGN) == ["PAUSED"]


async def test_a_confirmed_re_pause_after_a_late_activation_stays_paused(
    ads: Ads, runtime: ad_runs.AdsRuntime, connection: AsyncConnection
) -> None:
    run = await ads.paused_run()
    _late_activation(ads, runtime, connection, run["ad_run_id"], confirm=True)

    response = await ads.command(run, "activate", "reviewer-a")
    after = await ads.read(run["ad_run_id"])
    swept = await ad_runs.pause_due_runs(worker_sessions(connection), runtime)

    assert response.status_code == 409
    assert response.json()["details"]["state"] == "PAUSED"
    assert after["state"] == "PAUSED"
    assert after["state_code"] is None
    assert after["pending_operation"] is None
    assert after["pause_reason"] == "MANUAL"
    assert swept == 0
    assert ads.fake.status_of(AdStep.CAMPAIGN) == ["PAUSED"]


async def test_the_emergency_stop_settles_an_unconfirmed_re_pause(
    ads: Ads, runtime: ad_runs.AdsRuntime, connection: AsyncConnection
) -> None:
    run = await ads.paused_run()
    _late_activation(ads, runtime, connection, run["ad_run_id"], confirm=False)
    await ads.command(run, "activate", "reviewer-a")

    stopped = await ads.client.post(
        f"{API}/ad-controls/stop",
        headers=ads.headers("admin-a"),
        json={"reason": "Sponsor asked to halt all recruitment ads"},
    )
    sent = _pauses(ads)
    ads.clock.now += timedelta(minutes=5)
    swept = await ad_runs.pause_due_runs(worker_sessions(connection), runtime)
    after = await ads.read(run["ad_run_id"])

    assert stopped.status_code == 200, stopped.text
    assert stopped.json()["pause_results"] == [
        {"ad_run_id": run["ad_run_id"], "paused": True, "error_code": None}
    ]
    assert after["state"] == "PAUSED"
    assert after["pause_reason"] == "EMERGENCY_STOP"
    assert (swept, _pauses(ads)) == (0, sent)
    assert ads.fake.status_of(AdStep.CAMPAIGN) == ["PAUSED"]


# ---- Settings, modes, isolation


async def test_study_ad_settings_need_an_admin_and_if_match_to_change(ads: Ads) -> None:
    url = f"{API}/studies/{ads.scene.world.a.study_id}/ad-settings"
    body = {"irb_number": "IRB-2026-0999", "monthly_spend_cap": 50_000, "currency": "USD"}

    by_publisher = await ads.client.put(url, headers=ads.headers(), json=body)
    no_version = await ads.client.put(url, headers=ads.headers("admin-a"), json=body)
    current = await ads.client.get(url, headers=ads.headers())
    changed = await ads.client.put(
        url,
        headers=ads.headers("admin-a", **{"If-Match": current.headers["ETag"]}),
        json=body,
    )

    assert by_publisher.status_code == 403
    assert no_version.status_code == 428
    assert changed.status_code == 200
    assert changed.json()["irb_number"] == "IRB-2026-0999"
    assert changed.json()["version"] == 2


async def test_a_study_without_an_irb_number_can_still_advertise(ads: Ads) -> None:
    # NRC-65: the IRB number is optional; only the cap gates create, activate and budget change.
    saved = await ads.settings(irb=None)
    run = await ads.paused_run()

    activated = await ads.command(run, "activate", "reviewer-a")
    requested = await ads.command(
        activated.json(), "budget-change", "publisher-a", {"budget_amount": 3000}
    )
    approved = await ads.command(requested.json(), "budget-change/approve", "reviewer-a")

    assert saved["irb_number"] is None
    assert activated.status_code == 200, activated.text
    assert requested.status_code == 200, requested.text
    assert approved.status_code == 200, approved.text
    assert approved.json()["budget_amount"] == 3000
    events = await ads.events(run["ad_run_id"])
    assert events[0]["action"] == "CREATE_REQUESTED"
    assert events[0]["details"]["irb_number"] is None


@pytest.mark.parametrize("irb", [None, "", "   "])
async def test_an_irb_number_left_out_or_blank_is_stored_as_null(ads: Ads, irb: str | None) -> None:
    url = f"{API}/studies/{ads.scene.world.a.study_id}/ad-settings"
    current = await ads.client.get(url, headers=ads.headers())
    body = {"irb_number": irb, "monthly_spend_cap": 50_000, "currency": "USD"}

    cleared = await ads.client.put(
        url,
        headers=ads.headers("admin-a", **{"If-Match": current.headers["ETag"]}),
        json=body,
    )
    read = await ads.client.get(url, headers=ads.headers())

    assert current.json()["irb_number"] == "IRB-2026-0417"
    assert cleared.status_code == 200, cleared.text
    assert cleared.json()["irb_number"] is None
    assert read.json()["irb_number"] is None


async def test_study_ad_settings_still_need_a_cap_and_a_valid_irb_number_if_given(
    ads: Ads,
) -> None:
    url = f"{API}/studies/{ads.scene.world.a.study_id}/ad-settings"
    current = await ads.client.get(url, headers=ads.headers())
    headers = ads.headers("admin-a", **{"If-Match": current.headers["ETag"]})

    no_cap = await ads.client.put(url, headers=headers, json={"currency": "USD"})
    bad_irb = await ads.client.put(
        url,
        headers=headers,
        json={"irb_number": "<IRB>", "monthly_spend_cap": 50_000, "currency": "USD"},
    )

    assert no_cap.status_code == 422
    assert bad_irb.status_code == 422


async def test_ad_tables_are_tenant_isolated_with_least_privilege(
    connection: AsyncConnection,
) -> None:
    rows = (
        await connection.execute(
            text(
                "SELECT c.relname, c.relrowsecurity, c.relforcerowsecurity,"
                " (SELECT count(*) FROM pg_policies p WHERE p.tablename = c.relname"
                "  AND p.policyname = 'tenant_isolation') AS policies"
                " FROM pg_class c WHERE c.relname IN"
                " ('ad_runs', 'ad_run_events', 'study_ad_settings', 'tenant_ad_controls')"
            )
        )
    ).all()
    grants = await connection.scalars(
        text(
            "SELECT table_name || ':' || grantee || ':' || privilege_type"
            " FROM information_schema.role_table_grants"
            " WHERE table_name IN"
            " ('ad_runs', 'ad_run_events', 'study_ad_settings', 'tenant_ad_controls')"
            " AND grantee IN ('marketing_app', 'marketing_worker')"
        )
    )

    assert {(r.relname, r.relrowsecurity, r.relforcerowsecurity, r.policies) for r in rows} == {
        (name, True, True, 1)
        for name in ("ad_runs", "ad_run_events", "study_ad_settings", "tenant_ad_controls")
    }
    assert set(grants.all()) == {
        *(
            f"{t}:marketing_app:{p}"
            for t in ("ad_runs", "study_ad_settings", "tenant_ad_controls")
            for p in ("SELECT", "INSERT", "UPDATE")
        ),
        "ad_run_events:marketing_app:SELECT",
        "ad_run_events:marketing_app:INSERT",
        "ad_runs:marketing_worker:SELECT",
        "ad_runs:marketing_worker:UPDATE",
        "ad_run_events:marketing_worker:INSERT",
        "tenant_ad_controls:marketing_worker:SELECT",
    }


async def test_the_audit_is_append_only_for_the_api(ads: Ads, connection: AsyncConnection) -> None:
    run = await ads.paused_run()
    async with owner_session(connection, ads.tenant) as db:
        count = len(
            list(
                await db.scalars(
                    select(AdRunEvent.id).where(AdRunEvent.ad_run_id == UUID(run["ad_run_id"]))
                )
            )
        )
    assert count == 6
    with pytest.raises(DBAPIError, match="permission denied"):
        await connection.execute(text("DELETE FROM ad_run_events"))


# ---- Apply links (NRC-63)

APPLY_PAGE = "https://apply.example.org/studies/synthetic-0417"


async def test_a_study_apply_page_makes_a_link_ad_with_its_own_campaign_code(
    ads: Ads, link_media: FakeMedia
) -> None:
    await ads.settings(apply_url=APPLY_PAGE)

    run = await ads.paused_run()

    assert run["apply_url"] == APPLY_PAGE
    code = run["campaign_code"]
    assert code == f"nrc-{UUID(run['ad_run_id']).hex[:12]}"
    # A post with a link sends traffic there (docs/ads.md).
    assert ads.fake.spec_of(AdStep.CAMPAIGN).objective == "OUTCOME_TRAFFIC"
    assert ads.fake.spec_of(AdStep.AD_SET).optimization_goal == "LINK_CLICKS"
    creative = ads.fake.spec_of(AdStep.CREATIVE)
    assert creative.url_tags == f"nrc_cc={code}"
    # Its own copy of the approved post, with the link and an Apply button.
    post_id = run["meta"]["object_story_id"]
    assert creative.link is not None
    assert creative.link.page_id == post_id.split("_")[0]
    assert creative.link.link == APPLY_PAGE
    assert creative.link.call_to_action == "APPLY_NOW"
    assert creative.link.message is not None
    assert creative.link.message == ads.scene.meta.seen_text[-1]
    # A text post: Meta builds the link preview from the apply page; nothing to sign.
    assert creative.link.picture_url is None
    assert link_media.signed == []
    events = await ads.events(run["ad_run_id"])
    assert events[0]["details"]["apply_url"] == APPLY_PAGE
    assert events[0]["details"]["link_ad"] is True
    # The signed URL is never stored or shown.
    assert "X-Amz-Signature" not in str(run)
    assert all("X-Amz-Signature" not in str(event) for event in events)


async def test_a_campaign_code_given_by_the_publisher_is_kept(ads: Ads) -> None:
    await ads.settings(apply_url=APPLY_PAGE)

    response = await ads.create(await ads.published(), campaign_code="doral-dec-01")

    assert response.status_code == 201, response.text
    assert response.json()["campaign_code"] == "doral-dec-01"
    assert ads.fake.spec_of(AdStep.CREATIVE).url_tags == "nrc_cc=doral-dec-01"


async def test_an_apply_page_on_a_host_that_is_not_allowed_is_refused(ads: Ads) -> None:
    response = await ads.put_settings(apply_url="https://apply.example.com/study")

    assert response.status_code == 409, response.text
    assert response.json()["details"]["reason"] == "APPLY_LINK_NOT_ALLOWED"
    current = await ads.client.get(
        f"{API}/studies/{ads.scene.world.a.study_id}/ad-settings", headers=ads.headers("admin-a")
    )
    assert current.json()["apply_url"] is None


async def test_a_link_ad_whose_image_cannot_be_signed_fails_before_meta_is_called(
    ads: Ads, runtime: ad_runs.AdsRuntime
) -> None:
    await ads.settings(apply_url=APPLY_PAGE)
    object.__setattr__(runtime, "media", None)

    response = await ads.create(await ads.published(image=True))

    assert response.status_code == 201, response.text
    run = response.json()
    assert run["state"] == "FAILED"
    assert run["state_code"] == "MEDIA_STORAGE_UNAVAILABLE"
    assert run["meta"]["creative_id"] is None
    assert "create_creative" not in ads.fake.calls


async def test_results_show_what_the_ad_brought_in_from_the_synced_figures(
    ads: Ads, connection: AsyncConnection
) -> None:
    await ads.settings(apply_url=APPLY_PAGE)
    run = await ads.paused_run()
    url = f"{AD_RUNS}/{run['ad_run_id']}/results"

    before = await ads.client.get(url, headers=ads.headers())

    assert before.status_code == 200, before.text
    assert before.json()["days_synced"] == 0
    assert before.json()["clicks"] == 0
    assert before.json()["leads"] is None
    ad_id, campaign_id = run["meta"]["ad_id"], run["meta"]["campaign_id"]
    async with owner_session(connection, ads.tenant) as db:
        for day, (spend, impressions, clicks) in enumerate(
            [(Decimal("4.10"), 900, 12), (Decimal("6.25"), 1300, 19)], start=1
        ):
            for level, object_id in ((MetricLevel.AD, ad_id), (MetricLevel.CAMPAIGN, campaign_id)):
                db.add(
                    AdDailyMetric(
                        tenant_id=ads.tenant,
                        social_set_id=UUID(ads.set_id),
                        ad_account_id=AD_ACCOUNT,
                        level=level,
                        meta_object_id=object_id,
                        meta_campaign_id=campaign_id,
                        metric_date=date(2026, 12, day),
                        currency="USD",
                        spend=spend,
                        impressions=impressions,
                        clicks=clicks,
                        results=None,
                        result_indicator=None,
                        synced_at=datetime(2026, 12, 9, 9, tzinfo=UTC),
                    )
                )

    after = (await ads.client.get(url, headers=ads.headers())).json()

    # The ad's own rows only: the campaign row of the same days is not counted again.
    assert after["campaign_code"] == run["campaign_code"]
    assert after["apply_url"] == APPLY_PAGE
    assert Decimal(after["spend"]) == Decimal("10.35")
    assert after["impressions"] == 2200
    assert after["clicks"] == 31
    assert after["days_synced"] == 2
    assert after["first_day"] == "2026-12-01"
    assert after["last_day"] == "2026-12-02"
    other = await ads.client.get(
        url, headers=ads.scene.auth("admin-b", ads.scene.world.b.tenant_id)
    )
    assert other.status_code == 404


async def test_a_link_ad_of_an_image_post_carries_the_approved_image_signed_for_meta(
    ads: Ads, link_media: FakeMedia
) -> None:
    await ads.settings(apply_url=APPLY_PAGE)

    response = await ads.create(await ads.published(image=True))

    assert response.status_code == 201, response.text
    run = response.json()
    assert run["state"] == "PAUSED", run
    link = ads.fake.spec_of(AdStep.CREATIVE).link
    assert link is not None
    assert link.picture_url is not None
    assert link.picture_url.startswith("https://media.example.test/")
    # The same stored image the post went out with, signed once just before Meta fetches it.
    assert link_media.signed == ads.scene.media.signed[-1:]
    assert link.message == ads.scene.meta.seen_text[-1]
    assert "X-Amz-Signature" not in str(run)


async def test_activation_is_refused_while_the_ad_account_payment_failed(ads: Ads) -> None:
    # NRC-62: Meta could not charge the card (account_status 3, UNSETTLED). The paused run stays
    # paused, nothing is sent to Meta, and the refusal says where to fix it.
    run = await ads.paused_run()
    async with owner_session(ads.scene.connection, ads.tenant) as db:
        await db.execute(
            update(SocialSetAdAccount)
            .where(SocialSetAdAccount.id == ads.ad_account_row)
            .values(account_status=3)
        )

    refused = await ads.command(run, "activate", "reviewer-a")

    assert refused.status_code == 409, refused.text
    body = refused.json()
    assert body["code"] == "AD_NOT_ALLOWED"
    assert body["details"]["reason"] == "AD_ACCOUNT_NOT_READY"
    assert body["details"]["payment_state"] == "PAYMENT_FAILED"
    assert "billing_hub" in body["details"]["billing_url"]
    assert "ACTIVE" not in ads.fake.status_of(AdStep.CAMPAIGN)
    async with owner_session(ads.scene.connection, ads.tenant) as db:
        await db.execute(
            update(SocialSetAdAccount)
            .where(SocialSetAdAccount.id == ads.ad_account_row)
            .values(account_status=1)
        )
    activated = await ads.command(run, "activate", "reviewer-a")
    assert activated.status_code == 200, activated.text


async def _set_account(ads: Ads, **values: object) -> None:
    async with owner_session(ads.scene.connection, ads.tenant) as db:
        await db.execute(
            update(SocialSetAdAccount)
            .where(SocialSetAdAccount.id == ads.ad_account_row)
            .values(**values)
        )


async def test_activation_is_refused_while_an_active_account_is_at_its_spending_limit(
    ads: Ads,
) -> None:
    # NRC-84 review: Meta reports the account ACTIVE, but its spending limit is used up, so Meta
    # pauses every campaign. Recording an activation then would claim ads that cannot spend.
    run = await ads.paused_run()
    await _set_account(ads, account_status=1, spend_cap=100_000, amount_spent=100_000)

    refused = await ads.command(run, "activate", "reviewer-a")

    assert refused.status_code == 409, refused.text
    details = refused.json()["details"]
    assert details["reason"] == "AD_ACCOUNT_NOT_READY"
    assert details["payment_state"] == "OK"
    assert details["spend_cap_reached"] is True
    assert "spending limit" in refused.json()["message"]
    assert "ACTIVE" not in ads.fake.status_of(AdStep.CAMPAIGN)


async def test_activation_goes_ahead_below_the_limit_and_without_one(ads: Ads) -> None:
    # Controls for the case above: one unit under the limit, and Meta's 0 (no limit) with any
    # amount spent, both deliver.
    run = await ads.paused_run()
    await _set_account(ads, account_status=1, spend_cap=100_000, amount_spent=99_999)
    below = await ads.command(run, "activate", "reviewer-a")
    assert below.status_code == 200, below.text

    other = await ads.paused_run()
    await _set_account(ads, account_status=1, spend_cap=0, amount_spent=50_000_000)
    uncapped = await ads.command(other, "activate", "reviewer-a")
    assert uncapped.status_code == 200, uncapped.text
