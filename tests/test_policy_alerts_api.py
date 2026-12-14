# Meta policy alerts and the weekly review reminder (NRC-70): list, dismiss, per-login reminder and
# the review-link settings. Everything here is synthetic.

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any, Final
from uuid import UUID, uuid4

import httpx
import pytest
from pydantic import SecretStr, ValidationError
from sqlalchemy.ext.asyncio import AsyncConnection

from app.auth.access import ROLE_CAPABILITIES, Capability, Role
from app.core.config import Settings, get_settings
from tests.conftest import AuthHeaders, World, owner_sql

API: Final = "/v1/marketing"
ADMIN_ROLES: Final = (Role.POLICY_ADMIN, Role.ADMIN)
REFUSED_ROLES: Final = (Role.CREATOR, Role.REVIEWER, Role.PUBLISHER, Role.POLICY_APPROVER)
KIND: Final = "META_AD_DISAPPROVED"
REQUIRED: Final[dict[str, Any]] = {
    "database_url": "postgresql+asyncpg://u:p@localhost/db",
    "cognito_region": "ap-south-1",
    "cognito_user_pool_id": "ap-south-1_TESTPOOL",
    "cognito_client_ids": ("c",),
    "required_scope": "marketing/api",
}
LINK: Final = {"label": "Synthetic rules", "url": "https://example.org/rules/"}


def _login(role: Role) -> str:
    return f"login-{role.value}"


@pytest.fixture
def settings() -> list[Settings]:
    # Mutable holder: a test swaps in other settings before its requests.
    return [get_settings()]


@pytest.fixture
def app_overrides(settings: list[Settings]) -> dict[Callable[..., object], Callable[..., object]]:
    return {get_settings: lambda: settings[0]}


@pytest.fixture(autouse=True)
async def logins(connection: AsyncConnection, world: World) -> None:
    # One login per role in tenant A, a second policy admin, and an admin of tenant B.
    members = [(world.a.tenant_id, _login(role), [role.value]) for role in Role]
    members.append((world.a.tenant_id, "second-policy-admin", [Role.POLICY_ADMIN.value]))
    members.append((world.b.tenant_id, "admin-b", [Role.ADMIN.value]))
    for tenant, sub, roles in members:
        await owner_sql(
            connection,
            tenant,
            "INSERT INTO memberships (tenant_id, user_sub, roles)"
            " VALUES (:t, :u, CAST(:r AS varchar[]))",
            {"t": tenant, "u": sub, "r": roles},
        )


async def _social_set(connection: AsyncConnection, tenant: UUID) -> UUID:
    set_id = uuid4()
    await owner_sql(
        connection,
        tenant,
        "INSERT INTO social_sets (id, tenant_id, name, name_key, created_by)"
        " VALUES (:id, :t, 'Synthetic set', :key, 'admin')",
        {"id": set_id, "t": tenant, "key": uuid4().hex},
    )
    return set_id


async def _alert(
    connection: AsyncConnection,
    tenant: UUID,
    social_set: UUID,
    *,
    ad: str,
    opened_at: datetime | None = None,
    resolved: bool = False,
    dismissed_by: str | None = None,
    alert_id: UUID | None = None,
) -> UUID:
    alert_id = alert_id or uuid4()
    opened = opened_at or datetime.now(UTC)
    await owner_sql(
        connection,
        tenant,
        "INSERT INTO policy_alerts (id, tenant_id, social_set_id, ad_account_id, kind, meta_ad_id,"
        " ad_name, reasons, opened_at, last_seen_at, resolved_at, dismissed_at, dismissed_by)"
        " VALUES (:id, :t, :set, 'act_1', :kind, :ad, 'Synthetic ad',"
        " CAST('[\"Synthetic reason\"]' AS jsonb), :opened, :opened, :resolved, :dismissed, :by)",
        {
            "id": alert_id,
            "t": tenant,
            "set": social_set,
            "kind": KIND,
            "ad": ad,
            "opened": opened,
            "resolved": opened if resolved else None,
            "dismissed": opened if dismissed_by else None,
            "by": dismissed_by,
        },
    )
    return alert_id


async def _seed_many(
    connection: AsyncConnection, tenant: UUID, social_set: UUID, count: int, *, tied: bool = False
) -> None:
    # `count` alerts; newest first is ad-0, or all opened at the same instant when `tied`.
    await owner_sql(
        connection,
        tenant,
        "INSERT INTO policy_alerts (id, tenant_id, social_set_id, ad_account_id, kind, meta_ad_id,"
        " ad_name, opened_at, last_seen_at)"
        " SELECT gen_random_uuid(), :t, :set, 'act_1', :kind, 'ad-' || n, 'Synthetic ad',"
        " CASE WHEN :tied THEN TIMESTAMPTZ '2026-12-01 10:00+00'"
        " ELSE TIMESTAMPTZ '2026-12-01 10:00+00' - n * interval '1 minute' END,"
        " TIMESTAMPTZ '2026-12-01 10:00+00' FROM generate_series(0, :last) AS n",
        {"t": tenant, "set": social_set, "kind": KIND, "tied": tied, "last": count - 1},
    )


async def _list(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    tenant: UUID,
    sub: str = _login(Role.POLICY_ADMIN),
    **params: Any,
) -> httpx.Response:
    return await client.get(f"{API}/policy-alerts", headers=auth(sub, tenant), params=params)


async def _walk(
    client: httpx.AsyncClient, auth: AuthHeaders, tenant: UUID, limit: int, **params: Any
) -> list[list[str]]:
    # Follows next_cursor to the end; returns each page's alert ids.
    pages: list[list[str]] = []
    cursor: str | None = None
    while True:
        extra = {"cursor": cursor} if cursor else {}
        response = await _list(client, auth, tenant, limit=limit, **params, **extra)
        assert response.status_code == 200, response.text
        body = response.json()
        pages.append([item["id"] for item in body["items"]])
        cursor = body["next_cursor"]
        if cursor is None:
            return pages
        assert len(pages) < 50


# ---- access

ROUTES: Final = (
    ("GET", f"{API}/policy-alerts"),
    ("POST", f"{API}/policy-alerts/{uuid4()}/dismiss"),
    ("POST", f"{API}/policy-review-reminder/dismiss"),
)


@pytest.mark.parametrize(("method", "path"), ROUTES)
async def test_a_request_without_a_token_is_401(
    client: httpx.AsyncClient, method: str, path: str
) -> None:
    response = await client.request(method, path)

    assert response.status_code == 401


@pytest.mark.parametrize(("method", "path"), ROUTES)
@pytest.mark.parametrize("role", REFUSED_ROLES)
async def test_a_role_without_the_capability_is_403(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, role: Role, method: str, path: str
) -> None:
    response = await client.request(method, path, headers=auth(_login(role), world.a.tenant_id))

    assert response.status_code == 403
    assert Capability.POLICY_ALERT_MANAGE.value in response.json()["message"]


def test_only_policy_admin_and_admin_hold_the_capability() -> None:
    holders = {
        role for role, held in ROLE_CAPABILITIES.items() if Capability.POLICY_ALERT_MANAGE in held
    }

    assert holders == set(ADMIN_ROLES)


@pytest.mark.parametrize("role", ADMIN_ROLES)
async def test_policy_admin_and_admin_may_list_dismiss_and_dismiss_the_reminder(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    connection: AsyncConnection,
    world: World,
    role: Role,
) -> None:
    social_set = await _social_set(connection, world.a.tenant_id)
    alert = await _alert(connection, world.a.tenant_id, social_set, ad="ad-1")
    headers = auth(_login(role), world.a.tenant_id)

    listed = await client.get(f"{API}/policy-alerts", headers=headers)
    dismissed = await client.post(f"{API}/policy-alerts/{alert}/dismiss", headers=headers)
    reminder = await client.post(f"{API}/policy-review-reminder/dismiss", headers=headers)

    assert [r.status_code for r in (listed, dismissed, reminder)] == [200, 200, 200], [
        r.text for r in (listed, dismissed, reminder)
    ]


# ---- list and dismiss


async def test_the_list_holds_the_alert_fields_newest_first_and_hides_dismissed(
    client: httpx.AsyncClient, auth: AuthHeaders, connection: AsyncConnection, world: World
) -> None:
    tenant = world.a.tenant_id
    social_set = await _social_set(connection, tenant)
    now = datetime.now(UTC)
    old = await _alert(connection, tenant, social_set, ad="ad-old", opened_at=now - timedelta(1))
    new = await _alert(connection, tenant, social_set, ad="ad-new", opened_at=now)
    hidden = await _alert(
        connection, tenant, social_set, ad="ad-hidden", opened_at=now, dismissed_by="someone"
    )

    default = (await _list(client, auth, tenant)).json()
    everything = (await _list(client, auth, tenant, include_dismissed="true")).json()

    assert [item["id"] for item in default["items"]] == [str(new), str(old)]
    assert {item["id"] for item in everything["items"]} == {str(new), str(old), str(hidden)}
    first = default["items"][0]
    assert first["social_set_id"] == str(social_set)
    assert (first["ad_account_id"], first["kind"], first["meta_ad_id"]) == (
        "act_1",
        KIND,
        "ad-new",
    )
    assert (first["ad_name"], first["reasons"]) == ("Synthetic ad", ["Synthetic reason"])
    assert (first["resolved_at"], first["dismissed_at"], first["dismissed_by"]) == (
        None,
        None,
        None,
    )
    shown = next(i for i in everything["items"] if i["id"] == str(hidden))
    assert shown["dismissed_by"] == "someone"
    assert shown["dismissed_at"] is not None


async def test_a_resolved_alert_is_listed_with_resolved_at_until_dismissed(
    client: httpx.AsyncClient, auth: AuthHeaders, connection: AsyncConnection, world: World
) -> None:
    tenant = world.a.tenant_id
    social_set = await _social_set(connection, tenant)
    alert = await _alert(connection, tenant, social_set, ad="ad-1", resolved=True)

    before = (await _list(client, auth, tenant)).json()["items"]
    await client.post(
        f"{API}/policy-alerts/{alert}/dismiss",
        headers=auth(_login(Role.ADMIN), tenant),
    )
    after = (await _list(client, auth, tenant)).json()["items"]

    assert [(i["id"], i["resolved_at"] is not None) for i in before] == [(str(alert), True)]
    assert after == []


async def test_another_tenants_alert_is_absent_from_the_list_and_404_on_dismiss(
    client: httpx.AsyncClient, auth: AuthHeaders, connection: AsyncConnection, world: World
) -> None:
    set_b = await _social_set(connection, world.b.tenant_id)
    alert_b = await _alert(connection, world.b.tenant_id, set_b, ad="ad-b")

    listed = await _list(client, auth, world.a.tenant_id)
    dismissed = await client.post(
        f"{API}/policy-alerts/{alert_b}/dismiss",
        headers=auth(_login(Role.POLICY_ADMIN), world.a.tenant_id),
    )
    own_listed = await _list(client, auth, world.b.tenant_id, sub="admin-b")
    stored = await owner_sql(
        connection,
        world.b.tenant_id,
        "SELECT dismissed_at FROM policy_alerts WHERE id = :id",
        {"id": alert_b},
    )

    assert listed.json()["items"] == []
    assert dismissed.status_code == 404
    assert dismissed.json()["code"] == "NOT_FOUND"
    assert [i["id"] for i in own_listed.json()["items"]] == [str(alert_b)]
    assert stored[0].dismissed_at is None


async def test_an_unknown_alert_id_is_404(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World
) -> None:
    response = await client.post(
        f"{API}/policy-alerts/{uuid4()}/dismiss",
        headers=auth(_login(Role.POLICY_ADMIN), world.a.tenant_id),
    )

    assert response.status_code == 404
    assert response.json()["message"] == "Policy alert not found."


async def test_dismissing_twice_keeps_the_first_dismissal(
    client: httpx.AsyncClient, auth: AuthHeaders, connection: AsyncConnection, world: World
) -> None:
    tenant = world.a.tenant_id
    social_set = await _social_set(connection, tenant)
    alert = await _alert(connection, tenant, social_set, ad="ad-1")
    url = f"{API}/policy-alerts/{alert}/dismiss"

    first = await client.post(url, headers=auth(_login(Role.POLICY_ADMIN), tenant))
    second = await client.post(url, headers=auth(_login(Role.ADMIN), tenant))

    assert first.status_code == second.status_code == 200
    assert first.json()["dismissed_by"] == _login(Role.POLICY_ADMIN)
    assert first.json()["dismissed_at"] is not None
    assert second.json() == first.json()


# ---- paging


@pytest.mark.parametrize(("total", "pages"), [(100, [100]), (101, [100, 1])])
async def test_paging_at_the_maximum_limit_and_one_over(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    connection: AsyncConnection,
    world: World,
    total: int,
    pages: list[int],
) -> None:
    tenant = world.a.tenant_id
    await _seed_many(connection, tenant, await _social_set(connection, tenant), total)

    walked = await _walk(client, auth, tenant, limit=100)

    assert [len(page) for page in walked] == pages
    assert len({i for page in walked for i in page}) == total


async def test_a_limit_above_the_maximum_or_below_one_is_422(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World
) -> None:
    over = await _list(client, auth, world.a.tenant_id, limit=101)
    zero = await _list(client, auth, world.a.tenant_id, limit=0)

    assert (over.status_code, zero.status_code) == (422, 422)


async def test_the_default_page_is_fifty_alerts(
    client: httpx.AsyncClient, auth: AuthHeaders, connection: AsyncConnection, world: World
) -> None:
    tenant = world.a.tenant_id
    await _seed_many(connection, tenant, await _social_set(connection, tenant), 51)

    body = (await _list(client, auth, tenant)).json()

    assert len(body["items"]) == 50
    assert body["next_cursor"] == body["items"][-1]["id"]


async def test_the_cursor_walks_every_alert_once_in_order_even_when_opened_at_ties(
    client: httpx.AsyncClient, auth: AuthHeaders, connection: AsyncConnection, world: World
) -> None:
    tenant = world.a.tenant_id
    await _seed_many(connection, tenant, await _social_set(connection, tenant), 5, tied=True)

    walked = await _walk(client, auth, tenant, limit=2)
    flat = [i for page in walked for i in page]
    ordered = sorted(flat, key=UUID, reverse=True)

    assert [len(page) for page in walked] == [2, 2, 1]
    assert len(set(flat)) == 5
    assert flat == [str(i) for i in sorted(map(UUID, flat), reverse=True)]
    assert flat == [str(i) for i in map(UUID, ordered)]


async def test_a_page_ending_exactly_at_the_last_alert_has_no_cursor(
    client: httpx.AsyncClient, auth: AuthHeaders, connection: AsyncConnection, world: World
) -> None:
    tenant = world.a.tenant_id
    await _seed_many(connection, tenant, await _social_set(connection, tenant), 3)

    exact = (await _list(client, auth, tenant, limit=3)).json()
    short = (await _list(client, auth, tenant, limit=2)).json()

    assert (len(exact["items"]), exact["next_cursor"]) == (3, None)
    assert (len(short["items"]), short["next_cursor"] is not None) == (2, True)


async def test_dismissing_the_last_alert_of_a_page_keeps_its_cursor_valid(
    client: httpx.AsyncClient, auth: AuthHeaders, connection: AsyncConnection, world: World
) -> None:
    tenant = world.a.tenant_id
    await _seed_many(connection, tenant, await _social_set(connection, tenant), 3)
    page = (await _list(client, auth, tenant, limit=2)).json()
    await client.post(
        f"{API}/policy-alerts/{page['next_cursor']}/dismiss",
        headers=auth(_login(Role.ADMIN), tenant),
    )

    rest = await _list(client, auth, tenant, limit=2, cursor=page["items"][-1]["id"])

    assert rest.status_code == 200
    assert len(rest.json()["items"]) == 1
    assert rest.json()["next_cursor"] is None


async def test_a_cursor_from_another_tenant_or_unknown_is_404(
    client: httpx.AsyncClient, auth: AuthHeaders, connection: AsyncConnection, world: World
) -> None:
    set_b = await _social_set(connection, world.b.tenant_id)
    alert_b = await _alert(connection, world.b.tenant_id, set_b, ad="ad-b")

    foreign = await _list(client, auth, world.a.tenant_id, cursor=str(alert_b))
    unknown = await _list(client, auth, world.a.tenant_id, cursor=str(uuid4()))

    assert foreign.status_code == unknown.status_code == 404
    assert foreign.json()["message"] == "The cursor names no alert."


# ---- reminder


async def _reminder(
    client: httpx.AsyncClient, auth: AuthHeaders, tenant: UUID, sub: str
) -> dict[str, Any]:
    body: dict[str, Any] = (await _list(client, auth, tenant, sub=sub)).json()["reminder"]
    return body


async def test_the_reminder_is_due_with_no_dismissal(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World
) -> None:
    reminder = await _reminder(client, auth, world.a.tenant_id, _login(Role.POLICY_ADMIN))

    assert reminder == {"due": True, "last_dismissed_at": None, "next_due_at": None}


async def test_the_reminder_is_not_due_after_a_dismissal_and_due_again_after_the_interval(
    client: httpx.AsyncClient, auth: AuthHeaders, connection: AsyncConnection, world: World
) -> None:
    tenant, sub = world.a.tenant_id, _login(Role.POLICY_ADMIN)
    interval = get_settings().policy_review_reminder_interval_days

    dismissed = await client.post(
        f"{API}/policy-review-reminder/dismiss", headers=auth(sub, tenant)
    )
    right_after = await _reminder(client, auth, tenant, sub)
    just_inside = await owner_sql(
        connection,
        tenant,
        "UPDATE policy_review_reminders SET last_dismissed_at = now() - make_interval(days => :d)"
        " + interval '1 minute' WHERE user_id = :u RETURNING 1",
        {"d": interval, "u": sub},
    )
    inside = await _reminder(client, auth, tenant, sub)
    await owner_sql(
        connection,
        tenant,
        "UPDATE policy_review_reminders SET last_dismissed_at = now() - make_interval(days => :d)"
        " - interval '1 minute' WHERE user_id = :u",
        {"d": interval, "u": sub},
    )
    after = await _reminder(client, auth, tenant, sub)

    assert dismissed.status_code == 200
    assert dismissed.json()["due"] is False
    assert dismissed.json() == right_after
    assert len(just_inside) == 1
    assert (right_after["due"], inside["due"], after["due"]) == (False, False, True)
    assert after["next_due_at"] is not None


async def test_dismissing_the_reminder_again_moves_the_time_and_keeps_one_row(
    client: httpx.AsyncClient, auth: AuthHeaders, connection: AsyncConnection, world: World
) -> None:
    tenant, sub = world.a.tenant_id, _login(Role.ADMIN)
    url = f"{API}/policy-review-reminder/dismiss"
    await client.post(url, headers=auth(sub, tenant))
    await owner_sql(
        connection,
        tenant,
        "UPDATE policy_review_reminders SET last_dismissed_at = now() - interval '30 days'",
    )
    assert (await _reminder(client, auth, tenant, sub))["due"] is True

    await client.post(url, headers=auth(sub, tenant))

    rows = await owner_sql(
        connection,
        tenant,
        "SELECT user_id FROM policy_review_reminders WHERE user_id = :u",
        {"u": sub},
    )
    assert len(rows) == 1
    assert (await _reminder(client, auth, tenant, sub))["due"] is False


async def test_the_reminder_is_per_login(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World
) -> None:
    tenant = world.a.tenant_id
    await client.post(
        f"{API}/policy-review-reminder/dismiss",
        headers=auth(_login(Role.POLICY_ADMIN), tenant),
    )

    mine = await _reminder(client, auth, tenant, _login(Role.POLICY_ADMIN))
    other = await _reminder(client, auth, tenant, "second-policy-admin")

    assert (mine["due"], other["due"]) == (False, True)


async def test_another_tenants_dismissal_does_not_count(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World
) -> None:
    # The same login name in both tenants would still be one row per tenant; here tenant B's
    # admin dismisses, and tenant A's login stays due.
    await client.post(
        f"{API}/policy-review-reminder/dismiss", headers=auth("admin-b", world.b.tenant_id)
    )

    in_b = await _reminder(client, auth, world.b.tenant_id, "admin-b")
    in_a = await _reminder(client, auth, world.a.tenant_id, _login(Role.ADMIN))

    assert (in_b["due"], in_a["due"]) == (False, True)


# ---- review links and settings


async def test_review_links_default_to_metas_two_standards_pages(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World
) -> None:
    links = (await _list(client, auth, world.a.tenant_id)).json()["review_links"]

    assert links == [
        {
            "label": "Meta's advertising standards",
            "url": "https://transparency.meta.com/policies/ad-standards/",
        },
        {
            "label": "Meta's community standards",
            "url": "https://transparency.meta.com/policies/community-standards/",
        },
    ]


async def test_review_links_and_interval_come_from_settings(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, settings: list[Settings]
) -> None:
    settings[0] = get_settings().model_copy(
        update={
            "meta_policy_review_links": Settings(
                _env_file=None, **REQUIRED, meta_policy_review_links=[LINK]
            ).meta_policy_review_links,
            "policy_review_reminder_interval_days": 3,
        }
    )
    sub = _login(Role.POLICY_ADMIN)

    body = (await _list(client, auth, world.a.tenant_id, sub=sub)).json()
    dismissed = await client.post(
        f"{API}/policy-review-reminder/dismiss", headers=auth(sub, world.a.tenant_id)
    )

    assert body["review_links"] == [LINK]
    next_due = datetime.fromisoformat(dismissed.json()["next_due_at"])
    last = datetime.fromisoformat(dismissed.json()["last_dismissed_at"])
    assert next_due - last == timedelta(days=3)


def _settings(**overrides: Any) -> Settings:
    return Settings(_env_file=None, **{**REQUIRED, **overrides})


def test_the_default_links_and_interval_load() -> None:
    settings = _settings()

    assert len(settings.meta_policy_review_links) == 2
    assert settings.policy_review_reminder_interval_days == 7


def test_the_links_load_from_a_json_environment_value(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(
        "META_POLICY_REVIEW_LINKS", '[{"label": "Rules", "url": "https://a.test/r"}]'
    )

    settings = Settings(_env_file=None, **REQUIRED)

    assert [(link.label, str(link.url)) for link in settings.meta_policy_review_links] == [
        ("Rules", "https://a.test/r")
    ]


@pytest.mark.parametrize(
    "links",
    [
        [{"label": "Plain http", "url": "http://example.org/rules"}],
        [{"label": "No scheme", "url": "example.org/rules"}],
        [],
        [{"label": "", "url": "https://example.org/a"}],
        [{"label": "x" * 121, "url": "https://example.org/a"}],
        [
            {"label": "A", "url": "https://example.org/a"},
            {"label": "B", "url": "https://example.org/a"},
        ],
        [{"label": f"L{i}", "url": f"https://example.org/{i}"} for i in range(11)],
    ],
    ids=["http", "no-scheme", "empty", "blank-label", "label-121", "duplicate", "eleven"],
)
def test_bad_review_links_are_refused_at_load(links: list[dict[str, str]]) -> None:
    with pytest.raises(ValidationError, match="meta_policy_review_links"):
        _settings(meta_policy_review_links=links)


def test_review_links_at_the_limits_are_accepted() -> None:
    ten = [{"label": "x" * 120, "url": f"https://example.org/{i}"} for i in range(10)]

    assert len(_settings(meta_policy_review_links=ten).meta_policy_review_links) == 10


def test_a_duplicate_link_error_does_not_echo_other_settings() -> None:
    duplicate = [{"label": "A", "url": "https://example.org/a"}] * 2
    canary = "unit-canary-value"

    with pytest.raises(ValidationError, match="lists a URL twice") as refused:
        _settings(meta_policy_review_links=duplicate, meta_app_secret=SecretStr(canary))

    assert canary not in str(refused.value)


@pytest.mark.parametrize(("days", "ok"), [(0, False), (1, True), (90, True), (91, False)])
def test_the_reminder_interval_is_one_to_ninety_days(days: int, ok: bool) -> None:
    if ok:
        assert _settings(policy_review_reminder_interval_days=days)
    else:
        with pytest.raises(ValidationError, match="policy_review_reminder_interval_days"):
            _settings(policy_review_reminder_interval_days=days)
