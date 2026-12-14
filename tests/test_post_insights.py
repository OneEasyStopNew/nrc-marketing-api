# Post insights collection (NRC-45): what the scheduled job reads from Meta (FakeInsights) and
# stores per post, metric and day, and what it refuses to collect.

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncConnection

from app.core.config import Settings, get_settings
from app.db.session import bind_tenant
from app.models import PostInsightCollection, PostInsightMetric
from app.models.channel_accounts import AccountChannel, AccountState
from app.models.post_insights import MetricStatus
from app.models.publications import PublicationState
from app.schemas.analytics import (
    CanonicalMetric,
    CollectionError,
    InsightPostStatus,
    MetricUnavailableReason,
)
from app.schemas.channel_capabilities import ContentType
from app.services.post_insights import AccountCallBudget, CollectOutcome, collect_post
from app.services.providers.meta_insights import (
    InsightsFailure,
    _InsightsBody,
    _PostFieldsBody,
    lifetime_values,
    post_field_values,
)
from app.workers.post_insights import InsightsRunReport, run_once
from tests.conftest import AuthHeaders, Sessions, World, owner_sql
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
from tests.publication_world import CIPHER, PAGE_TOKEN, Scene

NOW = PUBLISHED_AT + timedelta(days=1)
FB_POST = "101_201"
IG_MEDIA = "17900000000000001"


def _settings(**overrides: Any) -> Settings:
    return get_settings().model_copy(update={"post_insights_enabled": True, **overrides})


@dataclass
class Insights:
    scene: Scene
    sessions: Sessions
    meta: FakeInsights
    creative: Callable[[], Any]

    @property
    def tenant(self) -> UUID:
        return self.scene.tenant

    async def run(self, now: datetime = NOW, **overrides: Any) -> InsightsRunReport:
        return await run_once(self.sessions, self.meta, CIPHER, _settings(**overrides), now=now)

    async def collect(self, publication: UUID, now: datetime = NOW) -> CollectOutcome:
        async with self.sessions() as db:
            await bind_tenant(db, self.tenant)
            return await collect_post(
                db,
                publication,
                graph=self.meta,
                cipher=CIPHER,
                budget=AccountCallBudget(60),
                settings=_settings(),
                now=now,
            )

    async def metrics(self, publication: UUID) -> dict[CanonicalMetric, PostInsightMetric]:
        async with self.sessions() as db:
            await bind_tenant(db, self.tenant)
            rows = (
                await db.scalars(
                    select(PostInsightMetric).where(PostInsightMetric.publication_id == publication)
                )
            ).all()
        return {row.metric: row for row in rows}

    async def collection(self, publication: UUID) -> PostInsightCollection | None:
        async with self.sessions() as db:
            await bind_tenant(db, self.tenant)
            return await db.get(PostInsightCollection, (self.tenant, publication))


@pytest.fixture
async def insights(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    connection: AsyncConnection,
    world: World,
    sessions: Sessions,
) -> Insights:
    scene = await build_scene(client, auth, connection, world, sessions)
    meta = FakeInsights(
        values={FB_POST: dict(FB_VALUES), IG_MEDIA: dict(IG_VALUES)},
        fields={FB_POST: dict(FB_FIELDS)},
    )

    async def creative() -> UUID:
        return await add_creative(connection, scene.tenant, world.a.study_id, world.a.snapshot_id)

    return Insights(scene, sessions, meta, creative)


async def _facebook(insights: Insights, post_id: str | None = FB_POST, **fields: Any) -> UUID:
    assert insights.scene.social is not None
    return await add_publication(
        insights.scene,
        await insights.creative(),
        insights.scene.social.a_fb,
        provider_post_id=fields.pop("provider_post_id", post_id),
        **fields,
    )


async def _instagram(insights: Insights, media_id: str = IG_MEDIA, **fields: Any) -> UUID:
    assert insights.scene.social is not None
    asset = await insights.scene.add_upload()
    return await add_publication(
        insights.scene,
        await insights.creative(),
        insights.scene.social.a_ig,
        channel=AccountChannel.INSTAGRAM,
        provider_post_id=media_id,
        content_type=fields.pop("content_type", ContentType.IMAGE),
        asset=asset,
        **fields,
    )


async def test_stores_facebook_and_instagram_metrics(insights: Insights) -> None:
    fb, ig = await _facebook(insights), await _instagram(insights)

    report = await insights.run()

    assert report.outcomes[CollectOutcome.COLLECTED] == 2
    fb_rows, ig_rows = await insights.metrics(fb), await insights.metrics(ig)
    assert {metric: row.value for metric, row in fb_rows.items()} == {
        CanonicalMetric.VIEWS: 1200,
        CanonicalMetric.REACH: 800,
        CanonicalMetric.REACTIONS: 45,
        CanonicalMetric.CLICKS: 30,
        CanonicalMetric.COMMENTS: 6,
        CanonicalMetric.SHARES: 3,
    }
    assert {metric: row.value for metric, row in ig_rows.items()} == {
        CanonicalMetric.VIEWS: 2500,
        CanonicalMetric.REACH: 1900,
        CanonicalMetric.REACTIONS: 120,
        CanonicalMetric.COMMENTS: 14,
        CanonicalMetric.SHARES: 9,
        CanonicalMetric.SAVES: 21,
    }
    row = fb_rows[CanonicalMetric.VIEWS]
    assert (row.provider_metric, row.period, row.api_version) == (
        "post_media_view",
        "lifetime",
        "v27.0",
    )
    assert (row.collected_at, row.snapshot_date) == (NOW, NOW.date())
    collection = await insights.collection(fb)
    assert collection is not None
    assert collection.last_complete is True
    assert collection.next_attempt_at == NOW + timedelta(seconds=21_600)
    # Every call used the account's own stored token.
    assert set(insights.meta.tokens) == {PAGE_TOKEN}


async def test_collecting_again_overwrites_the_days_snapshot(insights: Insights) -> None:
    fb = await _facebook(insights)

    assert await insights.collect(fb) is CollectOutcome.COLLECTED
    insights.meta.values[FB_POST]["post_media_view"] = 1500
    assert await insights.collect(fb) is CollectOutcome.COLLECTED

    rows = await owner_sql(
        insights.scene.connection,
        insights.tenant,
        "SELECT value FROM post_insight_metrics WHERE publication_id = :p AND metric = 'views'",
        {"p": fb},
    )
    assert [row.value for row in rows] == [1500]
    # A later day is a new snapshot; the API reads only the newest.
    await insights.collect(fb, NOW + timedelta(days=1))
    days = await owner_sql(
        insights.scene.connection,
        insights.tenant,
        "SELECT count(*) AS n FROM post_insight_metrics WHERE publication_id = :p"
        " AND metric = 'views'",
        {"p": fb},
    )
    assert days[0].n == 2


async def test_a_metric_meta_does_not_report_is_unavailable_not_zero(
    insights: Insights,
) -> None:
    del insights.meta.values[IG_MEDIA]["saved"]
    insights.meta.unsupported[IG_MEDIA] = {"shares"}
    ig = await _instagram(insights)

    await insights.collect(ig)

    rows = await insights.metrics(ig)
    saves, shares = rows[CanonicalMetric.SAVES], rows[CanonicalMetric.SHARES]
    assert (saves.status, saves.value, saves.unavailable_reason) == (
        MetricStatus.UNAVAILABLE,
        None,
        MetricUnavailableReason.DATA_DELAYED,
    )
    assert (shares.value, shares.unavailable_reason) == (
        None,
        MetricUnavailableReason.UNSUPPORTED_METRIC,
    )
    assert rows[CanonicalMetric.REACH].value == 1900
    collection = await insights.collection(ig)
    assert collection is not None
    assert collection.last_complete is False
    # One refused batch, then one call per metric.
    assert len(insights.meta.calls) == 1 + len(IG_VALUES)


async def test_missing_permission_records_unavailable_and_calls_nothing(
    insights: Insights,
) -> None:
    assert insights.scene.social is not None
    await grant(
        insights.scene.connection,
        insights.tenant,
        insights.scene.social.a_fb,
        ["pages_read_engagement"],
    )
    fb = await _facebook(insights)

    assert await insights.collect(fb) is CollectOutcome.FAILED

    assert insights.meta.calls == []
    assert await insights.metrics(fb) == {}
    collection = await insights.collection(fb)
    assert collection is not None
    assert collection.last_error_code is CollectionError.PERMISSION_MISSING
    assert "read_insights" in (collection.last_error_message or "")
    assert collection.next_attempt_at == NOW + timedelta(seconds=900)


async def test_a_revoked_token_keeps_earlier_figures_and_backs_off(insights: Insights) -> None:
    fb = await _facebook(insights)
    await insights.collect(fb)
    insights.meta.failures[FB_POST] = InsightsFailure.TOKEN_INVALID

    later = NOW + timedelta(hours=7)
    assert await insights.collect(fb, later) is CollectOutcome.FAILED
    assert await insights.collect(fb, later) is CollectOutcome.FAILED

    collection = await insights.collection(fb)
    assert collection is not None
    assert collection.last_error_code is CollectionError.TOKEN_INVALID
    assert collection.last_collected_at == NOW
    assert collection.consecutive_failures == 2
    assert collection.next_attempt_at == later + timedelta(seconds=1800)
    assert (await insights.metrics(fb))[CanonicalMetric.VIEWS].value == 1200


async def test_an_account_meta_revoked_is_not_called(insights: Insights) -> None:
    assert insights.scene.social is not None
    await owner_sql(
        insights.scene.connection,
        insights.tenant,
        "UPDATE channel_accounts SET state = :s WHERE id = :a",
        {"s": AccountState.REVOKED.value, "a": insights.scene.social.a_fb},
    )
    fb = await _facebook(insights)

    assert await insights.collect(fb) is CollectOutcome.FAILED

    assert insights.meta.calls == []
    collection = await insights.collection(fb)
    assert collection is not None
    assert collection.last_error_code is CollectionError.TOKEN_INVALID


@pytest.mark.parametrize(
    "fields",
    [
        {"simulated": True},
        {"state": PublicationState.UNKNOWN},
        {"state": PublicationState.PROCESSING},
        {"state": PublicationState.SCHEDULED},
        {"provider_post_id": None},
    ],
)
async def test_only_confirmed_real_posts_are_collected(
    insights: Insights, fields: dict[str, Any]
) -> None:
    fb = await _facebook(insights, **fields)

    report = await insights.run()

    assert sum(report.outcomes.values()) == 0
    assert insights.meta.calls == []
    assert await insights.collection(fb) is None


async def test_posts_outside_the_backfill_are_not_collected(insights: Insights) -> None:
    await _facebook(insights, published_at=PUBLISHED_AT - timedelta(days=40))

    report = await insights.run()

    assert sum(report.outcomes.values()) == 0


async def test_a_deleted_post_stops_and_keeps_its_figures(insights: Insights) -> None:
    fb = await _facebook(insights)
    await insights.collect(fb)
    insights.meta.failures[FB_POST] = InsightsFailure.NOT_FOUND

    assert await insights.collect(fb, NOW + timedelta(days=1)) is CollectOutcome.STOPPED

    collection = await insights.collection(fb)
    assert collection is not None
    assert collection.post_status is InsightPostStatus.DELETED
    assert collection.next_attempt_at is None
    assert (await insights.metrics(fb))[CanonicalMetric.VIEWS].value == 1200
    # Not due any more.
    assert sum((await insights.run(NOW + timedelta(days=2))).outcomes.values()) == 0


async def test_an_expired_story_keeps_what_was_collected(insights: Insights) -> None:
    story = await _instagram(insights, content_type=ContentType.STORY)

    assert await insights.collect(story, PUBLISHED_AT + timedelta(hours=20)) is (
        CollectOutcome.COLLECTED
    )
    collection = await insights.collection(story)
    assert collection is not None
    # Read once more just before the Story expires, not 6 hours later.
    assert collection.next_attempt_at == PUBLISHED_AT + timedelta(hours=23)
    assert insights.meta.calls[0][2] == ("views", "reach", "shares")

    assert await insights.collect(story, PUBLISHED_AT + timedelta(hours=25)) is (
        CollectOutcome.STOPPED
    )
    collection = await insights.collection(story)
    assert collection is not None
    assert collection.post_status is InsightPostStatus.STORY_EXPIRED
    assert len(insights.meta.calls) == 1
    assert (await insights.metrics(story))[CanonicalMetric.REACH].value == 1900


async def test_the_per_account_budget_defers_the_rest(insights: Insights) -> None:
    first = await _facebook(insights, "101_301")
    second = await _facebook(insights, "101_302", published_at=PUBLISHED_AT - timedelta(hours=1))
    for post in ("101_301", "101_302"):
        insights.meta.values[post] = dict(FB_VALUES)

    # A Facebook post takes two calls (insights and fields); three allow only one post.
    report = await insights.run(post_insights_account_call_budget=3)

    assert report.outcomes[CollectOutcome.COLLECTED] == 1
    assert report.outcomes[CollectOutcome.DEFERRED] == 1
    assert await insights.collection(first) is not None
    assert await insights.collection(second) is None


async def test_throttling_stops_calls_for_that_account_only(insights: Insights) -> None:
    await _facebook(insights, "101_401")
    await _facebook(insights, "101_402", published_at=PUBLISHED_AT - timedelta(hours=1))
    await _instagram(insights)
    insights.meta.failures["101_401"] = InsightsFailure.THROTTLED

    report = await insights.run()

    assert report.outcomes[CollectOutcome.FAILED] == 1
    assert report.outcomes[CollectOutcome.DEFERRED] == 1
    assert report.outcomes[CollectOutcome.COLLECTED] == 1
    assert {object_id for _, object_id, _ in insights.meta.calls} == {"101_401", IG_MEDIA}


async def test_the_job_is_off_unless_enabled(insights: Insights) -> None:
    await _facebook(insights)

    report = await run_once(insights.sessions, insights.meta, CIPHER, get_settings(), now=NOW)

    assert sum(report.outcomes.values()) == 0
    assert insights.meta.calls == []


async def test_another_tenants_post_is_not_visible_to_the_collector(
    insights: Insights, world: World
) -> None:
    fb = await _facebook(insights)

    async with insights.sessions() as db:
        await bind_tenant(db, world.b.tenant_id)
        outcome = await collect_post(
            db,
            fb,
            graph=insights.meta,
            cipher=CIPHER,
            budget=AccountCallBudget(60),
            settings=_settings(),
            now=NOW,
        )

    assert outcome is CollectOutcome.SKIPPED
    assert insights.meta.calls == []


def test_parses_lifetime_values_and_reaction_breakdowns() -> None:
    body = _InsightsBody.model_validate(
        {
            "data": [
                {"name": "post_media_view", "period": "lifetime", "values": [{"value": 12}]},
                {
                    "name": "post_reactions_by_type_total",
                    "values": [{"value": {"like": 3, "love": 2}}],
                },
                {"name": "reach", "total_value": {"value": 7}},
                {"name": "post_clicks", "values": []},
            ]
        }
    )

    assert lifetime_values(body) == {
        "post_media_view": 12,
        "post_reactions_by_type_total": 5,
        "reach": 7,
    }


def test_post_fields_without_shares_mean_no_shares() -> None:
    body = _PostFieldsBody.model_validate(
        {"id": "1_2", "comments": {"data": [], "summary": {"total_count": 4}}}
    )

    assert post_field_values(body) == {"shares": 0, "comments": 4}
