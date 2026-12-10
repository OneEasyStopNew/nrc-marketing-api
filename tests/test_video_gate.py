# The approval and publish gates of a video creative (NRC-9): it cannot be approved or published
# without a passing video validation of exactly its chosen video under the active policy.

from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncConnection

from app.core.config import get_settings
from app.db.session import bind_tenant
from app.schemas.approvals import BlockerCode
from app.schemas.channel_capabilities import ContentType, Network
from app.services.approval_gate import BLOCKER_MESSAGES
from app.services.publication_checks import (
    BlockReason,
    ContentTarget,
    PublicationBlockedError,
    check_content,
)
from tests.approval_flow import (
    API,
    CAPTION,
    CLEAN_PROMPT,
    decide,
    get_manifest,
    review_accounts,
    validate,
)
from tests.conftest import (
    APP_ROLE,
    AuthHeaders,
    World,
    as_role,
    owner_session,
    owner_sql,
    worker_sessions,
)
from tests.video_world import finish_video_run, video_asset


@pytest.fixture(autouse=True)
def video_mode() -> Iterator[None]:
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("APP_ENV", "local")
        patch.setenv("VIDEO_VALIDATION_MODE", "simulator")
        patch.setenv("VALIDATION_MODEL_MODE", "off")
        get_settings.cache_clear()
        yield
    get_settings.cache_clear()


@pytest.fixture(autouse=True)
async def accounts(connection: AsyncConnection, world: World) -> None:
    async with owner_session(connection, world.a.tenant_id) as db:
        db.add_all(review_accounts(world.a.tenant_id))


async def _video_creative(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    connection: AsyncConnection,
    world: World,
    *,
    with_video: bool = True,
) -> tuple[str, str | None]:
    # A Facebook Reel draft whose brief and caption passed; its video is not validated yet.
    asset = await video_asset(connection, world.a) if with_video else None
    created = await client.post(
        f"{API}/creatives",
        headers=auth("creator-a", world.a.tenant_id, **{"Idempotency-Key": uuid4().hex}),
        json={
            "study_id": str(world.a.study_id),
            "prompt": CLEAN_PROMPT,
            "caption": CAPTION,
            "language": "en",
            "channel": "facebook",
            "post_format": "short_video",
            "video_asset_id": asset,
        },
    )
    assert created.status_code == 201, created.text
    creative_id: str = created.json()["id"]
    worker = worker_sessions(connection)
    for kind in ("brief", "text"):
        await validate(client, auth, world.a.tenant_id, creative_id, 1, kind, worker)
    await as_role(connection, APP_ROLE)
    return creative_id, asset


async def _validate_video(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    connection: AsyncConnection,
    world: World,
    creative_id: str,
    asset: str,
    outcome: str,
) -> str:
    queued = await client.post(
        f"{API}/validations",
        headers=auth("creator-a", world.a.tenant_id, **{"Idempotency-Key": uuid4().hex}),
        json={
            "creative_id": creative_id,
            "creative_version": 1,
            "input_kind": "video",
            "asset_id": asset,
        },
    )
    assert queued.status_code == 202, queued.text
    run_id: str = queued.json()["validation_run_id"]
    await finish_video_run(connection, world, UUID(run_id), outcome)
    return run_id


def _blockers(view: dict[str, Any]) -> list[tuple[str, str | None]]:
    return [(b["code"], b["input_kind"]) for b in view["blockers"]]


async def test_a_video_format_without_its_video_cannot_be_approved(
    client: httpx.AsyncClient, auth: AuthHeaders, connection: AsyncConnection, world: World
) -> None:
    creative_id, _ = await _video_creative(client, auth, connection, world, with_video=False)

    view = await get_manifest(client, auth, world.a.tenant_id, creative_id)
    refused = await decide(client, auth, world.a.tenant_id, view)

    assert _blockers(view) == [("VIDEO_MISSING", None)]
    assert view["blockers"][0]["message"] == BLOCKER_MESSAGES[BlockerCode.VIDEO_MISSING]
    assert (refused.status_code, refused.json()["code"]) == (409, "APPROVAL_NOT_ALLOWED")


async def test_a_video_with_no_video_validation_cannot_be_approved(
    client: httpx.AsyncClient, auth: AuthHeaders, connection: AsyncConnection, world: World
) -> None:
    creative_id, _ = await _video_creative(client, auth, connection, world)

    view = await get_manifest(client, auth, world.a.tenant_id, creative_id)
    refused = await decide(client, auth, world.a.tenant_id, view)

    assert _blockers(view) == [("VIDEO_NOT_VALIDATED", "video")]
    assert (refused.status_code, refused.json()["code"]) == (409, "APPROVAL_NOT_ALLOWED")


async def test_a_failed_video_validation_blocks_approval(
    client: httpx.AsyncClient, auth: AuthHeaders, connection: AsyncConnection, world: World
) -> None:
    creative_id, asset = await _video_creative(client, auth, connection, world)
    assert asset is not None
    run_id = await _validate_video(client, auth, connection, world, creative_id, asset, "FAIL")

    view = await get_manifest(client, auth, world.a.tenant_id, creative_id)

    assert _blockers(view) == [("VALIDATION_FAILED", "video")]
    assert view["blockers"][0]["validation_run_id"] == run_id


async def test_a_pass_of_another_stored_version_of_the_video_does_not_clear_it(
    client: httpx.AsyncClient, auth: AuthHeaders, connection: AsyncConnection, world: World
) -> None:
    creative_id, asset = await _video_creative(client, auth, connection, world)
    assert asset is not None
    run_id = await _validate_video(client, auth, connection, world, creative_id, asset, "PASS")
    await owner_sql(
        connection,
        world.a.tenant_id,
        "UPDATE validation_runs SET asset_s3_version_id = 'v0' WHERE id = :run",
        {"run": run_id},
    )

    view = await get_manifest(client, auth, world.a.tenant_id, creative_id)

    assert _blockers(view) == [("VIDEO_NOT_VALIDATED", "video")]
    assert view["blockers"][0]["validation_run_id"] == run_id


async def test_a_passing_video_validation_lets_the_reviewer_approve(
    client: httpx.AsyncClient, auth: AuthHeaders, connection: AsyncConnection, world: World
) -> None:
    creative_id, asset = await _video_creative(client, auth, connection, world)
    assert asset is not None
    await _validate_video(client, auth, connection, world, creative_id, asset, "PASS")

    view = await get_manifest(client, auth, world.a.tenant_id, creative_id)
    approved = await decide(client, auth, world.a.tenant_id, view, reason="Checked the video.")

    assert (view["approvable"], view["blockers"]) == (True, [])
    kinds = sorted(run["input_kind"] for run in view["manifest"]["validation_runs"])
    assert kinds == ["brief", "text", "video"]
    assert approved.status_code == 201, approved.text
    assert approved.json()["manifest"]["asset"]["asset_id"] == asset


@pytest.mark.parametrize(
    ("outcome", "status"),
    [
        (None, "NOT_VALIDATED"),
        ("FAIL", "VALIDATION_FAILED"),
        ("NEEDS_REVIEW", "NEEDS_REVIEW"),
        ("PASS", None),
    ],
)
async def test_publishing_rechecks_the_video_validation(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    connection: AsyncConnection,
    world: World,
    outcome: str | None,
    status: str | None,
) -> None:
    creative_id, asset = await _video_creative(client, auth, connection, world)
    assert asset is not None
    run_id = None
    if outcome is not None:
        run_id = await _validate_video(client, auth, connection, world, creative_id, asset, outcome)
    target = ContentTarget(
        tenant_id=world.a.tenant_id,
        creative_id=UUID(creative_id),
        creative_version=1,
        content_type=ContentType.SHORT_VIDEO,
        asset_ids=(UUID(asset),),
        network=Network.FACEBOOK,
    )

    sessions = worker_sessions(connection)
    async with sessions() as db:
        await bind_tenant(db, world.a.tenant_id)
        if status is None:
            content = await check_content(db, target, datetime.now(UTC))
            assert [item.key for item in content.items] == [f"uploads/2026/12/{asset}.mp4"]
            return
        with pytest.raises(PublicationBlockedError) as blocked:
            await check_content(db, target, datetime.now(UTC))

    assert blocked.value.reason == BlockReason.VIDEO_NOT_VALIDATED
    assert blocked.value.details["status"] == status
    assert blocked.value.details["validation_run_id"] == run_id
