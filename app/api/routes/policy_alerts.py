# Alerts about Meta's ad policies and the weekly "review Meta's ad rules" reminder (NRC-70).

from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, Query

from app.api.deps import DbSession, SettingsDep, require_capability
from app.auth.access import Capability, TenantContext
from app.schemas.common import ErrorBody
from app.schemas.policy_alerts import PolicyAlertList, PolicyAlertRead, PolicyReminderRead
from app.services import policy_alerts

router = APIRouter(tags=["policy-alerts"])

# People who keep the rules (policy admins) and tenant admins.
AlertManager = Annotated[TenantContext, Depends(require_capability(Capability.POLICY_ALERT_MANAGE))]
Cursor = Annotated[UUID | None, Query(description="next_cursor from the last page.")]
Limit = Annotated[
    int, Query(ge=1, le=policy_alerts.MAX_ALERTS_PER_PAGE, description="Alerts per page.")
]
_404: dict[int | str, dict[str, Any]] = {
    404: {"model": ErrorBody, "description": "Alert not found, or the cursor names no alert."}
}


@router.get(
    "/policy-alerts",
    summary="Meta policy alerts, the review links and the weekly reminder",
    description="An alert is one ad that Meta disapproved, opened by the hourly ad spend sync "
    "with Meta's reasons. Newest opened first. resolved_at is set when Meta no longer "
    "disapproves the ad; a resolved alert stays listed until someone dismisses it. Dismissed "
    "alerts are hidden unless include_dismissed is true. review_links are the pages of Meta's "
    "rules the reminder points to. reminder is per login: due when this login never dismissed "
    "it or the interval has passed. A cursor naming no alert of the tenant is a 404.",
    responses=_404,
)
async def list_policy_alerts(
    ctx: AlertManager,
    db: DbSession,
    settings: SettingsDep,
    cursor: Cursor = None,
    limit: Limit = policy_alerts.DEFAULT_ALERTS_PER_PAGE,
    include_dismissed: bool = False,
) -> PolicyAlertList:
    return await policy_alerts.list_alerts(
        db, ctx, settings, after=cursor, limit=limit, include_dismissed=include_dismissed
    )


@router.post(
    "/policy-alerts/{alert_id}/dismiss",
    summary="Dismiss a Meta policy alert",
    description="Hides the alert from the default list for everyone in the tenant. Dismissing "
    "again changes nothing and returns the alert as first dismissed. If Meta accepted the ad "
    "(resolved_at set) and later disapproves it again, the alert opens again, undismissed.",
    responses=_404,
)
async def dismiss_policy_alert(alert_id: UUID, ctx: AlertManager, db: DbSession) -> PolicyAlertRead:
    return await policy_alerts.dismiss_alert(db, ctx, alert_id)


@router.post(
    "/policy-review-reminder/dismiss",
    summary="Dismiss the weekly reminder to review Meta's ad rules",
    description="Per login: it records that the caller reviewed the rules now, and the reminder "
    "is due again for this login after the configured interval. Repeating it only moves the "
    "time. Other logins of the tenant are not affected.",
)
async def dismiss_policy_review_reminder(
    ctx: AlertManager, db: DbSession, settings: SettingsDep
) -> PolicyReminderRead:
    return await policy_alerts.dismiss_reminder(db, ctx, settings)
