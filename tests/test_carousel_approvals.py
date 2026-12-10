# NRC-32: approving an ordered image list (Instagram carousel, Facebook multi-photo post) and
# publishing it through NRC-12's real dispatch guard. Instagram and Facebook are faked
# (FakeInstagram, FakeMeta; no network); image runs are inserted as NRC-8 stores them.

import hashlib
import json
from collections.abc import Callable, Sequence
from typing import Any
from uuid import UUID

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncConnection

from app.api.routes.publications import get_approval_guard
from app.core.errors import ApprovalNotFreshError
from app.db.session import bind_tenant
from app.models import Asset, AssetArchiveEvent
from app.models.enums import ArchiveAction, Channel, Outcome
from app.schemas.approvals import ApprovalManifest
from app.services import approvals
from app.services.approval_gate import manifest_sha256
from app.services.approval_placement import DispatchPlacement
from app.services.providers.instagram_publisher import ContainerKind
from app.services.publication_approval import build_approval_guard
from app.workers.publications import Publishing
from tests.approval_flow import (
    API,
    add_image,
    create_creative,
    decide,
    get_manifest,
    history,
    image_pin,
    image_run,
    validate,
)
from tests.conftest import AuthHeaders, Sessions, World, owner_session
from tests.publication_world import PUBLICATIONS, FakeGuard, FakeMedia, FakeMeta, Scene
from tests.social_world import Api

# add_image stores generated images in this bucket; the worker signs URLs only for its own one.
IMAGE_BUCKET = "synthetic-test"
ITEMS = f"{API}/creatives/{{}}/media-items"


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
    # The FakeGuard stays empty: every clearance here comes from the real guard.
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


async def _draft(
    scene: Scene, *, channel: str = "instagram", images: int = 3, validated: Sequence[int] = ()
) -> tuple[str, list[UUID]]:
    """A draft for channel with brief and caption validated and images generated for it (JPEG on
    Instagram, PNG on Facebook). validated: the images with a current image run (default all).
    """
    tenant = scene.world.a
    creative = await create_creative(scene.client, scene.auth, tenant, channel=channel)
    for kind in ("brief", "text"):
        await validate(
            scene.client, scene.auth, tenant.tenant_id, creative["id"], 1, kind, scene.sessions
        )
    mime_type = "image/jpeg" if channel == "instagram" else "image/png"
    checked = set(validated or range(images))
    assets = []
    async with owner_session(scene.connection, tenant.tenant_id) as db:
        for position in range(images):
            asset_id, checksum = await add_image(db, tenant, creative["id"], 1, mime_type=mime_type)
            if position in checked:
                pin = await image_pin(db, asset_id)
                db.add(image_run(tenant, creative["id"], 1, checksum, pin=pin))
            assets.append(asset_id)
    return creative["id"], assets


async def _set_items(
    scene: Scene, creative_id: str, assets: Sequence[UUID], *, version: int = 1
) -> httpx.Response:
    return await scene.client.put(
        ITEMS.format(creative_id),
        headers=scene.auth("creator-a", scene.tenant, **{"If-Match": f'"{version}"'}),
        json={"asset_ids": [str(asset) for asset in assets]},
    )


async def _approve(scene: Scene, creative_id: str, account: UUID) -> dict[str, Any]:
    view = await get_manifest(scene.client, scene.auth, scene.tenant, creative_id, account=account)
    assert view["approvable"], view["blockers"]
    response = await decide(scene.client, scene.auth, scene.tenant, view)
    assert response.status_code == 201, response.text
    return {"view": view, "approval": response.json()}


def _publication(
    scene: Scene, creative_id: str, approved: dict[str, Any], account: UUID, assets: Sequence[UUID]
) -> dict[str, object]:
    body = scene.body(
        UUID(creative_id),
        UUID(approved["approval"]["approval_id"]),
        content_type="multi_image",
        asset_ids=assets,
        account=account,
    )
    body["approval_manifest_hash"] = approved["view"]["manifest_sha256"]
    return body


def _real_guard(scene: Scene) -> Publishing:
    guard = build_approval_guard()
    assert guard is not None
    return scene.publishing(guard=guard)


async def _keys(scene: Scene, assets: Sequence[UUID]) -> list[str]:
    async with scene.sessions() as db:
        await bind_tenant(db, scene.tenant)
        keys = {row.id: row.s3_key for row in await db.execute(select(Asset.id, Asset.s3_key))}
    return [keys[asset] for asset in assets]


async def _read(scene: Scene, publication_id: str) -> dict[str, Any]:
    response = await scene.client.get(f"{PUBLICATIONS}/{publication_id}", headers=scene.headers())
    assert response.status_code == 200, response.text
    body: dict[str, Any] = response.json()
    return body


# ---- Instagram carousel, end to end.


async def test_a_three_image_carousel_is_approved_and_published_in_order(scene: Scene) -> None:
    creative_id, assets = await _draft(scene)
    carousel = [assets[2], assets[0], assets[1]]

    listed = await _set_items(scene, creative_id, carousel)
    approved = await _approve(scene, creative_id, scene.ig_account)
    created = await scene.post(
        _publication(scene, creative_id, approved, scene.ig_account, carousel)
    )
    assert created.status_code == 202, created.text
    assert await scene.run(publishing=_real_guard(scene)) == 1

    assert listed.status_code == 200, listed.text
    assert listed.json()["asset_ids"] == [str(asset) for asset in carousel]
    assert listed.json()["revision"] == 1
    manifest = approved["view"]["manifest"]
    assert [item["asset_id"] for item in manifest["assets"]] == [str(a) for a in carousel]
    assert manifest["asset"] == manifest["assets"][0]
    image_runs = [run for run in manifest["validation_runs"] if run["input_kind"] == "image"]
    assert [run["asset_id"] for run in image_runs] == [str(a) for a in carousel]
    body = await _read(scene, created.json()["publication_id"])
    assert body["state"] == "PUBLISHED", body
    assert body["asset_ids"] == [str(asset) for asset in carousel]
    assert scene.instagram.seen_kinds == [ContainerKind.CAROUSEL_IMAGE] * 3
    signed = [url.split("/", 3)[3].split("?")[0] for url in scene.instagram.seen_urls]
    assert signed == await _keys(scene, carousel)
    assert len(scene.instagram.seen_children) == 1
    assert len(scene.instagram.seen_children[0]) == 3
    assert scene.guard.calls == []


async def test_a_publication_with_the_images_in_another_order_is_refused(scene: Scene) -> None:
    creative_id, assets = await _draft(scene)
    await _set_items(scene, creative_id, assets)
    approved = await _approve(scene, creative_id, scene.ig_account)

    swapped = [assets[1], assets[0], assets[2]]
    refused = await scene.post(
        _publication(scene, creative_id, approved, scene.ig_account, swapped)
    )
    fewer = await scene.post(
        _publication(scene, creative_id, approved, scene.ig_account, assets[:2])
    )

    for response in (refused, fewer):
        assert response.status_code == 409, response.text
        assert response.json()["details"]["reason"] == "APPROVAL_MISMATCH"
    assert scene.instagram.calls == []


async def test_reordering_after_approval_makes_it_stale_and_dispatch_refuses_it(
    scene: Scene,
) -> None:
    creative_id, assets = await _draft(scene)
    await _set_items(scene, creative_id, assets)
    approved = await _approve(scene, creative_id, scene.ig_account)
    created = await scene.post(_publication(scene, creative_id, approved, scene.ig_account, assets))
    assert created.status_code == 202, created.text

    reordered = await _set_items(scene, creative_id, [assets[2], assets[1], assets[0]])
    assert await scene.run(publishing=_real_guard(scene)) == 1

    assert reordered.json()["revision"] == 2
    body = await _read(scene, created.json()["publication_id"])
    assert (body["state"], body["state_code"]) == ("BLOCKED", "APPROVAL_NOT_FRESH")
    assert scene.instagram.calls == []
    [read] = (await history(scene.client, scene.auth, scene.tenant, creative_id))["items"]
    assert read["approval_id"] == approved["approval"]["approval_id"]
    assert read["fresh"] is False
    assert "ASSET_CHANGED" in read["stale_reasons"]
    asset_changed = [item for item in read["invalidations"] if item["reason"] == "ASSET_CHANGED"]
    assert asset_changed[0]["details"]["approved_asset_ids"] == [str(a) for a in assets]
    assert asset_changed[0]["details"]["current_asset_ids"] == [
        str(assets[2]),
        str(assets[1]),
        str(assets[0]),
    ]


async def test_removing_an_image_after_approval_makes_it_stale(scene: Scene) -> None:
    creative_id, assets = await _draft(scene)
    await _set_items(scene, creative_id, assets)
    approved = await _approve(scene, creative_id, scene.ig_account)

    await _set_items(scene, creative_id, assets[:2])

    async with scene.sessions() as db:
        await bind_tenant(db, scene.tenant)
        with pytest.raises(ApprovalNotFreshError) as stale:
            await approvals.assert_dispatch_allowed(
                db,
                scene.tenant,
                UUID(approved["approval"]["approval_id"]),
                placement=DispatchPlacement(Channel.INSTAGRAM, scene.ig_account),
            )
    assert stale.value.details is not None
    reasons = stale.value.details["stale_reasons"]
    assert isinstance(reasons, list)
    assert "ASSET_CHANGED" in reasons


# ---- The review queue and the drafts list (app.services.review_status).


async def _review_states(scene: Scene, creative_id: str) -> tuple[str | None, str]:
    # The version's state in the review queue (None: not listed) and in the drafts list.
    queue = await scene.client.post(
        f"{API}/approvals/search",
        headers=scene.auth("reviewer-a", scene.tenant),
        json={"sort": "submitted_at", "direction": "desc", "page": 1, "page_size": 50},
    )
    drafts = await scene.client.post(
        f"{API}/creatives/search",
        headers=scene.auth("creator-a", scene.tenant),
        json={"sort": "updated_at", "direction": "desc", "page": 1, "page_size": 50},
    )
    assert queue.status_code == 200, queue.text
    assert drafts.status_code == 200, drafts.text
    queued = {
        (item["creative_id"], item["creative_version"]): item["state"]
        for item in queue.json()["items"]
    }
    review = {item["id"]: item["review"] for item in drafts.json()["items"]}
    return queued.get((creative_id, 1)), review[creative_id]


async def test_a_list_with_one_unchecked_image_does_not_wait_for_review(scene: Scene) -> None:
    creative_id, assets = await _draft(scene, validated=(0, 2))
    alone = await _review_states(scene, creative_id)

    await _set_items(scene, creative_id, assets)
    listed = await _review_states(scene, creative_id)
    async with owner_session(scene.connection, scene.tenant) as db:
        checksum = await db.scalar(select(Asset.checksum_sha256).where(Asset.id == assets[1]))
        assert checksum is not None
        pin = await image_pin(db, assets[1])
        db.add(image_run(scene.world.a, creative_id, 1, checksum, pin=pin))
    checked = await _review_states(scene, creative_id)

    # Without a list the newest image's run is enough; the list needs one per image.
    assert alone == ("PENDING", "PENDING")
    assert listed == (None, "NOT_SUBMITTED")
    assert checked == ("PENDING", "PENDING")


async def test_a_list_image_whose_newest_run_failed_does_not_wait_for_review(
    scene: Scene,
) -> None:
    creative_id, assets = await _draft(scene)
    await _set_items(scene, creative_id, assets)
    # The third image fails again, then the first passes again: the version's newest image run
    # passed, but the third image's newest run did not.
    async with owner_session(scene.connection, scene.tenant) as db:
        for asset_id, outcome in ((assets[2], Outcome.FAIL), (assets[0], Outcome.PASS)):
            checksum = await db.scalar(select(Asset.checksum_sha256).where(Asset.id == asset_id))
            assert checksum is not None
            pin = await image_pin(db, asset_id)
            db.add(image_run(scene.world.a, creative_id, 1, checksum, pin=pin, outcome=outcome))
            await db.flush()

    assert await _review_states(scene, creative_id) == (None, "NOT_SUBMITTED")


async def _add_image_run(
    scene: Scene, creative_id: str, asset_id: UUID, outcome: Outcome | None = None
) -> None:
    async with owner_session(scene.connection, scene.tenant) as db:
        checksum = await db.scalar(select(Asset.checksum_sha256).where(Asset.id == asset_id))
        assert checksum is not None
        pin = await image_pin(db, asset_id)
        db.add(image_run(scene.world.a, creative_id, 1, checksum, pin=pin, outcome=outcome))


async def test_a_failed_run_of_a_removed_image_does_not_hold_the_list_back(
    scene: Scene,
) -> None:
    creative_id, assets = await _draft(scene)
    await _set_items(scene, creative_id, assets[:2])
    # The newest image run of the version, but of an image the list no longer holds.
    await _add_image_run(scene, creative_id, assets[2], Outcome.FAIL)

    assert await _review_states(scene, creative_id) == ("PENDING", "PENDING")


async def test_a_fresh_list_approval_starting_with_an_upload_is_approved_in_the_lists(
    scene: Scene,
) -> None:
    # The list's first image is an upload, not the version's newest generated image: the
    # approval is judged by the list, as the gate judges it.
    creative_id, assets = await _draft(scene, channel="facebook", images=1)
    upload = await scene.add_upload(mime_type="image/png", channels=["facebook"])
    await _set_items(scene, creative_id, [upload, assets[0]])
    await _add_image_run(scene, creative_id, upload)
    await _approve(scene, creative_id, scene.account)

    effective = await history(scene.client, scene.auth, scene.tenant, creative_id)

    assert effective["effective"]["state"] == "APPROVED"
    assert await _review_states(scene, creative_id) == ("APPROVED", "APPROVED")


async def test_a_list_reordered_after_approval_is_stale_in_the_lists(scene: Scene) -> None:
    creative_id, assets = await _draft(scene)
    await _set_items(scene, creative_id, assets)
    await _approve(scene, creative_id, scene.ig_account)
    approved = await _review_states(scene, creative_id)

    await _set_items(scene, creative_id, [assets[1], assets[0], assets[2]])
    effective = await history(scene.client, scene.auth, scene.tenant, creative_id)

    assert approved == ("APPROVED", "APPROVED")
    assert effective["effective"]["state"] == "STALE"
    assert await _review_states(scene, creative_id) == ("STALE", "STALE")


# ---- What blocks approving a list.


async def test_an_image_without_a_validation_blocks_naming_its_position(scene: Scene) -> None:
    creative_id, assets = await _draft(scene, validated=(0, 2))
    await _set_items(scene, creative_id, assets)

    view = await get_manifest(
        scene.client, scene.auth, scene.tenant, creative_id, account=scene.ig_account
    )

    assert view["approvable"] is False
    assert view["blockers"] == [
        {
            "code": "IMAGE_NOT_VALIDATED",
            "message": "This image has no stored validation under the active policy.",
            "input_kind": "image",
            "validation_run_id": None,
            "rule_id": None,
            "channel_account_id": None,
            "asset_id": str(assets[1]),
            "position": 1,
        }
    ]
    image_runs = [r for r in view["manifest"]["validation_runs"] if r["input_kind"] == "image"]
    assert [run["asset_id"] for run in image_runs] == [str(assets[0]), str(assets[2])]
    refused = await decide(scene.client, scene.auth, scene.tenant, view)
    assert refused.status_code == 409, refused.text


async def test_a_single_image_manifest_hashes_exactly_as_before(scene: Scene) -> None:
    creative_id, _ = await _draft(scene, images=1)

    view = await get_manifest(
        scene.client, scene.auth, scene.tenant, creative_id, account=scene.ig_account
    )

    manifest = view["manifest"]
    assert list(manifest) == [
        "manifest_schema",
        "creative",
        "content",
        "placement",
        "asset",
        "study",
        "policy",
        "validation_runs",
        "media_authorizations",
    ]
    assert [list(run) for run in manifest["validation_runs"]] == [
        ["input_kind", "validation_run_id", "outcome", "input_hash", "policy_bundle_version"]
    ] * 3
    canonical = json.dumps(manifest, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    assert view["manifest_sha256"] == hashlib.sha256(canonical.encode()).hexdigest()
    assert manifest_sha256(ApprovalManifest.model_validate(manifest)) == view["manifest_sha256"]
    assert view["approvable"], view["blockers"]


# ---- Facebook multi-photo post.


async def test_a_facebook_multi_photo_post_is_approved_and_published_in_order(
    scene: Scene,
) -> None:
    creative_id, assets = await _draft(scene, channel="facebook", images=2)
    photos = [assets[1], assets[0]]

    await _set_items(scene, creative_id, photos)
    approved = await _approve(scene, creative_id, scene.account)
    created = await scene.post(_publication(scene, creative_id, approved, scene.account, photos))
    assert created.status_code == 202, created.text
    assert await scene.run(publishing=_real_guard(scene)) == 1

    body = await _read(scene, created.json()["publication_id"])
    assert body["state"] == "PUBLISHED", body
    assert body["asset_ids"] == [str(asset) for asset in photos]
    signed = [url.split("/", 3)[3].split("?")[0] for url in scene.meta.seen_urls]
    assert signed == await _keys(scene, photos)
    assert scene.meta.calls.count("publish_multi_photo") == 1


async def test_an_instagram_carousel_draft_also_covers_a_facebook_page(scene: Scene) -> None:
    creative_id, assets = await _draft(scene)
    await _set_items(scene, creative_id, assets)
    accounts = [scene.ig_account, scene.account]

    view = await scene.client.get(
        f"{API}/creatives/{creative_id}/approval-manifest",
        headers=scene.auth("reviewer-a", scene.tenant),
        params=[("channel_account_ids", str(account)) for account in accounts],
    )

    assert view.status_code == 200, view.text
    assert (view.json()["approvable"], view.json()["blockers"]) == (True, [])
    assert len(view.json()["manifest"]["assets"]) == 3


# ---- Setting the list.


async def test_the_list_takes_only_what_the_network_publishes_as_one_post(scene: Scene) -> None:
    creative_id, assets = await _draft(scene, images=11)
    story = await create_creative(scene.client, scene.auth, scene.world.a, channel="instagram")
    upload = await scene.add_upload(mime_type="image/jpeg", channels=["instagram"])

    too_many = await _set_items(scene, creative_id, assets)
    one = await _set_items(scene, creative_id, assets[:1])
    repeated = await _set_items(scene, creative_id, [assets[0], assets[0]])
    as_uploaded = await _set_items(scene, creative_id, [assets[0], upload])
    old_version = await _set_items(scene, creative_id, assets[:2], version=2)
    unknown = await _set_items(scene, story["id"], assets[:2])

    assert too_many.status_code == 409, too_many.text
    assert too_many.json()["code"] == "MEDIA_ITEMS_NOT_SUPPORTED"
    assert too_many.json()["details"] == {
        "reason": "MEDIA_ITEM_COUNT",
        "count": 11,
        "min_items": 2,
        "max_items": 10,
    }
    assert (one.status_code, repeated.status_code) == (422, 422)
    # Instagram takes only images this service encoded: an upload as uploaded is not listable.
    assert as_uploaded.status_code == 404, as_uploaded.text
    assert as_uploaded.json()["details"] == {"asset_ids": [str(upload)]}
    assert old_version.status_code == 412, old_version.text
    # Another creative's images are not this version's.
    assert unknown.status_code == 404, unknown.text
    listed = await scene.client.get(
        ITEMS.format(creative_id), headers=scene.auth("creator-a", scene.tenant)
    )
    assert listed.json() == {
        "creative_id": creative_id,
        "creative_version": 1,
        "revision": 0,
        "asset_ids": [],
        "set_by": None,
        "set_at": None,
    }


async def test_a_story_version_cannot_list_images(scene: Scene) -> None:
    created = await scene.client.post(
        f"{API}/creatives",
        headers=scene.auth("creator-a", scene.tenant, **{"Idempotency-Key": "story-list-1"}),
        json={
            "study_id": str(scene.world.a.study_id),
            "prompt": "Invite adults with high blood pressure to learn about our study.",
            "language": "en",
            "channel": "instagram",
            "post_format": "story_image",
        },
    )
    assert created.status_code == 201, created.text
    creative_id = created.json()["id"]
    async with owner_session(scene.connection, scene.tenant) as db:
        first, _ = await add_image(db, scene.world.a, creative_id, 1, mime_type="image/jpeg")
        second, _ = await add_image(db, scene.world.a, creative_id, 1, mime_type="image/jpeg")

    refused = await _set_items(scene, creative_id, [first, second])

    assert refused.status_code == 409, refused.text
    assert refused.json()["details"] == {
        "reason": "POST_FORMAT",
        "channel": "instagram",
        "post_format": "story_image",
    }


async def test_a_facebook_list_may_use_an_uploaded_image_of_the_study(scene: Scene) -> None:
    creative_id, assets = await _draft(scene, channel="facebook", images=1)
    upload = await scene.add_upload(mime_type="image/png", channels=["facebook"])

    listed = await _set_items(scene, creative_id, [upload, assets[0]])
    again = await _set_items(scene, creative_id, [upload, assets[0]])
    view = await get_manifest(
        scene.client, scene.auth, scene.tenant, creative_id, account=scene.account
    )

    assert listed.status_code == 200, listed.text
    # The same list again changes nothing.
    assert again.json()["revision"] == 1
    assert [item["asset_id"] for item in view["manifest"]["assets"]] == [
        str(upload),
        str(assets[0]),
    ]
    assert [item["upload_id"] for item in view["manifest"]["media_authorizations"]] == [str(upload)]
    # The upload has no image run of this version yet.
    assert [(b["code"], b.get("position")) for b in view["blockers"]] == [
        ("IMAGE_NOT_VALIDATED", 0)
    ]


# ---- Archived images (NRC-3's library) in a list.


async def test_an_image_a_draft_lists_cannot_be_archived(scene: Scene) -> None:
    # As a draft's current single image: 409 ASSET_IN_USE naming the draft. An uploaded image
    # belongs to no version, so only the list holds it.
    creative_id, assets = await _draft(scene, channel="facebook", images=2)
    upload = await scene.add_upload(mime_type="image/png", channels=["facebook"])
    await _set_items(scene, creative_id, [upload, assets[0]])

    in_use = await scene.client.post(
        f"{API}/assets/{upload}/archive", headers=scene.auth("creator-a", scene.tenant), json={}
    )
    changed = await _set_items(scene, creative_id, assets)
    dropped = await scene.client.post(
        f"{API}/assets/{upload}/archive", headers=scene.auth("creator-a", scene.tenant), json={}
    )

    assert in_use.status_code == 409, in_use.text
    assert (in_use.json()["code"], in_use.json()["details"]) == (
        "ASSET_IN_USE",
        {"creatives": [creative_id]},
    )
    # Once the list no longer holds it, nothing does.
    assert changed.status_code == 200, changed.text
    assert dropped.status_code == 200, dropped.text


async def test_an_archived_image_in_the_list_blocks_naming_its_position(scene: Scene) -> None:
    creative_id, assets = await _draft(scene)
    await _set_items(scene, creative_id, assets)
    # Archived anyway: an event stored before this list existed, or by an older build.
    async with owner_session(scene.connection, scene.tenant) as db:
        db.add(
            AssetArchiveEvent(
                tenant_id=scene.tenant,
                asset_id=assets[1],
                action=ArchiveAction.ARCHIVED,
                actor="creator-a",
                reason="Wrong study photo",
            )
        )

    view = await get_manifest(
        scene.client, scene.auth, scene.tenant, creative_id, account=scene.ig_account
    )

    assert view["approvable"] is False
    assert view["blockers"] == [
        {
            "code": "ASSET_ARCHIVED",
            "message": "This image was removed from the library. Restore it or change the image "
            "list.",
            "input_kind": None,
            "validation_run_id": None,
            "rule_id": None,
            "channel_account_id": None,
            "asset_id": str(assets[1]),
            "position": 1,
        }
    ]
    refused = await decide(scene.client, scene.auth, scene.tenant, view)
    assert refused.status_code == 409, refused.text
