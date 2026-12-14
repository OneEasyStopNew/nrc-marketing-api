# GET /analytics/social (NRC-45): approval and publication counts and Meta engagement per post,
# account, network and local day, with freshness, time zones and tenant and account isolation.

from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

import httpx
import pytest
from sqlalchemy import insert
from sqlalchemy.ext.asyncio import AsyncConnection

from app.core.config import get_settings
from app.models import ApprovalInvalidation
from app.models.channel_accounts import AccountChannel
from app.models.enums import InvalidationSource, StaleReason
from app.models.publications import PublicationState
from app.schemas.analytics import CanonicalMetric
from app.schemas.channel_capabilities import ContentType
from app.workers.post_insights import run_once
from tests.conftest import AuthHeaders, Sessions, World, as_tenant_owner
from tests.insights_world import (
    FB_FIELDS,
    FB_VALUES,
    IG_VALUES,
    PUBLISHED_AT,
    FakeInsights,
    add_creative,
    add_publication,
    build_scene,
    grant,
)
from tests.publication_world import CIPHER, Scene

SOCIAL = "/v1/marketing/analytics/social"
FB_POST, FB_POST_2, IG_MEDIA = "101_201", "101_202", "17900000000000001"


def _window(time_zone: str = "UTC", **days: int) -> dict[str, str]:
    start = PUBLISHED_AT.date() - timedelta(days=days.get("before", 1))
    end = datetime.now(PUBLISHED_AT.tzinfo).date() + timedelta(days=days.get("after", 1))
    return {"from_date": str(start), "to_date": str(end), "time_zone": time_zone}


async def _social(
    scene: Scene, sub: str = "admin-a", params: dict[str, str] | None = None
) -> dict[str, Any]:
    response = await scene.client.get(
        SOCIAL, headers=scene.auth(sub, scene.tenant), params=params or _window()
    )
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    body: dict[str, Any] = response.json()
    return body


def _metric(post: dict[str, Any], metric: CanonicalMetric) -> dict[str, Any]:
    return next(row for row in post["metrics"] if row["metric"] == metric.value)


def _post(body: dict[str, Any], publication: UUID) -> dict[str, Any]:
    return next(
        post for post in body["engagement"]["posts"] if post["publication_id"] == str(publication)
    )


@pytest.fixture
async def scene(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    connection: AsyncConnection,
    world: World,
    sessions: Sessions,
) -> Scene:
    return await build_scene(client, auth, connection, world, sessions)


async def _creative(scene: Scene) -> UUID:
    world = scene.world
    return await add_creative(scene.connection, scene.tenant, world.a.study_id, world.a.snapshot_id)


async def _collect(sessions: Sessions, meta: FakeInsights) -> None:
    settings = get_settings().model_copy(update={"post_insights_enabled": True})
    await run_once(sessions, meta, CIPHER, settings, now=PUBLISHED_AT + timedelta(days=1))


@pytest.fixture
async def posts(scene: Scene, sessions: Sessions) -> dict[str, UUID]:
    """Two confirmed Facebook posts on two Pages and one Instagram post, collected; plus posts
    that must never count as published."""
    assert scene.social is not None
    social = scene.social
    image = await scene.add_upload()
    ids = {
        "fb": await add_publication(
            scene, await _creative(scene), social.a_fb, provider_post_id=FB_POST
        ),
        "fb2": await add_publication(
            scene,
            await _creative(scene),
            social.a_fb2,
            provider_post_id=FB_POST_2,
            published_at=PUBLISHED_AT + timedelta(hours=1),
        ),
        "ig": await add_publication(
            scene,
            await _creative(scene),
            social.a_ig,
            channel=AccountChannel.INSTAGRAM,
            provider_post_id=IG_MEDIA,
            content_type=ContentType.IMAGE,
            asset=image,
        ),
        "simulated": await add_publication(
            scene, await _creative(scene), social.a_fb, provider_post_id="101_9", simulated=True
        ),
        "unknown": await add_publication(
            scene, await _creative(scene), social.a_fb, state=PublicationState.UNKNOWN
        ),
        "processing": await add_publication(
            scene, await _creative(scene), social.a_fb, state=PublicationState.PROCESSING
        ),
        "scheduled": await add_publication(
            scene, await _creative(scene), social.a_fb, state=PublicationState.SCHEDULED
        ),
    }
    meta = FakeInsights(
        values={FB_POST: dict(FB_VALUES), FB_POST_2: dict(FB_VALUES), IG_MEDIA: dict(IG_VALUES)},
        fields={FB_POST: dict(FB_FIELDS), FB_POST_2: dict(FB_FIELDS)},
    )
    del meta.values[IG_MEDIA]["saved"]
    await _collect(sessions, meta)
    return ids


async def test_counts_only_confirmed_real_posts_and_approvals(
    scene: Scene, posts: dict[str, UUID]
) -> None:
    body = await _social(scene)

    publications = body["publications"]
    assert publications["status"] == "available"
    assert publications["published"] == 3
    assert publications["published_by_network"] == [
        {"network": "facebook", "published": 2},
        {"network": "instagram", "published": 1},
    ]
    assert (publications["simulated"], publications["unknown"]) == (1, 1)
    assert publications["in_progress"] == 2
    # One approval per publication row, all fresh.
    approvals = body["approvals"]
    assert (approvals["approved"], approvals["approved_creatives"], approvals["fresh"]) == (7, 7, 7)
    sources = {source["source"]: source for source in body["sources"]}
    assert sources["publications"]["status"] == "live"
    assert sources["publications"]["unsettled_records"] == 3
    assert sources["usage_ledger"]["status"] == "unavailable"


async def test_a_stale_approval_is_approved_but_not_fresh(
    scene: Scene, posts: dict[str, UUID], connection: AsyncConnection
) -> None:
    approval = await scene.approve(await _creative(scene))
    async with as_tenant_owner(connection, scene.tenant):
        await connection.execute(
            insert(ApprovalInvalidation).values(
                tenant_id=scene.tenant,
                approval_id=approval,
                reason=StaleReason.CONTENT_CHANGED,
                details={},
                source=InvalidationSource.EDIT,
            )
        )

    approvals = (await _social(scene))["approvals"]

    assert (approvals["approved"], approvals["fresh"]) == (8, 7)


async def test_engagement_per_post_with_units_and_freshness(
    scene: Scene, posts: dict[str, UUID]
) -> None:
    body = await _social(scene)

    engagement = body["engagement"]
    assert engagement["status"] == "available"
    assert engagement["networks_collected"] == ["facebook", "instagram"]
    assert engagement["posts_total"] == 3
    # Newest first.
    assert engagement["posts"][0]["publication_id"] == str(posts["fb2"])
    fb = _post(body, posts["fb"])
    views = _metric(fb, CanonicalMetric.VIEWS)
    assert (views["value"], views["unit"], views["provider_metric"]) == (
        1200,
        "count",
        "post_media_view",
    )
    assert _metric(fb, CanonicalMetric.SHARES)["value"] == 3
    # Facebook has no saves: unavailable, not zero.
    saves = _metric(fb, CanonicalMetric.SAVES)
    assert (saves["value"], saves["status"], saves["reason"]) == (
        None,
        "unavailable",
        "UNSUPPORTED_METRIC",
    )
    freshness = fb["freshness"]
    assert freshness["api_version"] == "v27.0"
    assert freshness["period"] == "lifetime"
    assert freshness["complete"] is True
    assert datetime.fromisoformat(freshness["collected_at"]) == PUBLISHED_AT + timedelta(days=1)
    ig_saves = _metric(_post(body, posts["ig"]), CanonicalMetric.SAVES)
    assert (ig_saves["value"], ig_saves["reason"]) == (None, "DATA_DELAYED")
    sources = {source["source"]: source for source in body["sources"]}
    assert sources["social_insights"]["status"] == "live"
    # The Instagram post is missing saves.
    assert sources["social_insights"]["unsettled_records"] == 1


async def test_aggregates_per_network_never_across_and_never_sum_reach(
    scene: Scene, posts: dict[str, UUID]
) -> None:
    engagement = (await _social(scene))["engagement"]

    by_network = {row["network"]: row for row in engagement["by_network"]}
    assert set(by_network) == {"facebook", "instagram"}
    facebook = {row["metric"]: row for row in by_network["facebook"]["metrics"]}
    assert by_network["facebook"]["posts"] == 2
    assert (facebook["views"]["total"], facebook["views"]["posts_reporting"]) == (2400, 2)
    assert facebook["reach"]["additive"] is False
    assert facebook["reach"]["total"] is None
    assert facebook["reach"]["posts_reporting"] == 2
    assert (facebook["saves"]["total"], facebook["saves"]["posts_unavailable"]) == (None, 2)
    instagram = {row["metric"]: row for row in by_network["instagram"]["metrics"]}
    assert instagram["views"]["total"] == 2500
    assert [row["posts"] for row in engagement["by_account"]] == [1, 1, 1]
    assert {row["network"] for row in engagement["by_day"]} == {"facebook", "instagram"}
    # No figure anywhere adds the networks together.
    assert "total" not in engagement
    assert sum(row["posts"] for row in engagement["by_day"]) == 3


async def test_missing_permission_and_uncollected_posts_are_unavailable_not_zero(
    scene: Scene, sessions: Sessions
) -> None:
    assert scene.social is not None
    await grant(scene.connection, scene.tenant, scene.social.a_fb, ["pages_read_engagement"])
    denied = await add_publication(
        scene, await _creative(scene), scene.social.a_fb, provider_post_id=FB_POST
    )
    await _collect(sessions, FakeInsights(values={FB_POST: dict(FB_VALUES)}))
    waiting = await add_publication(
        scene, await _creative(scene), scene.social.a_fb2, provider_post_id=FB_POST_2
    )

    body = await _social(scene)

    denied_views = _metric(_post(body, denied), CanonicalMetric.VIEWS)
    assert (denied_views["value"], denied_views["reason"]) == (None, "PERMISSION_MISSING")
    assert _post(body, denied)["freshness"]["last_error"] == "PERMISSION_MISSING"
    waiting_views = _metric(_post(body, waiting), CanonicalMetric.VIEWS)
    assert (waiting_views["value"], waiting_views["reason"]) == (None, "NOT_COLLECTED_YET")
    facebook = body["engagement"]["by_network"][0]
    views = next(row for row in facebook["metrics"] if row["metric"] == "views")
    assert (views["total"], views["posts_unavailable"]) == (None, 2)


async def test_the_publish_day_follows_the_time_zone(scene: Scene) -> None:
    assert scene.social is not None
    # 20:00 UTC is 01:30 the next day in Kolkata.
    late = PUBLISHED_AT.replace(hour=20)
    await add_publication(
        scene,
        await _creative(scene),
        scene.social.a_fb,
        provider_post_id=FB_POST,
        published_at=late,
    )
    next_day = str(late.date() + timedelta(days=1))
    kolkata = {"from_date": next_day, "to_date": next_day, "time_zone": "Asia/Kolkata"}
    utc = {"from_date": next_day, "to_date": next_day, "time_zone": "UTC"}

    in_kolkata = await _social(scene, params=kolkata)
    in_utc = await _social(scene, params=utc)

    assert in_kolkata["publications"]["published"] == 1
    assert in_kolkata["engagement"]["by_day"][0]["day"] == next_day
    assert in_kolkata["engagement"]["posts"][0]["published_day"] == next_day
    assert in_utc["publications"]["published"] == 0
    assert in_utc["engagement"]["posts"] == []


async def test_other_tenants_and_hidden_accounts_see_nothing(
    scene: Scene, posts: dict[str, UUID]
) -> None:
    world = scene.world
    refused = await scene.client.get(
        SOCIAL, headers=scene.auth("admin-b", scene.tenant), params=_window()
    )
    assert refused.status_code == 403

    response = await scene.client.get(
        SOCIAL, headers=scene.auth("admin-b", world.b.tenant_id), params=_window()
    )
    assert response.status_code == 200, response.text
    other = response.json()
    assert other["publications"]["published"] == 0
    assert other["approvals"]["approved"] == 0
    assert other["engagement"]["posts"] == []
    # publisher-a2 is not in the Brand North group that holds every account.
    hidden = await _social(scene, "publisher-a2")
    assert hidden["publications"]["published"] == 0
    assert hidden["engagement"]["posts_total"] == 0
    visible = await _social(scene, "publisher-a")
    assert visible["publications"]["published"] == 3
