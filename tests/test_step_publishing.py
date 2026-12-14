# NRC-34 (Threads), NRC-36 (LinkedIn), NRC-71 (X): a Facebook draft approved for an account on
# these networks is published by the worker through the network's step publisher (HTTP fakes),
# with NRC-12's real guard. Over-limit captions and accounts that cannot publish are refused, a
# lost answer is UNKNOWN and reconciled without a second post, and a batch keeps one outcome per
# account.

from collections.abc import AsyncIterator, Callable
from types import MappingProxyType
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncConnection

from app.api.routes.publications import get_approval_guard
from app.models import ChannelAccount
from app.models.channel_accounts import AccountChannel, AccountState
from app.models.enums import Channel, PostFormat
from app.schemas.channel_capabilities import Network
from app.services import channel_capabilities
from app.services.approval_placement import draft_fits_network
from app.services.publication_approval import build_approval_guard
from app.services.publication_checks import BlockReason, PublicationBlockedError, check_caption
from tests.approval_flow import API, CAPTION, CLEAN_PROMPT, create_creative, validate
from tests.batch_world import BATCHES, build_scene
from tests.conftest import AuthHeaders, Sessions, World, owner_session
from tests.publication_world import PUBLICATIONS, Scene
from tests.step_world import (
    IMAGE_BYTES,
    Networks,
    approve,
    connect_accounts,
    drive,
    manifest,
    networks,
    publication_body,
    sha256,
)

CREATIVES = f"{API}/creatives"
NETWORKS = [AccountChannel.THREADS, AccountChannel.LINKEDIN, AccountChannel.X]


@pytest.fixture
def app_overrides() -> dict[Callable[..., object], Callable[..., object]]:
    return {get_approval_guard: build_approval_guard}


@pytest.fixture
def x_access(monkeypatch: pytest.MonkeyPatch) -> None:
    # As if NRC's X app had its X API access: nothing waits for the platform any more.
    monkeypatch.setattr(channel_capabilities, "WAITING_FOR_PLATFORM_APPROVAL", MappingProxyType({}))


@pytest.fixture
async def nets() -> AsyncIterator[Networks]:
    async with networks() as built:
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


async def _post(scene: Scene, body: dict[str, object]) -> httpx.Response:
    return await scene.client.post(
        PUBLICATIONS, headers=scene.headers(**{"Idempotency-Key": uuid4().hex}), json=body
    )


async def _read(scene: Scene, publication_id: str) -> dict[str, Any]:
    response = await scene.client.get(f"{PUBLICATIONS}/{publication_id}", headers=scene.headers())
    assert response.status_code == 200, response.text
    body: dict[str, Any] = response.json()
    return body


def _live_posts(nets: Networks, channel: AccountChannel) -> list[str | None]:
    # The text of every post each fake has live.
    if channel is AccountChannel.X:
        return [post.text for post in nets.x.posts.values()]
    if channel is AccountChannel.THREADS:
        return [post.text for post in nets.threads.published()]
    return [post.commentary for post in nets.linkedin.posts]


@pytest.mark.usefixtures("x_access")
@pytest.mark.parametrize("channel", NETWORKS)
async def test_a_facebook_text_draft_approved_for_the_account_is_published(
    scene: Scene, nets: Networks, connection: AsyncConnection, channel: AccountChannel
) -> None:
    account = nets.accounts[channel]
    approved = await approve(scene, [account])

    created = await _post(scene, publication_body(approved, account))
    assert created.status_code == 202, created.text
    await drive(scene, connection, nets.publishing(scene))

    read = await _read(scene, created.json()["publication_id"])
    placement = approved["manifest"]["placement"]
    assert approved["manifest"]["manifest_schema"] == "approval-manifest-v2"
    assert placement["channel_accounts"] == [
        {"channel_account_id": str(account), "channel": channel.value}
    ]
    assert (read["state"], read["state_code"]) == ("PUBLISHED", None)
    assert read["provider_post_id"]
    assert len(_live_posts(nets, channel)) == 1
    attempt = (await scene.attempts(read["publication_id"]))[0]
    assert attempt.publish_requested_at is not None
    assert attempt.provider_progress is not None
    assert attempt.provider_post_id == read["provider_post_id"]


@pytest.mark.usefixtures("x_access")
@pytest.mark.parametrize("channel", NETWORKS)
async def test_a_facebook_image_draft_goes_out_as_one_image_post(
    scene: Scene, nets: Networks, connection: AsyncConnection, channel: AccountChannel
) -> None:
    account = nets.accounts[channel]
    approved = await approve(scene, [account], post_format="feed_image")

    created = await _post(scene, publication_body(approved, account))
    assert created.status_code == 202, created.text
    await drive(scene, connection, nets.publishing(scene))

    read = await _read(scene, created.json()["publication_id"])
    assert read["state"] == "PUBLISHED", read
    if channel is AccountChannel.X:
        # The approved bytes were uploaded, then posted with the caption.
        assert [sha256(IMAGE_BYTES)] == [sha256(nets.media.content)]
        assert len(nets.x.media) == 1
        assert [len(post.media_ids) for post in nets.x.posts.values()] == [1]
    elif channel is AccountChannel.THREADS:
        [container] = [c for c in nets.threads.containers.values() if c.status == "PUBLISHED"]
        assert container.form["media_type"] == "IMAGE"
        # A generated image carries Threads' AI label.
        assert container.form.get("is_made_with_ai") == "true"
    else:
        assert len(nets.linkedin.posts) == 1
        assert nets.linkedin.posts[0].media_ids


@pytest.mark.usefixtures("x_access")
async def test_a_caption_over_the_network_limit_blocks_the_approval_and_the_publication(
    scene: Scene, nets: Networks
) -> None:
    x_account, threads_account = (
        nets.accounts[AccountChannel.X],
        nets.accounts[AccountChannel.THREADS],
    )
    # 162 characters, 292 as X weighs them (each arrow counts 2), under Threads' 500.
    caption = "Join a research study near you. " + "→" * 130
    tenant = scene.world.a
    creative = await create_creative(
        scene.client, scene.auth, tenant, post_format="text", caption=caption
    )
    for kind in ("brief", "text"):
        await validate(
            scene.client, scene.auth, tenant.tenant_id, creative["id"], 1, kind, scene.sessions
        )
    view = await manifest(scene, creative["id"], [x_account, threads_account])

    blockers = [b for b in view["blockers"] if b["code"] == "CAPTION_TOO_LONG"]
    assert [b["channel_account_id"] for b in blockers] == [str(x_account)]
    assert "280" in blockers[0]["message"]
    with pytest.raises(PublicationBlockedError) as refused:
        check_caption(Network.X, caption)
    assert refused.value.reason == BlockReason.CAPTION_TOO_LONG
    assert refused.value.details["max_chars"] == 280
    check_caption(Network.THREADS, caption)


async def test_an_x_account_waiting_for_platform_access_is_refused(
    scene: Scene, nets: Networks, connection: AsyncConnection
) -> None:
    account = nets.accounts[AccountChannel.X]
    approved = await approve(scene, [account])
    # Only a listed test account (TEST_ONLY) may publish to X in test_only; any other waits.
    async with owner_session(connection, scene.tenant) as db:
        await db.execute(
            update(ChannelAccount)
            .where(ChannelAccount.id == account)
            .values(state=AccountState.CONNECTED)
        )

    refused = await _post(scene, publication_body(approved, account))

    assert refused.status_code == 409, refused.text
    details = refused.json()["details"]
    assert details["reason"] == "ACCOUNT_NOT_PUBLISHABLE"
    assert details["connection_state"] == "waiting_for_platform_approval"
    assert _live_posts(nets, AccountChannel.X) == []


async def test_an_expired_account_is_refused_at_scheduling_and_before_sending(
    scene: Scene, nets: Networks, connection: AsyncConnection
) -> None:
    threads, linkedin = (
        nets.accounts[AccountChannel.THREADS],
        nets.accounts[AccountChannel.LINKEDIN],
    )
    approved = await approve(scene, [threads, linkedin])
    created = await _post(scene, publication_body(approved, linkedin))
    assert created.status_code == 202, created.text

    async def expire(db: Any) -> None:
        await db.execute(
            update(ChannelAccount)
            .where(ChannelAccount.id.in_([threads, linkedin]))
            .values(state=AccountState.EXPIRED)
        )

    async with owner_session(connection, scene.tenant) as db:
        await expire(db)
    refused = await _post(scene, publication_body(approved, threads))
    await drive(scene, connection, nets.publishing(scene))

    assert refused.status_code == 409, refused.text
    assert refused.json()["details"]["reason"] == "ACCOUNT_NOT_PUBLISHABLE"
    assert refused.json()["details"]["connection_state"] == "expired"
    read = await _read(scene, created.json()["publication_id"])
    assert (read["state"], read["state_code"]) == ("BLOCKED", "ACCOUNT_NOT_PUBLISHABLE")
    assert nets.linkedin.posts == []


@pytest.mark.usefixtures("x_access")
async def test_a_lost_x_answer_is_unknown_then_reconciled_without_a_second_post(
    scene: Scene, nets: Networks, connection: AsyncConnection
) -> None:
    account = nets.accounts[AccountChannel.X]
    approved = await approve(scene, [account])
    nets.x.fail("post", ("apply", httpx.ReadTimeout("answer lost")))
    created = await _post(scene, publication_body(approved, account))
    publishing = nets.publishing(scene)

    assert await scene.run(publishing=publishing) == 1
    unknown = await _read(scene, created.json()["publication_id"])
    await drive(scene, connection, publishing)
    read = await _read(scene, created.json()["publication_id"])

    assert (unknown["state"], unknown["state_code"]) == ("UNKNOWN", "PROVIDER_OUTCOME_UNKNOWN")
    assert read["state"] == "PUBLISHED"
    [post_id] = nets.x.posts
    assert read["provider_post_id"] == post_id
    assert nets.x.calls.count("post") == 1


async def test_a_lost_threads_answer_is_unknown_then_reconciled_without_a_second_post(
    scene: Scene, nets: Networks, connection: AsyncConnection
) -> None:
    account = nets.accounts[AccountChannel.THREADS]
    approved = await approve(scene, [account])
    nets.threads.fail("publish", ("apply", httpx.ReadTimeout("answer lost")))
    created = await _post(scene, publication_body(approved, account))

    await drive(scene, connection, nets.publishing(scene))
    read = await _read(scene, created.json()["publication_id"])

    assert read["state"] == "PUBLISHED"
    assert [post.id for post in nets.threads.published()] == [read["provider_post_id"]]
    assert [operation for operation, _ in nets.threads.calls].count("publish") == 1


@pytest.mark.usefixtures("x_access")
async def test_one_batch_to_a_page_linkedin_and_x_keeps_separate_outcomes(
    scene: Scene, nets: Networks, connection: AsyncConnection
) -> None:
    accounts = [
        scene.account,
        nets.accounts[AccountChannel.LINKEDIN],
        nets.accounts[AccountChannel.X],
    ]
    approved = await approve(scene, accounts)
    nets.x.fail("post", (400, {"title": "Invalid Request", "detail": "Refused", "status": 400}))

    created = await scene.client.post(
        BATCHES,
        headers=scene.headers(**{"Idempotency-Key": "batch-three-networks"}),
        json={
            "creative_id": approved["creative_id"],
            "creative_version": 1,
            "approval_id": approved["approval_id"],
            "approval_manifest_hash": approved["manifest_sha256"],
            "channel_account_ids": [str(account) for account in accounts],
            "content_type": "text",
            "publish_now": True,
        },
    )
    assert created.status_code == 202, created.text
    await drive(scene, connection, nets.publishing(scene))

    read = await scene.client.get(
        f"{BATCHES}/{created.json()['batch_id']}", headers=scene.headers()
    )
    states = {item["channel"]: (item["state"], item["state_code"]) for item in read.json()["items"]}
    assert states == {
        "facebook": ("PUBLISHED", None),
        "linkedin": ("PUBLISHED", None),
        "x": ("FAILED", "PROVIDER_REJECTED"),
    }
    assert len(nets.linkedin.posts) == 1
    assert nets.x.posts == {}


@pytest.mark.parametrize(
    ("channel", "post_format", "network", "size", "fits"),
    [
        (Channel.FACEBOOK, PostFormat.TEXT, Channel.X, None, True),
        (Channel.FACEBOOK, PostFormat.TEXT, Channel.THREADS, None, True),
        (Channel.FACEBOOK, PostFormat.TEXT, Channel.LINKEDIN, None, True),
        (Channel.FACEBOOK, PostFormat.FEED_IMAGE, Channel.X, 2048, True),
        # X takes images up to 5 MB; Threads up to 8 MB.
        (Channel.FACEBOOK, PostFormat.FEED_IMAGE, Channel.X, 6_000_000, False),
        (Channel.FACEBOOK, PostFormat.FEED_IMAGE, Channel.THREADS, 6_000_000, True),
        (Channel.INSTAGRAM, PostFormat.FEED_IMAGE, Channel.LINKEDIN, 2048, True),
        (Channel.FACEBOOK, PostFormat.STORY_IMAGE, Channel.X, 2048, False),
        (Channel.INSTAGRAM, PostFormat.STORY_IMAGE, Channel.THREADS, 2048, False),
        # Unchanged: a Facebook draft never fits Instagram.
        (Channel.FACEBOOK, PostFormat.TEXT, Channel.INSTAGRAM, None, False),
    ],
)
def test_which_drafts_fit_threads_linkedin_and_x(
    channel: Channel, post_format: PostFormat, network: Channel, size: int | None, fits: bool
) -> None:
    assert (
        draft_fits_network(
            channel, post_format, network, mime_type=None, has_link=False, size_bytes=size
        )
        is fits
    )


def test_a_draft_with_a_link_fits_only_a_threads_text_post() -> None:
    # Threads carries a text post's link as link_attachment; LinkedIn and X posts would go out
    # without it, and Threads takes no link on an image post.
    for network in (Channel.LINKEDIN, Channel.X):
        assert not draft_fits_network(
            Channel.FACEBOOK, PostFormat.TEXT, network, mime_type=None, has_link=True
        )
    assert draft_fits_network(
        Channel.FACEBOOK, PostFormat.TEXT, Channel.THREADS, mime_type=None, has_link=True
    )
    assert not draft_fits_network(
        Channel.FACEBOOK, PostFormat.FEED_IMAGE, Channel.THREADS, mime_type=None, has_link=True
    )


# ---- Threads link posts (NRC-34): the version's link goes out as link_attachment

LINK = "https://example.org/synthetic-staging-study"


async def _approve_link_post(scene: Scene, account: UUID) -> dict[str, Any]:
    # A Facebook text draft with a link (headline, call to action and link go together),
    # validated and approved for account.
    tenant = scene.world.a
    response = await scene.client.post(
        CREATIVES,
        headers=scene.auth("creator-a", tenant.tenant_id, **{"Idempotency-Key": uuid4().hex}),
        json={
            "study_id": str(tenant.study_id),
            "prompt": CLEAN_PROMPT,
            "caption": CAPTION,
            "language": "en",
            "channel": "facebook",
            "post_format": "text",
            "headline": "See if you qualify for a blood pressure study",
            "call_to_action": "learn_more",
            "destination_url": LINK,
        },
    )
    assert response.status_code == 201, response.text
    creative_id = response.json()["id"]
    for kind in ("brief", "text"):
        await validate(
            scene.client, scene.auth, tenant.tenant_id, creative_id, 1, kind, scene.sessions
        )
    view = await manifest(scene, creative_id, [account])
    assert view["approvable"], view["blockers"]
    assert view["manifest"]["placement"]["destination_url"] == LINK
    decided = await scene.client.post(
        f"{API}/approvals",
        headers=scene.auth("reviewer-a", tenant.tenant_id) | {"Idempotency-Key": uuid4().hex},
        json={
            "creative_id": creative_id,
            "creative_version": 1,
            "channel_account_ids": [str(account)],
            "manifest_sha256": view["manifest_sha256"],
            "decision": "APPROVE",
            "expected_sequence": view["latest_sequence"],
        },
    )
    assert decided.status_code == 201, decided.text
    return {
        "creative_id": creative_id,
        "asset_id": None,
        "approval_id": decided.json()["approval_id"],
        "manifest_sha256": view["manifest_sha256"],
    }


def _link_posts(nets: Networks) -> list[str | None]:
    # The link_attachment of every text container Threads was asked to make.
    return [
        container.form.get("link_attachment")
        for container in nets.threads.containers.values()
        if container.form["media_type"] == "TEXT"
    ]


async def test_a_threads_text_post_carries_the_approved_link_once(
    scene: Scene, nets: Networks, connection: AsyncConnection
) -> None:
    account = nets.accounts[AccountChannel.THREADS]
    approved = await _approve_link_post(scene, account)

    created = await _post(scene, publication_body(approved, account))
    assert created.status_code == 202, created.text
    await drive(scene, connection, nets.publishing(scene))

    read = await _read(scene, created.json()["publication_id"])
    assert (read["state"], read["state_code"]) == ("PUBLISHED", None), read
    assert _link_posts(nets) == [LINK]
    assert [post.id for post in nets.threads.published()] == [read["provider_post_id"]]
    assert [operation for operation, _ in nets.threads.calls].count("publish") == 1


async def test_a_lost_threads_link_post_answer_is_reconciled_without_a_second_post(
    scene: Scene, nets: Networks, connection: AsyncConnection
) -> None:
    account = nets.accounts[AccountChannel.THREADS]
    approved = await _approve_link_post(scene, account)
    nets.threads.fail("publish", ("apply", httpx.ReadTimeout("answer lost")))
    created = await _post(scene, publication_body(approved, account))
    assert created.status_code == 202, created.text

    await drive(scene, connection, nets.publishing(scene))
    read = await _read(scene, created.json()["publication_id"])

    assert read["state"] == "PUBLISHED", read
    assert [post.id for post in nets.threads.published()] == [read["provider_post_id"]]
    assert [operation for operation, _ in nets.threads.calls].count("publish") == 1
    assert _link_posts(nets) == [LINK]
    attempt = (await scene.attempts(read["publication_id"]))[0]
    assert attempt.provider_progress is not None
    assert attempt.provider_progress.get("content_fingerprint")


async def test_a_link_draft_is_not_offered_to_a_linkedin_account(
    scene: Scene, nets: Networks
) -> None:
    linkedin = nets.accounts[AccountChannel.LINKEDIN]
    tenant = scene.world.a
    response = await scene.client.post(
        CREATIVES,
        headers=scene.auth("creator-a", tenant.tenant_id, **{"Idempotency-Key": uuid4().hex}),
        json={
            "study_id": str(tenant.study_id),
            "prompt": CLEAN_PROMPT,
            "caption": CAPTION,
            "language": "en",
            "channel": "facebook",
            "post_format": "text",
            "headline": "See if you qualify for a blood pressure study",
            "call_to_action": "learn_more",
            "destination_url": LINK,
        },
    )
    assert response.status_code == 201, response.text

    view = await manifest(scene, response.json()["id"], [linkedin])

    codes = [(b["code"], b["channel_account_id"]) for b in view["blockers"]]
    assert ("ACCOUNT_FORMAT_NOT_SUPPORTED", str(linkedin)) in codes
