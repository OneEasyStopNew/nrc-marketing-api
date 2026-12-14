# NRC-34, NRC-36: an approved image list (NRC-32) goes to Threads as a carousel and to LinkedIn
# as a multi-image post, in the approved order (HTTP fakes, NRC-12's real guard); wrong order,
# over-limit lists, X and lost answers are covered too.

from collections.abc import AsyncIterator, Callable, Sequence
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncConnection

from app.api.routes.publications import get_approval_guard
from app.db.session import bind_tenant
from app.models import Asset
from app.models.channel_accounts import AccountChannel
from app.models.enums import Channel, PostFormat
from app.schemas.approvals import ManifestAsset
from app.schemas.channel_capabilities import ContentType, Network
from app.services import channel_capabilities
from app.services.approval_placement import draft_fits_network, item_refusals
from app.services.channel_capabilities import format_rule
from app.services.publication_approval import build_approval_guard
from tests.approval_flow import API, add_image, create_creative, image_pin, image_run, validate
from tests.batch_world import build_scene
from tests.conftest import AuthHeaders, Sessions, World, owner_session
from tests.publication_world import PUBLICATIONS, Scene
from tests.step_world import IMAGE_BYTES, Networks, StoredMedia, connect_accounts, drive, networks

ITEMS = f"{API}/creatives/{{}}/media-items"


@dataclass
class KeyedMedia(StoredMedia):
    # StoredMedia whose bytes name the object, so an upload shows which image it was.

    served: dict[bytes, str] = field(default_factory=dict)

    async def read(self, key: str, *, version_id: str | None = None) -> bytes:
        self.reads.append(key)
        data = key.encode().ljust(len(IMAGE_BYTES), b"\x00")
        self.served[data] = key
        return data


@pytest.fixture
def app_overrides() -> dict[Callable[..., object], Callable[..., object]]:
    return {get_approval_guard: build_approval_guard}


@pytest.fixture
async def nets() -> AsyncIterator[Networks]:
    async with networks() as built:
        built.media = KeyedMedia(bucket=built.media.bucket)
        yield built


@pytest.fixture
async def scene(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    connection: AsyncConnection,
    world: World,
    sessions: Sessions,
    nets: Networks,
) -> Scene:
    built = await build_scene(client, auth, connection, world, sessions)
    await connect_accounts(built, nets)
    return built


async def _image_list(
    scene: Scene,
    *,
    images: int = 3,
    validated: Sequence[int] | None = None,
    order: Sequence[int] | None = None,
) -> tuple[str, list[UUID]]:
    # A Facebook feed image draft, brief and caption validated, with PNG images (each with an
    # image run unless left out of validated) listed in order (generated order by default).
    tenant = scene.world.a
    creative = await create_creative(
        scene.client, scene.auth, tenant, channel="facebook", post_format="feed_image"
    )
    for kind in ("brief", "text"):
        await validate(
            scene.client, scene.auth, tenant.tenant_id, creative["id"], 1, kind, scene.sessions
        )
    checked = set(range(images) if validated is None else validated)
    assets: list[UUID] = []
    async with owner_session(scene.connection, tenant.tenant_id) as db:
        for position in range(images):
            asset_id, checksum = await add_image(db, tenant, creative["id"], 1)
            if position in checked:
                pin = await image_pin(db, asset_id)
                db.add(image_run(tenant, creative["id"], 1, checksum, pin=pin))
            assets.append(asset_id)
    if order is not None:
        assets = [assets[position] for position in order]
    listed = await scene.client.put(
        ITEMS.format(creative["id"]),
        headers=scene.auth("creator-a", scene.tenant, **{"If-Match": '"1"'}),
        json={"asset_ids": [str(asset) for asset in assets]},
    )
    assert listed.status_code == 200, listed.text
    return creative["id"], assets


async def _manifest(scene: Scene, creative_id: str, accounts: Sequence[UUID]) -> dict[str, Any]:
    view = await scene.client.get(
        f"{API}/creatives/{creative_id}/approval-manifest",
        headers=scene.auth("reviewer-a", scene.tenant),
        params=[("channel_account_ids", str(account)) for account in accounts],
    )
    assert view.status_code == 200, view.text
    body: dict[str, Any] = view.json()
    return body


async def _approve(scene: Scene, creative_id: str, accounts: Sequence[UUID]) -> dict[str, Any]:
    view = await _manifest(scene, creative_id, accounts)
    assert view["approvable"], view["blockers"]
    decided = await scene.client.post(
        f"{API}/approvals",
        headers=scene.auth("reviewer-a", scene.tenant) | {"Idempotency-Key": uuid4().hex},
        json={
            "creative_id": creative_id,
            "creative_version": 1,
            "channel_account_ids": [str(account) for account in accounts],
            "manifest_sha256": view["manifest_sha256"],
            "decision": "APPROVE",
            "expected_sequence": view["latest_sequence"],
        },
    )
    assert decided.status_code == 201, decided.text
    return {"view": view, "approval_id": decided.json()["approval_id"]}


async def _publish(
    scene: Scene,
    creative_id: str,
    approved: dict[str, Any],
    account: UUID,
    assets: Sequence[UUID],
) -> httpx.Response:
    return await scene.client.post(
        PUBLICATIONS,
        headers=scene.headers(**{"Idempotency-Key": uuid4().hex}),
        json={
            "creative_id": creative_id,
            "creative_version": 1,
            "approval_id": approved["approval_id"],
            "approval_manifest_hash": approved["view"]["manifest_sha256"],
            "channel_account_id": str(account),
            "content_type": "multi_image",
            "asset_ids": [str(asset) for asset in assets],
            "publish_now": True,
        },
    )


async def _read(scene: Scene, publication_id: str) -> dict[str, Any]:
    response = await scene.client.get(f"{PUBLICATIONS}/{publication_id}", headers=scene.headers())
    assert response.status_code == 200, response.text
    body: dict[str, Any] = response.json()
    return body


async def _keys(scene: Scene, assets: Sequence[UUID]) -> list[str]:
    async with scene.sessions() as db:
        await bind_tenant(db, scene.tenant)
        keys = {row.id: row.s3_key for row in await db.execute(select(Asset.id, Asset.s3_key))}
    return [keys[asset] for asset in assets]


def _signed_key(url: str) -> str:
    # https://media.example.test/<key>?X-Amz-Signature=...
    return url.split("/", 3)[3].split("?")[0]


def _carousel(nets: Networks) -> tuple[dict[str, str], list[str]]:
    # The published carousel container's form, and the signed keys of its items in its order.
    [post] = [
        c
        for c in nets.threads.containers.values()
        if c.status == "PUBLISHED" and c.form["media_type"] == "CAROUSEL"
    ]
    children = post.form["children"].split(",")
    return post.form, [_signed_key(nets.threads.containers[c].form["image_url"]) for c in children]


def _linkedin_order(nets: Networks) -> list[str]:
    # The object keys of the published LinkedIn post's images, in the post's order.
    [post] = nets.linkedin.posts
    media = nets.media
    assert isinstance(media, KeyedMedia)
    return [media.served[nets.linkedin.assets[urn].data] for urn in post.media_ids]


# ---- approved and published in the approved order


async def test_an_image_list_is_approved_for_threads_and_linkedin_and_published_in_order(
    scene: Scene, nets: Networks, connection: AsyncConnection
) -> None:
    threads, linkedin = (
        nets.accounts[AccountChannel.THREADS],
        nets.accounts[AccountChannel.LINKEDIN],
    )
    # Listed in another order than generated: that order is the post's.
    creative_id, order = await _image_list(scene, order=[2, 0, 1])
    approved = await _approve(scene, creative_id, [threads, linkedin])

    created = [await _publish(scene, creative_id, approved, a, order) for a in (threads, linkedin)]
    for response in created:
        assert response.status_code == 202, response.text
    await drive(scene, connection, nets.publishing(scene))

    manifest = approved["view"]["manifest"]
    assert [item["asset_id"] for item in manifest["assets"]] == [str(a) for a in order]
    assert {a["channel"] for a in manifest["placement"]["channel_accounts"]} == {
        "threads",
        "linkedin",
    }
    for response in created:
        read = await _read(scene, response.json()["publication_id"])
        assert (read["state"], read["state_code"]) == ("PUBLISHED", None), read
        assert read["asset_ids"] == [str(a) for a in order]
    keys = await _keys(scene, order)
    form, carousel = _carousel(nets)
    assert carousel == keys
    assert form["text"]
    # Threads' AI label goes on the carousel, never on its items.
    assert form.get("is_made_with_ai") == "true"
    assert len(nets.threads.published()) == 1
    assert nets.threads.published()[0].media_type == "CAROUSEL_ALBUM"
    assert _linkedin_order(nets) == keys
    assert len(nets.linkedin.posts[0].media_ids) == 3


async def test_a_publication_with_the_images_in_another_order_is_refused(
    scene: Scene, nets: Networks
) -> None:
    threads, linkedin = (
        nets.accounts[AccountChannel.THREADS],
        nets.accounts[AccountChannel.LINKEDIN],
    )
    creative_id, assets = await _image_list(scene)
    approved = await _approve(scene, creative_id, [threads, linkedin])

    swapped = [assets[1], assets[0], assets[2]]
    refused = [
        await _publish(scene, creative_id, approved, threads, swapped),
        await _publish(scene, creative_id, approved, linkedin, assets[:2]),
    ]

    for response in refused:
        assert response.status_code == 409, response.text
        assert response.json()["details"]["reason"] == "APPROVAL_MISMATCH"
    assert nets.threads.calls == []
    assert nets.linkedin.posts == []


# ---- what blocks the approval


async def test_a_list_over_the_network_limit_blocks_the_approval_for_that_account(
    scene: Scene, nets: Networks, monkeypatch: pytest.MonkeyPatch
) -> None:
    threads, linkedin = (
        nets.accounts[AccountChannel.THREADS],
        nets.accounts[AccountChannel.LINKEDIN],
    )
    # As if Threads took two images per carousel: three are over its limit, not LinkedIn's.
    record = channel_capabilities.RECORDS[Network.THREADS]
    formats = tuple(
        rule.model_copy(update={"max_items": 2})
        if rule.content_type is ContentType.MULTI_IMAGE
        else rule
        for rule in record.formats
    )
    records = dict(channel_capabilities.RECORDS)
    records[Network.THREADS] = record.model_copy(update={"formats": formats})
    monkeypatch.setattr(channel_capabilities, "RECORDS", MappingProxyType(records))
    creative_id, _ = await _image_list(scene)

    view = await _manifest(scene, creative_id, [threads, linkedin])

    assert not view["approvable"]
    blockers = [b for b in view["blockers"] if b["code"] == "MEDIA_ITEMS_NOT_SUPPORTED"]
    assert [b["channel_account_id"] for b in blockers] == [str(threads)]
    assert "asset_id" not in blockers[0]
    assert "3 images" in blockers[0]["message"]


async def test_an_x_account_takes_no_image_list(scene: Scene, nets: Networks) -> None:
    x, threads = nets.accounts[AccountChannel.X], nets.accounts[AccountChannel.THREADS]
    creative_id, _ = await _image_list(scene)

    view = await _manifest(scene, creative_id, [x, threads])

    blockers = [(b["code"], b["channel_account_id"]) for b in view["blockers"]]
    assert blockers == [("ACCOUNT_FORMAT_NOT_SUPPORTED", str(x))]


async def test_an_image_without_a_validation_blocks_naming_its_position(
    scene: Scene, nets: Networks
) -> None:
    threads = nets.accounts[AccountChannel.THREADS]
    creative_id, assets = await _image_list(scene, validated=[0, 2])

    view = await _manifest(scene, creative_id, [threads])

    assert [(b["code"], b.get("asset_id"), b.get("position")) for b in view["blockers"]] == [
        ("IMAGE_NOT_VALIDATED", str(assets[1]), 1)
    ]


# ---- a lost answer


async def test_a_lost_threads_carousel_answer_is_reconciled_without_a_second_post(
    scene: Scene, nets: Networks, connection: AsyncConnection
) -> None:
    threads = nets.accounts[AccountChannel.THREADS]
    creative_id, assets = await _image_list(scene)
    approved = await _approve(scene, creative_id, [threads])
    nets.threads.fail("publish", ("apply", httpx.ReadTimeout("answer lost")))
    created = await _publish(scene, creative_id, approved, threads, assets)
    assert created.status_code == 202, created.text

    await drive(scene, connection, nets.publishing(scene))
    read = await _read(scene, created.json()["publication_id"])

    assert read["state"] == "PUBLISHED", read
    assert [post.id for post in nets.threads.published()] == [read["provider_post_id"]]
    assert [operation for operation, _ in nets.threads.calls].count("publish") == 1
    assert _carousel(nets)[1] == await _keys(scene, assets)


async def test_a_lost_linkedin_multi_image_answer_is_reconciled_without_a_second_post(
    scene: Scene, nets: Networks, connection: AsyncConnection
) -> None:
    linkedin = nets.accounts[AccountChannel.LINKEDIN]
    creative_id, assets = await _image_list(scene)
    approved = await _approve(scene, creative_id, [linkedin])
    nets.linkedin.post_faults.append("timeout_after_create")
    created = await _publish(scene, creative_id, approved, linkedin, assets)
    assert created.status_code == 202, created.text

    await drive(scene, connection, nets.publishing(scene), rounds=10)
    read = await _read(scene, created.json()["publication_id"])

    assert read["state"] == "PUBLISHED", read
    [post] = nets.linkedin.posts
    assert read["provider_post_id"] == post.urn
    creates = [
        r for r in nets.linkedin.requests if r.method == "POST" and r.url.path == "/rest/posts"
    ]
    assert len(creates) == 1
    attempt = (await scene.attempts(read["publication_id"]))[0]
    assert attempt.publish_requested_at is not None
    assert _linkedin_order(nets) == await _keys(scene, assets)


# ---- the placement rules, unit level


def _items(count: int, mime_type: str = "image/png", size: int = 2048) -> list[ManifestAsset]:
    return [
        ManifestAsset(
            asset_id=uuid4(),
            checksum_sha256="0" * 64,
            s3_version_id=None,
            mime_type=mime_type,
            size_bytes=size,
            width_px=1080,
            height_px=1080,
        )
        for _ in range(count)
    ]


@pytest.mark.parametrize(
    ("network", "fits"),
    [(Channel.THREADS, True), (Channel.LINKEDIN, True), (Channel.X, False)],
)
def test_which_networks_take_an_image_list(network: Channel, fits: bool) -> None:
    assert (
        draft_fits_network(
            Channel.FACEBOOK,
            PostFormat.FEED_IMAGE,
            network,
            mime_type=None,
            has_link=False,
            item_mime_types=["image/png", "image/png"],
        )
        is fits
    )


@pytest.mark.parametrize("network", [Channel.THREADS, Channel.LINKEDIN])
def test_the_network_limits_of_an_image_list(network: Channel) -> None:
    record = channel_capabilities.RECORDS[Network(network.value)]
    rule = format_rule(record, ContentType.MULTI_IMAGE)
    assert rule is not None
    assert rule.max_items is not None
    too_many = rule.max_items + 1

    assert item_refusals(network, PostFormat.FEED_IMAGE, _items(2)) == []
    [over] = item_refusals(network, PostFormat.FEED_IMAGE, _items(too_many))
    assert over.position is None
    assert over.details["reason"] == "MEDIA_ITEM_COUNT"
    assert over.details["max_items"] == rule.max_items
    webp = _items(2)
    webp[1] = _items(1, "image/webp")[0]
    [refused] = item_refusals(network, PostFormat.FEED_IMAGE, webp)
    assert (refused.position, refused.details["reason"]) == (1, "MEDIA_TYPE_MISMATCH")


def test_a_threads_carousel_image_over_its_image_size_is_refused() -> None:
    # Threads' carousel rule names no types or size: its image rule does (JPEG, PNG, 8 MB).
    items = _items(2) + _items(1, size=9_000_000)
    [refused] = item_refusals(Channel.THREADS, PostFormat.FEED_IMAGE, items)
    assert (refused.position, refused.details["reason"]) == (2, "MEDIA_TOO_LARGE")
