"""Shared setup for the NRC-31 tests: members, connected accounts and API shortcuts.

Accounts are inserted directly (no provider): their tokens are placeholders, never real.
"""

from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID, uuid4

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncConnection

from app.db.session import bind_tenant
from app.models import ChannelAccount, Membership, MembershipStudy, SocialAccessEvent
from app.models.channel_accounts import AccountChannel, AccountState
from app.services.channel_accounts import CAPABILITY_VERSIONS
from scripts.set_social_limits import set_social_limits
from tests.conftest import AuthHeaders, World, app_session, owner_session

API = "/v1/marketing"
FAKE_TOKEN = "enc:placeholder-not-a-token"  # noqa: S105  # fake, never decrypted


@dataclass(frozen=True, slots=True)
class SocialWorld:
    # Tenant A: two Facebook Pages, an Instagram account (all CONNECTED). Tenant B: one Page.
    a_fb: UUID
    a_fb2: UUID
    a_ig: UUID
    b_fb: UUID


async def add_account(
    connection: AsyncConnection,
    tenant_id: UUID,
    *,
    name: str,
    channel: AccountChannel = AccountChannel.FACEBOOK,
    state: AccountState = AccountState.CONNECTED,
    capability_version: str | None = None,
    missing: list[str] | None = None,
) -> UUID:
    account_id = uuid4()
    async with owner_session(connection, tenant_id) as db:
        db.add(
            ChannelAccount(
                id=account_id,
                tenant_id=tenant_id,
                channel=channel,
                provider_account_id=str(uuid4().int)[:15],
                page_id=str(uuid4().int)[:15],
                name=name,
                state=state,
                missing_permissions=missing or [],
                token_encrypted=None if state is AccountState.DISCONNECTED else FAKE_TOKEN,
                capability_version=capability_version or CAPABILITY_VERSIONS[channel],
                connected_by="admin-a",
                connected_at=datetime(2026, 11, 30, tzinfo=UTC),
            )
        )
    return account_id


async def seed_social_world(connection: AsyncConnection, world: World) -> SocialWorld:
    """Admins and publishers in both tenants (with every study), and connected accounts."""
    members = {
        world.a.tenant_id: (
            ("admin-a", ["admin"]),
            ("publisher-a", ["publisher"]),
            ("publisher-a2", ["publisher"]),
        ),
        world.b.tenant_id: (("admin-b", ["admin"]), ("publisher-b", ["publisher"])),
    }
    for tenant, studies in (
        (world.a, (world.a.study_id, world.a.closed_study_id)),
        (world.b, (world.b.study_id, world.b.closed_study_id)),
    ):
        async with owner_session(connection, tenant.tenant_id) as db:
            for sub, roles in members[tenant.tenant_id]:
                db.add(Membership(tenant_id=tenant.tenant_id, user_sub=sub, roles=roles))
            await db.flush()
            for sub, _ in members[tenant.tenant_id]:
                db.add_all(
                    MembershipStudy(tenant_id=tenant.tenant_id, user_sub=sub, study_id=study)
                    for study in studies
                )
    return SocialWorld(
        a_fb=await add_account(connection, world.a.tenant_id, name="Synthetic Clinic North"),
        a_fb2=await add_account(connection, world.a.tenant_id, name="Synthetic Clinic South"),
        a_ig=await add_account(
            connection,
            world.a.tenant_id,
            name="Synthetic Clinic IG",
            channel=AccountChannel.INSTAGRAM,
        ),
        b_fb=await add_account(connection, world.b.tenant_id, name="Synthetic Other Tenant"),
    )


async def limits(connection: AsyncConnection, tenant_id: UUID, **values: int | None) -> None:
    async with owner_session(connection, tenant_id) as db:
        await set_social_limits(db, tenant_id, values, updated_by="ops-test")


async def events(connection: AsyncConnection, tenant_id: UUID) -> list[SocialAccessEvent]:
    # As the API role, oldest first.
    async with app_session(connection) as db:
        await bind_tenant(db, tenant_id)
        return list(
            await db.scalars(select(SocialAccessEvent).order_by(SocialAccessEvent.occurred_at))
        )


class Api:
    # Shortcuts for the admin flows; each asserts the expected status.

    def __init__(self, client: httpx.AsyncClient, auth: AuthHeaders, tenant_id: UUID) -> None:
        self.client = client
        self.auth = auth
        self.tenant_id = tenant_id

    def headers(self, sub: str) -> dict[str, str]:
        return self.auth(sub, self.tenant_id)

    async def new_set(self, name: str, sub: str = "admin-a") -> str:
        response = await self.client.post(
            f"{API}/social-sets", headers=self.headers(sub), json={"name": name}
        )
        assert response.status_code == 201, response.text
        set_id: str = response.json()["id"]
        return set_id

    async def new_group(self, name: str, sub: str = "admin-a") -> str:
        response = await self.client.post(
            f"{API}/access-groups", headers=self.headers(sub), json={"name": name}
        )
        assert response.status_code == 201, response.text
        group_id: str = response.json()["id"]
        return group_id

    async def put_account(self, set_id: str, account: UUID, sub: str = "admin-a") -> httpx.Response:
        return await self.client.put(
            f"{API}/social-sets/{set_id}/accounts/{account}", headers=self.headers(sub)
        )

    async def member(self, group_id: str, user: str, sub: str = "admin-a") -> None:
        response = await self.client.put(
            f"{API}/access-groups/{group_id}/members/{user}", headers=self.headers(sub)
        )
        assert response.status_code == 200, response.text

    async def grant(
        self, group_id: str, set_id: str, permission: str, sub: str = "admin-a"
    ) -> None:
        response = await self.client.put(
            f"{API}/access-groups/{group_id}/grants/{set_id}",
            headers=self.headers(sub),
            json={"permission": permission},
        )
        assert response.status_code == 200, response.text

    async def team(
        self, set_name: str, accounts: list[UUID], users: list[str], permission: str
    ) -> tuple[str, str]:
        # A set with these accounts and a group of these users holding permission on it.
        set_id = await self.new_set(set_name)
        for account in accounts:
            response = await self.put_account(set_id, account)
            assert response.status_code == 200, response.text
        group_id = await self.new_group(f"{set_name} team")
        for user in users:
            await self.member(group_id, user)
        await self.grant(group_id, set_id, permission)
        return set_id, group_id
