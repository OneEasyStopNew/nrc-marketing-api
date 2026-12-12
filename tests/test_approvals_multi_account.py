# NRC-68: one approval covering several channel accounts (approval-manifest-v2), its blockers
# (ACCOUNT_FORMAT_NOT_SUPPORTED, CHANNEL_RULES_NOT_CHECKED), and the dispatch guard per account.

import hashlib
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession

from app.core.errors import ApprovalPlacementMismatchError
from app.db.session import bind_tenant
from app.models import Approval, ChannelAccount, PolicyNode, PolicyRuleRecord
from app.models.channel_accounts import AccountChannel, AccountState
from app.models.enums import (
    Channel,
    CheckType,
    Gate,
    PolicyLanguage,
    PolicyNodeType,
    PostFormat,
    ReviewState,
    Severity,
)
from app.schemas.approvals import ApprovalManifest
from app.services import approvals
from app.services.approval_gate import manifest_sha256
from app.services.approval_placement import DispatchPlacement, draft_fits_network
from app.services.channel_accounts import CAPABILITY_VERSION
from tests.approval_flow import (
    ACCOUNT_ID,
    API,
    OTHER_ACCOUNT_ID,
    add_image,
    create_creative,
    edit,
    history,
    image_pin,
    image_run,
    review_accounts,
    validate,
)
from tests.conftest import (
    APP_ROLE,
    AuthHeaders,
    World,
    app_session,
    as_role,
    owner_session,
    worker_sessions,
)
from tests.social_world import FAKE_TOKEN

IG_ACCOUNT_ID = UUID("3e5a7c9b-1d2f-4b6a-8c0e-2f4a6b8d0c13")
MANIFEST = f"{API}/creatives/{{}}/approval-manifest"


def _instagram_account(tenant_id: UUID, account_id: UUID = IG_ACCOUNT_ID) -> ChannelAccount:
    return ChannelAccount(
        id=account_id,
        tenant_id=tenant_id,
        channel=AccountChannel.INSTAGRAM,
        provider_account_id=str(account_id.int)[:15],
        page_id=str(account_id.int)[-15:],
        name="Synthetic Clinic IG",
        state=AccountState.CONNECTED,
        token_encrypted=FAKE_TOKEN,
        capability_version=CAPABILITY_VERSION,
        connected_by="admin-a",
        connected_at=datetime(2026, 11, 30, tzinfo=UTC),
    )


@pytest.fixture(autouse=True)
async def accounts(connection: AsyncConnection, world: World) -> None:
    # Two Facebook Pages and an Instagram account of tenant A in no social set (every member sees
    # them), and a Page of tenant B.
    async with owner_session(connection, world.a.tenant_id) as db:
        db.add_all(review_accounts(world.a.tenant_id))
        db.add(_instagram_account(world.a.tenant_id))
    async with owner_session(connection, world.b.tenant_id) as db:
        db.add(ChannelAccount(**_page_of_b(world.b.tenant_id)))


def _page_of_b(tenant_id: UUID) -> dict[str, Any]:
    return {
        "id": UUID("9b1d3f5a-7c2e-4e6a-b8d0-1f3b5d7a9c44"),
        "tenant_id": tenant_id,
        "channel": AccountChannel.FACEBOOK,
        "provider_account_id": "104567890123499",
        "page_id": "104567890123499",
        "name": "Synthetic Other Tenant",
        "state": AccountState.CONNECTED,
        "token_encrypted": FAKE_TOKEN,
        "capability_version": CAPABILITY_VERSION,
        "connected_by": "admin-b",
        "connected_at": datetime(2026, 11, 30, tzinfo=UTC),
    }


@asynccontextmanager
async def _app_db(connection: AsyncConnection, tenant_id: UUID) -> AsyncIterator[AsyncSession]:
    async with app_session(connection) as db:
        await bind_tenant(db, tenant_id)
        yield db
        await db.commit()


async def _draft(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    connection: AsyncConnection,
    world: World,
    *,
    channel: str = "instagram",
) -> dict[str, Any]:
    # A draft for channel with brief, caption and image validated; the image is what generation
    # stores for the channel (JPEG for Instagram, PNG for Facebook).
    creative = await create_creative(client, auth, world.a, channel=channel)
    worker = worker_sessions(connection)
    for kind in ("brief", "text"):
        await validate(client, auth, world.a.tenant_id, creative["id"], 1, kind, worker)
    await as_role(connection, APP_ROLE)
    mime_type = "image/jpeg" if channel == "instagram" else "image/png"
    async with _app_db(connection, world.a.tenant_id) as db:
        asset_id, checksum = await add_image(db, world.a, creative["id"], 1, mime_type=mime_type)
        db.add(image_run(world.a, creative["id"], 1, checksum, pin=await image_pin(db, asset_id)))
    return creative


async def _manifest(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    creative_id: str,
    accounts: list[UUID],
) -> httpx.Response:
    return await client.get(
        MANIFEST.format(creative_id),
        headers=auth("reviewer-a", world.a.tenant_id),
        params=[("channel_account_ids", str(account)) for account in accounts],
    )


async def _approve(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    view: dict[str, Any],
    accounts: list[UUID],
) -> httpx.Response:
    return await client.post(
        f"{API}/approvals",
        headers=auth("reviewer-a", world.a.tenant_id, **{"Idempotency-Key": uuid4().hex}),
        json={
            "creative_id": view["creative_id"],
            "creative_version": view["creative_version"],
            "channel_account_ids": [str(account) for account in accounts],
            "manifest_sha256": view["manifest_sha256"],
            "decision": "APPROVE",
            "expected_sequence": view["latest_sequence"],
        },
    )


async def _add_rule(
    connection: AsyncConnection,
    world: World,
    rule_id: str,
    channels: list[str],
    *,
    approved: bool = True,
) -> None:
    # A rule of the active policy's graph scoped to channels (as the owner import writes it).
    assert world.a.policy_bundle_id is not None
    node_id = uuid4()
    async with owner_session(connection, world.a.tenant_id) as db:
        db.add(
            PolicyNode(
                id=node_id,
                tenant_id=world.a.tenant_id,
                policy_bundle_id=world.a.policy_bundle_id,
                node_key=f"node-{rule_id}",
                node_type=PolicyNodeType.RULE,
                text=f"Synthetic {rule_id} rule.",
                language=PolicyLanguage.EN,
                approved=approved,
                review_state=ReviewState.APPROVED if approved else ReviewState.PROPOSED,
                reviewed_by="system:import" if approved else None,
                reviewed_at=datetime.now(UTC) if approved else None,
                channels=channels,
            )
        )
        await db.flush()
        db.add(
            PolicyRuleRecord(
                tenant_id=world.a.tenant_id,
                policy_bundle_id=world.a.policy_bundle_id,
                node_id=node_id,
                rule_id=rule_id,
                rule_version=1,
                title=f"Synthetic {rule_id}",
                requirement="A synthetic channel rule.",
                gate=Gate.POLICY,
                severity=Severity.MAJOR,
                mandatory=True,
                check_type=CheckType.DETERMINISTIC,
            )
        )


async def _dispatch(
    connection: AsyncConnection, world: World, approval_id: str, placement: DispatchPlacement
) -> approvals.DispatchClearance:
    async with _app_db(connection, world.a.tenant_id) as db:
        return await approvals.assert_dispatch_allowed(
            db, world.a.tenant_id, UUID(approval_id), placement=placement
        )


def _codes(body: dict[str, Any]) -> list[tuple[str, str | None]]:
    return [(item["code"], item["channel_account_id"]) for item in body["blockers"]]


# ---- Which networks a draft fits (pure).


@pytest.mark.parametrize(
    ("channel", "post_format", "network", "mime_type", "has_link", "fits"),
    [
        (Channel.INSTAGRAM, "feed_image", Channel.FACEBOOK, "image/jpeg", False, True),
        (Channel.INSTAGRAM, "story_image", Channel.FACEBOOK, "image/jpeg", False, True),
        (Channel.INSTAGRAM, "feed_image", Channel.INSTAGRAM, "image/png", False, True),
        (Channel.INSTAGRAM, "feed_image", Channel.FACEBOOK, "image/gif", False, False),
        (Channel.FACEBOOK, "feed_image", Channel.INSTAGRAM, "image/jpeg", False, False),
        (Channel.FACEBOOK, "feed_image", Channel.INSTAGRAM, None, False, False),
        (Channel.FACEBOOK, "story_image", Channel.INSTAGRAM, "image/jpeg", True, False),
    ],
)
def test_a_draft_fits_another_network_only_when_its_format_carries_over(
    channel: Channel,
    post_format: str,
    network: Channel,
    mime_type: str | None,
    has_link: bool,
    fits: bool,
) -> None:
    assert (
        draft_fits_network(
            channel, PostFormat(post_format), network, mime_type=mime_type, has_link=has_link
        )
        is fits
    )


# ---- Single-account manifests stay v1.


async def test_a_single_account_manifest_hashes_exactly_as_its_v1_json(
    client: httpx.AsyncClient, auth: AuthHeaders, connection: AsyncConnection, world: World
) -> None:
    creative = await _draft(client, auth, connection, world, channel="facebook")

    response = await client.get(
        MANIFEST.format(creative["id"]),
        headers=auth("reviewer-a", world.a.tenant_id),
        params={"channel_account_id": str(ACCOUNT_ID)},
    )

    assert response.status_code == 200, response.text
    body = response.json()
    manifest = body["manifest"]
    assert manifest["manifest_schema"] == "approval-manifest-v1"
    assert list(manifest["placement"]) == [
        "channel",
        "post_format",
        "channel_account_id",
        "audience",
        "site",
        "destination_url",
    ]
    # The hash is SHA-256 over the canonical JSON of the v1 manifest as answered, nothing added.
    canonical = json.dumps(manifest, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    assert body["manifest_sha256"] == hashlib.sha256(canonical.encode()).hexdigest()
    assert manifest_sha256(ApprovalManifest.model_validate(manifest)) == body["manifest_sha256"]


# ---- An Instagram draft also going to a Facebook Page.


async def test_an_instagram_draft_is_approved_for_its_account_and_a_facebook_page(
    client: httpx.AsyncClient, auth: AuthHeaders, connection: AsyncConnection, world: World
) -> None:
    creative = await _draft(client, auth, connection, world)
    accounts = [ACCOUNT_ID, IG_ACCOUNT_ID]

    view = await _manifest(client, auth, world, creative["id"], accounts)
    assert view.status_code == 200, view.text
    approved = await _approve(client, auth, world, view.json(), accounts)

    body = view.json()
    placement = body["manifest"]["placement"]
    assert body["manifest"]["manifest_schema"] == "approval-manifest-v2"
    assert (body["approvable"], body["blockers"]) == (True, [])
    assert placement["channel"] == "instagram"
    assert placement["channel_account_id"] is None
    assert placement["channel_accounts"] == [
        {"channel_account_id": str(ACCOUNT_ID), "channel": "facebook"},
        {"channel_account_id": str(IG_ACCOUNT_ID), "channel": "instagram"},
    ]
    assert approved.status_code == 201, approved.text
    approval = approved.json()
    assert approval["channel_account_ids"] == [str(ACCOUNT_ID), str(IG_ACCOUNT_ID)]
    assert approval["manifest"] == body["manifest"]
    assert approval["fresh"] is True
    async with _app_db(connection, world.a.tenant_id) as db:
        row = await db.scalar(select(Approval).where(Approval.id == UUID(approval["approval_id"])))
        assert row is not None
        assert row.manifest_schema == "approval-manifest-v2"
        assert row.manifest_sha256 == body["manifest_sha256"]


async def test_a_multi_account_approval_clears_a_dispatch_to_each_covered_account_only(
    client: httpx.AsyncClient, auth: AuthHeaders, connection: AsyncConnection, world: World
) -> None:
    creative = await _draft(client, auth, connection, world)
    accounts = [ACCOUNT_ID, IG_ACCOUNT_ID]
    view = (await _manifest(client, auth, world, creative["id"], accounts)).json()
    approval = (await _approve(client, auth, world, view, accounts)).json()

    to_page = await _dispatch(
        connection, world, approval["approval_id"], DispatchPlacement(Channel.FACEBOOK, ACCOUNT_ID)
    )
    to_instagram = await _dispatch(
        connection,
        world,
        approval["approval_id"],
        DispatchPlacement(Channel.INSTAGRAM, IG_ACCOUNT_ID),
    )

    assert to_page.placement == DispatchPlacement(Channel.FACEBOOK, ACCOUNT_ID)
    assert to_instagram.placement == DispatchPlacement(Channel.INSTAGRAM, IG_ACCOUNT_ID)
    with pytest.raises(ApprovalPlacementMismatchError) as other_page:
        await _dispatch(
            connection,
            world,
            approval["approval_id"],
            DispatchPlacement(Channel.FACEBOOK, OTHER_ACCOUNT_ID),
        )
    assert other_page.value.details is not None
    assert other_page.value.details["fields"] == ["channel_account_id"]
    with pytest.raises(ApprovalPlacementMismatchError) as wrong_network:
        await _dispatch(
            connection,
            world,
            approval["approval_id"],
            DispatchPlacement(Channel.INSTAGRAM, ACCOUNT_ID),
        )
    assert wrong_network.value.details is not None
    assert wrong_network.value.details["fields"] == ["channel"]


async def test_a_multi_account_approval_goes_stale_when_the_draft_is_edited(
    client: httpx.AsyncClient, auth: AuthHeaders, connection: AsyncConnection, world: World
) -> None:
    creative = await _draft(client, auth, connection, world)
    accounts = [ACCOUNT_ID, IG_ACCOUNT_ID]
    view = (await _manifest(client, auth, world, creative["id"], accounts)).json()
    approval = (await _approve(client, auth, world, view, accounts)).json()

    edited = await edit(client, auth, world.a.tenant_id, creative["id"], 1)
    record = await history(client, auth, world.a.tenant_id, creative["id"])

    assert edited.status_code == 200, edited.text
    [read] = record["items"]
    assert read["approval_id"] == approval["approval_id"]
    assert read["fresh"] is False
    assert "CONTENT_CHANGED" in read["stale_reasons"]
    assert read["channel_account_ids"] == [str(ACCOUNT_ID), str(IG_ACCOUNT_ID)]
    assert record["effective"]["state"] == "STALE"


async def test_a_manifest_for_two_accounts_cannot_approve_them_in_another_order(
    client: httpx.AsyncClient, auth: AuthHeaders, connection: AsyncConnection, world: World
) -> None:
    creative = await _draft(client, auth, connection, world)
    view = (
        await _manifest(client, auth, world, creative["id"], [ACCOUNT_ID, IG_ACCOUNT_ID])
    ).json()

    response = await _approve(client, auth, world, view, [IG_ACCOUNT_ID, ACCOUNT_ID])

    assert response.status_code == 409, response.text
    assert response.json()["code"] == "APPROVAL_MANIFEST_MISMATCH"


# ---- Accounts a draft can't cover.


async def test_a_facebook_draft_cannot_cover_an_instagram_account(
    client: httpx.AsyncClient, auth: AuthHeaders, connection: AsyncConnection, world: World
) -> None:
    creative = await _draft(client, auth, connection, world, channel="facebook")
    accounts = [ACCOUNT_ID, IG_ACCOUNT_ID]

    view = await _manifest(client, auth, world, creative["id"], accounts)
    refused = await _approve(client, auth, world, view.json(), accounts)

    assert view.status_code == 200, view.text
    assert view.json()["approvable"] is False
    assert _codes(view.json()) == [("ACCOUNT_FORMAT_NOT_SUPPORTED", str(IG_ACCOUNT_ID))]
    assert refused.status_code == 409, refused.text
    assert refused.json()["code"] == "APPROVAL_NOT_ALLOWED"
    blockers = refused.json()["details"]["blockers"]
    assert [(b["code"], b["channel_account_id"]) for b in blockers] == [
        ("ACCOUNT_FORMAT_NOT_SUPPORTED", str(IG_ACCOUNT_ID))
    ]


async def test_two_pages_of_a_facebook_draft_are_approved_together(
    client: httpx.AsyncClient, auth: AuthHeaders, connection: AsyncConnection, world: World
) -> None:
    creative = await _draft(client, auth, connection, world, channel="facebook")
    accounts = [ACCOUNT_ID, OTHER_ACCOUNT_ID]

    view = await _manifest(client, auth, world, creative["id"], accounts)
    approved = await _approve(client, auth, world, view.json(), accounts)

    assert view.json()["approvable"] is True, view.json()["blockers"]
    assert approved.status_code == 201, approved.text
    assert approved.json()["channel_account_ids"] == [str(ACCOUNT_ID), str(OTHER_ACCOUNT_ID)]


async def test_a_policy_rule_only_for_facebook_blocks_an_instagram_draft_going_to_a_page(
    client: httpx.AsyncClient, auth: AuthHeaders, connection: AsyncConnection, world: World
) -> None:
    creative = await _draft(client, auth, connection, world)
    await _add_rule(connection, world, "FB-ADS-04", ["facebook"])
    # Not blocking: a rule for Instagram ran on the draft, an unscoped one too, and a proposed
    # rule is not part of the policy yet.
    await _add_rule(connection, world, "IG-ONLY-01", ["instagram"])
    await _add_rule(connection, world, "ALL-NET-01", [])
    await _add_rule(connection, world, "FB-DRAFT-02", ["facebook"], approved=False)
    await _add_rule(connection, world, "BOTH-NET-03", ["facebook", "instagram"])

    view = await _manifest(client, auth, world, creative["id"], [ACCOUNT_ID, IG_ACCOUNT_ID])
    instagram_only = await _manifest(client, auth, world, creative["id"], [IG_ACCOUNT_ID])

    assert view.status_code == 200, view.text
    blockers = view.json()["blockers"]
    assert [(b["code"], b["rule_id"], b["channel_account_id"]) for b in blockers] == [
        ("CHANNEL_RULES_NOT_CHECKED", "FB-ADS-04", str(ACCOUNT_ID))
    ]
    assert view.json()["approvable"] is False
    assert instagram_only.status_code == 200, instagram_only.text
    assert instagram_only.json()["blockers"] == []


# ---- Accounts the reviewer can't use.


@pytest.mark.parametrize(
    "hidden",
    [
        UUID("9b1d3f5a-7c2e-4e6a-b8d0-1f3b5d7a9c44"),  # tenant B's Page
        UUID("5f7a9c1b-3d5e-4f6a-8b0c-2d4e6f8a0b99"),  # no such account
    ],
)
async def test_any_account_the_reviewer_cannot_use_makes_the_manifest_unknown(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    connection: AsyncConnection,
    world: World,
    hidden: UUID,
) -> None:
    creative = await _draft(client, auth, connection, world)

    view = await _manifest(client, auth, world, creative["id"], [IG_ACCOUNT_ID, hidden])
    approve = await client.post(
        f"{API}/approvals",
        headers=auth("reviewer-a", world.a.tenant_id, **{"Idempotency-Key": uuid4().hex}),
        json={
            "creative_id": creative["id"],
            "creative_version": 1,
            "channel_account_ids": [str(IG_ACCOUNT_ID), str(hidden)],
            "manifest_sha256": "a" * 64,
            "decision": "APPROVE",
            "expected_sequence": 0,
        },
    )

    assert view.status_code == 404, view.text
    assert approve.status_code == 404, approve.text


async def test_a_disconnected_account_in_the_list_makes_the_manifest_unknown(
    client: httpx.AsyncClient, auth: AuthHeaders, connection: AsyncConnection, world: World
) -> None:
    creative = await _draft(client, auth, connection, world)
    async with owner_session(connection, world.a.tenant_id) as db:
        account = await db.get(ChannelAccount, OTHER_ACCOUNT_ID)
        assert account is not None
        account.state = AccountState.DISCONNECTED

    view = await _manifest(client, auth, world, creative["id"], [IG_ACCOUNT_ID, OTHER_ACCOUNT_ID])

    assert view.status_code == 404, view.text
