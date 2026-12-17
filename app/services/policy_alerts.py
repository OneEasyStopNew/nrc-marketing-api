"""In-app Meta policy alerts (NRC-70): opened by the ad spend sync, listed and dismissed by the API.

Meta offers no feed for policy changes, so the signal is Meta's own verdict on NRC's ads: the
hourly ad spend sync reads each ad's effective_status and review feedback, and an ad Meta
disapproves opens one alert holding Meta's reasons. At most one alert exists per ad (the unique key
uq_policy_alerts_ad), so syncing the same ad again never adds a second one.
"""

import logging
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from itertools import batched
from typing import Final
from uuid import UUID, uuid4

from sqlalchemy import case, select, tuple_, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.access import TenantContext
from app.core.config import Settings
from app.core.errors import NotFoundError
from app.models import PolicyAlert, PolicyReviewReminder, SocialSetAdAccount
from app.models.enums import PolicyAlertKind
from app.schemas.policy_alerts import (
    PolicyAlertList,
    PolicyAlertRead,
    PolicyReminderRead,
    PolicyReviewLink,
)
from app.services.meta_graph import MetaAd

logger = logging.getLogger(__name__)

# Meta's effective_status of an ad it refused on policy grounds.
DISAPPROVED_STATUS: Final = "DISAPPROVED"
# Meta's effective_status of an ad that delivers, so its review passed.
ACCEPTED_STATUS: Final = "ACTIVE"
# One statement per chunk: the loops below run over batches, never over single ads (asyncpg takes
# at most 32,767 bind parameters per statement).
_UPSERT_CHUNK: Final = 500


async def record_disapprovals(
    db: AsyncSession, account: SocialSetAdAccount, ads: Sequence[MetaAd], now: datetime
) -> int:
    """Open an alert for every disapproved ad the sync saw; resolve the ones Meta now accepts.

    Runs in the sync's transaction, bound to the account's tenant. An alert the people already
    dismissed stays dismissed while Meta keeps disapproving the ad; one Meta had accepted
    (resolved) opens again, undismissed, if Meta disapproves the ad again, keeping its opened_at.
    Returns how many ads are disapproved.
    """
    disapproved = [ad for ad in ads if ad.effective_status == DISAPPROVED_STATUS]
    for chunk in batched(disapproved, _UPSERT_CHUNK, strict=False):
        statement = pg_insert(PolicyAlert).values(
            [
                {
                    "id": uuid4(),
                    "tenant_id": account.tenant_id,
                    "social_set_id": account.social_set_id,
                    "ad_account_id": account.ad_account_id,
                    "kind": PolicyAlertKind.META_AD_DISAPPROVED,
                    "meta_ad_id": ad.ad_id,
                    "ad_name": ad.name[:400],
                    "reasons": list(ad.reasons),
                    "opened_at": now,
                    "last_seen_at": now,
                }
                for ad in chunk
            ]
        )
        # All right-hand sides read the row as it was before this update, so `resolved_at` below is
        # the old value in every CASE.
        was_resolved = PolicyAlert.resolved_at.is_not(None)
        await db.execute(
            statement.on_conflict_do_update(
                constraint="uq_policy_alerts_ad",
                set_={
                    "ad_name": statement.excluded.ad_name,
                    "reasons": statement.excluded.reasons,
                    "last_seen_at": statement.excluded.last_seen_at,
                    # social_set_id and ad_account_id keep the first sync's values: two social sets
                    # bound to one ad account see the same ad, and the alert must not flip between
                    # them. opened_at stays too, so the list order (the paging cursor) is stable.
                    "dismissed_at": case((was_resolved, None), else_=PolicyAlert.dismissed_at),
                    "dismissed_by": case((was_resolved, None), else_=PolicyAlert.dismissed_by),
                    "resolved_at": None,
                    # A reopened alert is emailed again (NRC-100, app.services.alert_emails).
                    "email_queued_at": case(
                        (was_resolved, None), else_=PolicyAlert.email_queued_at
                    ),
                },
            )
        )
    # Only ACTIVE shows Meta accepted the ad. PENDING_REVIEW, IN_PROCESS, PAUSED and the rest say
    # nothing about the verdict, so their alert stays open.
    accepted = [ad.ad_id for ad in ads if ad.effective_status == ACCEPTED_STATUS]
    for ad_ids in batched(accepted, _UPSERT_CHUNK, strict=False):
        await db.execute(
            update(PolicyAlert)
            .where(
                PolicyAlert.tenant_id == account.tenant_id,
                PolicyAlert.kind == PolicyAlertKind.META_AD_DISAPPROVED,
                PolicyAlert.meta_ad_id.in_(ad_ids),
                PolicyAlert.resolved_at.is_(None),
            )
            .values(resolved_at=now)
        )
    if disapproved:
        logger.info(
            "policy alerts tenant=%s social_set=%s disapproved_ads=%s",
            account.tenant_id,
            account.social_set_id,
            len(disapproved),
        )
    return len(disapproved)


MAX_ALERTS_PER_PAGE: Final = 100
DEFAULT_ALERTS_PER_PAGE: Final = 50


def _now() -> datetime:
    return datetime.now(UTC)


def reminder_state(
    last_dismissed_at: datetime | None, settings: Settings, now: datetime
) -> PolicyReminderRead:
    # Due when the login never dismissed the reminder, or its interval has passed.
    if last_dismissed_at is None:
        return PolicyReminderRead(due=True, last_dismissed_at=None, next_due_at=None)
    next_due_at = last_dismissed_at + timedelta(days=settings.policy_review_reminder_interval_days)
    return PolicyReminderRead(
        due=next_due_at <= now, last_dismissed_at=last_dismissed_at, next_due_at=next_due_at
    )


async def _last_dismissed(db: AsyncSession, ctx: TenantContext) -> datetime | None:
    return await db.scalar(
        select(PolicyReviewReminder.last_dismissed_at).where(
            PolicyReviewReminder.tenant_id == ctx.tenant_id,
            PolicyReviewReminder.user_id == ctx.principal.sub,
        )
    )


async def list_alerts(
    db: AsyncSession,
    ctx: TenantContext,
    settings: Settings,
    *,
    after: UUID | None,
    limit: int,
    include_dismissed: bool,
) -> PolicyAlertList:
    """One page of the tenant's alerts, newest opened first, with the review links and reminder.

    Resolved alerts stay listed until someone dismisses them. The cursor is the last alert's id;
    its sort values are read back from the table (dismissed or not, so a dismissal between two
    pages never invalidates it), and an id that names no alert of this tenant is a 404.
    """
    order = (PolicyAlert.opened_at.desc(), PolicyAlert.id.desc())
    query = select(PolicyAlert).where(PolicyAlert.tenant_id == ctx.tenant_id)
    if not include_dismissed:
        query = query.where(PolicyAlert.dismissed_at.is_(None))
    if after is not None:
        anchor = (
            await db.execute(
                select(PolicyAlert.opened_at, PolicyAlert.id).where(
                    PolicyAlert.tenant_id == ctx.tenant_id, PolicyAlert.id == after
                )
            )
        ).one_or_none()
        if anchor is None:
            raise NotFoundError("The cursor names no alert.")
        query = query.where(tuple_(PolicyAlert.opened_at, PolicyAlert.id) < tuple_(*anchor))
    rows = (await db.scalars(query.order_by(*order).limit(limit + 1))).all()
    page = rows[:limit]
    return PolicyAlertList(
        items=[PolicyAlertRead.model_validate(alert) for alert in page],
        next_cursor=page[-1].id if len(rows) > limit else None,
        review_links=[
            PolicyReviewLink(label=link.label, url=str(link.url))
            for link in settings.meta_policy_review_links
        ],
        reminder=reminder_state(await _last_dismissed(db, ctx), settings, _now()),
    )


async def dismiss_alert(db: AsyncSession, ctx: TenantContext, alert_id: UUID) -> PolicyAlertRead:
    # Hide an alert. The first dismissal sticks: a second one changes nothing.
    await db.execute(
        update(PolicyAlert)
        .where(
            PolicyAlert.tenant_id == ctx.tenant_id,
            PolicyAlert.id == alert_id,
            PolicyAlert.dismissed_at.is_(None),
        )
        .values(dismissed_at=_now(), dismissed_by=ctx.principal.sub)
    )
    alert = await db.scalar(
        select(PolicyAlert)
        .where(PolicyAlert.tenant_id == ctx.tenant_id, PolicyAlert.id == alert_id)
        .execution_options(populate_existing=True)
    )
    if alert is None:
        raise NotFoundError("Policy alert not found.")
    read = PolicyAlertRead.model_validate(alert)
    await db.commit()
    return read


async def dismiss_reminder(
    db: AsyncSession, ctx: TenantContext, settings: Settings
) -> PolicyReminderRead:
    # Record that this login reviewed Meta's rules now; asking again just moves the time.
    now = _now()
    statement = pg_insert(PolicyReviewReminder).values(
        tenant_id=ctx.tenant_id, user_id=ctx.principal.sub, last_dismissed_at=now
    )
    await db.execute(
        statement.on_conflict_do_update(
            index_elements=["tenant_id", "user_id"],
            set_={"last_dismissed_at": statement.excluded.last_dismissed_at},
        )
    )
    await db.commit()
    return reminder_state(now, settings, now)
