"""Social-post analytics: published posts, engagement and per-post usage.

None of the sources exist on main yet, so every figure is unavailable with the ticket that
brings it; the channel capability map says which metrics each network can provide once its
connector ships. How each section becomes live data is in docs/analytics.md.
"""

from typing import Final

from app.schemas.analytics import AnalyticsSource, SocialAnalytics, UnavailableReason
from app.services.analytics.channel_metrics import CHANNEL_CAPABILITIES
from app.services.analytics.common import Scope, unavailable, unavailable_source

PUBLISHING_TICKETS: Final = ("NRC-14", "NRC-15")
CONNECTOR_TICKETS: Final = tuple(
    sorted({capability.connector_ticket for capability in CHANNEL_CAPABILITIES.values()})
)


def social_analytics(scope: Scope) -> SocialAnalytics:
    return SocialAnalytics(
        window=scope.window,
        sources=[
            unavailable_source(
                AnalyticsSource.APPROVALS,
                UnavailableReason.DEPENDENCY_NOT_BUILT,
                "Approvals are not stored yet.",
                ("NRC-12",),
            ),
            unavailable_source(
                AnalyticsSource.PUBLICATIONS,
                UnavailableReason.DEPENDENCY_NOT_BUILT,
                "Publications are not stored yet.",
                PUBLISHING_TICKETS,
            ),
            unavailable_source(
                AnalyticsSource.SOCIAL_INSIGHTS,
                UnavailableReason.PROVIDER_ACCESS_PENDING,
                "No connector collects post insights yet.",
                CONNECTOR_TICKETS,
            ),
            unavailable_source(
                AnalyticsSource.USAGE_LEDGER,
                UnavailableReason.DEPENDENCY_NOT_BUILT,
                "Per-post usage needs the usage ledger.",
                ("NRC-42",),
            ),
        ],
        approvals=unavailable(
            UnavailableReason.DEPENDENCY_NOT_BUILT,
            "Approved counts come from version-bound approvals.",
            "NRC-12",
        ),
        publications=unavailable(
            UnavailableReason.DEPENDENCY_NOT_BUILT,
            "Published, failed and unknown publication counts come from the publishing "
            "framework. Scheduled, processing, manual-handoff and unknown posts will not count "
            "as published.",
            *PUBLISHING_TICKETS,
        ),
        engagement=unavailable(
            UnavailableReason.PROVIDER_ACCESS_PENDING,
            "Post insights need a connected account with insights permission on each network; "
            "see channel_capabilities for what each network can provide.",
            *PUBLISHING_TICKETS,
            *CONNECTOR_TICKETS,
        ),
        per_post_usage=unavailable(
            UnavailableReason.DEPENDENCY_NOT_BUILT,
            "Generation usage and confirmed charges per post come from the usage ledger.",
            "NRC-42",
        ),
        cost_per_published_post=unavailable(
            UnavailableReason.DEPENDENCY_NOT_BUILT,
            "Needs confirmed publications and per-post usage, with a reused asset charged once.",
            "NRC-42",
            *PUBLISHING_TICKETS,
        ),
        # Copies: the map is shared module state and a response must never alter it.
        channel_capabilities=[
            capability.model_copy(deep=True) for capability in CHANNEL_CAPABILITIES.values()
        ],
    )
