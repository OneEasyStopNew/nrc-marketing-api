# NRC-68: one approval and one publish to several accounts. Each account gets its own normal
# publication: the worker sends them separately (Meta and Instagram faked), outcomes and retries
# stay per account, and a replay with the same Idempotency-Key returns the same batch.

from collections.abc import Callable
from typing import Any

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncConnection

from app.api.routes.publications import get_approval_guard
from app.services.providers.meta_publisher import FailureKind, MetaPublishError
from app.services.publication_approval import build_approval_guard
from tests.batch_world import (
    approve_for,
    batch_body,
    build_scene,
    get_batch,
    post_batch,
    real_guard,
    stored,
)
from tests.conftest import AuthHeaders, Sessions, World
from tests.publication_world import PUBLICATIONS, Scene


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


def _by_account(batch: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {item["channel_account_id"]: item for item in batch["items"]}


async def test_one_batch_publishes_to_instagram_and_a_page_with_separate_outcomes(
    scene: Scene,
) -> None:
    accounts = [scene.ig_account, scene.account]
    approved = await approve_for(scene, accounts)
    scene.meta.errors["publish_photo"] = [
        MetaPublishError(FailureKind.REJECTED, "Refused by Meta", code=100)
    ]

    created = await post_batch(scene, batch_body(approved, accounts))

    assert created.status_code == 202, created.text
    batch = created.json()
    assert created.headers["Location"].endswith(f"/publication-batches/{batch['batch_id']}")
    assert [item["channel_account_id"] for item in batch["items"]] == [str(a) for a in accounts]
    assert {item["batch_id"] for item in batch["items"]} == {batch["batch_id"]}
    assert [item["channel"] for item in batch["items"]] == ["instagram", "facebook"]
    assert batch["counts"]["QUEUED"] == 2
    assert sum(batch["counts"].values()) == 2

    assert await scene.run(publishing=real_guard(scene)) == 2

    read = await get_batch(scene, batch["batch_id"], sub="reviewer-a")
    hidden = await get_batch(scene, batch["batch_id"], sub="creator-a")
    assert read.status_code == 200, read.text
    # creator-a sees the study but none of the brand's accounts, so not the batch either.
    assert hidden.status_code == 404
    items = _by_account(read.json())
    instagram, page = items[str(scene.ig_account)], items[str(scene.account)]
    assert (instagram["state"], instagram["state_code"]) == ("PUBLISHED", "SIMULATED")
    assert (page["state"], page["state_code"]) == ("FAILED", "PROVIDER_REJECTED")
    counts = read.json()["counts"]
    assert (counts["PUBLISHED"], counts["FAILED"], counts["QUEUED"]) == (1, 1, 0)
    assert "publish_container" in scene.instagram.calls
    assert scene.meta.calls == ["publish_photo"]
    assert scene.guard.calls == []


async def test_retrying_the_failed_account_leaves_the_published_one_alone(scene: Scene) -> None:
    accounts = [scene.ig_account, scene.account]
    approved = await approve_for(scene, accounts)
    scene.meta.errors["publish_photo"] = [
        MetaPublishError(FailureKind.REJECTED, "Refused by Meta", code=100)
    ]
    batch = (await post_batch(scene, batch_body(approved, accounts))).json()
    await scene.run(publishing=real_guard(scene))
    items = _by_account(batch)
    page, instagram = items[str(scene.account)], items[str(scene.ig_account)]
    instagram_calls = list(scene.instagram.calls)
    failed = (
        await scene.client.get(f"{PUBLICATIONS}/{page['publication_id']}", headers=scene.headers())
    ).json()

    retried = await scene.client.post(
        f"{PUBLICATIONS}/{page['publication_id']}/retry",
        headers=scene.headers(**{"If-Match": f'"{failed["version"]}"'}),
    )
    assert retried.status_code == 202, retried.text
    await scene.run(publishing=real_guard(scene))

    read = _by_account((await get_batch(scene, batch["batch_id"])).json())
    assert read[str(scene.account)]["state"] == "PUBLISHED"
    assert read[str(scene.ig_account)]["state"] == "PUBLISHED"
    assert len(await scene.attempts(page["publication_id"])) == 2
    assert len(await scene.attempts(instagram["publication_id"])) == 1
    assert scene.instagram.calls == instagram_calls
    # A published account is never posted to again: not by retry, nor by a second batch.
    published = read[str(scene.ig_account)]
    again = await scene.client.post(
        f"{PUBLICATIONS}/{published['publication_id']}/retry",
        headers=scene.headers(**{"If-Match": f'"{published["version"]}"'}),
    )
    assert again.status_code == 409
    assert again.json()["code"] == "PUBLICATION_STATE_CONFLICT"
    second = await post_batch(scene, batch_body(approved, accounts))
    assert second.status_code == 409, second.text
    reasons = {a["reason"] for a in second.json()["details"]["accounts"]}
    assert reasons == {"PUBLICATION_EXISTS"}
    assert scene.instagram.calls == instagram_calls


async def test_a_replay_returns_the_same_batch_and_another_body_is_refused(
    scene: Scene, connection: AsyncConnection
) -> None:
    accounts = [scene.ig_account, scene.account]
    approved = await approve_for(scene, accounts)
    body = batch_body(approved, accounts)

    first = await post_batch(scene, body, key="batch-key-0001")
    replay = await post_batch(scene, body, key="batch-key-0001")
    changed = await post_batch(scene, batch_body(approved, accounts[:1]), key="batch-key-0001")

    assert first.status_code == replay.status_code == 202, replay.text
    assert replay.headers["Idempotent-Replayed"] == "true"
    assert "Idempotent-Replayed" not in first.headers
    assert replay.json()["batch_id"] == first.json()["batch_id"]
    assert changed.status_code == 409
    assert changed.json()["code"] == "IDEMPOTENCY_KEY_REUSED"
    assert await stored(connection, scene.tenant) == (1, 2)
