"""Which organic post metrics each of the eight networks' official APIs expose (NRC-45).

Checked against the providers' official developer docs on 2026-12-01 (URLs per network below).
Facebook and Instagram are collected by the post insights job (app.services.post_insights);
the other networks are a capability map only until their connector ticket ships an insights
poll. A metric that is unsupported or unverified for a network must be shown as unavailable for
that network, never as zero, and "views" differ by network (see notes), so the UI must not sum or
compare them across networks.
"""

from datetime import date
from types import MappingProxyType
from typing import Final

from app.schemas.analytics import (
    AnalyticsNetwork,
    CanonicalMetric,
    ChannelCapability,
    MetricCapability,
    MetricSupport,
)

CHECKED_ON: Final = date(2026, 12, 1)

SUPPORTED = MetricSupport.SUPPORTED
RESTRICTED = MetricSupport.RESTRICTED
UNSUPPORTED = MetricSupport.UNSUPPORTED
UNVERIFIED = MetricSupport.UNVERIFIED

# (support, provider metric names, note) per canonical metric.
_Row = tuple[MetricSupport, tuple[str, ...], str | None]


def _metrics(rows: dict[CanonicalMetric, _Row]) -> list[MetricCapability]:
    # Every canonical metric appears for every network, in the enum's order.
    missing = set(CanonicalMetric) - set(rows)
    if missing:
        raise ValueError(f"capability map is missing metrics {sorted(missing)!r}")
    return [
        MetricCapability(
            metric=metric,
            support=rows[metric][0],
            provider_metrics=list(rows[metric][1]),
            note=rows[metric][2],
        )
        for metric in CanonicalMetric
    ]


_FACEBOOK = ChannelCapability(
    network=AnalyticsNetwork.FACEBOOK,
    api="Graph API Page/Post insights",
    api_version="v27.0",
    checked_on=CHECKED_ON,
    connector_ticket="NRC-14",
    collecting=True,
    metrics=_metrics(
        {
            CanonicalMetric.VIEWS: (
                SUPPORTED,
                ("post_media_view",),
                "Counts every play or display; not a 3s view.",
            ),
            CanonicalMetric.IMPRESSIONS: (
                UNSUPPORTED,
                (),
                "post_impressions* deprecated 15 Nov 2025 (use views).",
            ),
            CanonicalMetric.REACH: (SUPPORTED, ("post_total_media_view_unique",), None),
            CanonicalMetric.REACTIONS: (SUPPORTED, ("post_reactions_by_type_total",), None),
            CanonicalMetric.COMMENTS: (
                SUPPORTED,
                ("comments.summary.total_count",),
                "A Post field (comments.summary), not an insights metric.",
            ),
            CanonicalMetric.SHARES: (
                SUPPORTED,
                ("shares.count",),
                "A Post field; Meta leaves it out when nobody shared the post.",
            ),
            CanonicalMetric.SAVES: (UNSUPPORTED, (), None),
            CanonicalMetric.CLICKS: (SUPPORTED, ("post_clicks", "post_clicks_by_type"), None),
            CanonicalMetric.WATCH_TIME: (
                RESTRICTED,
                ("post_video_view_time", "post_video_avg_time_watched"),
                "Video posts only.",
            ),
        }
    ),
    notes=[
        "Needs read_insights and pages_read_engagement with a Page token (ANALYZE task).",
        "Most metrics refresh every 24 hours; since/until spans at most 90 days; 2-year history.",
    ],
    docs=[
        "https://developers.facebook.com/docs/graph-api/reference/v24.0/insights",
        "https://developers.facebook.com/documentation/pages-api/platforminsights/page/deprecated-metrics",
        "https://developers.facebook.com/docs/graph-api/changelog",
    ],
)

_INSTAGRAM = ChannelCapability(
    network=AnalyticsNetwork.INSTAGRAM,
    api="Instagram Graph API media insights",
    api_version="v27.0",
    checked_on=CHECKED_ON,
    connector_ticket="NRC-15",
    collecting=True,
    metrics=_metrics(
        {
            CanonicalMetric.VIEWS: (
                SUPPORTED,
                ("views",),
                "Plays and displays including replays; not unique.",
            ),
            CanonicalMetric.IMPRESSIONS: (
                UNSUPPORTED,
                (),
                "impressions deprecated in v22 (21 Apr 2025).",
            ),
            CanonicalMetric.REACH: (SUPPORTED, ("reach",), None),
            CanonicalMetric.REACTIONS: (SUPPORTED, ("likes",), None),
            CanonicalMetric.COMMENTS: (SUPPORTED, ("comments",), None),
            CanonicalMetric.SHARES: (SUPPORTED, ("shares",), None),
            CanonicalMetric.SAVES: (SUPPORTED, ("saved",), None),
            CanonicalMetric.CLICKS: (RESTRICTED, ("link_clicks",), "Stories only."),
            CanonicalMetric.WATCH_TIME: (
                RESTRICTED,
                ("ig_reels_avg_watch_time", "ig_reels_video_view_total_time"),
                "Reels only.",
            ),
        }
    ),
    notes=[
        "Scopes: instagram_business_basic + instagram_business_manage_insights (Instagram "
        "Login) or instagram_basic + instagram_manage_insights + pages_read_engagement.",
        "Up to 48 hours delay; Story metrics live 24 hours only; albums have no insights.",
    ],
    docs=[
        "https://developers.facebook.com/docs/instagram-platform/reference/instagram-media/insights"
    ],
)

_THREADS = ChannelCapability(
    network=AnalyticsNetwork.THREADS,
    api="Threads API media insights",
    api_version="v1.0",
    checked_on=CHECKED_ON,
    connector_ticket="NRC-34",
    collecting=False,
    metrics=_metrics(
        {
            CanonicalMetric.VIEWS: (SUPPORTED, ("views",), "Marked in development by Meta."),
            CanonicalMetric.IMPRESSIONS: (UNSUPPORTED, (), None),
            CanonicalMetric.REACH: (UNSUPPORTED, (), None),
            CanonicalMetric.REACTIONS: (SUPPORTED, ("likes",), None),
            CanonicalMetric.COMMENTS: (SUPPORTED, ("replies",), "Nested replies are not counted."),
            CanonicalMetric.SHARES: (
                SUPPORTED,
                ("shares", "reposts", "quotes"),
                "shares is marked in development.",
            ),
            CanonicalMetric.SAVES: (UNSUPPORTED, (), None),
            CanonicalMetric.CLICKS: (UNSUPPORTED, (), "clicks exists at user level only."),
            CanonicalMetric.WATCH_TIME: (UNSUPPORTED, (), None),
        }
    ),
    notes=["Scopes: threads_basic + threads_manage_insights.", "No data before 13 Apr 2024."],
    docs=["https://developers.facebook.com/docs/threads/insights"],
)

_TIKTOK = ChannelCapability(
    network=AnalyticsNetwork.TIKTOK,
    api="Display API video fields",
    api_version="v2",
    checked_on=CHECKED_ON,
    connector_ticket="NRC-35",
    collecting=False,
    metrics=_metrics(
        {
            CanonicalMetric.VIEWS: (
                SUPPORTED,
                ("view_count",),
                "Lifetime counter of public videos; no time series.",
            ),
            CanonicalMetric.IMPRESSIONS: (UNSUPPORTED, (), None),
            CanonicalMetric.REACH: (
                UNVERIFIED,
                (),
                "Business Organic API may offer it; its docs were not reachable.",
            ),
            CanonicalMetric.REACTIONS: (SUPPORTED, ("like_count",), None),
            CanonicalMetric.COMMENTS: (SUPPORTED, ("comment_count",), None),
            CanonicalMetric.SHARES: (SUPPORTED, ("share_count",), None),
            CanonicalMetric.SAVES: (UNSUPPORTED, (), None),
            CanonicalMetric.CLICKS: (UNSUPPORTED, (), None),
            CanonicalMetric.WATCH_TIME: (
                UNVERIFIED,
                (),
                "Business Organic API may offer it; its docs were not reachable.",
            ),
        }
    ),
    notes=[
        "Scope video.list; public videos only; 20 per page; lifetime totals only.",
        "The Content Posting API publishes but exposes no metrics.",
    ],
    docs=[
        "https://developers.tiktok.com/doc/tiktok-api-v2-video-object",
        "https://developers.tiktok.com/doc/tiktok-api-v2-video-list",
        "https://developers.tiktok.com/doc/tiktok-api-scopes",
    ],
)

_LINKEDIN = ChannelCapability(
    network=AnalyticsNetwork.LINKEDIN,
    api="Community Management API organizationalEntityShareStatistics / videoAnalytics",
    api_version="202611",
    checked_on=CHECKED_ON,
    connector_ticket="NRC-36",
    collecting=False,
    metrics=_metrics(
        {
            CanonicalMetric.VIEWS: (
                RESTRICTED,
                ("VIDEO_VIEW",),
                "Video posts only (3-second views).",
            ),
            CanonicalMetric.IMPRESSIONS: (SUPPORTED, ("impressionCount",), None),
            CanonicalMetric.REACH: (
                SUPPORTED,
                ("uniqueImpressionsCount",),
                "Per-post samples omit it; confirm live.",
            ),
            CanonicalMetric.REACTIONS: (SUPPORTED, ("likeCount",), None),
            CanonicalMetric.COMMENTS: (SUPPORTED, ("commentCount",), None),
            CanonicalMetric.SHARES: (SUPPORTED, ("shareCount",), None),
            CanonicalMetric.SAVES: (UNSUPPORTED, (), None),
            CanonicalMetric.CLICKS: (SUPPORTED, ("clickCount",), None),
            CanonicalMetric.WATCH_TIME: (
                RESTRICTED,
                ("TIME_WATCHED",),
                "Video posts only, milliseconds.",
            ),
        }
    ),
    notes=[
        "Organization posts: rw_organization_admin (ADMINISTRATOR); video: r_organization_social.",
        "Per-post queries return lifetime totals; rolling 12-month window; video data 6 months.",
        "LinkedIn-Version 202601 sunsets 15 Jan 2027.",
    ],
    docs=[
        "https://learn.microsoft.com/en-us/linkedin/marketing/community-management/organizations/share-statistics",
        "https://learn.microsoft.com/en-us/linkedin/marketing/community-management/shares/video-analytics-api",
    ],
)

_YOUTUBE = ChannelCapability(
    network=AnalyticsNetwork.YOUTUBE,
    api="YouTube Analytics API (and Data API statistics)",
    api_version="Analytics v2, Data v3",
    checked_on=CHECKED_ON,
    connector_ticket="NRC-37",
    collecting=False,
    metrics=_metrics(
        {
            CanonicalMetric.VIEWS: (
                SUPPORTED,
                ("views", "engagedViews"),
                "views counts Shorts replays and autoplay since 2025-2026; engagedViews keeps "
                "the older meaning.",
            ),
            CanonicalMetric.IMPRESSIONS: (
                RESTRICTED,
                ("video_thumbnail_impressions",),
                "Reporting API reports only.",
            ),
            CanonicalMetric.REACH: (UNSUPPORTED, (), None),
            CanonicalMetric.REACTIONS: (SUPPORTED, ("likes",), None),
            CanonicalMetric.COMMENTS: (SUPPORTED, ("comments",), None),
            CanonicalMetric.SHARES: (SUPPORTED, ("shares",), None),
            CanonicalMetric.SAVES: (UNSUPPORTED, (), None),
            CanonicalMetric.CLICKS: (RESTRICTED, ("cardClicks",), "Card clicks only."),
            CanonicalMetric.WATCH_TIME: (
                SUPPORTED,
                ("estimatedMinutesWatched", "averageViewDuration"),
                None,
            ),
        }
    ),
    notes=["Analytics data lags 48-72 hours; scopes yt-analytics.readonly / youtube.readonly."],
    docs=[
        "https://developers.google.com/youtube/analytics/metrics",
        "https://developers.google.com/youtube/analytics/revision_history",
        "https://developers.google.com/youtube/v3/docs/videos",
    ],
)

_PINTEREST = ChannelCapability(
    network=AnalyticsNetwork.PINTEREST,
    api="Pinterest API pin analytics",
    api_version="v5 (OpenAPI 5.32.0)",
    checked_on=CHECKED_ON,
    connector_ticket="NRC-33",
    collecting=False,
    metrics=_metrics(
        {
            CanonicalMetric.VIEWS: (RESTRICTED, ("VIDEO_MRC_VIEW",), "Video Pins only."),
            CanonicalMetric.IMPRESSIONS: (SUPPORTED, ("IMPRESSION",), None),
            CanonicalMetric.REACH: (UNSUPPORTED, (), None),
            CanonicalMetric.REACTIONS: (
                RESTRICTED,
                ("TOTAL_REACTIONS",),
                "Lifetime pin_metrics only.",
            ),
            CanonicalMetric.COMMENTS: (
                RESTRICTED,
                ("TOTAL_COMMENTS",),
                "Lifetime pin_metrics only.",
            ),
            CanonicalMetric.SHARES: (UNSUPPORTED, (), None),
            CanonicalMetric.SAVES: (SUPPORTED, ("SAVE",), None),
            CanonicalMetric.CLICKS: (SUPPORTED, ("PIN_CLICK", "OUTBOUND_CLICK"), None),
            CanonicalMetric.WATCH_TIME: (
                RESTRICTED,
                ("VIDEO_V50_WATCH_TIME", "VIDEO_AVG_WATCH_TIME"),
                "Video Pins only.",
            ),
        }
    ),
    notes=[
        "Scopes boards:read + pins:read; start_date at most 90 days back, range at most 90 days.",
        "Data delay not stated in the docs read.",
    ],
    docs=[
        "https://developers.pinterest.com/docs/analytics-and-reports/organic-reporting/",
        "https://raw.githubusercontent.com/pinterest/api-description/main/v5/openapi.yaml",
    ],
)

_SNAPCHAT = ChannelCapability(
    network=AnalyticsNetwork.SNAPCHAT,
    api="Public Profile API stats",
    api_version="v1",
    checked_on=CHECKED_ON,
    connector_ticket="NRC-38",
    collecting=False,
    metrics=_metrics(
        {
            CanonicalMetric.VIEWS: (SUPPORTED, ("VIEWS", "SPOTLIGHT_VIEWS"), None),
            CanonicalMetric.IMPRESSIONS: (RESTRICTED, ("LONG_IMPRESSIONS",), "Snaps only."),
            CanonicalMetric.REACH: (SUPPORTED, ("VIEWERS", "STORY_UNIQUES"), None),
            CanonicalMetric.REACTIONS: (SUPPORTED, ("FAVORITES", "SPOTLIGHT_FAVORITES"), None),
            CanonicalMetric.COMMENTS: (
                UNSUPPORTED,
                (),
                "REPLIES are private replies, not public comments.",
            ),
            CanonicalMetric.SHARES: (SUPPORTED, ("SHARES", "SPOTLIGHT_SHARES"), None),
            CanonicalMetric.SAVES: (UNSUPPORTED, (), None),
            CanonicalMetric.CLICKS: (RESTRICTED, ("SWIPE_UPS",), "Swipe-ups only."),
            CanonicalMetric.WATCH_TIME: (
                SUPPORTED,
                ("VIEW_TIME_MILLIS", "AVG_VIEW_TIME_MILLIS"),
                None,
            ),
        }
    ),
    notes=[
        "Only SPOTLIGHT_VIEWS, SPOTLIGHT_SHARES and SUBSCRIBERS are public; the rest need the "
        "creator's share_insights consent.",
        "Non-lifetime queries cover the last 90 days. OAuth scope name and delay not verified.",
    ],
    docs=["https://developers.snap.com/marketing-api/Public-Profile-API/Metrics"],
)

CHANNEL_CAPABILITIES: Final = MappingProxyType(
    {
        capability.network: capability
        for capability in (
            _FACEBOOK,
            _INSTAGRAM,
            _THREADS,
            _TIKTOK,
            _LINKEDIN,
            _YOUTUBE,
            _PINTEREST,
            _SNAPCHAT,
        )
    }
)
