# The demo's simulated Meta ad account (NRC-52 demo testing): only where the ads simulator is
# allowed, clearly named, sealed like a real token, bound once, never over a real binding; and a
# post run as an ad on it goes through the real checks to the labelled simulator.

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import UUID, uuid4

import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncConnection

from app.api.routes.ad_runs import get_ads_runtime
from app.api.routes.publications import get_approval_guard
from app.core.config import AdSitePreset, Settings, get_settings
from app.core.crypto import TokenCipher
from app.models import SocialSetAdAccount
from app.models.ad_runs import AdStep
from app.models.channel_accounts import AccountState
from app.services import ad_runs
from app.services.ad_audience import build_audience_policy
from app.services.meta_ads import ad_account_token, capabilities
from app.services.providers.meta_ads_api import SimulatedMetaAds
from app.workers.ad_spend import run_once
from scripts.seed_simulated_ad_account import (
    PLACEHOLDER_TOKEN,
    SimulatedAdAccountRefusedError,
    seed_simulated_ad_account,
)
from tests.conftest import AuthHeaders, Sessions, World, owner_session
from tests.meta_world import FakeAdsGraph
from tests.publication_world import KEY, FakeGuard, FakeMedia, FakeMeta, Scene
from tests.social_world import API, Api, seed_social_world

SITE = AdSitePreset(
    # The label must equal a site of the study's facts (SYNTHETIC_FACTS["sites"]).
    label="Synthetic Staging Site",
    latitude=Decimal("25.819500"),
    longitude=Decimal("-80.355300"),
)


def _settings(**changes: object) -> Settings:
    values: dict[str, object] = {
        "app_env": "demo",
        "ads_mode": "simulator",
        "token_encryption_key": SecretStr(KEY),
        "ads_site_presets": {"doral": SITE},
        "ads_apply_hosts": ("apply.example.org",),
        **changes,
    }
    return get_settings().model_copy(update=values)


@pytest.fixture
def guard() -> FakeGuard:
    return FakeGuard()


@pytest.fixture
def simulator() -> SimulatedMetaAds:
    return SimulatedMetaAds()


@pytest.fixture
def app_overrides(
    guard: FakeGuard, simulator: SimulatedMetaAds
) -> dict[Callable[..., object], Callable[..., object]]:
    settings = _settings()
    runtime = ad_runs.AdsRuntime(
        api=simulator,
        cipher=TokenCipher(SecretStr(KEY)),
        settings=settings,
        audience=build_audience_policy(settings),
        guard=guard,
        clock=lambda: datetime.now(UTC),
    )
    return {
        get_approval_guard: lambda: guard,
        get_ads_runtime: lambda: runtime,
        get_settings: lambda: settings,
    }


async def _new_set(
    connection: AsyncConnection, client: httpx.AsyncClient, auth: AuthHeaders, world: World
) -> tuple[Api, str]:
    social = await seed_social_world(connection, world)
    api = Api(client, auth, world.a.tenant_id)
    set_id, _ = await api.team("Demo set", [social.a_fb], ["publisher-a", "reviewer-a"], "publish")
    return api, set_id


async def test_a_simulated_ad_account_is_labelled_sealed_usable_and_bound_once(
    client: httpx.AsyncClient, auth: AuthHeaders, connection: AsyncConnection, world: World
) -> None:
    _, set_id = await _new_set(connection, client, auth, world)
    tenant = world.a.tenant_id
    async with owner_session(connection, tenant) as db:
        row, created = await seed_simulated_ad_account(
            db, _settings(), tenant, UUID(set_id), by="ops-demo"
        )
        again, created_again = await seed_simulated_ad_account(
            db, _settings(), tenant, UUID(set_id), by="ops-demo"
        )

    assert (created, created_again) == (True, False)
    assert again.id == row.id
    assert row.name == "Demo Ad Account (SIMULATED)"
    assert row.state_reason is not None
    assert row.state_reason.startswith("SIMULATED ad account for demo testing")
    assert (row.state, row.account_status, row.currency) == (AccountState.CONNECTED, 1, "USD")
    assert row.ad_account_id.startswith("9000")
    assert capabilities(row).manage_ads
    assert capabilities(row).can_deliver
    token = ad_account_token(TokenCipher(SecretStr(KEY)), row)
    assert token.get_secret_value() == PLACEHOLDER_TOKEN


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"app_env": "staging"}, "APP_ENV=local or demo"),
        ({"app_env": "production"}, "APP_ENV=local or demo"),
        ({"ads_mode": "live"}, "ADS_MODE=simulator"),
        ({"ads_mode": "off"}, "ADS_MODE=simulator"),
        ({"token_encryption_key": None}, "TOKEN_ENCRYPTION_KEY is required"),
    ],
)
async def test_a_simulated_ad_account_is_refused_outside_the_demo(
    connection: AsyncConnection, world: World, changes: dict[str, object], message: str
) -> None:
    settings = _settings(**changes)
    set_id = uuid4()
    async with owner_session(connection, world.a.tenant_id) as db:
        with pytest.raises(SimulatedAdAccountRefusedError, match=message):
            await seed_simulated_ad_account(db, settings, world.a.tenant_id, set_id, by="ops")


async def test_a_simulated_ad_account_is_refused_while_the_spend_sync_is_on(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    connection: AsyncConnection,
    world: World,
    sessions: Sessions,
) -> None:
    _, set_id = await _new_set(connection, client, auth, world)
    tenant = world.a.tenant_id
    settings = _settings(ad_spend_sync_enabled=True)
    async with owner_session(connection, tenant) as db:
        with pytest.raises(SimulatedAdAccountRefusedError, match="AD_SPEND_SYNC_ENABLED=false"):
            await seed_simulated_ad_account(db, settings, tenant, UUID(set_id), by="ops-demo")
        bound = await db.scalar(select(func.count()).select_from(SocialSetAdAccount))

    # Nothing was written, so a scheduled run with the sync on has no set to read and the real
    # Meta is never asked (no listing, no account read, no spend report).
    graph = FakeAdsGraph()
    report = await run_once(sessions, graph, TokenCipher(SecretStr(KEY)), settings)
    assert bound == 0
    assert (graph.ad_calls, graph.report_calls) == ([], [])
    assert (sum(report.outcomes.values()), report.skipped, report.errors) == (0, 0, 0)


@pytest.mark.parametrize(
    ("known_tenant", "currency", "message"),
    [
        (False, "USD", "no tenant with id"),
        (True, "USD", "no social set with id"),
        (True, "usd", "currency must be like USD"),
    ],
)
async def test_an_unknown_tenant_set_or_currency_is_refused(
    connection: AsyncConnection, world: World, known_tenant: bool, currency: str, message: str
) -> None:
    settings = _settings()
    tenant = world.a.tenant_id if known_tenant else uuid4()
    set_id = uuid4()
    async with owner_session(connection, world.a.tenant_id) as db:
        with pytest.raises(SimulatedAdAccountRefusedError, match=message):
            await seed_simulated_ad_account(
                db, settings, tenant, set_id, by="ops", currency=currency
            )


async def test_a_set_with_a_real_ad_account_is_never_overwritten(
    client: httpx.AsyncClient, auth: AuthHeaders, connection: AsyncConnection, world: World
) -> None:
    _, set_id = await _new_set(connection, client, auth, world)
    tenant = world.a.tenant_id
    async with owner_session(connection, tenant) as db:
        db.add(
            SocialSetAdAccount(
                tenant_id=tenant,
                social_set_id=UUID(set_id),
                ad_account_id="123456789012345",
                name="[SYNTHETIC] Real sandbox",
                currency="USD",
                timezone_name="America/New_York",
                account_status=1,
                disable_reason=0,
                amount_spent=0,
                state=AccountState.TEST_ONLY,
                connected_by="admin-a",
                connected_at=datetime(2026, 12, 4, tzinfo=UTC),
            )
        )
        await db.flush()
        settings = _settings()
        target = UUID(set_id)
        with pytest.raises(SimulatedAdAccountRefusedError, match="already has ad account"):
            await seed_simulated_ad_account(db, settings, tenant, target, by="ops")


async def test_a_post_runs_as_a_simulated_ad_on_the_seeded_account_and_says_so(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    connection: AsyncConnection,
    world: World,
    sessions: Sessions,
    guard: FakeGuard,
    simulator: SimulatedMetaAds,
) -> None:
    scene = Scene(client, auth, connection, world, sessions, guard, FakeMeta(), FakeMedia())
    scene.social = await seed_social_world(connection, world)
    tenant = world.a.tenant_id
    api = Api(client, auth, tenant)
    set_id, _ = await api.team(
        "Demo set", [scene.social.a_fb], ["publisher-a", "reviewer-a"], "publish"
    )
    scene.set_id = set_id
    await scene.seal_token(scene.social.a_fb)
    async with owner_session(connection, tenant) as db:
        await seed_simulated_ad_account(db, _settings(), tenant, UUID(set_id), by="ops-demo")
    settings_url = f"{API}/studies/{world.a.study_id}/ad-settings"
    put = await client.put(
        settings_url,
        headers=auth("admin-a", tenant),
        json={"irb_number": "IRB-2026-0417", "monthly_spend_cap": 100_000, "currency": "USD"},
    )
    assert put.status_code == 200, put.text
    publication = await scene.publish(account=scene.social.a_fb)
    assert await scene.run() == 1
    start = datetime.now(UTC) + timedelta(hours=2)

    created = await client.post(
        f"{API}/ad-runs",
        headers=auth("publisher-a", tenant, **{"Idempotency-Key": uuid4().hex}),
        json={
            "publication_id": str(publication["publication_id"]),
            "audience": {"site_key": "doral", "radius_miles": 15, "age_min": 18, "age_max": 64},
            "budget_type": "DAILY",
            "budget_amount": 2000,
            "start_at": start.isoformat(),
            "end_at": (start + timedelta(days=7)).isoformat(),
        },
    )
    assert created.status_code == 201, created.text
    run = created.json()
    assert (run["state"], run["simulated"]) == ("PAUSED", True)
    assert all(run["meta"][name].startswith("9000") for name in ("campaign_id", "ad_id"))

    activated = await client.post(
        f"{API}/ad-runs/{run['ad_run_id']}/activate",
        headers=auth("reviewer-a", tenant, **{"If-Match": f'"{run["version"]}"'}),
    )
    assert activated.status_code == 200, activated.text
    assert activated.json()["state"] == "ACTIVE"
    # Activation turns on the ad, ad set and campaign (a creative has no delivery status).
    delivering = {AdStep.CAMPAIGN, AdStep.AD_SET, AdStep.AD}
    assert {item.status for item in simulator.objects.values() if item.step in delivering} == {
        "ACTIVE"
    }
