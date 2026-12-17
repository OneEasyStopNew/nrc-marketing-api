# NRC-49: create -> validate -> approve -> publish with NRC-12's real dispatch guard (no FakeGuard),
# in the API (marketing_app) and in the worker (marketing_worker, so its grants are exercised).
# Meta and Instagram are faked (FakeMeta, FakeInstagram; no network). Image validation (NRC-8)
# is not stored by the API yet, so the image's validation run is inserted exactly as NRC-8 will
# store it (tests/approval_flow.py).

import hashlib
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from io import BytesIO
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from PIL import Image
from pydantic import SecretStr
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession

from app.api.routes.publications import get_approval_guard
from app.core.config import get_settings
from app.db.session import bind_tenant
from app.models import ApprovalInvalidation, Asset, OutboxEvent, Publication, StudySnapshot
from app.models.channel_accounts import AccountChannel
from app.models.enums import FORMAT_SPECS, Channel, PostFormat
from app.services import approval_gate
from app.services.providers.instagram_publisher_simulator import SimulatedInstagramPublisher
from app.services.providers.meta_publisher_simulator import SimulatedMetaPublisher
from app.services.publication_approval import build_approval_guard
from app.workers.publications import Publishing
from scripts.seed_simulated_page import seed_simulated_instagram, seed_simulated_page
from tests.approval_flow import (
    CAPTION,
    CLEAN_PROMPT,
    add_image,
    create_creative,
    decide,
    get_manifest,
    image_pin,
    image_run,
    validate,
)
from tests.conftest import BUCKET, AuthHeaders, Sessions, World, needs_seaweedfs, owner_session
from tests.instagram_upload_world import (
    add_stored_upload,
    assert_instagram_ready,
    attach,
    stored_bytes,
)
from tests.publication_world import KEY, PUBLICATIONS, FakeGuard, FakeMedia, FakeMeta, Scene
from tests.social_world import Api
from tests.video_world import finish_video_run, video_asset

# add_image stores generated images in this bucket; the worker signs URLs only for its own one.
IMAGE_BUCKET = "synthetic-test"


@pytest.fixture
def app_overrides() -> dict[Callable[..., object], Callable[..., object]]:
    # The API's guard comes from the production builder: NRC-12's assert_dispatch_allowed.
    return {get_approval_guard: build_approval_guard}


@pytest.fixture
async def scene(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    connection: AsyncConnection,
    world: World,
    sessions: Sessions,
) -> Scene:
    # The FakeGuard is never used here: it stays empty, which proves the real guard ran.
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
    # The reviewer sees the brand's Pages through a view-only group (NRC-31).
    api = Api(client, auth, world.a.tenant_id)
    group = await api.new_group("Brand North reviewers")
    await api.member(group, "reviewer-a")
    await api.grant(group, built.set_id, "view")
    return built


async def _approved_image(
    scene: Scene, account: UUID, *, channel: str = "facebook", mime_type: str | None = None
) -> dict[str, Any]:
    """A creative for channel with brief, caption and image validated, approved by reviewer-a
    for account. The image is what generation stores for the channel (JPEG on Instagram) unless
    mime_type says otherwise. Returns the creative id, image id, approval id and manifest hash."""
    tenant = scene.world.a
    creative = await create_creative(scene.client, scene.auth, tenant, channel=channel)
    for kind in ("brief", "text"):
        await validate(
            scene.client, scene.auth, tenant.tenant_id, creative["id"], 1, kind, scene.sessions
        )
    stored_type = FORMAT_SPECS[(Channel(channel), PostFormat.FEED_IMAGE)].mime_type
    async with owner_session(scene.connection, tenant.tenant_id) as db:
        asset_id, checksum = await add_image(
            db, tenant, creative["id"], 1, mime_type=mime_type or stored_type
        )
        db.add(image_run(tenant, creative["id"], 1, checksum, pin=await image_pin(db, asset_id)))
    view = await get_manifest(
        scene.client, scene.auth, tenant.tenant_id, creative["id"], account=account
    )
    assert view["approvable"], view["blockers"]
    response = await decide(scene.client, scene.auth, tenant.tenant_id, view)
    assert response.status_code == 201, response.text
    return {
        "creative_id": UUID(creative["id"]),
        "asset_id": asset_id,
        "approval_id": UUID(response.json()["approval_id"]),
        "manifest_sha256": view["manifest_sha256"],
    }


async def _approve(scene: Scene, creative: str, asset_id: UUID, account: UUID) -> dict[str, Any]:
    # reviewer-a approves version 1 of creative, with its image asset_id, for account.
    view = await get_manifest(scene.client, scene.auth, scene.tenant, creative, account=account)
    assert view["approvable"], view["blockers"]
    response = await decide(scene.client, scene.auth, scene.tenant, view)
    assert response.status_code == 201, response.text
    return {
        "creative_id": UUID(creative),
        "asset_id": asset_id,
        "approval_id": UUID(response.json()["approval_id"]),
        "manifest_sha256": view["manifest_sha256"],
        "manifest": view["manifest"],
    }


def _publication(
    scene: Scene, approved: dict[str, Any], account: UUID, content_type: str = "image"
) -> dict[str, object]:
    body = scene.body(
        approved["creative_id"],
        approved["approval_id"],
        content_type=content_type,
        asset_id=approved["asset_id"],
        account=account,
    )
    body["approval_manifest_hash"] = approved["manifest_sha256"]
    return body


async def _read(scene: Scene, publication_id: str) -> dict[str, Any]:
    response = await scene.client.get(f"{PUBLICATIONS}/{publication_id}", headers=scene.headers())
    assert response.status_code == 200, response.text
    body: dict[str, Any] = response.json()
    return body


async def _invalidations(scene: Scene) -> set[tuple[str, str]]:
    async with scene.sessions() as db:
        await bind_tenant(db, scene.tenant)
        rows = await db.execute(select(ApprovalInvalidation.reason, ApprovalInvalidation.source))
        return {(str(reason), str(source)) for reason, source in rows}


def _real_guard(scene: Scene) -> Publishing:
    guard = build_approval_guard()
    assert guard is not None
    return scene.publishing(guard=guard)


async def test_an_approved_image_is_published_to_the_approved_page_through_the_real_guard(
    scene: Scene,
) -> None:
    approved = await _approved_image(scene, scene.account)

    created = await scene.post(_publication(scene, approved, scene.account))
    assert created.status_code == 202, created.text
    assert created.json()["state"] == "QUEUED"

    assert await scene.run(publishing=_real_guard(scene)) == 1

    body = await _read(scene, created.json()["publication_id"])
    assert (body["state"], body["state_code"], body["simulated"]) == ("PUBLISHED", None, False)
    assert body["permalink_url"] is not None
    assert scene.meta.calls == ["publish_photo", "post_status"]
    assert len(scene.media.signed) == 1  # one signed URL for the approved image
    # The real guard ran at scheduling (API role) and at dispatch (worker role); the fake never.
    assert scene.guard.calls == []
    assert await _invalidations(scene) == set()


async def test_of_two_pages_the_publisher_may_use_only_the_reviewed_one_is_eligible(
    scene: Scene,
) -> None:
    assert scene.social is not None
    page_a, page_b = scene.account, scene.social.a_fb2
    # NRC-31 lets publisher-a publish images to both Pages of the brand.
    for page in (page_a, page_b):
        check = await scene.client.post(
            "/v1/marketing/publish-checks",
            headers=scene.headers(),
            json={
                "account_id": str(page),
                "content_type": "image",
                "study_id": str(scene.world.a.study_id),
            },
        )
        assert check.status_code == 200, check.text
        assert check.json()["allowed"] is True, check.json()
    approved = await _approved_image(scene, page_a)

    to_b = await scene.post(_publication(scene, approved, page_b))

    assert to_b.status_code == 409, to_b.text
    assert to_b.json()["code"] == "PUBLICATION_NOT_ALLOWED"
    details = to_b.json()["details"]
    assert details["reason"] == "APPROVAL_PLACEMENT_MISMATCH"
    assert details["fields"] == ["channel_account_id"]
    assert details["approval_id"] == str(approved["approval_id"])
    async with scene.sessions() as db:
        await bind_tenant(db, scene.tenant)
        assert list(await db.scalars(select(Publication.id))) == []

    to_a = await scene.post(_publication(scene, approved, page_a))
    assert to_a.status_code == 202, to_a.text
    await scene.run(publishing=_real_guard(scene))

    body = await _read(scene, to_a.json()["publication_id"])
    assert (body["state"], body["channel_account_id"]) == ("PUBLISHED", str(page_a))
    assert scene.meta.calls == ["publish_photo", "post_status"]
    assert scene.guard.calls == []


async def test_a_dispatch_redirected_to_another_page_is_blocked_by_the_worker(
    scene: Scene,
) -> None:
    assert scene.social is not None
    other_page = scene.social.a_fb2
    approved = await _approved_image(scene, scene.account)
    created = await scene.post(_publication(scene, approved, scene.account))
    assert created.status_code == 202, created.text

    async def redirect(db: AsyncSession) -> None:
        # The row points at another Page after scheduling (a bug or a hand edit).
        await db.execute(
            update(Publication)
            .where(Publication.id == UUID(created.json()["publication_id"]))
            .values(channel_account_id=other_page)
        )

    await scene.owner(redirect)
    await scene.run(publishing=_real_guard(scene))

    body = await _read(scene, created.json()["publication_id"])
    assert (body["state"], body["state_code"]) == ("BLOCKED", "APPROVAL_PLACEMENT_MISMATCH")
    assert scene.meta.sends() == 0


# NRC-15: an Instagram post is made, approved and published like a Facebook one. An approval still
# covers one placement, so it is approved for the Instagram account, never reused across them.


async def test_an_instagram_creative_approved_for_the_instagram_account_is_published(
    scene: Scene,
) -> None:
    assert scene.social is not None
    instagram = scene.social.a_ig
    approved = await _approved_image(scene, instagram, channel="instagram")

    created = await scene.post(_publication(scene, approved, instagram))
    assert created.status_code == 202, created.text
    assert await scene.run(publishing=_real_guard(scene)) == 1

    body = await _read(scene, created.json()["publication_id"])
    # FakeInstagram is the Instagram simulator with scripted failures, so the post says so.
    assert (body["state"], body["state_code"], body["simulated"]) == (
        "PUBLISHED",
        "SIMULATED",
        True,
    )
    assert (body["channel"], body["channel_account_id"]) == ("instagram", str(instagram))
    assert body["permalink_url"] is not None
    assert body["attempts"][0]["provider_container_id"] is not None
    assert scene.instagram.calls == [
        "create_container",
        "container_status",
        "publishing_quota",
        "publish_container",
        "media_status",
    ]
    assert scene.instagram.seen_captions == [CAPTION]
    assert scene.meta.sends() == 0
    # The real guard cleared it at scheduling (API role), at dispatch and before the publish
    # mark (worker role); the fake guard was never asked and nothing was invalidated.
    assert scene.guard.calls == []
    assert await _invalidations(scene) == set()


async def test_an_approval_for_the_page_does_not_cover_the_brands_instagram_account(
    scene: Scene,
) -> None:
    # A Facebook version approved for the Page cannot be posted on Instagram: the approval names
    # another channel and account. The Instagram post needs its own Instagram version, approved
    # for the Instagram account (test above).
    assert scene.social is not None
    approved = await _approved_image(scene, scene.account)

    to_instagram = await scene.post(_publication(scene, approved, scene.social.a_ig))

    assert to_instagram.status_code == 409, to_instagram.text
    details = to_instagram.json()["details"]
    assert details["reason"] == "APPROVAL_PLACEMENT_MISMATCH"
    assert details["fields"] == ["channel", "channel_account_id"]
    async with scene.sessions() as db:
        await bind_tenant(db, scene.tenant)
        assert list(await db.scalars(select(Publication.id))) == []
    assert scene.instagram.calls == []
    assert scene.guard.calls == []


async def test_an_approval_for_the_instagram_account_does_not_cover_the_page(
    scene: Scene,
) -> None:
    assert scene.social is not None
    approved = await _approved_image(scene, scene.social.a_ig, channel="instagram")

    to_page = await scene.post(_publication(scene, approved, scene.account))

    assert to_page.status_code == 409, to_page.text
    details = to_page.json()["details"]
    assert details["reason"] == "APPROVAL_PLACEMENT_MISMATCH"
    assert details["fields"] == ["channel", "channel_account_id"]
    async with scene.sessions() as db:
        await bind_tenant(db, scene.tenant)
        assert list(await db.scalars(select(Publication.id))) == []
    assert scene.meta.calls == []


async def test_an_instagram_version_cannot_be_approved_for_the_page(scene: Scene) -> None:
    # The reviewer can only pick an account on the version's channel (404 otherwise, NRC-49).
    tenant = scene.world.a
    creative = await create_creative(scene.client, scene.auth, tenant, channel="instagram")

    manifest = await scene.client.get(
        f"/v1/marketing/creatives/{creative['id']}/approval-manifest",
        headers=scene.auth("reviewer-a", tenant.tenant_id),
        params={"channel_account_id": str(scene.account)},
    )

    assert manifest.status_code == 404, manifest.text


async def test_a_png_on_an_instagram_version_is_refused_at_scheduling(scene: Scene) -> None:
    # Generation stores Instagram images as JPEG and an attached upload's copy is JPEG too, so a
    # PNG can only be an image stored before NRC-15 or by hand: refused when the post is
    # scheduled, before anything is sent to Instagram.
    assert scene.social is not None
    instagram = scene.social.a_ig
    approved = await _approved_image(scene, instagram, channel="instagram", mime_type="image/png")

    refused = await scene.post(_publication(scene, approved, instagram))

    assert refused.status_code == 409, refused.text
    details = refused.json()["details"]
    assert (details["reason"], details["mime_type"]) == ("MEDIA_TYPE_MISMATCH", "image/png")
    assert scene.instagram.calls == []


async def test_a_dispatch_redirected_to_instagram_is_blocked_before_any_container(
    scene: Scene,
) -> None:
    assert scene.social is not None
    instagram = scene.social.a_ig
    approved = await _approved_image(scene, scene.account)
    created = await scene.post(_publication(scene, approved, scene.account))
    assert created.status_code == 202, created.text

    async def redirect(db: AsyncSession) -> None:
        # The row is pointed at the Instagram account after scheduling (a bug or a hand edit).
        await db.execute(
            update(Publication)
            .where(Publication.id == UUID(created.json()["publication_id"]))
            .values(channel_account_id=instagram, channel=AccountChannel.INSTAGRAM)
        )

    await scene.owner(redirect)
    await scene.run(publishing=_real_guard(scene))

    body = await _read(scene, created.json()["publication_id"])
    assert (body["state"], body["state_code"]) == ("BLOCKED", "APPROVAL_PLACEMENT_MISMATCH")
    assert body["attempts"][0]["provider_container_id"] is None
    assert scene.instagram.calls == []
    assert scene.meta.sends() == 0


async def test_an_approval_invalidated_after_scheduling_blocks_the_dispatch(
    scene: Scene,
) -> None:
    approved = await _approved_image(scene, scene.account)
    created = await scene.post(_publication(scene, approved, scene.account))
    assert created.status_code == 202, created.text

    # A new image is generated for the approved version: the approval no longer covers it.
    async with owner_session(scene.connection, scene.tenant) as db:
        await add_image(db, scene.world.a, str(approved["creative_id"]), 1)
    await scene.run(publishing=_real_guard(scene))

    body = await _read(scene, created.json()["publication_id"])
    assert (body["state"], body["state_code"]) == ("BLOCKED", "APPROVAL_NOT_FRESH")
    assert '"ASSET_CHANGED"' in body["state_message"]
    assert scene.meta.sends() == 0
    # The worker (marketing_worker) recorded the evidence through the guard.
    assert ("ASSET_CHANGED", "dispatch") in await _invalidations(scene)


async def test_a_story_approved_without_an_image_check_is_refused_until_the_image_is_checked(
    scene: Scene, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Before NRC-32 a Story image needed no image check, so an older Story approval can hold
    # none. Its scheduled post must be blocked with no provider call, and only a new approval of
    # the same image after the image check publishes (on the brand's other Page: the blocked post
    # still holds the first one).
    assert scene.social is not None
    tenant = scene.world.a
    # A Story is sent without a caption, so the brief (validated here) is its only text.
    creative = str(await scene.creative(caption=None, post_format="story_image"))
    async with owner_session(scene.connection, tenant.tenant_id) as db:
        asset_id, checksum = await add_image(db, tenant, creative, 1, mime_type="image/jpeg")
    with monkeypatch.context() as old_rules:
        old_rules.setattr(approval_gate, "IMAGE_POST_FORMATS", frozenset({PostFormat.FEED_IMAGE}))
        legacy = await _approve(scene, creative, asset_id, scene.account)
        created = await scene.post(_publication(scene, legacy, scene.account, "story"))
        assert created.status_code == 202, created.text
    assert [run["input_kind"] for run in legacy["manifest"]["validation_runs"]] == ["brief"]

    await scene.run(publishing=_real_guard(scene))

    body = await _read(scene, created.json()["publication_id"])
    assert (body["state"], body["state_code"]) == ("BLOCKED", "APPROVAL_NOT_FRESH")
    assert '"IMAGE_NOT_VALIDATED"' in body["state_message"]
    assert scene.meta.calls == []
    assert ("IMAGE_NOT_VALIDATED", "dispatch") in await _invalidations(scene)

    async with owner_session(scene.connection, tenant.tenant_id) as db:
        db.add(image_run(tenant, creative, 1, checksum, pin=await image_pin(db, asset_id)))
    approved = await _approve(scene, creative, asset_id, scene.social.a_fb2)
    [image] = [
        run for run in approved["manifest"]["validation_runs"] if run["input_kind"] == "image"
    ]
    assert (approved["manifest"]["asset"]["asset_id"], image["input_hash"]) == (
        str(asset_id),
        checksum,
    )
    again = await scene.post(_publication(scene, approved, scene.social.a_fb2, "story"))
    assert again.status_code == 202, again.text
    await scene.run(publishing=_real_guard(scene))

    body = await _read(scene, again.json()["publication_id"])
    assert (body["state"], body["asset_id"]) == ("PUBLISHED", str(asset_id))
    assert scene.meta.calls == ["upload_unpublished_photo", "publish_photo_story", "story_status"]
    assert scene.guard.calls == []


async def test_an_approval_given_while_recruiting_is_blocked_once_the_end_date_has_passed(
    scene: Scene,
) -> None:
    # Approved and scheduled while the study recruits; the post is due after the study's approved
    # end date. Its stored status still says RECRUITING.
    ends_at = datetime.now(UTC).replace(microsecond=0) + timedelta(hours=2)

    async def set_end(db: AsyncSession) -> None:
        await db.execute(
            update(StudySnapshot)
            .where(StudySnapshot.id == scene.world.a.snapshot_id)
            .values(recruitment_ends_at=ends_at)
        )

    await scene.owner(set_end)
    approved = await _approved_image(scene, scene.account)
    due = ends_at + timedelta(minutes=5)
    body = _publication(scene, approved, scene.account)
    body |= {
        "publish_now": False,
        "scheduled_local_time": due.replace(tzinfo=None).isoformat(),
        "timezone": "UTC",
    }
    created = await scene.post(body)
    assert created.status_code == 202, created.text
    assert datetime.fromisoformat(created.json()["dispatch_at"]) == due

    async def make_due(db: AsyncSession) -> None:
        # The lease reads the database clock; the dispatcher's own clock is passed below.
        await db.execute(
            update(OutboxEvent)
            .where(OutboxEvent.processed_at.is_(None))
            .values(available_at=func.clock_timestamp() - timedelta(seconds=1))
        )

    await scene.owner(make_due)
    await scene.run(now=due + timedelta(seconds=1), publishing=_real_guard(scene))

    read = await _read(scene, created.json()["publication_id"])
    assert (read["state"], read["state_code"]) == ("BLOCKED", "APPROVAL_NOT_FRESH")
    assert '"STUDY_CLOSED"' in read["state_message"]
    assert scene.meta.calls == []
    assert scene.media.signed == []
    assert ("STUDY_CLOSED", "dispatch") in await _invalidations(scene)


async def test_the_demo_fallback_publishes_to_a_simulated_page_and_says_so(scene: Scene) -> None:
    # PUBLISHING_MODE=simulator with the seeded Page: same approval and guard path, labelled.
    settings = get_settings().model_copy(
        update={
            "app_env": "demo",
            "publishing_mode": "simulator",
            "token_encryption_key": SecretStr(KEY),
        }
    )
    async with owner_session(scene.connection, scene.tenant) as db:
        page, _ = await seed_simulated_page(db, settings, scene.tenant, by="ops-demo")
    api = Api(scene.client, scene.auth, scene.tenant)
    added = await api.put_account(scene.set_id, page.id)
    assert added.status_code == 200, added.text
    approved = await _approved_image(scene, page.id)
    created = await scene.post(_publication(scene, approved, page.id))
    assert created.status_code == 202, created.text

    simulator = scene.publishing(guard=build_approval_guard(), publisher=SimulatedMetaPublisher())
    await scene.run(publishing=simulator)

    body = await _read(scene, created.json()["publication_id"])
    assert (body["state"], body["state_code"], body["simulated"]) == (
        "PUBLISHED",
        "SIMULATED",
        True,
    )
    assert body["permalink_url"].startswith("https://simulated-facebook.invalid/posts/9000")
    assert scene.guard.calls == []


async def test_the_demo_fallback_publishes_to_a_simulated_instagram_account_and_says_so(
    scene: Scene,
) -> None:
    # The seeded Instagram account (linked to the seeded Page) takes a post through the same
    # approval and guard path, sent to the Instagram simulator and labelled.
    settings = get_settings().model_copy(
        update={
            "app_env": "demo",
            "publishing_mode": "simulator",
            "token_encryption_key": SecretStr(KEY),
        }
    )
    async with owner_session(scene.connection, scene.tenant) as db:
        await seed_simulated_page(db, settings, scene.tenant, by="ops-demo")
        account, _ = await seed_simulated_instagram(db, settings, scene.tenant, by="ops-demo")
    api = Api(scene.client, scene.auth, scene.tenant)
    added = await api.put_account(scene.set_id, account.id)
    assert added.status_code == 200, added.text
    approved = await _approved_image(scene, account.id, channel="instagram")
    created = await scene.post(_publication(scene, approved, account.id))
    assert created.status_code == 202, created.text

    simulator = scene.publishing(
        guard=build_approval_guard(), instagram=SimulatedInstagramPublisher()
    )
    await scene.run(publishing=simulator)

    body = await _read(scene, created.json()["publication_id"])
    assert (body["state"], body["state_code"], body["simulated"]) == (
        "PUBLISHED",
        "SIMULATED",
        True,
    )
    assert (body["channel"], body["channel_account_id"]) == ("instagram", str(account.id))
    assert body["permalink_url"].startswith("https://simulated-instagram.invalid/")
    assert scene.meta.sends() == 0
    assert scene.guard.calls == []


# NRC-15: an uploaded image goes to Instagram as the JPEG copy made when it was attached; that
# copy is validated, approved and sent byte for byte.


@dataclass
class _VersionedMedia(FakeMedia):
    # Also records the stored object version each signed URL is for.
    objects: list[tuple[str, str | None]] = field(default_factory=list)

    async def presigned_get(
        self, key: str, *, version_id: str | None = None, expires_in: int
    ) -> str:
        self.objects.append((key, version_id))
        return await super().presigned_get(key, version_id=version_id, expires_in=expires_in)


@needs_seaweedfs
async def test_an_uploaded_phone_photo_is_attached_approved_and_published_on_instagram(
    scene: Scene,
) -> None:
    assert scene.social is not None
    tenant, instagram = scene.world.a, scene.social.a_ig
    # A phone photo saved as MPO (two pictures), 3:4, which Instagram would refuse as it is.
    first = Image.new("RGB", (1536, 2048), (40, 120, 200))
    phone = BytesIO()
    first.save(phone, format="MPO", save_all=True, append_images=[first.rotate(90)])
    upload = await add_stored_upload(
        scene.connection, tenant, phone.getvalue(), mime_type="image/jpeg"
    )
    creative = await create_creative(scene.client, scene.auth, tenant, channel="instagram")
    for kind in ("brief", "text"):
        await validate(
            scene.client, scene.auth, tenant.tenant_id, creative["id"], 1, kind, scene.sessions
        )

    attached = await attach(scene.client, scene.auth, tenant.tenant_id, creative["id"], upload)
    assert attached.status_code == 201, attached.text
    copy_id = UUID(attached.json()["asset_id"])
    # 3:4 is narrower than 4:5, so white bars are added left and right.
    assert attached.json()["adjustments"] == ["first_frame_only", "downscaled", "padded"]
    # Image validation (NRC-8) checks the copy: its run is stored as NRC-8 stores it.
    async with owner_session(scene.connection, tenant.tenant_id) as db:
        copy = await db.get(Asset, copy_id)
        assert copy is not None
        db.add(
            image_run(
                tenant, creative["id"], 1, copy.checksum_sha256, pin=await image_pin(db, copy_id)
            )
        )
    view = await get_manifest(
        scene.client, scene.auth, tenant.tenant_id, creative["id"], account=instagram
    )
    assert view["approvable"], view["blockers"]
    manifest = view["manifest"]
    assert manifest["asset"]["asset_id"] == str(copy_id)
    assert manifest["asset"]["mime_type"] == "image/jpeg"
    assert [item["upload_id"] for item in manifest["media_authorizations"]] == [str(upload)]
    decided = await decide(scene.client, scene.auth, tenant.tenant_id, view)
    assert decided.status_code == 201, decided.text
    approved = {
        "creative_id": UUID(creative["id"]),
        "asset_id": copy_id,
        "approval_id": UUID(decided.json()["approval_id"]),
        "manifest_sha256": view["manifest_sha256"],
    }

    created = await scene.post(_publication(scene, approved, instagram))
    assert created.status_code == 202, created.text
    media = _VersionedMedia(bucket=BUCKET)
    guard = build_approval_guard()
    assert guard is not None
    assert await scene.run(publishing=scene.publishing(guard=guard, media=media)) == 1

    body = await _read(scene, created.json()["publication_id"])
    assert (body["state"], body["channel"]) == ("PUBLISHED", "instagram")
    # Instagram was given exactly the approved object version, and its bytes are the approved
    # bytes: one baseline JPEG frame.
    assert media.objects == [(copy.s3_key, copy.s3_version_id)]
    sent = stored_bytes(copy.s3_key, copy.s3_version_id)
    assert hashlib.sha256(sent).hexdigest() == manifest["asset"]["checksum_sha256"]
    assert_instagram_ready(sent)
    assert scene.instagram.sends() == 1
    assert scene.guard.calls == []


@pytest.fixture
def video_validation_on() -> Iterator[None]:
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("APP_ENV", "local")
        patch.setenv("VIDEO_VALIDATION_MODE", "simulator")
        get_settings.cache_clear()
        yield
    get_settings.cache_clear()


async def _scheduled_reel(
    scene: Scene,
    *,
    post_format: str = "short_video",
    content_type: str = "short_video",
    width_px: int = 1080,
    height_px: int = 1920,
) -> tuple[httpx.Response, str]:
    # A Facebook Reel (or feed video) names its uploaded video, the video passes its validation,
    # the reviewer approves it and the publication is posted through the real guard. Returns
    # the response and the video's asset id.
    tenant = scene.world.a
    asset = await video_asset(scene.connection, tenant, width_px=width_px, height_px=height_px)
    created = await scene.client.post(
        "/v1/marketing/creatives",
        headers=scene.auth("creator-a", tenant.tenant_id, **{"Idempotency-Key": uuid4().hex}),
        json={
            "study_id": str(tenant.study_id),
            "prompt": CLEAN_PROMPT,
            "caption": CAPTION,
            "language": "en",
            "channel": "facebook",
            "post_format": post_format,
            "video_asset_id": asset,
        },
    )
    assert created.status_code == 201, created.text
    creative_id = created.json()["id"]
    for kind in ("brief", "text"):
        await validate(
            scene.client, scene.auth, tenant.tenant_id, creative_id, 1, kind, scene.sessions
        )
    queued = await scene.client.post(
        "/v1/marketing/validations",
        headers=scene.auth("creator-a", tenant.tenant_id, **{"Idempotency-Key": uuid4().hex}),
        json={
            "creative_id": creative_id,
            "creative_version": 1,
            "input_kind": "video",
            "asset_id": asset,
        },
    )
    assert queued.status_code == 202, queued.text
    await finish_video_run(
        scene.connection, scene.world, UUID(queued.json()["validation_run_id"]), "PASS"
    )
    view = await get_manifest(
        scene.client, scene.auth, tenant.tenant_id, creative_id, account=scene.account
    )
    assert view["approvable"], view["blockers"]
    approved = await decide(scene.client, scene.auth, tenant.tenant_id, view)
    assert approved.status_code == 201, approved.text

    body = scene.body(
        UUID(creative_id),
        UUID(approved.json()["approval_id"]),
        content_type=content_type,
        asset_id=UUID(asset),
    )
    body["approval_manifest_hash"] = view["manifest_sha256"]
    return await scene.post(body), asset


@pytest.mark.usefixtures("video_validation_on")
async def test_an_approved_reel_with_a_passing_video_validation_is_scheduled(scene: Scene) -> None:
    response, asset = await _scheduled_reel(scene)

    assert response.status_code == 202, response.text
    assert (response.json()["content_type"], response.json()["asset_id"]) == ("short_video", asset)


@pytest.mark.usefixtures("video_validation_on")
@pytest.mark.parametrize(("width", "height"), [(1080, 1080), (1080, 1350), (1920, 1080)])
async def test_an_approved_feed_video_of_each_shape_is_scheduled_as_a_video(
    scene: Scene, width: int, height: int
) -> None:
    response, asset = await _scheduled_reel(
        scene, post_format="feed_video", content_type="video", width_px=width, height_px=height
    )

    assert response.status_code == 202, response.text
    assert (response.json()["content_type"], response.json()["asset_id"]) == ("video", asset)


@pytest.mark.usefixtures("video_validation_on")
async def test_a_feed_video_approval_is_not_a_reel_approval(scene: Scene) -> None:
    # Approved as feed_video, posted as short_video: the approved post format decides.
    response, _ = await _scheduled_reel(
        scene,
        post_format="feed_video",
        content_type="short_video",
        width_px=1080,
        height_px=1080,
    )

    assert response.status_code == 409, response.text
    assert response.json()["details"]["reason"] == "CONTENT_TYPE_NOT_APPROVED"
    assert response.json()["details"]["approved_content_types"] == ["video"]


@pytest.mark.usefixtures("video_validation_on")
@pytest.mark.parametrize(("width", "height"), [(1440, 1080), (1080, 1920)])
async def test_a_video_of_another_shape_cannot_be_a_feed_video(
    scene: Scene, width: int, height: int
) -> None:
    # 4:3 is inside Instagram's own range but is no feed shape; 9:16 is a Reel.
    tenant = scene.world.a
    asset = await video_asset(scene.connection, tenant, width_px=width, height_px=height)

    created = await scene.client.post(
        "/v1/marketing/creatives",
        headers=scene.auth("creator-a", tenant.tenant_id, **{"Idempotency-Key": uuid4().hex}),
        json={
            "study_id": str(tenant.study_id),
            "prompt": CLEAN_PROMPT,
            "caption": CAPTION,
            "language": "en",
            "channel": "facebook",
            "post_format": "feed_video",
            "video_asset_id": asset,
        },
    )

    assert created.status_code == 422, created.text
    field = created.json()["details"]["fields"][0]
    assert (field["loc"], field["type"]) == (["body", "video_asset_id"], "video_not_accepted")


@pytest.mark.usefixtures("video_validation_on")
async def test_a_reel_whose_stored_video_version_changes_after_scheduling_is_blocked_unsent(
    scene: Scene,
) -> None:
    # NRC-9: the approval and the passing video validation are of one stored version of the
    # video. If that object is written again before dispatch, nothing is sent to Meta.
    response, asset = await _scheduled_reel(scene)
    assert response.status_code == 202, response.text
    assert response.json()["state"] == "QUEUED"

    async def overwritten(db: AsyncSession) -> None:
        # Same bytes, new S3 version id (the object was uploaded again).
        await db.execute(
            update(Asset).where(Asset.id == UUID(asset)).values(s3_version_id="v2-rewritten")
        )

    await scene.owner(overwritten)
    assert await scene.run(publishing=_real_guard(scene)) == 1

    body = await _read(scene, response.json()["publication_id"])
    assert (body["state"], body["state_code"]) == ("BLOCKED", "APPROVAL_NOT_FRESH")
    assert '"ASSET_CHANGED"' in body["state_message"]
    # No provider call of any kind, no write, and no media URL was signed for it.
    assert scene.meta.calls == []
    assert scene.meta.sends() == 0
    assert scene.instagram.calls == []
    assert scene.media.signed == []
    assert ("ASSET_CHANGED", "dispatch") in await _invalidations(scene)
