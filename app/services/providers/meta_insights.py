"""Reading engagement of published posts from Meta (NRC-45). Worker-side only.

Endpoints (Graph API, pinned by META_GRAPH_VERSION; docs checked 10 Dec 2026, current v27.0):
- Facebook Page post insights: GET /{post-id}/insights?metric=post_media_view,
  post_total_media_view_unique,post_reactions_by_type_total,post_clicks (period lifetime).
  post_impressions* were deprecated on 15 Nov 2025; views and viewers replace them. Needs
  read_insights and pages_read_engagement on the Page token.
  https://developers.facebook.com/docs/graph-api/reference/v24.0/insights
- Facebook Page post fields: GET /{post-id}?fields=shares,comments.limit(0).summary(true),
  reactions.limit(0).summary(true). Comments and shares are not insights metrics. Meta leaves
  shares out when nobody shared the post. https://developers.facebook.com/docs/graph-api/reference/post
- Instagram media insights: GET /{ig-media-id}/insights?metric=views,reach,likes,comments,shares,
  saved (Stories: views, reach, shares). Needs instagram_basic, instagram_manage_insights and
  pages_read_engagement. A metric the media type doesn't support fails the whole request (#100).
  https://developers.facebook.com/docs/instagram-platform/reference/instagram-media/insights

Every call is a read, so a lost answer is just a failed read (GraphCaller with creates=False).
Tokens travel in the Authorization header with an appsecret_proof; no token or URL is logged.
"""

from collections.abc import Sequence
from enum import StrEnum
from typing import Any, Final, Protocol

import httpx
from pydantic import Field, SecretStr

from app.services.providers.meta_publisher import (
    FailureKind,
    GraphCaller,
    GraphModel,
    MetaPublishError,
    parse_body,
)

# Meta: "Invalid parameter" (an unsupported metric) and "object does not exist" (deleted).
_INVALID_PARAMETER: Final = 100
_OBJECT_MISSING_SUBCODE: Final = 33
FACEBOOK_POST_FIELDS: Final = (
    "shares,comments.limit(0).summary(true),reactions.limit(0).summary(true)"
)


class InsightsFailure(StrEnum):
    PERMISSION = "PERMISSION"
    TOKEN_INVALID = "TOKEN_INVALID"  # noqa: S105 - a failure kind, not a credential
    THROTTLED = "THROTTLED"
    # The post or media no longer exists at Meta.
    NOT_FOUND = "NOT_FOUND"
    # A requested metric is not available for this post (Meta's #100 invalid parameter).
    UNSUPPORTED = "UNSUPPORTED"
    META_ERROR = "META_ERROR"


class MetaInsightsError(Exception):
    """A read Meta refused or didn't answer. message is safe to store (no token, no URL)."""

    def __init__(self, failure: InsightsFailure, message: str, *, code: int | None = None):
        super().__init__(message)
        self.failure = failure
        self.message = message
        self.code = code


class MetaInsightsGraph(Protocol):
    """One Graph call per method, so the caller can count each against its rate budget.

    Each returns the lifetime value of every metric Meta reported; a metric missing from the
    result was not reported (yet). Raises MetaInsightsError.
    """

    @property
    def api_version(self) -> str: ...

    async def facebook_post_insights(
        self, post_id: str, token: SecretStr, metrics: Sequence[str]
    ) -> dict[str, int]: ...

    async def facebook_post_fields(self, post_id: str, token: SecretStr) -> dict[str, int]: ...

    async def instagram_media_insights(
        self, media_id: str, token: SecretStr, metrics: Sequence[str]
    ) -> dict[str, int]: ...


# ---- Response shapes (only what is read; Meta adds fields over time)

# A count Meta reports; dict values are per-type breakdowns (reactions by type).
_Count = int | dict[str, int]


class _InsightValue(GraphModel):
    value: _Count | None = None


class _InsightMetric(GraphModel):
    name: str = Field(max_length=64)
    values: list[_InsightValue] = Field(default_factory=list, max_length=100)
    total_value: _InsightValue | None = None


class _InsightsBody(GraphModel):
    data: list[_InsightMetric] = Field(default_factory=list, max_length=100)


class _Summary(GraphModel):
    total_count: int | None = Field(default=None, ge=0)


class _Edge(GraphModel):
    summary: _Summary | None = None


class _Shares(GraphModel):
    count: int | None = Field(default=None, ge=0)


class _PostFieldsBody(GraphModel):
    shares: _Shares | None = None
    comments: _Edge | None = None
    reactions: _Edge | None = None


def _count(raw: _Count | None) -> int | None:
    if raw is None:
        return None
    if isinstance(raw, dict):
        # Per-type breakdown (like, love, ...): the post's total is their sum.
        return sum(value for value in raw.values() if value >= 0)
    return raw if raw >= 0 else None


def lifetime_values(body: _InsightsBody) -> dict[str, int]:
    # Newer metrics answer in total_value, older ones in values[0]; either way one lifetime value.
    found: dict[str, int] = {}
    for metric in body.data:
        source = metric.total_value or (metric.values[-1] if metric.values else None)
        value = _count(source.value if source is not None else None)
        if value is not None:
            found[metric.name] = value
    return found


def post_field_values(body: _PostFieldsBody) -> dict[str, int]:
    found: dict[str, int] = {}
    # Meta omits shares when nobody shared the post: a successful read without it means 0.
    found["shares"] = body.shares.count if body.shares and body.shares.count is not None else 0
    for name, edge in (("comments", body.comments), ("reactions", body.reactions)):
        if edge is not None and edge.summary is not None and edge.summary.total_count is not None:
            found[name] = edge.summary.total_count
    return found


def _failure(error: MetaPublishError) -> MetaInsightsError:
    if error.kind is FailureKind.TOKEN_INVALID:
        failure = InsightsFailure.TOKEN_INVALID
    elif error.kind is FailureKind.PERMISSION:
        failure = InsightsFailure.PERMISSION
    elif error.kind is FailureKind.THROTTLED:
        failure = InsightsFailure.THROTTLED
    elif error.code == _INVALID_PARAMETER and error.subcode == _OBJECT_MISSING_SUBCODE:
        failure = InsightsFailure.NOT_FOUND
    elif error.code == _INVALID_PARAMETER:
        failure = InsightsFailure.UNSUPPORTED
    else:
        failure = InsightsFailure.META_ERROR
    return MetaInsightsError(failure, error.message, code=error.code)


class HttpMetaInsights:
    """The live adapter: one GraphCaller, the same one the publishers use."""

    def __init__(
        self, http: httpx.AsyncClient, *, graph_base_url: str, version: str, app_secret: SecretStr
    ) -> None:
        self._graph = GraphCaller(
            http, graph_base_url=graph_base_url, version=version, app_secret=app_secret
        )

    @property
    def api_version(self) -> str:
        return self._graph.version

    async def _get(self, path: str, token: SecretStr, params: dict[str, str]) -> dict[str, Any]:
        try:
            body, _ = await self._graph.call(
                "GET", f"{self._graph.base}/{path}", token, creates=False, params=params
            )
        except MetaPublishError as error:
            raise _failure(error) from None
        return body

    async def _insights(
        self, object_id: str, token: SecretStr, metrics: Sequence[str]
    ) -> dict[str, int]:
        params = {"metric": ",".join(metrics), "period": "lifetime"}
        body = await self._get(f"{object_id}/insights", token, params)
        try:
            return lifetime_values(parse_body(_InsightsBody, body, None))
        except MetaPublishError as error:
            raise _failure(error) from None

    async def facebook_post_insights(
        self, post_id: str, token: SecretStr, metrics: Sequence[str]
    ) -> dict[str, int]:
        return await self._insights(post_id, token, metrics)

    async def facebook_post_fields(self, post_id: str, token: SecretStr) -> dict[str, int]:
        body = await self._get(post_id, token, {"fields": FACEBOOK_POST_FIELDS})
        try:
            return post_field_values(parse_body(_PostFieldsBody, body, None))
        except MetaPublishError as error:
            raise _failure(error) from None

    async def instagram_media_insights(
        self, media_id: str, token: SecretStr, metrics: Sequence[str]
    ) -> dict[str, int]:
        # Instagram media insights take no period; every media metric is lifetime.
        body = await self._get(f"{media_id}/insights", token, {"metric": ",".join(metrics)})
        try:
            return lifetime_values(parse_body(_InsightsBody, body, None))
        except MetaPublishError as error:
            raise _failure(error) from None
