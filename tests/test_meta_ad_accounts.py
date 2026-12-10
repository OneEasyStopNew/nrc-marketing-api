# The Meta ad account of a social set (NRC-51). Meta is faked with a synthetic sandbox ad
# account; nothing here calls the real Marketing API, and nothing can create ads or spend.

import dataclasses
import logging
from collections.abc import Callable
from datetime import UTC, datetime
from urllib.parse import parse_qs, urlsplit
from uuid import UUID, uuid4

import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy import Row, func, select, text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.api.routes.channel_accounts import get_meta_config, get_meta_graph
from app.core.config import MetaAdsAccess
from app.core.crypto import TokenCipher
from app.models import Membership, MetaConnectSession, SocialAccessEvent, SocialSetAdAccount
from app.models.channel_accounts import AccountState
from app.models.social_access import AccessEventAction
from app.services import meta_ads
from app.services.channel_accounts import MetaConfig, require_config
from app.services.meta_graph import (
    REQUESTED_SCOPES,
    HttpMetaGraph,
    MetaGraphError,
    RejectedAd,
    TokenInfo,
)
from tests.conftest import AuthHeaders, World, _session
from tests.meta_world import (
    CALLBACK,
    CLIENT_ACCOUNT,
    KEY,
    PAGE_TOKEN,
    SANDBOX,
    USER_TOKEN,
    FakeAdsGraph,
    _as_owner,
    _callback,
    _config,
    _connect,
    bind_tenant_on,
)

API = "/v1/marketing"


@pytest.fixture
def meta_graph() -> FakeAdsGraph:
    return FakeAdsGraph()


@pytest.fixture
def config() -> list[MetaConfig | None]:
    return [_config()]


@pytest.fixture
def app_overrides(
    meta_graph: FakeAdsGraph, config: list[MetaConfig | None]
) -> dict[Callable[..., object], Callable[..., object]]:
    return {get_meta_graph: lambda: meta_graph, get_meta_config: lambda: require_config(config[0])}


@pytest.fixture(autouse=True)
async def admins(connection: AsyncConnection, world: World) -> None:
    async with _as_owner(connection), _session(connection) as db:
        db.add_all(
            [
                Membership(tenant_id=world.a.tenant_id, user_sub="admin-a", roles=["admin"]),
                Membership(tenant_id=world.a.tenant_id, user_sub="admin-a2", roles=["admin"]),
                Membership(tenant_id=world.b.tenant_id, user_sub="admin-b", roles=["admin"]),
            ]
        )
        await db.commit()


async def _new_set(
    client: httpx.AsyncClient, auth: AuthHeaders, tenant: UUID, sub: str = "admin-a"
) -> str:
    response = await client.post(
        f"{API}/social-sets", headers=auth(sub, tenant), json={"name": f"Set {uuid4().hex[:6]}"}
    )
    assert response.status_code == 201, response.text
    set_id: str = response.json()["id"]
    return set_id


async def _ads_login(
    client: httpx.AsyncClient, auth: AuthHeaders, tenant: UUID, sub: str = "admin-a"
) -> tuple[str, dict[str, list[str]]]:
    started = await client.post(
        f"{API}/integrations/meta/ads/connect", headers=auth(sub, tenant), json={}
    )
    assert started.status_code == 201, started.text
    state = parse_qs(urlsplit(started.json()["authorization_url"]).query)["state"][0]
    landing = await _callback(client, state=state, code="good-code")
    return started.json()["connection_id"], landing


async def _bind(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    *,
    account_id: str = SANDBOX.account_id,
    set_id: str | None = None,
) -> tuple[str, httpx.Response]:
    set_id = set_id or await _new_set(client, auth, world.a.tenant_id)
    connection_id, _ = await _ads_login(client, auth, world.a.tenant_id)
    response = await client.put(
        f"{API}/social-sets/{set_id}/ad-account",
        headers=auth("admin-a", world.a.tenant_id),
        json={"connection_id": connection_id, "ad_account_id": account_id},
    )
    return set_id, response


async def _events(
    connection: AsyncConnection, tenant: UUID
) -> list[Row[AccessEventAction, dict[str, object]]]:
    await bind_tenant_on(connection, tenant)
    rows = await connection.execute(
        select(SocialAccessEvent.action, SocialAccessEvent.details)
        .where(
            SocialAccessEvent.action.in_(
                [
                    AccessEventAction.AD_ACCOUNT_BOUND,
                    AccessEventAction.AD_ACCOUNT_UNBOUND,
                    AccessEventAction.AD_ACCOUNT_STATE_CHANGED,
                ]
            )
        )
        .order_by(SocialAccessEvent.occurred_at)
    )
    return list(rows.all())


# ---- Scopes: ads are opt-in, organic connect does not need them


async def test_ads_permissions_are_a_separate_opt_in_login(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders
) -> None:
    headers = auth("admin-a", world.a.tenant_id)
    organic = await client.post(f"{API}/integrations/meta/connect", headers=headers, json={})
    ads = await client.post(f"{API}/integrations/meta/ads/connect", headers=headers, json={})

    def scopes(response: httpx.Response) -> set[str]:
        query = parse_qs(urlsplit(response.json()["authorization_url"]).query)
        return set(query["scope"][0].split(","))

    assert ads.status_code == 201, ads.text
    assert scopes(organic) == set(REQUESTED_SCOPES)
    assert not scopes(organic) & {"ads_read", "ads_management"}
    assert scopes(ads) == {"business_management", "ads_read", "ads_management"}
    # Both come back on the one callback URL registered in the Meta app.
    for response in (organic, ads):
        query = parse_qs(urlsplit(response.json()["authorization_url"]).query)
        assert query["redirect_uri"] == [f"https://api.example.org{CALLBACK}"]


async def test_organic_connect_works_when_ads_permissions_are_not_granted(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders, meta_graph: FakeAdsGraph
) -> None:
    meta_graph.granted = frozenset(REQUESTED_SCOPES)  # no ads_read, no ads_management
    meta_graph.token_info = TokenInfo(
        is_valid=True, expires_at=None, scopes=frozenset(REQUESTED_SCOPES)
    )

    bound = await _connect(client, auth, world)

    assert bound.status_code == 200, bound.text
    assert [(a["channel"], a["state"], a["can_publish"]) for a in bound.json()["items"]] == [
        ("facebook", "TEST_ONLY", True),
        ("instagram", "TEST_ONLY", True),
    ]
    assert meta_graph.ad_calls == []  # an organic login never touches the Marketing API


# ---- Binding


async def test_admin_binds_the_sandbox_ad_account_and_sees_its_state_and_capabilities(
    client: httpx.AsyncClient,
    connection: AsyncConnection,
    world: World,
    auth: AuthHeaders,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    headers = auth("admin-a", world.a.tenant_id)
    set_id = await _new_set(client, auth, world.a.tenant_id)
    connection_id, landing = await _ads_login(client, auth, world.a.tenant_id)
    found = await client.get(
        f"{API}/integrations/meta/ads/connections/{connection_id}", headers=headers
    )
    bound = await client.put(
        f"{API}/social-sets/{set_id}/ad-account",
        headers=headers,
        json={"connection_id": connection_id, "ad_account_id": SANDBOX.account_id},
    )
    shown = await client.get(f"{API}/social-sets/{set_id}/ad-account", headers=headers)

    assert landing == {"meta_connection": [connection_id], "meta_connect": ["select_accounts"]}
    assert found.status_code == 200, found.text
    assert found.json()["permissions"] == ["ads_management", "ads_read"]
    assert found.json()["missing_permissions"] == []
    assert [
        (a["ad_account_id"], a["currency"], a["business_name"]) for a in found.json()["ad_accounts"]
    ] == [
        ("900000000000001", "USD", "Synthetic NRC Portfolio"),
        ("900000000000002", "EUR", "Synthetic Agency"),
    ]
    assert bound.status_code == 200, bound.text
    body = shown.json()
    assert shown.status_code == 200
    assert {k: body[k] for k in ("ad_account_id", "currency", "timezone_name")} == {
        "ad_account_id": "900000000000001",
        "currency": "USD",
        "timezone_name": "America/New_York",
    }
    assert (body["account_status"], body["account_status_name"]) == (1, "ACTIVE")
    assert (body["disable_reason"], body["disable_reason_name"]) == (0, "NONE")
    assert (body["spend_cap"], body["amount_spent"]) == (None, 0)
    assert body["state"] == "TEST_ONLY"
    assert body["social_set_id"] == set_id
    assert body["expires_at"] == "2027-02-01T00:00:00Z"
    assert body["capabilities"] == {
        "read_ads": True,
        "manage_ads": True,
        "can_deliver": True,
        "reasons": [],
    }
    for text_out in (found.text, bound.text, shown.text, caplog.text):
        assert USER_TOKEN not in text_out
        assert "short-lived" not in text_out

    await bind_tenant_on(connection, world.a.tenant_id)
    row = (
        await connection.execute(select(SocialSetAdAccount.id, SocialSetAdAccount.token_encrypted))
    ).one()
    session = (
        await connection.execute(
            select(MetaConnectSession.user_token_encrypted, MetaConnectSession.status).where(
                MetaConnectSession.id == UUID(connection_id)
            )
        )
    ).one()
    context = f"meta-ad-account:{world.a.tenant_id}:{row.id}"
    assert TokenCipher(SecretStr(KEY)).decrypt(row.token_encrypted, context=context) == USER_TOKEN
    assert USER_TOKEN not in row.token_encrypted
    assert (session.user_token_encrypted, session.status) == (None, "COMPLETED")
    events = await _events(connection, world.a.tenant_id)
    assert [(e.action, e.details["ad_account_id"]) for e in events] == [
        ("AD_ACCOUNT_BOUND", "900000000000001")
    ]


async def test_an_ads_login_and_an_organic_login_cannot_be_swapped(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders
) -> None:
    headers = auth("admin-a", world.a.tenant_id)
    ads_connection, _ = await _ads_login(client, auth, world.a.tenant_id)
    organic = await client.post(f"{API}/integrations/meta/connect", headers=headers, json={})
    organic_connection = organic.json()["connection_id"]
    set_id = await _new_set(client, auth, world.a.tenant_id)

    as_organic = await client.get(
        f"{API}/integrations/meta/connections/{ads_connection}", headers=headers
    )
    pages_from_ads = await client.post(
        f"{API}/integrations/meta/connections/{ads_connection}/accounts",
        headers=headers,
        json={"accounts": [{"channel": "facebook", "provider_account_id": "1001"}]},
    )
    as_ads = await client.get(
        f"{API}/integrations/meta/ads/connections/{organic_connection}", headers=headers
    )
    ad_from_organic = await client.put(
        f"{API}/social-sets/{set_id}/ad-account",
        headers=headers,
        json={"connection_id": organic_connection, "ad_account_id": SANDBOX.account_id},
    )

    assert [r.status_code for r in (as_organic, pages_from_ads, as_ads, ad_from_organic)] == [
        404,
        404,
        404,
        404,
    ]


async def test_an_ad_account_the_login_did_not_list_is_refused_and_a_login_binds_once(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders
) -> None:
    headers = auth("admin-a", world.a.tenant_id)
    set_id = await _new_set(client, auth, world.a.tenant_id)
    connection_id, _ = await _ads_login(client, auth, world.a.tenant_id)

    def bind(account: str) -> dict[str, str]:
        return {"connection_id": connection_id, "ad_account_id": account}

    url = f"{API}/social-sets/{set_id}/ad-account"
    unknown = await client.put(url, headers=headers, json=bind("900000000000999"))
    first = await client.put(url, headers=headers, json=bind(SANDBOX.account_id))
    again = await client.put(url, headers=headers, json=bind(CLIENT_ACCOUNT.account_id))

    assert unknown.status_code == 409
    assert unknown.json()["code"] == "ACCOUNT_NOT_OFFERED"
    assert first.status_code == 200, first.text
    assert again.status_code == 409
    assert again.json()["code"] == "CONNECT_SESSION_CLOSED"


async def test_access_removed_between_login_and_bind_refuses_the_ad_account(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders, meta_graph: FakeAdsGraph
) -> None:
    set_id = await _new_set(client, auth, world.a.tenant_id)
    connection_id, _ = await _ads_login(client, auth, world.a.tenant_id)
    meta_graph.ad_accounts_list = [CLIENT_ACCOUNT]

    response = await client.put(
        f"{API}/social-sets/{set_id}/ad-account",
        headers=auth("admin-a", world.a.tenant_id),
        json={"connection_id": connection_id, "ad_account_id": SANDBOX.account_id},
    )

    assert response.status_code == 409
    assert response.json()["details"] == {"ad_account_id": SANDBOX.account_id}


async def test_one_ad_account_per_set_binding_again_replaces_it(
    client: httpx.AsyncClient, connection: AsyncConnection, world: World, auth: AuthHeaders
) -> None:
    set_id, first = await _bind(client, auth, world)
    _, second = await _bind(
        client, auth, world, set_id=set_id, account_id=CLIENT_ACCOUNT.account_id
    )

    assert first.json()["id"] == second.json()["id"]
    assert second.json()["ad_account_id"] == CLIENT_ACCOUNT.account_id
    assert (second.json()["spend_cap"], second.json()["amount_spent"]) == (50000, 1250)
    await bind_tenant_on(connection, world.a.tenant_id)
    assert await connection.scalar(select(func.count()).select_from(SocialSetAdAccount)) == 1
    events = await _events(connection, world.a.tenant_id)
    assert [e.details["replaced_ad_account_id"] for e in events] == [None, SANDBOX.account_id]


async def test_a_login_without_ad_accounts_fails_with_a_reason(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders, meta_graph: FakeAdsGraph
) -> None:
    meta_graph.ad_accounts_list = []

    connection_id, landing = await _ads_login(client, auth, world.a.tenant_id)
    found = await client.get(
        f"{API}/integrations/meta/ads/connections/{connection_id}",
        headers=auth("admin-a", world.a.tenant_id),
    )

    assert landing["meta_connect"] == ["failed"]
    assert (found.json()["status"], found.json()["error_code"]) == ("FAILED", "no_ad_accounts")
    assert found.json()["ad_accounts"] == []


# ---- States


async def test_a_declined_ads_permission_shows_permission_missing(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders, meta_graph: FakeAdsGraph
) -> None:
    partial = frozenset({"business_management", "ads_read"})
    meta_graph.granted = partial
    meta_graph.token_info = TokenInfo(is_valid=True, expires_at=None, scopes=partial)

    _, bound = await _bind(client, auth, world)

    body = bound.json()
    assert body["state"] == "PERMISSION_MISSING"
    assert body["missing_permissions"] == ["ads_management"]
    assert body["capabilities"]["read_ads"] is False
    assert body["capabilities"]["manage_ads"] is False
    assert "Meta did not grant ads_management." in body["capabilities"]["reasons"]


@pytest.mark.parametrize(
    ("mode", "ads_access", "state"),
    [
        ("development", "standard", "TEST_ONLY"),
        # NRC's own ad account needs no App Review: standard access with app roles is enough,
        # even while the organic publishing permissions are in review.
        ("in_review", "standard", "CONNECTED"),
        ("live", "standard", "CONNECTED"),
        ("live", "in_review", "PENDING_APP_REVIEW"),
        ("live", "advanced", "CONNECTED"),
    ],
)
async def test_the_state_follows_the_app_mode_and_ads_access(
    client: httpx.AsyncClient,
    world: World,
    auth: AuthHeaders,
    config: list[MetaConfig | None],
    mode: str,
    ads_access: MetaAdsAccess,
    state: str,
) -> None:
    base = _config(mode)
    config[0] = MetaConfig(
        app_id=base.app_id,
        redirect_uri=base.redirect_uri,
        login_base_url=base.login_base_url,
        version=base.version,
        web_app_url=base.web_app_url,
        ttl=base.ttl,
        mode=mode,
        cipher=base.cipher,
        ads_access=ads_access,
    )

    _, bound = await _bind(client, auth, world)

    assert bound.json()["state"] == state
    assert bound.json()["capabilities"]["manage_ads"] is (state in {"CONNECTED", "TEST_ONLY"})


# ---- Health check


async def test_the_health_check_reports_status_disable_reason_and_rejected_ads(
    client: httpx.AsyncClient,
    connection: AsyncConnection,
    world: World,
    auth: AuthHeaders,
    meta_graph: FakeAdsGraph,
) -> None:
    set_id, _ = await _bind(client, auth, world)
    meta_graph.ad_accounts_list = [dataclasses.replace(SANDBOX, account_status=2, disable_reason=1)]
    meta_graph.rejected = [
        RejectedAd(
            ad_id="120000000000001",
            name="Synthetic study ad",
            effective_status="DISAPPROVED",
            reasons=("Personal health: Ads must not imply knowledge of a condition.",),
        )
    ]

    health = await client.post(
        f"{API}/social-sets/{set_id}/ad-account/check",
        headers=auth("admin-a", world.a.tenant_id),
    )

    assert health.status_code == 200, health.text
    body = health.json()
    assert body["checked"] is True
    account = body["ad_account"]
    assert (account["account_status_name"], account["disable_reason_name"]) == (
        "DISABLED",
        "ADS_INTEGRITY_POLICY",
    )
    assert account["state"] == "TEST_ONLY"
    assert account["capabilities"]["can_deliver"] is False
    assert body["recent_rejections"] == [
        {
            "ad_id": "120000000000001",
            "name": "Synthetic study ad",
            "effective_status": "DISAPPROVED",
            "reasons": ["Personal health: Ads must not imply knowledge of a condition."],
        }
    ]
    events = await _events(connection, world.a.tenant_id)
    assert [e.action for e in events] == ["AD_ACCOUNT_BOUND", "AD_ACCOUNT_STATE_CHANGED"]
    assert events[1].details["disable_reason"] == 1


@pytest.mark.parametrize(
    ("answer", "state"),
    [
        (
            TokenInfo(
                is_valid=False, expires_at=datetime(2026, 1, 1, tzinfo=UTC), scopes=frozenset()
            ),
            "EXPIRED",
        ),
        (TokenInfo(is_valid=False, expires_at=None, scopes=frozenset()), "REVOKED"),
        (MetaGraphError("Error validating access token", code=190), "REVOKED"),
    ],
    ids=["expired", "invalid", "token-error"],
)
async def test_the_health_check_marks_lost_access(
    client: httpx.AsyncClient,
    world: World,
    auth: AuthHeaders,
    meta_graph: FakeAdsGraph,
    answer: TokenInfo | Exception,
    state: str,
) -> None:
    set_id, _ = await _bind(client, auth, world)
    meta_graph.token_info = answer

    health = await client.post(
        f"{API}/social-sets/{set_id}/ad-account/check",
        headers=auth("admin-a", world.a.tenant_id),
    )

    assert health.json()["ad_account"]["state"] == state
    assert health.json()["ad_account"]["capabilities"]["read_ads"] is False


async def test_the_health_check_changes_nothing_when_meta_is_down(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders, meta_graph: FakeAdsGraph
) -> None:
    set_id, bound = await _bind(client, auth, world)
    meta_graph.ad_error = MetaGraphError("Service temporarily unavailable", code=2)

    health = await client.post(
        f"{API}/social-sets/{set_id}/ad-account/check",
        headers=auth("admin-a", world.a.tenant_id),
    )
    after = await client.get(
        f"{API}/social-sets/{set_id}/ad-account", headers=auth("admin-a", world.a.tenant_id)
    )

    assert health.status_code == 503
    assert after.json() == bound.json()


async def test_the_health_check_skips_rejections_without_ads_read(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders, meta_graph: FakeAdsGraph
) -> None:
    set_id, _ = await _bind(client, auth, world)
    meta_graph.token_info = TokenInfo(
        is_valid=True, expires_at=None, scopes=frozenset({"ads_management"})
    )

    health = await client.post(
        f"{API}/social-sets/{set_id}/ad-account/check",
        headers=auth("admin-a", world.a.tenant_id),
    )

    assert health.json()["recent_rejections"] == []
    assert health.json()["ad_account"]["state"] == "PERMISSION_MISSING"
    assert not any(call.startswith("rejected:") for call in meta_graph.ad_calls)


async def test_disconnect_forgets_the_token_and_keeps_the_record(
    client: httpx.AsyncClient, connection: AsyncConnection, world: World, auth: AuthHeaders
) -> None:
    set_id, _ = await _bind(client, auth, world)
    headers = auth("admin-a", world.a.tenant_id)

    gone = await client.post(f"{API}/social-sets/{set_id}/ad-account/disconnect", headers=headers)
    again = await client.post(f"{API}/social-sets/{set_id}/ad-account/disconnect", headers=headers)
    health = await client.post(f"{API}/social-sets/{set_id}/ad-account/check", headers=headers)

    assert gone.json()["state"] == again.json()["state"] == "DISCONNECTED"
    assert gone.json()["capabilities"]["manage_ads"] is False
    assert health.json()["checked"] is False
    await bind_tenant_on(connection, world.a.tenant_id)
    assert await connection.scalar(select(SocialSetAdAccount.token_encrypted)) is None
    events = await _events(connection, world.a.tenant_id)
    assert [e.action for e in events] == ["AD_ACCOUNT_BOUND", "AD_ACCOUNT_UNBOUND"]


# ---- Who may do it


async def test_only_admins_bind_or_read_ad_accounts(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders
) -> None:
    set_id, _ = await _bind(client, auth, world)
    creator = auth("creator-a", world.a.tenant_id)

    responses = [
        await client.post(f"{API}/integrations/meta/ads/connect", headers=creator, json={}),
        await client.get(f"{API}/social-sets/{set_id}/ad-account", headers=creator),
        await client.post(f"{API}/social-sets/{set_id}/ad-account/check", headers=creator),
        await client.post(f"{API}/social-sets/{set_id}/ad-account/disconnect", headers=creator),
        await client.put(
            f"{API}/social-sets/{set_id}/ad-account",
            headers=creator,
            json={"connection_id": str(uuid4()), "ad_account_id": SANDBOX.account_id},
        ),
    ]

    assert [r.status_code for r in responses] == [403] * 5


async def test_another_tenant_cannot_see_bind_or_check_the_ad_account(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders
) -> None:
    set_a, _ = await _bind(client, auth, world)
    connection_a, _ = await _ads_login(client, auth, world.a.tenant_id)
    other = auth("admin-b", world.b.tenant_id)

    read = await client.get(f"{API}/social-sets/{set_a}/ad-account", headers=other)
    check = await client.post(f"{API}/social-sets/{set_a}/ad-account/check", headers=other)
    set_b = await _new_set(client, auth, world.b.tenant_id, sub="admin-b")
    steal = await client.put(
        f"{API}/social-sets/{set_b}/ad-account",
        headers=other,
        json={"connection_id": connection_a, "ad_account_id": SANDBOX.account_id},
    )
    # Admin A's own login cannot bind to tenant B's set either.
    cross = await client.put(
        f"{API}/social-sets/{set_b}/ad-account",
        headers=auth("admin-a", world.a.tenant_id),
        json={"connection_id": connection_a, "ad_account_id": SANDBOX.account_id},
    )
    another_admin = await client.get(
        f"{API}/integrations/meta/ads/connections/{connection_a}",
        headers=auth("admin-a2", world.a.tenant_id),
    )

    assert [r.status_code for r in (read, check, steal, cross, another_admin)] == [404] * 5


async def test_connecting_ads_answers_501_until_meta_is_configured(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders, config: list[MetaConfig | None]
) -> None:
    config[0] = None

    started = await client.post(
        f"{API}/integrations/meta/ads/connect",
        headers=auth("admin-a", world.a.tenant_id),
        json={},
    )

    assert started.status_code == 501


async def test_the_ad_account_table_is_tenant_isolated_with_least_privilege(
    connection: AsyncConnection,
) -> None:
    row = (
        await connection.execute(
            text(
                "SELECT c.relrowsecurity, c.relforcerowsecurity,"
                " (SELECT count(*) FROM pg_policies p WHERE p.tablename = c.relname"
                "  AND p.policyname = 'tenant_isolation') AS policies"
                " FROM pg_class c WHERE c.relname = 'social_set_ad_accounts'"
            )
        )
    ).one()
    grants = await connection.scalars(
        text(
            "SELECT grantee || ':' || privilege_type FROM information_schema.role_table_grants"
            " WHERE table_name = 'social_set_ad_accounts'"
            " AND grantee = 'marketing_app'"
        )
    )

    assert (row.relrowsecurity, row.relforcerowsecurity, row.policies) == (True, True, 1)
    # No deletes (unbinding keeps the row). Read as marketing_app, so the worker's SELECT for
    # the ad spend sync (NRC-54) is not listed here; tests/test_ad_spend.py checks it.
    assert set(grants.all()) == {
        "marketing_app:SELECT",
        "marketing_app:INSERT",
        "marketing_app:UPDATE",
    }
    # The worker only reads it, to pause ads (NRC-52). has_table_privilege, because
    # role_table_grants hides grants to roles the session is not a member of.
    worker = await connection.execute(
        text(
            "SELECT has_table_privilege('marketing_worker', 'social_set_ad_accounts', 'SELECT')"
            " AS reads, has_table_privilege('marketing_worker', 'social_set_ad_accounts',"
            " 'INSERT, UPDATE, DELETE') AS writes"
        )
    )
    assert tuple(worker.one()) == (True, False)


# ---- Units: the Marketing API client


async def test_ad_calls_are_read_only_merge_business_accounts_and_keep_the_token_out_of_urls() -> (
    None
):
    seen: list[httpx.Request] = []
    sandbox = {
        "account_id": "900000000000001",
        "name": "Sandbox",
        "currency": "USD",
        "timezone_name": "America/New_York",
        "account_status": 1,
        "disable_reason": 0,
        "spend_cap": "0",
        "amount_spent": "0",
        "business": {"id": "800000000000001", "name": "Portfolio"},
    }
    owned = {**sandbox, "account_id": "900000000000003", "name": "Owned only", "spend_cap": "9900"}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        path = request.url.path.removeprefix("/v26.0/")
        answers: dict[str, object] = {
            "me/adaccounts": {"data": [sandbox]},
            "me/businesses": {"data": [{"id": "800000000000001", "name": "Portfolio"}]},
            "800000000000001/owned_ad_accounts": {"data": [sandbox, owned]},
            "800000000000001/client_ad_accounts": {"data": []},
            "act_900000000000001/ads": {
                "data": [
                    {
                        "id": "120000000000001",
                        "name": "Ad",
                        "effective_status": "DISAPPROVED",
                        "ad_review_feedback": {"global": {"Health": "Implies a condition."}},
                    }
                ]
            },
        }
        return httpx.Response(200, json=answers[path])

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        graph = HttpMetaGraph(
            http,
            graph_base_url="https://graph.facebook.com",
            version="v26.0",
            app_id="123",
            app_secret=SecretStr("app-secret"),
        )
        accounts = await graph.ad_accounts(SecretStr("user-tok"))
        rejected = await graph.rejected_ads(SecretStr("user-tok"), "900000000000001")

    assert [(a.account_id, a.spend_cap) for a in accounts] == [
        ("900000000000003", 9900),
        ("900000000000001", None),
    ]
    assert rejected == [
        RejectedAd(
            ad_id="120000000000001",
            name="Ad",
            effective_status="DISAPPROVED",
            reasons=("Health: Implies a condition.",),
        )
    ]
    ads_request = seen[-1]
    assert ads_request.url.params["effective_status"] == '["DISAPPROVED"]'
    assert {request.method for request in seen} == {"GET"}  # nothing is created or spent
    for request in seen:
        assert "user-tok" not in str(request.url)
        assert request.headers["authorization"] == "Bearer user-tok"


async def test_an_unexpected_ad_account_answer_is_an_error_without_the_token() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, json={"account_id": "act_1", "currency": "usd", "access_token": "tok-SECRET"}
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        graph = HttpMetaGraph(
            http,
            graph_base_url="https://graph.facebook.com",
            version="v26.0",
            app_id="123",
            app_secret=SecretStr("app-secret"),
        )
        with pytest.raises(MetaGraphError, match="unexpected") as failure:
            await graph.ad_account(SecretStr("user-tok"), "1")

    assert "SECRET" not in str(failure.value)
    assert PAGE_TOKEN not in str(failure.value)


@pytest.mark.parametrize(
    ("status", "reason", "expected"),
    [
        (1, 0, "OK"),
        (3, 0, "PAYMENT_FAILED"),
        (8, 0, "PAYMENT_FAILED"),
        (9, 0, "PAYMENT_FAILED"),
        (2, 3, "PAYMENT_FAILED"),
        (2, 1, "DISABLED"),
        (7, 0, "UNDER_REVIEW"),
        (101, 7, "CLOSED"),
        (42, 0, "UNKNOWN"),
    ],
)
def test_payment_state_follows_meta_account_status(status: int, reason: int, expected: str) -> None:
    row = SocialSetAdAccount(
        account_status=status,
        disable_reason=reason,
        spend_cap=None,
        amount_spent=0,
        ad_account_id="900000000000001",
    )

    state = meta_ads.payment(row)

    assert state.state.value == expected
    assert (state.message is None) is (expected == "OK")
    assert state.billing_url.endswith("asset_id=900000000000001")


def test_payment_shows_spend_against_the_account_limit() -> None:
    def view(cap: int | None, spent: int) -> tuple[object, ...]:
        row = SocialSetAdAccount(
            account_status=1,
            disable_reason=0,
            spend_cap=cap,
            amount_spent=spent,
            ad_account_id="900000000000001",
        )
        p = meta_ads.payment(row)
        return (p.spend_cap, p.remaining_before_cap, p.cap_used_pct, p.near_cap, p.message is None)

    # Meta's 0 means no limit.
    assert view(0, 5_000) == (None, None, None, False, True)
    assert view(100_000, 50_000) == (100_000, 50_000, 50, False, True)
    assert view(100_000, 80_000) == (100_000, 20_000, 80, True, True)
    # Used up: Meta pauses the whole account, so the message says so even though it is ACTIVE.
    assert view(100_000, 100_000) == (100_000, 0, 100, True, False)


@pytest.mark.parametrize(
    ("cap", "spent", "delivers"),
    [
        (100_000, 100_000, False),
        (100_000, 150_000, False),
        (100_000, 99_999, True),
        (0, 10**9, True),
    ],
)
def test_an_active_account_at_its_spending_limit_does_not_deliver(
    cap: int, spent: int, delivers: bool
) -> None:
    row = SocialSetAdAccount(
        state=AccountState.CONNECTED,
        granted_scopes=["ads_read", "ads_management"],
        account_status=1,
        disable_reason=0,
        spend_cap=cap,
        amount_spent=spent,
        ad_account_id="900000000000001",
    )

    caps = meta_ads.capabilities(row)

    assert caps.manage_ads is True
    assert caps.can_deliver is delivers
    assert (meta_ads.SPEND_CAP_REACHED in caps.reasons) is not delivers
