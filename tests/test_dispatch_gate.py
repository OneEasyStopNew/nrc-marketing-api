# The publish gate (NRC-31): the composer's preflight, and the re-check right before sending
# that blocks a scheduled post when a permission or capability changed, with a recorded reason.

from collections.abc import Awaitable, Callable
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy import delete, update
from sqlalchemy.ext.asyncio import AsyncConnection

from app.core.errors import TenantNotBoundError
from app.db.session import bind_tenant
from app.models import ChannelAccount, Membership, MembershipStudy
from app.models.channel_accounts import AccountState
from app.schemas.channel_capabilities import CapabilityRecord
from app.schemas.social_access import DispatchAuthorization
from app.services import channel_capabilities
from app.services.channel_accounts import CAPABILITY_VERSION
from app.services.dispatch_gate import check_dispatch
from tests.conftest import AuthHeaders, Sessions, World, as_tenant_owner, bind_test_tenant
from tests.social_world import API, Api, SocialWorld, events, seed_social_world

Change = Callable[["Scene"], Awaitable[None]]


class Scene:
    # Tenant A: "Brand North" holds the Facebook Page and the Instagram account; its team
    # (publisher-a) may publish there.

    def __init__(
        self, api: Api, connection: AsyncConnection, world: World, social: SocialWorld
    ) -> None:
        self.api = api
        self.connection = connection
        self.world = world
        self.social = social
        self.set_id = ""
        self.group_id = ""

    async def build(self) -> None:
        self.set_id, self.group_id = await self.api.team(
            "Brand North", [self.social.a_fb, self.social.a_ig], ["publisher-a"], "publish"
        )

    async def check(
        self,
        sub: str = "publisher-a",
        *,
        account: UUID | None = None,
        content_type: str = "image",
        study: UUID | None = None,
    ) -> httpx.Response:
        return await self.api.client.post(
            f"{API}/publish-checks",
            headers=self.api.headers(sub),
            json={
                "account_id": str(account or self.social.a_fb),
                "content_type": content_type,
                "study_id": str(study or self.world.a.study_id),
            },
        )

    async def set_state(self, state: AccountState) -> None:
        await bind_test_tenant(self.connection, self.world.a.tenant_id)
        await self.connection.execute(
            update(ChannelAccount).where(ChannelAccount.id == self.social.a_fb).values(state=state)
        )


@pytest.fixture
async def scene(
    client: httpx.AsyncClient, auth: AuthHeaders, connection: AsyncConnection, world: World
) -> Scene:
    social = await seed_social_world(connection, world)
    built = Scene(Api(client, auth, world.a.tenant_id), connection, world, social)
    await built.build()
    return built


async def test_a_publisher_in_a_publishing_group_is_allowed_with_an_authorization(
    scene: Scene,
) -> None:
    response = await scene.check()

    body = response.json()
    assert response.status_code == 200, response.text
    assert (body["allowed"], body["reason"]) == (True, None)
    assert body["authorization"]["social_set_id"] == scene.set_id
    assert body["authorization"]["actor_sub"] == "publisher-a"
    assert body["authorization"]["capability_version"] == CAPABILITY_VERSION


async def test_a_test_only_account_can_publish_to_the_meta_apps_testers(scene: Scene) -> None:
    await scene.set_state(AccountState.TEST_ONLY)

    assert (await scene.check()).json()["allowed"] is True


async def test_preflight_names_why_it_refuses(scene: Scene) -> None:
    viewers_set, _ = await scene.api.team(
        "Brand South", [scene.social.a_fb2], ["publisher-a"], "view"
    )
    # The Page is moved out of every set: visible as NRC-13 lists it, but nobody may publish.
    lonely = await scene.api.client.delete(
        f"{API}/social-sets/{viewers_set}/accounts/{scene.social.a_fb2}",
        headers=scene.api.headers("admin-a"),
    )
    assert lonely.status_code == 204

    reasons = {
        "creator role": await scene.check("creator-a", account=scene.social.a_fb2),
        "not in a set": await scene.check(account=scene.social.a_fb2),
        "instagram text": await scene.check(account=scene.social.a_ig, content_type="text"),
        "link not built": await scene.check(content_type="link"),
        "unknown study": await scene.check(study=uuid4()),
    }

    assert {name: r.json()["reason"] for name, r in reasons.items()} == {
        "creator role": "ROLE_NOT_ALLOWED",
        "not in a set": "ACCOUNT_NOT_IN_SET",
        "instagram text": "CONTENT_TYPE_NOT_AVAILABLE",
        "link not built": "CONTENT_TYPE_NOT_AVAILABLE",
        "unknown study": "STUDY_NOT_ALLOWED",
    }
    # Instagram is built since NRC-15, but never for text: every post needs media.
    assert reasons["instagram text"].json()["details"]["support"] == "unsupported"
    assert all(r.json()["authorization"] is None for r in reasons.values())


async def _remove_grant(scene: Scene) -> None:
    response = await scene.api.client.delete(
        f"{API}/access-groups/{scene.group_id}/grants/{scene.set_id}",
        headers=scene.api.headers("admin-a"),
    )
    assert response.status_code == 204


async def _view_only(scene: Scene) -> None:
    await scene.api.grant(scene.group_id, scene.set_id, "view")


async def _leave_group(scene: Scene) -> None:
    response = await scene.api.client.delete(
        f"{API}/access-groups/{scene.group_id}/members/publisher-a",
        headers=scene.api.headers("admin-a"),
    )
    assert response.status_code == 204


async def _move_account(scene: Scene) -> None:
    # Moved to a set where the same user may also publish: still blocked, the approval was
    # for Brand North.
    other, _ = await scene.api.team("Brand East", [], ["publisher-a"], "publish")
    assert (await scene.api.put_account(other, scene.social.a_fb)).status_code == 200


async def _revoke_account(scene: Scene) -> None:
    await scene.set_state(AccountState.REVOKED)


async def _deactivate_member(scene: Scene) -> None:
    async with as_tenant_owner(scene.connection, scene.world.a.tenant_id):
        await scene.connection.execute(
            update(Membership).where(Membership.user_sub == "publisher-a").values(is_active=False)
        )


async def _remove_study(scene: Scene) -> None:
    async with as_tenant_owner(scene.connection, scene.world.a.tenant_id):
        await scene.connection.execute(
            delete(MembershipStudy).where(
                MembershipStudy.user_sub == "publisher-a",
                MembershipStudy.study_id == scene.world.a.study_id,
            )
        )


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        (_remove_grant, "GROUP_PERMISSION_MISSING"),
        (_view_only, "GROUP_PERMISSION_MISSING"),
        (_leave_group, "GROUP_PERMISSION_MISSING"),
        (_move_account, "ACCOUNT_NOT_IN_SET"),
        (_revoke_account, "ACCOUNT_NOT_PUBLISHABLE"),
        (_deactivate_member, "ROLE_NOT_ALLOWED"),
        (_remove_study, "STUDY_NOT_ALLOWED"),
    ],
)
async def test_a_change_after_scheduling_blocks_dispatch_with_a_recorded_reason(
    scene: Scene, sessions: Sessions, change: Change, reason: str
) -> None:
    authorization = DispatchAuthorization.model_validate(
        (await scene.check()).json()["authorization"]
    )
    await change(scene)

    # The dispatcher runs as the worker role.
    async with sessions() as db:
        await bind_tenant(db, scene.world.a.tenant_id)
        decision = await check_dispatch(db, authorization, publication_ref="pub-1")
        await db.commit()

    assert (decision.allowed, decision.reason) == (False, reason)
    recorded = [
        e
        for e in await events(scene.connection, scene.world.a.tenant_id)
        if e.action.startswith("DISPATCH")
    ]
    assert [
        (e.action, e.subject_sub, e.details["reason"], e.details["publication_ref"])
        for e in recorded
    ] == [("DISPATCH_BLOCKED", "publisher-a", reason, "pub-1")]


async def test_a_capability_change_after_scheduling_blocks_dispatch(
    scene: Scene, sessions: Sessions, monkeypatch: pytest.MonkeyPatch
) -> None:
    authorization = DispatchAuthorization.model_validate(
        (await scene.check()).json()["authorization"]
    )
    current = channel_capabilities.capability_record

    def bumped(network: str) -> CapabilityRecord | None:
        record = current(network)
        return None if record is None else record.model_copy(update={"version": "meta-v27.0-new"})

    monkeypatch.setattr(channel_capabilities, "capability_record", bumped)

    async with sessions() as db:
        await bind_tenant(db, scene.world.a.tenant_id)
        decision = await check_dispatch(db, authorization, publication_ref="pub-2")
        await db.commit()

    assert decision.reason == "CAPABILITY_CHANGED"
    assert decision.details == {
        "scheduled_version": CAPABILITY_VERSION,
        "current_version": "meta-v27.0-new",
    }


async def test_an_unchanged_post_is_allowed_and_the_check_is_recorded(
    scene: Scene, sessions: Sessions
) -> None:
    authorization = DispatchAuthorization.model_validate(
        (await scene.check()).json()["authorization"]
    )

    async with sessions() as db:
        await bind_tenant(db, scene.world.a.tenant_id)
        decision = await check_dispatch(db, authorization, publication_ref="pub-3")
        await db.commit()

    assert decision.allowed
    assert decision.authorization == authorization
    history = await scene.api.client.get(
        f"{API}/social-access-events",
        params={"account_id": str(scene.social.a_fb)},
        headers=scene.api.headers("admin-a"),
    )
    assert history.json()["items"][0]["action"] == "DISPATCH_ALLOWED"
    assert history.json()["items"][0]["details"]["content_type"] == "image"


async def test_dispatch_refuses_a_session_bound_to_another_tenant(
    scene: Scene, sessions: Sessions
) -> None:
    authorization = DispatchAuthorization.model_validate(
        (await scene.check()).json()["authorization"]
    )

    async with sessions() as db:
        await bind_tenant(db, scene.world.b.tenant_id)
        with pytest.raises(TenantNotBoundError):
            await check_dispatch(db, authorization, publication_ref="pub-4")
