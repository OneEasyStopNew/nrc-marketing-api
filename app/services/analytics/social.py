"""Social-post analytics: approvals, confirmed publications and post engagement (NRC-45).

Approvals and publications are counted in SQL from their tables. Engagement reads the newest
snapshot of each metric the post insights job stored (app.services.post_insights) for confirmed
Facebook and Instagram posts published inside the window, and aggregates it per account, per
network and per local publish day, never across networks. Reach is not added up at all. A metric
without a value is unavailable with a reason, never 0.

Every read is limited to the caller's tenant (RLS plus an explicit filter), the creatives of the
studies in scope and the channel accounts the caller may see (NRC-31 access groups), as
GET /publications is. Per-post usage waits on the usage ledger (NRC-42).
"""

from collections.abc import Iterable, Mapping
from datetime import date
from typing import Any, Final
from uuid import UUID

from sqlalchemy import (
    BigInteger,
    ColumnElement,
    Select,
    and_,
    cast,
    distinct,
    exists,
    func,
    or_,
    select,
    tuple_,
)
from sqlalchemy.dialects.postgresql import distinct_on
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased
from sqlalchemy.sql.selectable import CTE

from app.models import (
    Approval,
    ApprovalInvalidation,
    ChannelAccount,
    Creative,
    PostInsightCollection,
    PostInsightMetric,
    Publication,
)
from app.models.channel_accounts import AccountChannel
from app.models.enums import ApprovalDecision
from app.models.post_insights import MetricStatus
from app.models.publications import PublicationState
from app.schemas.analytics import (
    AccountEngagement,
    AnalyticsNetwork,
    AnalyticsSource,
    ApprovalCounts,
    CanonicalMetric,
    DayEngagement,
    InsightPostStatus,
    LiveSource,
    MetricTotal,
    MetricUnavailableReason,
    MetricUnit,
    NetworkCount,
    NetworkEngagement,
    PostEngagement,
    PostFreshness,
    PostMetric,
    PublicationCounts,
    SocialAnalytics,
    SocialEngagement,
    UnavailableReason,
)
from app.schemas.channel_capabilities import ContentType
from app.services import account_access
from app.services.analytics.channel_metrics import CHANNEL_CAPABILITIES
from app.services.analytics.common import Scope, live_source, unavailable, unavailable_source
from app.services.post_insights import (
    COLLECTED_CHANNELS,
    FACEBOOK_FIELD_METRICS,
    FACEBOOK_INSIGHT_METRICS,
    INSTAGRAM_METRICS,
    INSTAGRAM_STORY_METRICS,
)

# Posts listed one by one; the aggregates cover every post in the window.
POSTS_LISTED: Final = 100
NON_ADDITIVE: Final = frozenset({CanonicalMetric.REACH})
_CHANNELS: Final = sorted(COLLECTED_CHANNELS)
ENGAGEMENT_NETWORKS: Final = tuple(AnalyticsNetwork(channel.value) for channel in _CHANNELS)
# What the collector asks Meta for, per network and format; anything else is unsupported.
_COLLECTED: Final = {
    AccountChannel.FACEBOOK: frozenset(FACEBOOK_INSIGHT_METRICS.values())
    | frozenset(FACEBOOK_FIELD_METRICS.values()),
    AccountChannel.INSTAGRAM: frozenset(INSTAGRAM_METRICS.values()),
}
_INSTAGRAM_STORY: Final = frozenset(INSTAGRAM_METRICS[name] for name in INSTAGRAM_STORY_METRICS)
_STOPPED_REASONS: Final = {
    InsightPostStatus.DELETED: MetricUnavailableReason.POST_DELETED,
    InsightPostStatus.STORY_EXPIRED: MetricUnavailableReason.STORY_EXPIRED,
    InsightPostStatus.UNSUPPORTED: MetricUnavailableReason.UNSUPPORTED_FORMAT,
}
_IN_PROGRESS: Final = (
    PublicationState.QUEUED,
    PublicationState.SCHEDULED,
    PublicationState.VALIDATING,
    PublicationState.SUBMITTING,
    PublicationState.PROCESSING,
)
_NOT_SENT: Final = (PublicationState.FAILED, PublicationState.BLOCKED, PublicationState.CANCELLED)
# grouping(channel_account_id, day) for each grouping set of the engagement aggregates.
_BY_ACCOUNT, _BY_DAY, _BY_NETWORK = 1, 2, 3

# (grouping level, account, channel, local day) of one aggregate row.
GroupKey = tuple[int, UUID | None, AccountChannel, date | None]


def _unit(metric: CanonicalMetric) -> MetricUnit:
    return MetricUnit.MILLISECONDS if metric is CanonicalMetric.WATCH_TIME else MetricUnit.COUNT


def _visible(scope: Scope) -> tuple[ColumnElement[bool], ...]:
    # The tenant, a creative of a study in scope, and an account the caller may see.
    creative = exists(
        select(Creative.id).where(
            Creative.tenant_id == Publication.tenant_id,
            Creative.id == Publication.creative_id,
            Creative.study_id.in_(scope.study_ids),
        )
    )
    account = exists(
        select(ChannelAccount.id).where(
            ChannelAccount.tenant_id == Publication.tenant_id,
            ChannelAccount.id == Publication.channel_account_id,
            account_access.visible_accounts(scope.ctx),
        )
    )
    return (Publication.tenant_id == scope.ctx.tenant_id, creative, account)


def _confirmed(scope: Scope) -> tuple[ColumnElement[bool], ...]:
    return (
        Publication.state == PublicationState.PUBLISHED,
        Publication.simulated.is_(False),
        scope.in_window(Publication.published_at),
    )


# ---- Approvals


async def _approvals(db: AsyncSession, scope: Scope) -> tuple[ApprovalCounts, LiveSource]:
    approve = Approval.decision == ApprovalDecision.APPROVE
    invalidated = exists(
        select(ApprovalInvalidation.id).where(
            ApprovalInvalidation.tenant_id == Approval.tenant_id,
            ApprovalInvalidation.approval_id == Approval.id,
        )
    )
    row = (
        await db.execute(
            select(
                func.count().filter(approve).label("approved"),
                func.count(distinct(Approval.creative_id)).filter(approve).label("creatives"),
                func.count()
                .filter(approve, Approval.expires_at > scope.window.as_of, ~invalidated)
                .label("fresh"),
                func.count().filter(Approval.decision == ApprovalDecision.REJECT).label("rejected"),
                func.count()
                .filter(Approval.decision == ApprovalDecision.REQUEST_CHANGES)
                .label("changes"),
                func.max(Approval.created_at).label("latest"),
            )
            .join(
                Creative,
                and_(Creative.tenant_id == Approval.tenant_id, Creative.id == Approval.creative_id),
            )
            .where(
                Approval.tenant_id == scope.ctx.tenant_id,
                *scope.creative_filter(),
                scope.in_window(Approval.created_at),
            )
        )
    ).one()
    counts = ApprovalCounts(
        approved=row.approved,
        approved_creatives=row.creatives,
        fresh=row.fresh,
        rejected=row.rejected,
        changes_requested=row.changes,
    )
    return counts, live_source(scope, AnalyticsSource.APPROVALS, row.latest, 0)


# ---- Publications


async def _publications(db: AsyncSession, scope: Scope) -> tuple[PublicationCounts, LiveSource]:
    published = and_(
        Publication.state == PublicationState.PUBLISHED, scope.in_window(Publication.published_at)
    )
    due = scope.in_window(Publication.dispatch_at)
    row = (
        await db.execute(
            select(
                func.count().filter(published, Publication.simulated.is_(False)).label("real"),
                func.count().filter(published, Publication.simulated.is_(True)).label("simulated"),
                func.count()
                .filter(due, Publication.state == PublicationState.UNKNOWN)
                .label("unknown"),
                func.count().filter(due, Publication.state.in_(_IN_PROGRESS)).label("in_progress"),
                func.count().filter(due, Publication.state.in_(_NOT_SENT)).label("failed"),
                func.max(Publication.updated_at).label("latest"),
            ).where(*_visible(scope), or_(published, due))
        )
    ).one()
    by_network = (
        await db.execute(
            select(Publication.channel, func.count().label("published"))
            .where(*_visible(scope), *_confirmed(scope))
            .group_by(Publication.channel)
            .order_by(Publication.channel)
        )
    ).all()
    counts = PublicationCounts(
        published=row.real,
        published_by_network=[
            NetworkCount(network=AnalyticsNetwork(item.channel.value), published=item.published)
            for item in by_network
        ],
        simulated=row.simulated,
        unknown=row.unknown,
        in_progress=row.in_progress,
        failed=row.failed,
    )
    unsettled = row.unknown + row.in_progress
    return counts, live_source(scope, AnalyticsSource.PUBLICATIONS, row.latest, unsettled)


# ---- Engagement


def _posts(scope: Scope) -> CTE:
    return (
        select(
            Publication.id.label("publication_id"),
            Publication.channel_account_id,
            Publication.channel,
            scope.local_day(Publication.published_at).label("day"),
        )
        .where(*_visible(scope), *_confirmed(scope), Publication.channel.in_(_CHANNELS))
        .cte("posts")
    )


def _latest(scope: Scope, publication_ids: Select[Any]) -> Select[PostInsightMetric]:
    # The newest value of each metric of each post; an older available value wins over a newer
    # unavailable one, so figures already collected are kept.
    return (
        select(PostInsightMetric)
        .where(
            PostInsightMetric.tenant_id == scope.ctx.tenant_id,
            PostInsightMetric.publication_id.in_(publication_ids),
        )
        .ext(distinct_on(PostInsightMetric.publication_id, PostInsightMetric.metric))
        .order_by(
            PostInsightMetric.publication_id,
            PostInsightMetric.metric,
            (PostInsightMetric.status == MetricStatus.AVAILABLE).desc(),
            PostInsightMetric.collected_at.desc(),
        )
    )


async def _aggregates(
    db: AsyncSession, scope: Scope, posts: CTE
) -> tuple[dict[GroupKey, int], dict[tuple[GroupKey, CanonicalMetric], tuple[int, int]]]:
    """Posts per group, and (sum, posts reporting) per group and metric, one query each."""
    account, channel, day = posts.c.channel_account_id, posts.c.channel, posts.c.day
    level = func.grouping(account, day).label("level")
    counted = await db.execute(
        select(level, account, channel, day, func.count().label("posts"))
        .select_from(posts)
        .group_by(
            func.grouping_sets(tuple_(account, channel), tuple_(channel), tuple_(day, channel))
        )
    )
    post_counts: dict[GroupKey, int] = {
        (row.level, row.channel_account_id, row.channel, row.day): row.posts for row in counted
    }
    latest = _latest(scope, select(posts.c.publication_id)).subquery("latest")
    available = latest.c.status == MetricStatus.AVAILABLE
    total = cast(func.coalesce(func.sum(latest.c.value).filter(available), 0), BigInteger)
    summed = await db.execute(
        select(
            level,
            account,
            channel,
            day,
            latest.c.metric,
            total.label("total"),
            func.count().filter(available).label("reporting"),
        )
        .select_from(posts.join(latest, latest.c.publication_id == posts.c.publication_id))
        .group_by(
            func.grouping_sets(
                tuple_(account, channel, latest.c.metric),
                tuple_(channel, latest.c.metric),
                tuple_(day, channel, latest.c.metric),
            )
        )
    )
    totals = {
        ((row.level, row.channel_account_id, row.channel, row.day), row.metric): (
            row.total,
            row.reporting,
        )
        for row in summed
    }
    return post_counts, totals


def _metric_totals(
    key: GroupKey, posts: int, totals: Mapping[tuple[GroupKey, CanonicalMetric], tuple[int, int]]
) -> list[MetricTotal]:
    rows = []
    for metric in CanonicalMetric:
        total, reporting = totals.get((key, metric), (0, 0))
        additive = metric not in NON_ADDITIVE
        rows.append(
            MetricTotal(
                metric=metric,
                unit=_unit(metric),
                additive=additive,
                total=total if additive and reporting else None,
                posts_reporting=reporting,
                posts_unavailable=posts - reporting,
            )
        )
    return rows


def _missing_reason(
    metric: CanonicalMetric,
    collected: frozenset[CanonicalMetric],
    collection: PostInsightCollection | None,
) -> MetricUnavailableReason:
    # Why a metric with no stored snapshot has no value.
    if metric not in collected:
        return MetricUnavailableReason.UNSUPPORTED_METRIC
    if collection is None:
        return MetricUnavailableReason.NOT_COLLECTED_YET
    if collection.post_status in _STOPPED_REASONS:
        return _STOPPED_REASONS[collection.post_status]
    if collection.last_error_code is not None:
        return MetricUnavailableReason(collection.last_error_code.value)
    return MetricUnavailableReason.NOT_COLLECTED_YET


def _post_metric(
    metric: CanonicalMetric,
    snapshot: PostInsightMetric | None,
    collected: frozenset[CanonicalMetric],
    collection: PostInsightCollection | None,
) -> PostMetric:
    if snapshot is not None and snapshot.status is MetricStatus.AVAILABLE:
        return PostMetric(
            metric=metric,
            unit=_unit(metric),
            status="available",
            value=snapshot.value,
            reason=None,
            provider_metric=snapshot.provider_metric,
            collected_at=snapshot.collected_at,
        )
    return PostMetric(
        metric=metric,
        unit=_unit(metric),
        status="unavailable",
        value=None,
        reason=(
            snapshot.unavailable_reason
            if snapshot is not None
            else _missing_reason(metric, collected, collection)
        ),
        provider_metric=snapshot.provider_metric if snapshot is not None else None,
        collected_at=snapshot.collected_at if snapshot is not None else None,
    )


def _collected_metrics(
    channel: AccountChannel, content_type: ContentType
) -> frozenset[CanonicalMetric]:
    if channel is AccountChannel.INSTAGRAM and content_type is ContentType.STORY:
        return _INSTAGRAM_STORY
    return _COLLECTED.get(channel, frozenset())


def _freshness(collection: PostInsightCollection | None) -> PostFreshness:
    if collection is None:
        return PostFreshness(
            post_status=None,
            collected_at=None,
            last_attempt_at=None,
            last_error=None,
            api_version=None,
            complete=False,
        )
    return PostFreshness(
        post_status=collection.post_status,
        collected_at=collection.last_collected_at,
        last_attempt_at=collection.last_attempt_at,
        last_error=collection.last_error_code,
        api_version=collection.api_version,
        complete=collection.last_complete,
    )


async def _listed_posts(db: AsyncSession, scope: Scope) -> list[PostEngagement]:
    # An alias: _visible()'s EXISTS subqueries read ChannelAccount themselves.
    account = aliased(ChannelAccount)
    rows = (
        await db.execute(
            select(
                Publication,
                account.name,
                scope.local_day(Publication.published_at).label("day"),
                PostInsightCollection,
            )
            .join(
                account,
                and_(
                    account.tenant_id == Publication.tenant_id,
                    account.id == Publication.channel_account_id,
                ),
            )
            .outerjoin(
                PostInsightCollection,
                and_(
                    PostInsightCollection.tenant_id == Publication.tenant_id,
                    PostInsightCollection.publication_id == Publication.id,
                ),
            )
            .where(*_visible(scope), *_confirmed(scope), Publication.channel.in_(_CHANNELS))
            .order_by(Publication.published_at.desc(), Publication.id)
            .limit(POSTS_LISTED)
        )
    ).all()
    snapshots: dict[tuple[UUID, CanonicalMetric], PostInsightMetric] = {}
    ids = [row.Publication.id for row in rows]
    if ids:
        listed = select(Publication.id).where(Publication.id.in_(ids))
        for snapshot in await db.scalars(_latest(scope, listed)):
            snapshots[(snapshot.publication_id, snapshot.metric)] = snapshot
    return [_post(row, snapshots) for row in rows]


def _post(
    row: Any, snapshots: Mapping[tuple[UUID, CanonicalMetric], PostInsightMetric]
) -> PostEngagement:
    publication: Publication = row.Publication
    collection: PostInsightCollection | None = row.PostInsightCollection
    if publication.published_at is None:
        # Unreachable: _confirmed() requires published_at inside the window.
        raise ValueError(f"publication {publication.id} has no published_at")
    collected = _collected_metrics(publication.channel, publication.content_type)
    return PostEngagement(
        publication_id=publication.id,
        creative_id=publication.creative_id,
        channel_account_id=publication.channel_account_id,
        account_name=row.name,
        network=AnalyticsNetwork(publication.channel.value),
        content_type=publication.content_type,
        published_at=publication.published_at,
        published_day=row.day,
        permalink_url=publication.permalink_url,
        freshness=_freshness(collection),
        metrics=[
            _post_metric(metric, snapshots.get((publication.id, metric)), collected, collection)
            for metric in CanonicalMetric
        ],
    )


async def _account_names(db: AsyncSession, scope: Scope, ids: Iterable[UUID]) -> dict[UUID, str]:
    wanted = sorted(set(ids))
    if not wanted:
        return {}
    rows = await db.execute(
        select(ChannelAccount.id, ChannelAccount.name).where(
            ChannelAccount.tenant_id == scope.ctx.tenant_id, ChannelAccount.id.in_(wanted)
        )
    )
    return {row.id: row.name for row in rows}


async def _engagement_source(db: AsyncSession, scope: Scope, posts: CTE) -> LiveSource:
    # Unsettled: posts still collected whose last collection was not complete and error-free.
    settled = and_(
        PostInsightCollection.last_complete.is_(True),
        PostInsightCollection.last_error_code.is_(None),
    )
    stopped = PostInsightCollection.post_status != InsightPostStatus.ACTIVE
    row = (
        await db.execute(
            select(
                func.max(PostInsightCollection.last_collected_at).label("latest"),
                func.count()
                .filter(or_(PostInsightCollection.publication_id.is_(None), ~(settled | stopped)))
                .label("unsettled"),
            )
            .select_from(posts)
            .outerjoin(
                PostInsightCollection,
                and_(
                    PostInsightCollection.tenant_id == scope.ctx.tenant_id,
                    PostInsightCollection.publication_id == posts.c.publication_id,
                ),
            )
        )
    ).one()
    return live_source(scope, AnalyticsSource.SOCIAL_INSIGHTS, row.latest, row.unsettled)


def _grouped(level: int, post_counts: Mapping[GroupKey, int]) -> list[GroupKey]:
    keys = [key for key in post_counts if key[0] == level]
    return sorted(keys, key=lambda key: (key[3] or date.min, key[2].value, str(key[1])))


async def _engagement(db: AsyncSession, scope: Scope) -> tuple[SocialEngagement, LiveSource]:
    posts = _posts(scope)
    post_counts, totals = await _aggregates(db, scope, posts)
    accounts = [key for key in _grouped(_BY_ACCOUNT, post_counts) if key[1] is not None]
    names = await _account_names(db, scope, (key[1] for key in accounts if key[1] is not None))

    def metrics(key: GroupKey) -> list[MetricTotal]:
        return _metric_totals(key, post_counts[key], totals)

    engagement = SocialEngagement(
        networks_collected=list(ENGAGEMENT_NETWORKS),
        posts_total=sum(post_counts[key] for key in _grouped(_BY_NETWORK, post_counts)),
        posts=await _listed_posts(db, scope),
        by_account=[
            AccountEngagement(
                channel_account_id=account_id,
                account_name=names.get(account_id, ""),
                network=AnalyticsNetwork(key[2].value),
                posts=post_counts[key],
                metrics=metrics(key),
            )
            for key in accounts
            if (account_id := key[1]) is not None
        ],
        by_network=[
            NetworkEngagement(
                network=AnalyticsNetwork(key[2].value),
                posts=post_counts[key],
                metrics=metrics(key),
            )
            for key in _grouped(_BY_NETWORK, post_counts)
        ],
        by_day=[
            DayEngagement(
                day=day,
                network=AnalyticsNetwork(key[2].value),
                posts=post_counts[key],
                metrics=metrics(key),
            )
            for key in _grouped(_BY_DAY, post_counts)
            if (day := key[3]) is not None
        ],
    )
    return engagement, await _engagement_source(db, scope, posts)


async def social_analytics(db: AsyncSession, scope: Scope) -> SocialAnalytics:
    approvals, approvals_source = await _approvals(db, scope)
    publications, publications_source = await _publications(db, scope)
    engagement, insights_source = await _engagement(db, scope)
    return SocialAnalytics(
        window=scope.window,
        sources=[
            approvals_source,
            publications_source,
            insights_source,
            unavailable_source(
                AnalyticsSource.USAGE_LEDGER,
                UnavailableReason.DEPENDENCY_NOT_BUILT,
                "Per-post usage needs the usage ledger.",
                ("NRC-42",),
            ),
        ],
        approvals=approvals,
        publications=publications,
        engagement=engagement,
        per_post_usage=unavailable(
            UnavailableReason.DEPENDENCY_NOT_BUILT,
            "Generation usage and confirmed charges per post come from the usage ledger.",
            "NRC-42",
        ),
        cost_per_published_post=unavailable(
            UnavailableReason.DEPENDENCY_NOT_BUILT,
            "Needs per-post usage, with a reused asset charged once.",
            "NRC-42",
        ),
        # Copies: the map is shared module state and a response must never alter it.
        channel_capabilities=[
            capability.model_copy(deep=True) for capability in CHANNEL_CAPABILITIES.values()
        ],
    )
