# NRC-68 test helpers: the publishing scene with NRC-12's real guard, an Instagram image draft
# approved once for the Instagram account and a Facebook Page, and the batch calls.

from typing import Any
from uuid import UUID, uuid4

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncConnection

from app.db.session import bind_tenant
from app.models import Publication, PublicationBatch
from app.services.publication_approval import build_approval_guard
from app.workers.publications import Publishing
from tests.approval_flow import API, add_image, create_creative, image_pin, image_run, validate
from tests.conftest import AuthHeaders, Sessions, World, app_session, owner_session
from tests.publication_world import FakeGuard, FakeMedia, FakeMeta, Scene
from tests.social_world import Api

BATCHES = f"{API}/publication-batches"
# add_image stores generated images in this bucket; the worker signs URLs only for its own one.
IMAGE_BUCKET = "synthetic-test"


async def build_scene(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    connection: AsyncConnection,
    world: World,
    sessions: Sessions,
) -> Scene:
    # The FakeGuard stays empty: the API and the worker run the real guard.
    built = Scene(
        client,
        auth,
        connection,
        world,
        sessions,
        FakeGuard(),
        FakeMeta(),
        FakeMedia(bucket=IMAGE_BUCKET),
    )
    await built.build()
    api = Api(client, auth, world.a.tenant_id)
    group = await api.new_group("Brand North reviewers")
    await api.member(group, "reviewer-a")
    await api.grant(group, built.set_id, "view")
    return built


def real_guard(scene: Scene) -> Publishing:
    guard = build_approval_guard()
    assert guard is not None
    return scene.publishing(guard=guard)


async def approve_for(scene: Scene, accounts: list[UUID]) -> dict[str, Any]:
    """An Instagram image draft (brief, caption and JPEG image validated) approved by reviewer-a
    for accounts in one approval-manifest-v2 decision."""
    tenant = scene.world.a
    creative = await create_creative(scene.client, scene.auth, tenant, channel="instagram")
    for kind in ("brief", "text"):
        await validate(
            scene.client, scene.auth, tenant.tenant_id, creative["id"], 1, kind, scene.sessions
        )
    async with owner_session(scene.connection, tenant.tenant_id) as db:
        asset_id, checksum = await add_image(db, tenant, creative["id"], 1, mime_type="image/jpeg")
        db.add(image_run(tenant, creative["id"], 1, checksum, pin=await image_pin(db, asset_id)))
    reviewer = scene.auth("reviewer-a", tenant.tenant_id)
    view = await scene.client.get(
        f"{API}/creatives/{creative['id']}/approval-manifest",
        headers=reviewer,
        params=[("channel_account_ids", str(account)) for account in accounts],
    )
    assert view.status_code == 200, view.text
    assert view.json()["approvable"], view.json()["blockers"]
    decided = await scene.client.post(
        f"{API}/approvals",
        headers=reviewer | {"Idempotency-Key": uuid4().hex},
        json={
            "creative_id": creative["id"],
            "creative_version": 1,
            "channel_account_ids": [str(account) for account in accounts],
            "manifest_sha256": view.json()["manifest_sha256"],
            "decision": "APPROVE",
            "expected_sequence": view.json()["latest_sequence"],
        },
    )
    assert decided.status_code == 201, decided.text
    return {
        "creative_id": creative["id"],
        "asset_id": str(asset_id),
        "approval_id": decided.json()["approval_id"],
        "manifest_sha256": view.json()["manifest_sha256"],
    }


def batch_body(approved: dict[str, Any], accounts: list[UUID]) -> dict[str, object]:
    return {
        "creative_id": approved["creative_id"],
        "creative_version": 1,
        "approval_id": approved["approval_id"],
        "approval_manifest_hash": approved["manifest_sha256"],
        "channel_account_ids": [str(account) for account in accounts],
        "content_type": "image",
        "asset_id": approved["asset_id"],
        "publish_now": True,
    }


async def post_batch(
    scene: Scene, body: dict[str, object], *, key: str | None = None
) -> httpx.Response:
    return await scene.client.post(
        BATCHES, headers=scene.headers(**{"Idempotency-Key": key or uuid4().hex}), json=body
    )


async def get_batch(scene: Scene, batch_id: str, sub: str = "publisher-a") -> httpx.Response:
    return await scene.client.get(f"{BATCHES}/{batch_id}", headers=scene.headers(sub))


async def stored(connection: AsyncConnection, tenant_id: UUID) -> tuple[int, int]:
    # How many batches and publications the tenant has, read as the API's role.
    async with app_session(connection) as db:
        await bind_tenant(db, tenant_id)
        batches = list(await db.scalars(select(PublicationBatch.id)))
        publications = list(await db.scalars(select(Publication.id)))
        await db.commit()
    return len(batches), len(publications)
