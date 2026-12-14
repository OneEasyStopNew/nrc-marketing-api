# NRC-68: a batch with any failing account creates nothing and lists every failing account
# (409 PUBLICATION_BATCH_NOT_ALLOWED); batches are tenant rows under forced RLS.

from collections.abc import Callable
from datetime import UTC, datetime
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection

from app.api.routes.publications import get_approval_guard
from app.db.session import bind_tenant
from app.models import PublicationBatch
from app.services.publication_approval import build_approval_guard
from tests.approval_flow import edit
from tests.batch_world import approve_for, batch_body, build_scene, post_batch, stored
from tests.conftest import AuthHeaders, Sessions, World, app_session
from tests.publication_world import Scene
from tests.social_world import Api, add_account


@pytest.fixture
def app_overrides() -> dict[Callable[..., object], Callable[..., object]]:
    return {get_approval_guard: build_approval_guard}


@pytest.fixture
async def scene(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    connection: AsyncConnection,
    world: World,
    sessions: Sessions,
) -> Scene:
    return await build_scene(client, auth, connection, world, sessions)


async def test_every_failing_account_is_listed_and_nothing_is_created(
    scene: Scene, connection: AsyncConnection
) -> None:
    assert scene.social is not None
    accounts = [scene.ig_account, scene.account]
    approved = await approve_for(scene, accounts)
    # Another brand's Page in tenant A that only publisher-a2 may use.
    hidden = await add_account(connection, scene.tenant, name="Synthetic Clinic West")
    await Api(scene.client, scene.auth, scene.tenant).team(
        "Brand West", [hidden], ["publisher-a2"], "publish"
    )
    single = batch_body(approved, []) | {"channel_account_id": str(scene.ig_account)}
    del single["channel_account_ids"]
    existing = await scene.post(single)
    assert existing.status_code == 202, existing.text
    requested = [scene.ig_account, scene.account, scene.social.a_fb2, scene.social.b_fb, hidden]

    refused = await post_batch(scene, batch_body(approved, requested))

    assert refused.status_code == 409, refused.text
    assert refused.json()["code"] == "PUBLICATION_BATCH_NOT_ALLOWED"
    listed = [
        (a["channel_account_id"], a["reason"], a["publication_id"])
        for a in refused.json()["details"]["accounts"]
    ]
    assert listed == [
        (str(scene.ig_account), "PUBLICATION_EXISTS", existing.json()["publication_id"]),
        (str(scene.social.a_fb2), "ACCOUNT_NOT_COVERED", None),
        (str(scene.social.b_fb), "ACCOUNT_NOT_AVAILABLE", None),
        (str(hidden), "ACCOUNT_NOT_AVAILABLE", None),
    ]
    assert all(a["message"] for a in refused.json()["details"]["accounts"])
    assert await stored(connection, scene.tenant) == (0, 1)


async def test_a_stale_approval_refuses_every_account(
    scene: Scene, connection: AsyncConnection
) -> None:
    accounts = [scene.ig_account, scene.account]
    approved = await approve_for(scene, accounts)
    edited = await edit(scene.client, scene.auth, scene.tenant, approved["creative_id"], 1)
    assert edited.status_code == 200, edited.text

    refused = await post_batch(scene, batch_body(approved, accounts))

    assert refused.status_code == 409, refused.text
    reasons = [
        (a["channel_account_id"], a["reason"]) for a in refused.json()["details"]["accounts"]
    ]
    assert reasons == [(str(a), "APPROVAL_NOT_FRESH") for a in accounts]
    assert await stored(connection, scene.tenant) == (0, 0)


async def test_batches_are_hidden_from_and_closed_to_other_tenants(
    scene: Scene, connection: AsyncConnection, world: World
) -> None:
    accounts = [scene.ig_account, scene.account]
    approved = await approve_for(scene, accounts)
    created = await post_batch(scene, batch_body(approved, accounts))
    assert created.status_code == 202, created.text

    other = await scene.client.get(
        f"/v1/marketing/publication-batches/{created.json()['batch_id']}",
        headers=scene.auth("publisher-b", world.b.tenant_id),
    )
    assert other.status_code == 404
    async with app_session(connection) as db:
        await bind_tenant(db, world.b.tenant_id)
        assert list(await db.scalars(select(PublicationBatch.id))) == []
        db.add(
            PublicationBatch(
                id=uuid4(),
                tenant_id=scene.tenant,
                creative_id=UUID(approved["creative_id"]),
                creative_version=1,
                approval_id=UUID(approved["approval_id"]),
                channel_account_ids=accounts,
                correlation_id="rls-check",
                created_by="publisher-b",
                created_at=datetime.now(UTC),
            )
        )
        with pytest.raises(DBAPIError, match="row-level security"):
            await db.flush()
        await db.rollback()
    assert await stored(connection, scene.tenant) == (1, 2)
