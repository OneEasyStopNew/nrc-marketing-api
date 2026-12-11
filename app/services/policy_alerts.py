"""In-app Meta policy alerts (NRC-70): opened by the ad spend sync, listed and dismissed by the API.

Meta offers no feed for policy changes, so the signal is Meta's own verdict on NRC's ads: the
hourly ad spend sync reads each ad's effective_status and review feedback, and an ad Meta
disapproves opens one alert holding Meta's reasons. At most one alert exists per ad (the unique key
uq_policy_alerts_ad), so syncing the same ad again never adds a second one.
"""

import logging
from collections.abc import Sequence
from datetime import datetime
from itertools import batched
from typing import Final
from uuid import uuid4

from sqlalchemy import case, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import PolicyAlert, SocialSetAdAccount
from app.models.enums import PolicyAlertKind
from app.services.meta_graph import MetaAd

logger = logging.getLogger(__name__)

# Meta's effective_status of an ad it refused on policy grounds.
DISAPPROVED_STATUS: Final = "DISAPPROVED"
_UPSERT_CHUNK: Final = 500


async def record_disapprovals(
    db: AsyncSession, account: SocialSetAdAccount, ads: Sequence[MetaAd], now: datetime
) -> int:
    """Open an alert for every disapproved ad the sync saw; resolve the ones Meta now accepts.

    Runs in the sync's transaction, bound to the account's tenant. An alert the people already
    dismissed stays dismissed while Meta keeps disapproving the ad; one Meta had accepted
    (resolved) opens again, undismissed, if Meta disapproves the ad again. Returns how many ads
    are disapproved.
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
                    "social_set_id": statement.excluded.social_set_id,
                    "ad_account_id": statement.excluded.ad_account_id,
                    "opened_at": case(
                        (was_resolved, statement.excluded.opened_at), else_=PolicyAlert.opened_at
                    ),
                    "dismissed_at": case((was_resolved, None), else_=PolicyAlert.dismissed_at),
                    "dismissed_by": case((was_resolved, None), else_=PolicyAlert.dismissed_by),
                    "resolved_at": None,
                },
            )
        )
    accepted = [ad.ad_id for ad in ads if ad.effective_status != DISAPPROVED_STATUS]
    for ad_ids in batched(accepted, _UPSERT_CHUNK, strict=False):
        await db.execute(
            update(PolicyAlert)
            .where(
                PolicyAlert.tenant_id == account.tenant_id,
                PolicyAlert.kind == PolicyAlertKind.META_AD_DISAPPROVED,
                PolicyAlert.meta_ad_id.in_(ad_ids),
                PolicyAlert.resolved_at.is_(None),
            )
            .values(resolved_at=now, last_seen_at=now)
        )
    if disapproved:
        logger.info(
            "policy alerts tenant=%s social_set=%s disapproved_ads=%s",
            account.tenant_id,
            account.social_set_id,
            len(disapproved),
        )
    return len(disapproved)
