# A validation-only creative (NRC-40) goes through the same approval (NRC-12) and publication
# (NRC-14) paths as a generated one: its passing report is the evidence, the approval binds the
# exact version, and the worker re-checks the real dispatch guard before the (faked) Meta call.
# OCR, judges, storage and Meta are scripted fakes; nothing here touches the network.

from collections.abc import Callable, Iterator
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession

from app.api.routes.publications import get_approval_guard
from app.core.config import get_settings
from app.db.session import bind_tenant
from app.models import Approval, ApprovalInvalidation, Membership, MembershipStudy, Publication
from app.services.publication_approval import build_approval_guard
from scripts.import_policy_graph import PolicyGraphImport
from scripts.seed_demo import SYNTHETIC_FACTS
from tests.conftest import AuthHeaders, Sessions, World
from tests.publication_world import FakeGuard, FakeMedia, FakeMeta, Scene
from tests.social_world import Api
from tests.validation_only_world import (
    BUCKET,
    CAPTION,
    CLIENT,
    DISCLOSURE,
    create_client_creative,
    imagery_judged_rest_by_code,
    make_rig,
    report_and_refresh,
    upload_image,
)
from tests.web_zod import (
    APPROVAL_REQUEST,
    DRAFT_SUMMARY,
    DRAFT_VALIDATION,
    REVIEW_STATE,
    check_page,
)

APPROVALS = "/v1/marketing/approvals"
DRAFTS = "/v1/marketing/creatives/search"
QUEUE = f"{APPROVALS}/search"
KIND = "client_creative"
AUTHOR = "author-reviewer-a"
IRB = {
    "reference": "IRB-2026-0412",
    "board_name": "Synthetic Regional Research Ethics Board",
    "approval_date": "2026-11-20",
    "note": "Approved for paid placement on Facebook through 31 March 2027.",
}


@pytest.fixture
def graph() -> PolicyGraphImport:
    # A clean caption and a clean image can pass: only the imagery rule needs the judge.
    return imagery_judged_rest_by_code()


@pytest.fixture(autouse=True)
def image_mode_on() -> Iterator[None]:
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("APP_ENV", "local")
        patch.setenv("VALIDATION_MODEL_MODE", "simulator")
        patch.setenv("IMAGE_VALIDATION_MODE", "simulator")
        get_settings.cache_clear()
        yield
    get_settings.cache_clear()


@pytest.fixture
def app_overrides() -> dict[Callable[..., object], Callable[..., object]]:
    # The API's guard is the production one (NRC-12's assert_dispatch_allowed).
    return {get_approval_guard: build_approval_guard}


@pytest.fixture
async def scene(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    connection: AsyncConnection,
    world: World,
    sessions: Sessions,
) -> Scene:
    # The FakeGuard stays unused: the worker gets the real guard below.
    built = Scene(
        client,
        auth,
        connection,
        world,
        sessions,
        FakeGuard(),
        FakeMeta(),
        FakeMedia(bucket=BUCKET),
    )
    await built.build()
    api = Api(client, auth, world.a.tenant_id)
    group = await api.new_group("Brand North reviewers")
    await api.member(group, "reviewer-a")
    await api.grant(group, built.set_id, "view")
    return built


async def _validated(scene: Scene, caption: str = CAPTION) -> tuple[str, str, dict[str, Any]]:
    # The client's own post: one uploaded image and a caption, reported and settled.
    rig = make_rig()
    asset = await upload_image(scene.connection, scene.world, rig)
    creative = await create_client_creative(
        scene.client, scene.auth, scene.world, [asset], caption=caption
    )
    _, done = await report_and_refresh(
        scene.client, scene.auth, scene.world, scene.sessions, rig, creative
    )
    return creative, asset, done


async def _manifest(
    scene: Scene,
    creative: str,
    account: UUID,
    *,
    sub: str = "reviewer-a",
    tenant: UUID | None = None,
) -> httpx.Response:
    return await scene.client.get(
        f"{CLIENT}/{creative}/approval-manifest",
        headers=scene.auth(sub, tenant or scene.tenant),
        params={"channel_account_id": str(account)},
    )


async def _listed(
    scene: Scene, creative: str, *, sub: str = "reviewer-a", tenant: UUID | None = None
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    # The post's row in the Posts list (drafts search) and in the review queue, or None.
    headers = scene.auth(sub, tenant or scene.tenant)
    found: list[dict[str, Any] | None] = []
    for path, sort, item, keys in (
        (DRAFTS, "updated_at", DRAFT_SUMMARY, DRAFT_VALIDATION),
        (QUEUE, "submitted_at", APPROVAL_REQUEST, REVIEW_STATE),
    ):
        response = await scene.client.post(
            path,
            headers=headers,
            json={"sort": sort, "direction": "desc", "page": 1, "page_size": 50},
        )
        assert response.status_code == 200, response.text
        page = response.json()
        # The web app's zod schemas still parse it.
        assert check_page(page, item, keys) == []
        rows = [row for row in page["items"] if creative in (row.get("id"), row.get("creative_id"))]
        assert len(rows) <= 1, rows
        found.append(rows[0] if rows else None)
    return found[0], found[1]


async def _decide(
    scene: Scene,
    view: dict[str, Any],
    *,
    sub: str = "reviewer-a",
    tenant: UUID | None = None,
    **extra: object,
) -> httpx.Response:
    return await scene.client.post(
        APPROVALS,
        headers=scene.auth(sub, tenant or scene.tenant, **{"Idempotency-Key": uuid4().hex}),
        json={
            "creative_kind": KIND,
            "creative_id": view["creative_id"],
            "creative_version": view["creative_version"],
            "channel_account_id": view["manifest"]["placement"]["channel_account_id"],
            "manifest_sha256": view["manifest_sha256"],
            "decision": "APPROVE",
            "expected_sequence": view["latest_sequence"],
        }
        | extra,
    )


async def _approve(scene: Scene, creative: str, account: UUID) -> dict[str, Any]:
    response = await _manifest(scene, creative, account)
    assert response.status_code == 200, response.text
    view: dict[str, Any] = response.json()
    assert view["approvable"], view["blockers"]
    decided = await _decide(scene, view)
    assert decided.status_code == 201, decided.text
    return {"view": view, "approval": decided.json()}


def _publication(
    creative: str, asset: str, account: UUID, approved: dict[str, Any]
) -> dict[str, object]:
    return {
        "creative_kind": KIND,
        "creative_id": creative,
        "creative_version": 1,
        "approval_id": approved["approval"]["approval_id"],
        "approval_manifest_hash": approved["view"]["manifest_sha256"],
        "channel_account_id": str(account),
        "content_type": "image",
        "asset_id": asset,
        "publish_now": True,
    }


async def test_a_passing_client_post_is_approved_and_published_to_each_page(
    scene: Scene,
) -> None:
    creative, asset, done = await _validated(scene)
    assert (done["outcome"], done["ready_for_approval"]) == ("PASS", True)

    # One approval per account, as for generated creatives until NRC-68: a new approval
    # supersedes the last, so each page is approved and published in turn.
    assert scene.social is not None
    for count, account in enumerate((scene.social.a_fb, scene.social.a_fb2), start=1):
        approved = await _approve(scene, creative, account)
        manifest = approved["view"]["manifest"]
        assert manifest["manifest_schema"] == "approval-manifest-client-v1"
        assert manifest["validation_report"]["report_id"] == done["report_id"]
        assert manifest["content"]["prompt"] is None
        assert approved["approval"]["creative_kind"] == KIND
        response = await scene.post(_publication(creative, asset, account, approved))
        assert response.status_code == 202, response.text
        assert response.json()["creative_kind"] == KIND

        # The worker re-checks the real guard (approval, report, media) before the Meta call.
        await scene.run(publishing=scene.publishing(guard=build_approval_guard()))
        row = await scene.load(response.json()["publication_id"])
        assert (row.client_creative_id, row.creative_id) == (UUID(creative), None)
        assert (row.state, row.channel_account_id) == ("PUBLISHED", account), row.state_code
        assert scene.meta.calls.count("publish_photo") == count
    assert scene.guard.calls == []

    listed = await scene.client.get(
        f"{CLIENT}/{creative}/approvals", headers=scene.auth("reviewer-a", scene.tenant)
    )
    assert listed.status_code == 200, listed.text
    assert [item["creative_kind"] for item in listed.json()["items"]] == [KIND, KIND]


async def test_a_passing_checked_post_is_listed_and_sent_through_the_review_queue(
    scene: Scene,
) -> None:
    creative, _, done = await _validated(scene)

    draft, entry = await _listed(scene, creative)
    assert draft is not None
    assert entry is not None
    assert (draft["creative_kind"], draft["version"], draft["has_image"]) == (KIND, 1, True)
    assert (draft["validation"], draft["review"]) == ("PASS", "PENDING")
    assert draft["prompt_preview"] == CAPTION[:80]
    assert draft["caption_preview"] == CAPTION[:80]
    # Waiting for its first decision, with the report as its check.
    assert (entry["approval_id"], entry["state"]) == (f"{creative}:v1", "PENDING")
    assert (entry["creative_kind"], entry["prompt"], entry["is_own"]) == (KIND, "", False)
    check = entry["validation"]
    assert (check["outcome"], check["is_current"], check["run_id"]) == (
        "PASS",
        True,
        done["report_id"],
    )

    view = (await _manifest(scene, creative, scene.account)).json()
    assert view["approvable"], view["blockers"]
    decided = await _decide(scene, view, post_for_ad=True, irb=IRB)
    assert decided.status_code == 201, decided.text
    approval = decided.json()
    assert (approval["post_for_ad"], approval["irb"]) == (True, IRB)

    draft, entry = await _listed(scene, creative)
    assert draft is not None
    assert entry is not None
    assert draft["review"] == "APPROVED"
    assert (entry["approval_id"], entry["state"]) == (approval["approval_id"], "APPROVED")
    assert (entry["decided_by"], entry["post_for_ad"]) == ("reviewer-a", True)


async def test_a_post_checked_on_an_older_version_is_stale_and_refused(scene: Scene) -> None:
    creative, _, _ = await _validated(scene)
    old = (await _manifest(scene, creative, scene.account)).json()
    assert old["approvable"], old["blockers"]

    # A new caption makes version 2; its report waits on the image job, not run here.
    replaced = await scene.client.post(
        f"{CLIENT}/{creative}/versions",
        headers=scene.auth(
            "creator-a", scene.tenant, **{"Idempotency-Key": uuid4().hex, "If-Match": '"1"'}
        ),
        json={"caption": f"Adults may be able to join a study near you. {DISCLOSURE}"},
    )
    assert replaced.status_code == 201, replaced.text

    draft, entry = await _listed(scene, creative)
    assert draft is not None
    assert (draft["version"], draft["validation"], draft["review"]) == (
        2,
        "RUNNING",
        "NOT_SUBMITTED",
    )
    assert entry is None

    # The manifest the reviewer loaded for version 1 no longer approves anything (its report
    # was invalidated by the edit, so the rebuilt manifest differs, or it is not current).
    refused = await _decide(scene, old)
    assert refused.status_code == 409, refused.text
    assert refused.json()["code"] in {"APPROVAL_MANIFEST_MISMATCH", "APPROVAL_NOT_ALLOWED"}
    response = await scene.client.get(
        f"{CLIENT}/{creative}/approval-manifest",
        headers=scene.auth("reviewer-a", scene.tenant),
        params={"channel_account_id": str(scene.account), "version": 1},
    )
    assert response.status_code == 200, response.text
    view = response.json()
    assert "NOT_CURRENT_VERSION" in [b["code"] for b in view["blockers"]]
    refused = await _decide(scene, view)
    assert refused.status_code == 409, refused.text
    assert refused.json()["code"] == "APPROVAL_NOT_ALLOWED"

    current = (await _manifest(scene, creative, scene.account)).json()
    assert [b["code"] for b in current["blockers"]] == ["VALIDATION_MISSING"]


async def test_a_failed_report_cannot_be_approved_or_published(scene: Scene) -> None:
    # No disclosure in the caption and a cure claim: the report fails.
    creative, asset, done = await _validated(scene, caption="A cure for high blood pressure.")
    assert (done["outcome"], done["ready_for_approval"]) == ("FAIL", False)
    draft, entry = await _listed(scene, creative)
    assert draft is not None
    assert (draft["creative_kind"], draft["validation"], draft["review"]) == (
        KIND,
        "FAIL",
        "NOT_SUBMITTED",
    )
    assert entry is None

    response = await _manifest(scene, creative, scene.account)
    assert response.status_code == 200, response.text
    view = response.json()
    assert view["approvable"] is False
    assert [b["code"] for b in view["blockers"]] == ["VALIDATION_FAILED"]
    refused = await _decide(scene, view)
    assert refused.status_code == 409, refused.text
    assert refused.json()["code"] == "APPROVAL_NOT_ALLOWED"

    # Without an approval there is nothing to publish with.
    body = _publication(
        creative,
        asset,
        scene.account,
        {"approval": {"approval_id": str(uuid4())}, "view": {"manifest_sha256": "0" * 64}},
    )
    response = await scene.post(body)
    assert response.status_code == 409, response.text
    assert response.json()["code"] == "PUBLICATION_NOT_ALLOWED"
    assert scene.meta.sends() == 0


async def test_editing_the_caption_after_approval_makes_the_approval_stale(
    scene: Scene,
) -> None:
    creative, asset, _ = await _validated(scene)
    approved = await _approve(scene, creative, scene.account)

    replaced = await scene.client.post(
        f"{CLIENT}/{creative}/versions",
        headers=scene.auth(
            "creator-a", scene.tenant, **{"Idempotency-Key": uuid4().hex, "If-Match": '"1"'}
        ),
        json={"caption": f"Adults may be able to join a study near you. {DISCLOSURE}"},
    )
    assert replaced.status_code == 201, replaced.text

    async with scene.sessions() as db:
        await bind_tenant(db, scene.tenant)
        reasons = list(
            await db.scalars(
                select(ApprovalInvalidation.reason).where(
                    ApprovalInvalidation.approval_id == UUID(approved["approval"]["approval_id"])
                )
            )
        )
    assert reasons == ["CONTENT_CHANGED"]

    response = await scene.post(_publication(creative, asset, scene.account, approved))
    assert response.status_code == 409, response.text
    assert response.json()["details"]["reason"] == "APPROVAL_NOT_FRESH"
    assert scene.meta.sends() == 0


async def test_the_author_cannot_approve_their_own_post(
    scene: Scene, client: httpx.AsyncClient, auth: AuthHeaders
) -> None:
    # A member who both creates and reviews uploads the post.
    async def add_member(db: AsyncSession) -> None:
        db.add(Membership(tenant_id=scene.tenant, user_sub=AUTHOR, roles=["creator", "reviewer"]))
        await db.flush()
        db.add(MembershipStudy(tenant_id=scene.tenant, user_sub=AUTHOR, study_id=study))

    study = scene.world.a.study_id
    await scene.owner(add_member)
    api = Api(client, auth, scene.tenant)
    group = await api.new_group("Authors who review")
    await api.member(group, AUTHOR)
    await api.grant(group, scene.set_id, "view")
    rig = make_rig()
    asset = await upload_image(scene.connection, scene.world, rig)
    creative = await create_client_creative(
        client, auth, scene.world, [asset], caption=CAPTION, sub=AUTHOR
    )
    await report_and_refresh(client, auth, scene.world, scene.sessions, rig, creative)
    response = await _manifest(scene, creative, scene.account)
    view = response.json()
    assert AUTHOR in view["manifest"]["creative"]["authors"]

    refused = await _decide(scene, view, sub=AUTHOR)
    assert refused.status_code == 403, refused.text
    assert refused.json()["code"] == "SELF_APPROVAL_NOT_ALLOWED"


async def test_another_tenant_sees_nothing_of_the_post(scene: Scene) -> None:
    creative, asset, _ = await _validated(scene)
    approved = await _approve(scene, creative, scene.account)
    other = scene.world.b.tenant_id

    seen = await scene.client.get(f"{CLIENT}/{creative}", headers=scene.auth("creator-b", other))
    assert seen.status_code == 404, seen.text
    assert await _listed(scene, creative, sub="creator-b", tenant=other) == (None, None)
    manifest = await _manifest(scene, creative, scene.account, sub="creator-b", tenant=other)
    assert manifest.status_code == 404, manifest.text
    response = await scene.client.post(
        "/v1/marketing/publications",
        headers=scene.auth("publisher-b", other, **{"Idempotency-Key": uuid4().hex}),
        json=_publication(creative, asset, scene.account, approved),
    )
    assert response.status_code == 404, response.text
    # Row-level security hides tenant A's client approval from tenant B.
    async with scene.sessions() as db:
        await bind_tenant(db, other)
        assert await db.scalar(select(func.count()).select_from(Approval)) == 0
        assert await db.scalar(select(func.count()).select_from(Publication)) == 0


@pytest.fixture
def irb_every_post(monkeypatch: pytest.MonkeyPatch) -> None:
    # The seeded study asks for IRB review of every post; set before the world is seeded.
    monkeypatch.setitem(SYNTHETIC_FACTS, "irb_review_every_post", True)


@pytest.mark.usefixtures("irb_every_post")
async def test_the_review_carries_the_irb_flag_of_the_reports_runs(scene: Scene) -> None:
    creative, _, done = await _validated(scene)
    assert done["ready_for_approval"] is True

    response = await _manifest(scene, creative, scene.account)
    assert response.status_code == 200, response.text
    view = response.json()

    # A notice beside the manifest (NRC-67): the post stays approvable.
    assert (view["approvable"], view["irb_needed"], view["irb_suspected"]) == (True, True, False)
    flags = view["irb_flags"]
    assert (
        sorted(item["validation_run_id"] for item in flags)
        == (view["manifest"]["validation_report"]["validation_run_ids"])
    )
    assert {item["input_kind"] for item in flags} == {"text", "image"}
    assert all(item["irb_flag"]["reasons"] == ["STUDY_SETTING"] for item in flags)
