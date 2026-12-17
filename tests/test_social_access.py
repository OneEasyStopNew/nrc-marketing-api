# Social sets, access groups and grants (NRC-31): who sees which account, isolation between
# tenants and groups, names, moves and the access history. No provider is called.

from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncConnection

from app.models import ChannelAccount
from app.models.channel_accounts import AccountChannel, AccountState
from app.services.channel_capabilities import threads as threads_record
from app.services.channel_capabilities import x as x_record
from tests.conftest import AuthHeaders, World, bind_test_tenant
from tests.social_world import (
    API,
    FAKE_TOKEN,
    Api,
    SocialWorld,
    add_account,
    events,
    seed_social_world,
)

# "BRAND" in fullwidth letters: NFKC folds it to ASCII, so it clashes with "Brand".
FULLWIDTH_BRAND = "".join(chr(ord(letter) + 0xFEE0) for letter in "BRAND")


@pytest.fixture
async def social(connection: AsyncConnection, world: World) -> SocialWorld:
    return await seed_social_world(connection, world)


@pytest.fixture
def api_a(client: httpx.AsyncClient, auth: AuthHeaders, world: World) -> Api:
    return Api(client, auth, world.a.tenant_id)


@pytest.fixture
def api_b(client: httpx.AsyncClient, auth: AuthHeaders, world: World) -> Api:
    return Api(client, auth, world.b.tenant_id)


async def _names(client: httpx.AsyncClient, headers: dict[str, str]) -> set[str]:
    response = await client.get(f"{API}/channel-accounts", headers=headers)
    assert response.status_code == 200, response.text
    return {item["name"] for item in response.json()["items"]}


async def test_members_see_only_the_accounts_their_groups_are_granted(
    client: httpx.AsyncClient, api_a: Api, social: SocialWorld
) -> None:
    north, _ = await api_a.team("Brand North", [social.a_fb], ["publisher-a"], "view")
    south = await api_a.new_set("Brand South")
    assert (await api_a.put_account(south, social.a_fb2)).status_code == 200
    viewer = api_a.headers("publisher-a")

    seen = await _names(client, viewer)
    sets = (await client.get(f"{API}/social-sets", headers=viewer)).json()["items"]
    probes = [
        await client.get(f"{API}/social-sets/{south}", headers=viewer),
        await client.get(f"{API}/social-sets/{south}/accounts", headers=viewer),
        await client.get(f"{API}/channel-accounts/{social.a_fb2}/capabilities", headers=viewer),
        await client.get(f"{API}/channel-accounts?cursor={social.a_fb2}", headers=viewer),
        await client.post(
            f"{API}/publish-checks",
            headers=viewer,
            json={
                "account_id": str(social.a_fb2),
                "content_type": "image",
                "study_id": str(uuid4()),
            },
        ),
    ]

    # The unassigned Instagram account stays visible, as NRC-13 lists it; South's Page does not.
    assert seen == {"Synthetic Clinic North", "Synthetic Clinic IG"}
    assert [(s["id"], s["permission"]) for s in sets] == [(north, "view")]
    assert [p.status_code for p in probes] == [404] * 5
    assert await _names(client, api_a.headers("publisher-a2")) == {"Synthetic Clinic IG"}
    assert await _names(client, api_a.headers("admin-a")) == {
        "Synthetic Clinic North",
        "Synthetic Clinic South",
        "Synthetic Clinic IG",
    }
    admin_sets = (await client.get(f"{API}/social-sets", headers=api_a.headers("admin-a"))).json()
    assert [(s["name"], s["account_count"], s["permission"]) for s in admin_sets["items"]] == [
        ("Brand North", 1, None),
        ("Brand South", 1, None),
    ]


async def test_another_tenants_ids_answer_404_and_change_nothing(
    client: httpx.AsyncClient, api_a: Api, api_b: Api, social: SocialWorld
) -> None:
    a_set, a_group = await api_a.team("Brand North", [social.a_fb], ["publisher-a"], "publish")
    b_set = await api_b.new_set("Brand B", sub="admin-b")
    b_group = await api_b.new_group("Team B", sub="admin-b")
    b = api_b.headers("admin-b")

    attempts = [
        await client.get(f"{API}/social-sets/{a_set}", headers=b),
        await client.patch(f"{API}/social-sets/{a_set}", headers=b, json={"name": "Taken"}),
        await client.get(f"{API}/social-sets/{a_set}/accounts", headers=b),
        await api_b.put_account(b_set, social.a_fb, sub="admin-b"),
        await api_b.put_account(a_set, social.b_fb, sub="admin-b"),
        await client.delete(f"{API}/social-sets/{a_set}/accounts/{social.a_fb}", headers=b),
        await client.get(f"{API}/access-groups/{a_group}", headers=b),
        await client.put(f"{API}/access-groups/{a_group}/members/admin-b", headers=b),
        await client.put(f"{API}/access-groups/{b_group}/members/publisher-a", headers=b),
        await client.put(
            f"{API}/access-groups/{b_group}/grants/{a_set}", headers=b, json={"permission": "view"}
        ),
        await client.delete(f"{API}/access-groups/{a_group}/grants/{a_set}", headers=b),
        await client.get(f"{API}/channel-accounts/{social.a_fb}/capabilities", headers=b),
        await client.post(
            f"{API}/publish-checks",
            headers=api_b.headers("publisher-b"),
            json={
                "account_id": str(social.a_fb),
                "content_type": "image",
                "study_id": str(uuid4()),
            },
        ),
    ]
    history = await client.get(
        f"{API}/social-access-events", params={"account_id": str(social.a_fb)}, headers=b
    )
    b_sets = await client.get(f"{API}/social-sets", headers=b)

    assert [r.status_code for r in attempts] == [404] * len(attempts)
    assert history.json()["items"] == []
    assert [s["id"] for s in b_sets.json()["items"]] == [b_set]
    group = await api_a.client.get(
        f"{API}/access-groups/{a_group}", headers=api_a.headers("admin-a")
    )
    assert [m["user_sub"] for m in group.json()["members"]] == ["publisher-a"]
    assert [g["social_set_id"] for g in group.json()["grants"]] == [a_set]
    accounts = await client.get(
        f"{API}/social-sets/{a_set}/accounts", headers=api_a.headers("admin-a")
    )
    assert [a["id"] for a in accounts.json()["items"]] == [str(social.a_fb)]


async def test_only_admins_change_sets_groups_and_grants(
    client: httpx.AsyncClient, api_a: Api, social: SocialWorld
) -> None:
    set_id, group_id = await api_a.team("Brand North", [social.a_fb], ["publisher-a"], "publish")
    publisher = api_a.headers("publisher-a")

    responses = [
        await client.post(f"{API}/social-sets", headers=publisher, json={"name": "Mine"}),
        await client.patch(f"{API}/social-sets/{set_id}", headers=publisher, json={"name": "X"}),
        await api_a.put_account(set_id, social.a_fb2, sub="publisher-a"),
        await client.post(f"{API}/access-groups", headers=publisher, json={"name": "Mine"}),
        await client.get(f"{API}/access-groups", headers=publisher),
        await client.put(f"{API}/access-groups/{group_id}/members/publisher-a2", headers=publisher),
        await client.put(
            f"{API}/access-groups/{group_id}/grants/{set_id}",
            headers=publisher,
            json={"permission": "publish"},
        ),
        await client.get(f"{API}/social-limits", headers=publisher),
        await client.get(f"{API}/social-access-events", headers=publisher),
    ]
    anonymous = await client.get(f"{API}/social-sets")

    assert [r.status_code for r in responses] == [403] * len(responses)
    assert anonymous.status_code == 401


async def test_names_are_unique_ignoring_case_width_and_spacing(
    client: httpx.AsyncClient, api_a: Api, social: SocialWorld
) -> None:
    north = await api_a.new_set("Brand  North ")
    south = await api_a.new_set("Brand South")
    admin = api_a.headers("admin-a")
    await api_a.new_group("North team")

    duplicate = await client.post(
        f"{API}/social-sets",
        headers=admin,
        json={"name": FULLWIDTH_BRAND + " north"},
    )
    group_duplicate = await client.post(
        f"{API}/access-groups", headers=admin, json={"name": "north TEAM"}
    )
    rename_clash = await client.patch(
        f"{API}/social-sets/{south}", headers=admin, json={"name": "brand north"}
    )
    blank = await client.post(f"{API}/social-sets", headers=admin, json={"name": "   "})
    null_name = await client.patch(f"{API}/social-sets/{south}", headers=admin, json={"name": None})
    extra = await client.post(f"{API}/social-sets", headers=admin, json={"name": "A", "x": 1})
    cleared = await client.patch(
        f"{API}/social-sets/{north}", headers=admin, json={"description": None}
    )

    assert duplicate.status_code == 409
    assert duplicate.json()["code"] == "NAME_TAKEN"
    assert group_duplicate.json()["code"] == "NAME_TAKEN"
    assert rename_clash.json()["code"] == "NAME_TAKEN"
    assert [blank.status_code, null_name.status_code, extra.status_code] == [422, 422, 422]
    assert cleared.status_code == 200
    assert cleared.json()["name"] == "Brand North"


async def test_moving_an_account_changes_only_its_set_and_is_recorded(
    client: httpx.AsyncClient, connection: AsyncConnection, api_a: Api, social: SocialWorld
) -> None:
    north = await api_a.new_set("Brand North")
    south = await api_a.new_set("Brand South")

    added = await api_a.put_account(north, social.a_fb)
    moved = await api_a.put_account(south, social.a_fb)
    again = await api_a.put_account(south, social.a_fb)
    removed = await client.delete(
        f"{API}/social-sets/{south}/accounts/{social.a_fb}", headers=api_a.headers("admin-a")
    )
    removed_twice = await client.delete(
        f"{API}/social-sets/{south}/accounts/{social.a_fb}", headers=api_a.headers("admin-a")
    )

    assert added.json()["moved_from"] is None
    assert moved.json()["moved_from"] == north
    assert again.status_code == 200
    assert again.json()["moved_from"] is None
    assert [removed.status_code, removed_twice.status_code] == [204, 404]
    await bind_test_tenant(connection, api_a.tenant_id)
    account = (
        await connection.execute(select(ChannelAccount).where(ChannelAccount.id == social.a_fb))
    ).one()
    assert (account.state, account.token_encrypted, account.connected_by) == (
        AccountState.CONNECTED,
        FAKE_TOKEN,
        "admin-a",
    )
    history = [
        (e.action, e.social_set_id, e.details)
        for e in await events(connection, api_a.tenant_id)
        if e.account_id == social.a_fb
    ]
    assert history == [
        ("ACCOUNT_CONNECTED", None, history[0][2]),
        ("ACCOUNT_ADDED", UUID(north), {}),
        ("ACCOUNT_MOVED", UUID(south), {"from_social_set_id": north}),
        ("ACCOUNT_REMOVED", UUID(south), {}),
    ]


async def test_group_members_must_be_active_members_of_the_tenant(
    client: httpx.AsyncClient, connection: AsyncConnection, api_a: Api, social: SocialWorld
) -> None:
    group = await api_a.new_group("North team")
    admin = api_a.headers("admin-a")

    stranger = await client.put(f"{API}/access-groups/{group}/members/creator-b", headers=admin)
    unknown = await client.put(f"{API}/access-groups/{group}/members/nobody", headers=admin)
    bad_sub = await client.put(f"{API}/access-groups/{group}/members/a%20b", headers=admin)
    first = await client.put(f"{API}/access-groups/{group}/members/publisher-a", headers=admin)
    repeat = await client.put(f"{API}/access-groups/{group}/members/publisher-a", headers=admin)
    gone = await client.delete(f"{API}/access-groups/{group}/members/publisher-a", headers=admin)
    gone_twice = await client.delete(
        f"{API}/access-groups/{group}/members/publisher-a", headers=admin
    )

    assert [stranger.status_code, unknown.status_code, bad_sub.status_code] == [404, 404, 422]
    assert [first.status_code, repeat.status_code] == [200, 200]
    assert first.json()["added_at"] == repeat.json()["added_at"]
    assert [gone.status_code, gone_twice.status_code] == [204, 404]
    actions = [e.action for e in await events(connection, api_a.tenant_id) if e.group_id]
    assert actions == ["GROUP_CREATED", "MEMBER_ADDED", "MEMBER_REMOVED"]


async def test_a_grant_is_replaced_not_duplicated_and_both_changes_are_recorded(
    client: httpx.AsyncClient, connection: AsyncConnection, api_a: Api, social: SocialWorld
) -> None:
    set_id, group_id = await api_a.team("Brand North", [social.a_fb], ["publisher-a"], "view")

    await api_a.grant(group_id, set_id, "publish")
    detail = await client.get(f"{API}/access-groups/{group_id}", headers=api_a.headers("admin-a"))
    listed = await client.get(f"{API}/access-groups", headers=api_a.headers("admin-a"))
    sets = await client.get(f"{API}/social-sets", headers=api_a.headers("publisher-a"))

    assert [(g["social_set_name"], g["permission"]) for g in detail.json()["grants"]] == [
        ("Brand North", "publish")
    ]
    assert [(g["member_count"], g["grant_count"]) for g in listed.json()["items"]] == [(1, 1)]
    assert sets.json()["items"][0]["permission"] == "publish"
    grants = [
        e.details for e in await events(connection, api_a.tenant_id) if e.action == "GRANT_SET"
    ]
    assert grants == [
        {"permission": "view", "previous": None},
        {"permission": "publish", "previous": "view"},
    ]


async def test_connections_reconnects_and_state_changes_are_kept_as_history(
    client: httpx.AsyncClient, connection: AsyncConnection, api_a: Api, social: SocialWorld
) -> None:
    # The same row through its life, as every channel's connect flow writes it.
    account = await add_account(
        connection, api_a.tenant_id, name="Synthetic Lifecycle", state=AccountState.DISCONNECTED
    )
    await bind_test_tenant(connection, api_a.tenant_id)
    for values in (
        {"state": AccountState.TEST_ONLY, "connected_by": "admin-a"},
        {"state": AccountState.REVOKED},
        {"state": AccountState.PERMISSION_MISSING, "missing_permissions": ["pages_manage_posts"]},
    ):
        await connection.execute(
            update(ChannelAccount).where(ChannelAccount.id == account).values(**values)
        )
    disconnected = await client.post(
        f"{API}/channel-accounts/{account}/disconnect", headers=api_a.headers("admin-a")
    )
    await bind_test_tenant(connection, api_a.tenant_id)
    await connection.execute(
        update(ChannelAccount)
        .where(ChannelAccount.id == account)
        .values(state=AccountState.CONNECTED, connected_by="admin-a2", disconnected_at=None)
    )

    history = [e for e in await events(connection, api_a.tenant_id) if e.account_id == account]

    assert disconnected.status_code == 200
    assert [(e.action, e.actor) for e in history] == [
        ("ACCOUNT_CONNECTED", "admin-a"),
        ("ACCOUNT_STATE_CHANGED", None),
        ("ACCOUNT_STATE_CHANGED", None),
        ("ACCOUNT_DISCONNECTED", "admin-a"),
        ("ACCOUNT_RECONNECTED", "admin-a2"),
    ]
    assert [e.details["to_state"] for e in history] == [
        "TEST_ONLY",
        "REVOKED",
        "PERMISSION_MISSING",
        "DISCONNECTED",
        "CONNECTED",
    ]
    assert history[2].details["missing_permissions"] == ["pages_manage_posts"]
    # Reconnect revived the same account: one provider id throughout.
    assert len({e.details["provider_account_id"] for e in history}) == 1
    page = await client.get(
        f"{API}/social-access-events",
        params={"account_id": str(account), "limit": 2},
        headers=api_a.headers("admin-a"),
    )
    rest = await client.get(
        f"{API}/social-access-events",
        params={"account_id": str(account), "cursor": page.json()["next_cursor"]},
        headers=api_a.headers("admin-a"),
    )
    assert [e["action"] for e in page.json()["items"] + rest.json()["items"]] == [
        e.action for e in reversed(history)
    ]


@pytest.mark.parametrize(
    ("state", "availability", "connection_state", "can_publish"),
    [
        (AccountState.CONNECTED, "available", "ready", True),
        (AccountState.TEST_ONLY, "test_only", "test_only", True),
        (
            AccountState.PENDING_APP_REVIEW,
            "app_review_pending",
            "waiting_for_platform_approval",
            False,
        ),
        (AccountState.PERMISSION_MISSING, "scope_missing", "scope_missing", False),
        (AccountState.EXPIRED, "expired", "expired", False),
        (AccountState.REVOKED, "revoked", "revoked", False),
        (AccountState.DISCONNECTED, "disconnected", "disconnected", False),
    ],
)
async def test_account_capabilities_name_each_state(
    client: httpx.AsyncClient,
    connection: AsyncConnection,
    api_a: Api,
    social: SocialWorld,
    state: AccountState,
    availability: str,
    connection_state: str,
    can_publish: bool,
) -> None:
    account = await add_account(connection, api_a.tenant_id, name="Synthetic Page", state=state)

    body = (
        await client.get(
            f"{API}/channel-accounts/{account}/capabilities", headers=api_a.headers("admin-a")
        )
    ).json()

    assert (body["account_state"], body["availability"], body["can_publish"]) == (
        state.value,
        availability,
        can_publish,
    )
    # Facebook is in the publish flow, so publishing_available follows the account state.
    assert body["connection_state"] == connection_state
    assert body["publishing_available"] is can_publish
    built = ["text", "image", "multi_image", "video", "short_video", "story"]
    assert body["publishable_content_types"] == (built if can_publish else [])
    assert body["capability_stale"] is False
    assert body["record"]["network"] == "facebook"


async def test_capabilities_flag_an_account_connected_under_an_older_record(
    client: httpx.AsyncClient, connection: AsyncConnection, api_a: Api, social: SocialWorld
) -> None:
    account = await add_account(
        connection, api_a.tenant_id, name="Synthetic Old", capability_version="meta-v25.0-old"
    )
    instagram = await client.get(
        f"{API}/channel-accounts/{social.a_ig}/capabilities", headers=api_a.headers("admin-a")
    )

    body = (
        await client.get(
            f"{API}/channel-accounts/{account}/capabilities", headers=api_a.headers("admin-a")
        )
    ).json()

    assert body["capability_stale"] is True
    assert body["connected_under_version"] == "meta-v25.0-old"
    # Instagram publishing: single image and Reels (NRC-15), carousels and Stories (NRC-32),
    # never text.
    assert instagram.json()["availability"] == "available"
    assert instagram.json()["can_publish"] is True
    assert instagram.json()["publishable_content_types"] == [
        "image",
        "multi_image",
        "video",
        "short_video",
        "story",
    ]
    assert instagram.json()["capability_stale"] is False


async def test_registry_lists_all_nine_networks(
    client: httpx.AsyncClient, api_a: Api, social: SocialWorld
) -> None:
    response = await client.get(f"{API}/channel-capabilities", headers=api_a.headers("creator-a"))

    assert response.status_code == 200
    assert [r["network"] for r in response.json()["items"]] == [
        "facebook",
        "instagram",
        "threads",
        "tiktok",
        "linkedin",
        "youtube",
        "pinterest",
        "snapchat",
        "x",
    ]


async def test_new_tables_are_tenant_isolated_with_least_privilege(
    connection: AsyncConnection,
) -> None:
    tables = (
        "social_sets",
        "social_set_accounts",
        "access_groups",
        "access_group_members",
        "access_group_grants",
        "social_entitlements",
        "social_access_events",
    )
    rls = await connection.execute(
        text(
            "SELECT relname, relrowsecurity, relforcerowsecurity FROM pg_class"
            " WHERE relname = ANY(:tables)"
        ),
        {"tables": list(tables)},
    )
    grants = await connection.execute(
        text(
            "SELECT table_name, privilege_type FROM information_schema.role_table_grants"
            " WHERE grantee = 'marketing_app' AND table_name = ANY(:tables)"
        ),
        {"tables": list(tables)},
    )
    granted: dict[str, set[str]] = {}
    for row in grants:
        granted.setdefault(row.table_name, set()).add(row.privilege_type)

    assert {
        row.relname: (row.relrowsecurity, row.relforcerowsecurity) for row in rls
    } == dict.fromkeys(tables, (True, True))
    # No deletes on sets, groups or history; limits are read-only to the API.
    assert granted == {
        "social_sets": {"SELECT", "INSERT", "UPDATE"},
        "social_set_accounts": {"SELECT", "INSERT", "UPDATE", "DELETE"},
        "access_groups": {"SELECT", "INSERT", "UPDATE"},
        "access_group_members": {"SELECT", "INSERT", "DELETE"},
        "access_group_grants": {"SELECT", "INSERT", "UPDATE", "DELETE"},
        "social_entitlements": {"SELECT"},
        "social_access_events": {"SELECT", "INSERT"},
    }


async def test_the_accounts_list_shows_ready_meta_accounts_and_channels_waiting_for_approval(
    client: httpx.AsyncClient, connection: AsyncConnection, api_a: Api, social: SocialWorld
) -> None:
    # NRC-31 done-when: Facebook and Instagram ready; a test channel waiting for approval.
    threads = await add_account(
        connection,
        api_a.tenant_id,
        name="Synthetic Threads",
        channel=AccountChannel.THREADS,
        capability_version=threads_record.RECORD.version,
    )
    waiting = await add_account(
        connection,
        api_a.tenant_id,
        name="Synthetic Threads In Review",
        channel=AccountChannel.THREADS,
        state=AccountState.PENDING_APP_REVIEW,
        capability_version=threads_record.RECORD.version,
    )
    x_account = await add_account(
        connection,
        api_a.tenant_id,
        name="Synthetic X",
        channel=AccountChannel.X,
        capability_version=x_record.RECORD.version,
    )

    response = await client.get(f"{API}/channel-accounts", headers=api_a.headers("admin-a"))

    assert response.status_code == 200, response.text
    shown = {
        item["id"]: (item["connection_state"], item["publishing_available"], item["can_publish"])
        for item in response.json()["items"]
    }
    assert shown[str(social.a_fb)] == ("ready", True, True)
    assert shown[str(social.a_ig)] == ("ready", True, True)
    # The publication worker sends Threads text and image posts (NRC-34).
    assert shown[str(threads)] == ("ready", True, True)
    assert shown[str(waiting)] == ("waiting_for_platform_approval", False, False)
    # X has no approved developer app: even a CONNECTED row waits and never publishes.
    assert shown[str(x_account)] == ("waiting_for_platform_approval", False, True)


async def test_publishing_to_an_x_account_is_refused_while_waiting_for_platform_approval(
    client: httpx.AsyncClient,
    connection: AsyncConnection,
    api_a: Api,
    social: SocialWorld,
    world: World,
) -> None:
    x_account = await add_account(
        connection,
        api_a.tenant_id,
        name="Synthetic X",
        channel=AccountChannel.X,
        capability_version=x_record.RECORD.version,
    )
    await api_a.team("Brand X", [x_account], ["publisher-a"], "publish")

    check = await client.post(
        f"{API}/publish-checks",
        headers=api_a.headers("publisher-a"),
        json={
            "account_id": str(x_account),
            "content_type": "text",
            "study_id": str(world.a.study_id),
        },
    )
    capabilities = await client.get(
        f"{API}/channel-accounts/{x_account}/capabilities", headers=api_a.headers("admin-a")
    )

    assert check.status_code == 200, check.text
    assert check.json()["allowed"] is False
    assert check.json()["reason"] == "ACCOUNT_NOT_PUBLISHABLE"
    assert check.json()["details"] == {
        "availability": "app_review_pending",
        "state": "CONNECTED",
        "connection_state": "waiting_for_platform_approval",
    }
    body = capabilities.json()
    assert (body["network"], body["connection_state"], body["publishing_available"]) == (
        "x",
        "waiting_for_platform_approval",
        False,
    )
    assert body["publishable_content_types"] == []


async def test_the_registry_says_which_channels_this_app_publishes_to(
    client: httpx.AsyncClient, api_a: Api, social: SocialWorld
) -> None:
    response = await client.get(f"{API}/channel-capabilities", headers=api_a.headers("admin-a"))

    assert response.status_code == 200, response.text
    items = {item["network"]: item for item in response.json()["items"]}
    assert {n: (i["status"], i["publishing_available"]) for n, i in items.items()} == {
        "facebook": ("ready", True),
        "instagram": ("ready", True),
        "threads": ("ready", True),
        "tiktok": ("not_built", False),
        "linkedin": ("ready", True),
        "youtube": ("not_built", False),
        "pinterest": ("not_built", False),
        "snapchat": ("not_built", False),
        "x": ("waiting_for_platform_approval", False),
    }
    assert items["facebook"]["status_reason"] is None
    assert items["instagram"]["publishable_content_types"] == [
        "image",
        "multi_image",
        "video",
        "short_video",
        "story",
    ]
    # The flow sends Threads text, one image and an image list (FLOW_CONTENT_TYPES), even where it
    # builds more.
    assert items["threads"]["publishable_content_types"] == ["text", "image", "multi_image"]
    assert items["x"]["status_reason"].startswith("Waiting for platform access")
    assert items["x"]["text_max_chars"] == 280
