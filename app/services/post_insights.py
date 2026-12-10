"""Collecting engagement of one published post from Meta (NRC-45), for the scheduled job.

Only confirmed posts are read: state PUBLISHED, not simulated, with Meta's post or media id, on a
Facebook Page or an Instagram account. Every metric is stored as Meta's lifetime value in a
snapshot keyed by post, metric, period and UTC day, so collecting again on the same day overwrites
it and a replayed run never counts twice.

A metric Meta doesn't report is stored as unavailable with a reason, never as 0. A failure of the
whole read (missing permission, revoked token, throttling, Meta error) is recorded on the post's
collection row with a backoff and leaves earlier figures as they were. A deleted post or an
expired Story stops being collected and keeps what was collected before.
"""

import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import StrEnum
from types import MappingProxyType
from typing import Final
from uuid import UUID

from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.crypto import TokenCipher, TokenDecryptError
from app.models import ChannelAccount, Publication
from app.models.channel_accounts import AccountChannel, AccountState
from app.models.post_insights import (
    ERROR_MESSAGE_MAX_CHARS,
    LIFETIME,
    MetricStatus,
    PostInsightCollection,
    PostInsightMetric,
)
from app.models.publications import PublicationState
from app.schemas.analytics import (
    CanonicalMetric,
    CollectionError,
    InsightPostStatus,
    MetricUnavailableReason,
)
from app.schemas.channel_capabilities import ContentType
from app.services.channel_accounts import decrypt_account_token
from app.services.providers.meta_insights import (
    InsightsFailure,
    MetaInsightsError,
    MetaInsightsGraph,
)

logger = logging.getLogger(__name__)

# Permissions each network's insights need on the stored token (Graph API docs, 10 Dec 2026).
FACEBOOK_INSIGHTS_SCOPES: Final = ("read_insights", "pages_read_engagement")
INSTAGRAM_INSIGHTS_SCOPES: Final = (
    "instagram_basic",
    "instagram_manage_insights",
    "pages_read_engagement",
)
INSIGHTS_SCOPES: Final = MappingProxyType(
    {
        AccountChannel.FACEBOOK: FACEBOOK_INSIGHTS_SCOPES,
        AccountChannel.INSTAGRAM: INSTAGRAM_INSIGHTS_SCOPES,
    }
)
COLLECTED_CHANNELS: Final = frozenset(INSIGHTS_SCOPES)
# Provider metric -> canonical metric. Facebook comments and shares are Post fields.
FACEBOOK_INSIGHT_METRICS: Final = MappingProxyType(
    {
        "post_media_view": CanonicalMetric.VIEWS,
        "post_total_media_view_unique": CanonicalMetric.REACH,
        "post_reactions_by_type_total": CanonicalMetric.REACTIONS,
        "post_clicks": CanonicalMetric.CLICKS,
    }
)
FACEBOOK_FIELD_METRICS: Final = MappingProxyType(
    {"comments": CanonicalMetric.COMMENTS, "shares": CanonicalMetric.SHARES}
)
INSTAGRAM_METRICS: Final = MappingProxyType(
    {
        "views": CanonicalMetric.VIEWS,
        "reach": CanonicalMetric.REACH,
        "likes": CanonicalMetric.REACTIONS,
        "comments": CanonicalMetric.COMMENTS,
        "shares": CanonicalMetric.SHARES,
        "saved": CanonicalMetric.SAVES,
    }
)
# Instagram Story insights: no likes, comments or saves.
INSTAGRAM_STORY_METRICS: Final = ("views", "reach", "shares")
# Story insights end with the Story; the last collection is planned just before that.
STORY_LIFETIME: Final = timedelta(hours=24)
_STORY_LAST_READ: Final = timedelta(hours=23)
_MAX_BACKOFF_EXPONENT: Final = 20
_USABLE_STATES: Final = frozenset({AccountState.CONNECTED, AccountState.TEST_ONLY})


class CollectOutcome(StrEnum):
    COLLECTED = "COLLECTED"
    # The read failed as a whole; recorded with a backoff.
    FAILED = "FAILED"
    # Deleted, Story expired or a format without insights: no longer collected.
    STOPPED = "STOPPED"
    # This run's call budget for the account is spent; the post stays due.
    DEFERRED = "DEFERRED"
    # Not a confirmed Facebook or Instagram post (any more).
    SKIPPED = "SKIPPED"


@dataclass(slots=True)
class AccountCallBudget:
    """Graph calls one run may still make per connected account (a per-account rate budget)."""

    per_account: int
    used: dict[UUID, int] = field(default_factory=dict)

    def spend(self, account_id: UUID) -> bool:
        used = self.used.get(account_id, 0)
        if used >= self.per_account:
            return False
        self.used[account_id] = used + 1
        return True

    def remaining(self, account_id: UUID) -> int:
        return max(self.per_account - self.used.get(account_id, 0), 0)

    def exhaust(self, account_id: UUID) -> None:
        # Meta throttled this account: nothing more for it in this run.
        self.used[account_id] = self.per_account


@dataclass(frozen=True, slots=True)
class MetricReading:
    metric: CanonicalMetric
    provider_metric: str
    value: int | None
    reason: MetricUnavailableReason | None


class _Failed(Exception):
    def __init__(self, code: CollectionError, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message[:ERROR_MESSAGE_MAX_CHARS]


class _Stop(Exception):
    def __init__(self, status: InsightPostStatus) -> None:
        super().__init__(status.value)
        self.status = status


class _OutOfBudget(Exception):
    pass


_FAILURE_CODES: Final = MappingProxyType(
    {
        InsightsFailure.PERMISSION: CollectionError.PERMISSION_MISSING,
        InsightsFailure.TOKEN_INVALID: CollectionError.TOKEN_INVALID,
        InsightsFailure.THROTTLED: CollectionError.THROTTLED,
        InsightsFailure.META_ERROR: CollectionError.META_ERROR,
        InsightsFailure.UNSUPPORTED: CollectionError.META_ERROR,
    }
)


def _readings(
    names: Mapping[str, CanonicalMetric],
    values: Mapping[str, int],
    unsupported: frozenset[str] = frozenset(),
) -> list[MetricReading]:
    # A requested metric Meta left out is delayed, not zero.
    readings = []
    for name, metric in names.items():
        if name in unsupported:
            reason: MetricUnavailableReason | None = MetricUnavailableReason.UNSUPPORTED_METRIC
        elif name in values:
            reason = None
        else:
            reason = MetricUnavailableReason.DATA_DELAYED
        readings.append(MetricReading(metric, name, values.get(name), reason))
    return readings


class _Reader:
    """The Graph calls for one post, each paid from the account's budget."""

    def __init__(
        self, graph: MetaInsightsGraph, token: SecretStr, budget: AccountCallBudget, account: UUID
    ) -> None:
        self._graph = graph
        self._token = token
        self._budget = budget
        self._account = account

    def _pay(self) -> None:
        if not self._budget.spend(self._account):
            raise _OutOfBudget

    async def _insights(
        self, object_id: str, names: Sequence[str], *, facebook: bool
    ) -> tuple[dict[str, int], frozenset[str]]:
        # One call for every metric; if Meta refuses one of them (#100), one call per metric.
        call = (
            self._graph.facebook_post_insights if facebook else self._graph.instagram_media_insights
        )
        self._pay()
        try:
            return await call(object_id, self._token, names), frozenset()
        except MetaInsightsError as error:
            if error.failure is not InsightsFailure.UNSUPPORTED or len(names) == 1:
                raise
        values: dict[str, int] = {}
        unsupported: set[str] = set()
        for name in names:
            self._pay()
            try:
                values.update(await call(object_id, self._token, [name]))
            except MetaInsightsError as error:
                if error.failure is not InsightsFailure.UNSUPPORTED:
                    raise
                unsupported.add(name)
        return values, frozenset(unsupported)

    async def facebook(self, post_id: str) -> list[MetricReading]:
        names = list(FACEBOOK_INSIGHT_METRICS)
        values, unsupported = await self._insights(post_id, names, facebook=True)
        self._pay()
        fields = await self._graph.facebook_post_fields(post_id, self._token)
        return _readings(FACEBOOK_INSIGHT_METRICS, values, unsupported) + _readings(
            FACEBOOK_FIELD_METRICS, fields
        )

    async def instagram(self, media_id: str, content_type: ContentType) -> list[MetricReading]:
        if content_type is ContentType.STORY:
            wanted = {name: INSTAGRAM_METRICS[name] for name in INSTAGRAM_STORY_METRICS}
        else:
            wanted = dict(INSTAGRAM_METRICS)
        values, unsupported = await self._insights(media_id, list(wanted), facebook=False)
        return _readings(wanted, values, unsupported)


def _check_account(publication: Publication, account: ChannelAccount | None) -> ChannelAccount:
    if account is None or account.state in (AccountState.EXPIRED, AccountState.REVOKED):
        raise _Failed(CollectionError.TOKEN_INVALID, "The account's Meta login has expired.")
    if account.state not in _USABLE_STATES or account.token_encrypted is None:
        raise _Failed(CollectionError.ACCOUNT_NOT_CONNECTED, "The account is not connected.")
    missing = sorted(set(INSIGHTS_SCOPES[publication.channel]) - set(account.granted_scopes))
    if missing:
        raise _Failed(
            CollectionError.PERMISSION_MISSING,
            f"Meta did not grant: {', '.join(missing)}. Reconnect the account and allow them.",
        )
    return account


def _check_format(publication: Publication, now: datetime) -> None:
    if publication.content_type is not ContentType.STORY:
        return
    if publication.channel is AccountChannel.FACEBOOK:
        # Page Stories have no post insights edge this collector reads.
        raise _Stop(InsightPostStatus.UNSUPPORTED)
    published = publication.published_at
    if published is not None and now >= published + STORY_LIFETIME:
        raise _Stop(InsightPostStatus.STORY_EXPIRED)


def _next_due(publication: Publication, now: datetime, settings: Settings) -> datetime:
    due = now + timedelta(seconds=settings.post_insights_interval_seconds)
    if publication.content_type is ContentType.STORY and publication.published_at is not None:
        # One more read just before the Story (and its insights) expires.
        last_read = publication.published_at + _STORY_LAST_READ
        if now < last_read:
            return min(due, last_read)
    return due


def _backoff(failures: int, settings: Settings) -> timedelta:
    exponent = min(max(failures - 1, 0), _MAX_BACKOFF_EXPONENT)
    seconds = min(
        settings.post_insights_retry_base_seconds * 2**exponent,
        settings.post_insights_retry_max_seconds,
    )
    return timedelta(seconds=seconds)


async def _store_readings(
    db: AsyncSession,
    publication: Publication,
    readings: Sequence[MetricReading],
    now: datetime,
    api_version: str,
) -> None:
    if not readings:
        return
    rows = [
        {
            "tenant_id": publication.tenant_id,
            "publication_id": publication.id,
            "metric": reading.metric,
            "provider_metric": reading.provider_metric,
            "period": LIFETIME,
            "snapshot_date": now.date(),
            "status": MetricStatus.UNAVAILABLE if reading.reason else MetricStatus.AVAILABLE,
            "value": None if reading.reason else reading.value,
            "unavailable_reason": reading.reason,
            "collected_at": now,
            "api_version": api_version,
        }
        for reading in readings
    ]
    insert = pg_insert(PostInsightMetric).values(rows)
    await db.execute(
        insert.on_conflict_do_update(
            constraint="uq_post_insight_metrics_snapshot",
            set_={
                name: insert.excluded[name]
                for name in (
                    "provider_metric",
                    "status",
                    "value",
                    "unavailable_reason",
                    "collected_at",
                    "api_version",
                )
            },
        )
    )


async def _save_collection(
    db: AsyncSession, publication: Publication, values: dict[str, object], *, failed: bool = False
) -> None:
    insert = pg_insert(PostInsightCollection).values(
        tenant_id=publication.tenant_id,
        publication_id=publication.id,
        channel_account_id=publication.channel_account_id,
        channel=publication.channel,
        **values,
    )
    update: dict[str, object] = {**values, "updated_at": insert.excluded.last_attempt_at}
    if failed:
        # Counted in the row itself, so an overlapping run can't lose a failure.
        update["consecutive_failures"] = PostInsightCollection.consecutive_failures + 1
    await db.execute(
        insert.on_conflict_do_update(index_elements=["tenant_id", "publication_id"], set_=update)
    )


async def _eligible(db: AsyncSession, publication_id: UUID) -> Publication | None:
    publication = await db.scalar(select(Publication).where(Publication.id == publication_id))
    if (
        publication is None
        or publication.state is not PublicationState.PUBLISHED
        or publication.simulated
        or publication.provider_post_id is None
        or publication.channel not in COLLECTED_CHANNELS
    ):
        return None
    return publication


async def collect_post(
    db: AsyncSession,
    publication_id: UUID,
    *,
    graph: MetaInsightsGraph,
    cipher: TokenCipher,
    budget: AccountCallBudget,
    settings: Settings,
    now: datetime,
) -> CollectOutcome:
    """Read one post's lifetime metrics from Meta and store them; the session is tenant-bound.

    Commits what it stores. Returns what happened; a Meta failure is recorded, not raised.
    """
    publication = await _eligible(db, publication_id)
    if publication is None:
        return CollectOutcome.SKIPPED
    previous = await db.get(PostInsightCollection, (publication.tenant_id, publication.id))
    failures = previous.consecutive_failures if previous is not None else 0
    common: dict[str, object] = {"last_attempt_at": now, "api_version": graph.api_version}
    try:
        readings = await _read(db, publication, graph, cipher, budget, now)
    except _OutOfBudget:
        await db.rollback()
        return CollectOutcome.DEFERRED
    except _Stop as stop:
        await _save_collection(
            db,
            publication,
            {
                **common,
                "post_status": stop.status,
                "last_complete": previous.last_complete if previous is not None else False,
                "last_error_code": None,
                "last_error_message": None,
                "consecutive_failures": 0,
                "next_attempt_at": None,
            },
        )
        await db.commit()
        logger.info("post insights stopped publication=%s status=%s", publication.id, stop.status)
        return CollectOutcome.STOPPED
    except _Failed as failed:
        await _save_collection(
            db,
            publication,
            {
                **common,
                "post_status": InsightPostStatus.ACTIVE,
                "last_complete": previous.last_complete if previous is not None else False,
                "last_error_code": failed.code,
                "last_error_message": failed.message,
                "consecutive_failures": 1,
                "next_attempt_at": now + _backoff(failures + 1, settings),
            },
            failed=True,
        )
        await db.commit()
        logger.info("post insights failed publication=%s code=%s", publication.id, failed.code)
        return CollectOutcome.FAILED
    await _store_readings(db, publication, readings, now, graph.api_version)
    await _save_collection(
        db,
        publication,
        {
            **common,
            "post_status": InsightPostStatus.ACTIVE,
            "last_collected_at": now,
            "last_complete": all(reading.reason is None for reading in readings),
            "last_error_code": None,
            "last_error_message": None,
            "consecutive_failures": 0,
            "next_attempt_at": _next_due(publication, now, settings),
        },
    )
    await db.commit()
    return CollectOutcome.COLLECTED


async def _read(
    db: AsyncSession,
    publication: Publication,
    graph: MetaInsightsGraph,
    cipher: TokenCipher,
    budget: AccountCallBudget,
    now: datetime,
) -> list[MetricReading]:
    """The post's readings. Raises _Stop, _Failed or _OutOfBudget."""
    _check_format(publication, now)
    account = _check_account(
        publication, await db.get(ChannelAccount, publication.channel_account_id)
    )
    try:
        token = decrypt_account_token(cipher, account)
    except TokenDecryptError:
        raise _Failed(CollectionError.TOKEN_UNREADABLE, "The stored token can't be read.") from None
    reader = _Reader(graph, token, budget, account.id)
    post_id = publication.provider_post_id or ""
    try:
        if publication.channel is AccountChannel.FACEBOOK:
            return await reader.facebook(post_id)
        return await reader.instagram(post_id, publication.content_type)
    except MetaInsightsError as error:
        if error.failure is InsightsFailure.NOT_FOUND:
            raise _Stop(InsightPostStatus.DELETED) from None
        if error.failure is InsightsFailure.THROTTLED:
            budget.exhaust(account.id)
        raise _Failed(_FAILURE_CODES[error.failure], error.message) from None
