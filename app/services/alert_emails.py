"""Emails about a tenant's ad alerts (NRC-100): what is queued, and what each email says.

The ad spend sync queues at most one email per run and social set, in its own transaction: the ads
Meta newly disapproved (NRC-70) and the campaigns that started spending ahead of budget (NRC-54).
The outbox event carries ids only. The connector worker (app.workers.alert_emails) loads the rows
again, so the email shows what is true when it is sent, and sends it to the tenant's
alert_recipients.
"""

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from enum import StrEnum
from typing import Final
from uuid import UUID

from pydantic import BaseModel
from sqlalchemy import ARRAY, ColumnElement, String, Uuid, any_, cast, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.models import (
    AdCampaign,
    AlertRecipient,
    OutboxEvent,
    PolicyAlert,
    SocialSetAdAccount,
)
from app.models.ad_spend import ALERT_STATES, PacingState

ALERT_EMAIL_EVENT: Final = "alert_email.send"
EVENT_VERSION: Final = 1
# A campaign can drop back on track and run ahead again within the day: one "ahead" email a day.
AHEAD_EMAIL_INTERVAL: Final = timedelta(hours=24)
# Ads, and campaigns, named in one email; the rest is counted, and the Ads page has them all.
LISTED_MAX: Final = 20
# The web app's Ads page.
ADS_PATH: Final = "/marketing/ads"


class AlertEmailKind(StrEnum):
    # payload["kind"]: an email about ads, or the operator's test (scripts.alert_recipients).
    ADS = "ads"
    TEST = "test"


class AlertEmailEvent(BaseModel):
    # The outbox payload: ids only. The outbox adds trace fields, which are ignored here.
    event_version: int = EVENT_VERSION
    kind: AlertEmailKind
    social_set_id: UUID | None = None
    ad_account_id: str | None = None
    policy_alert_ids: list[UUID] = []
    meta_campaign_ids: list[str] = []


@dataclass(frozen=True, slots=True)
class PacingAlerts:
    # Campaigns (Meta ids) that entered a pacing alert state in this sync.
    ahead: list[str] = field(default_factory=list)
    over_budget: list[str] = field(default_factory=list)

    def add(self, campaign_id: str, state: PacingState) -> None:
        (self.over_budget if state is PacingState.OVER_BUDGET else self.ahead).append(campaign_id)


@dataclass(frozen=True, slots=True)
class AlertText:
    subject: str
    text: str


# ---- Queueing, in the sync's transaction


async def queue_ad_alerts(
    db: AsyncSession, account: SocialSetAdAccount, pacing: PacingAlerts, now: datetime
) -> bool:
    """Queue one email about what is new in this sync. Returns whether there was anything new.

    An alert is claimed by setting email_queued_at in the same UPDATE that reads it as empty, so
    two social sets syncing one ad account never both email it. Call it inside a savepoint: the
    claim and the event must stand or fall together.
    """
    claimed = await db.scalars(
        update(PolicyAlert)
        .where(
            PolicyAlert.tenant_id == account.tenant_id,
            PolicyAlert.ad_account_id == account.ad_account_id,
            PolicyAlert.email_queued_at.is_(None),
            PolicyAlert.resolved_at.is_(None),
        )
        .values(email_queued_at=now)
        .returning(PolicyAlert.id)
        .execution_options(synchronize_session=False)
    )
    alerts = sorted(claimed)
    campaigns = await _claim_campaigns(db, account, pacing, now)
    if not alerts and not campaigns:
        return False
    _add_event(
        db,
        account.tenant_id,
        AlertEmailEvent(
            kind=AlertEmailKind.ADS,
            social_set_id=account.social_set_id,
            ad_account_id=account.ad_account_id,
            policy_alert_ids=alerts,
            meta_campaign_ids=campaigns,
        ),
    )
    return True


async def _claim_campaigns(
    db: AsyncSession, account: SocialSetAdAccount, pacing: PacingAlerts, now: datetime
) -> list[str]:
    # Over budget is always emailed (spend only grows within a day, so it happens once a day);
    # ahead only when no email was queued about the campaign in the last AHEAD_EMAIL_INTERVAL.
    if not pacing.ahead and not pacing.over_budget:
        return []
    queued_at = AdCampaign.pacing_email_queued_at
    claimed = await db.scalars(
        update(AdCampaign)
        .where(
            AdCampaign.tenant_id == account.tenant_id,
            AdCampaign.social_set_id == account.social_set_id,
            AdCampaign.ad_account_id == account.ad_account_id,
            or_(
                _campaign_in(pacing.over_budget),
                _campaign_in(pacing.ahead)
                & or_(queued_at.is_(None), queued_at <= now - AHEAD_EMAIL_INTERVAL),
            ),
        )
        .values(pacing_email_queued_at=now)
        .returning(AdCampaign.meta_campaign_id)
        .execution_options(synchronize_session=False)
    )
    return sorted(claimed)


def _campaign_in(campaign_ids: Sequence[str]) -> ColumnElement[bool]:
    # One array parameter however many campaigns there are.
    return AdCampaign.meta_campaign_id == any_(cast(campaign_ids, ARRAY(String)))


def queue_test(db: AsyncSession, tenant_id: UUID) -> None:
    # A test email to the tenant's recipients (scripts.alert_recipients test).
    _add_event(db, tenant_id, AlertEmailEvent(kind=AlertEmailKind.TEST))


def _add_event(db: AsyncSession, tenant_id: UUID, event: AlertEmailEvent) -> None:
    db.add(
        OutboxEvent(
            tenant_id=tenant_id,
            job_id=None,
            event_type=ALERT_EMAIL_EVENT,
            payload=event.model_dump(mode="json", exclude_none=True),
            attempts=0,
        )
    )


# ---- Reading back and wording, in the worker


async def recipients(db: AsyncSession, tenant_id: UUID) -> tuple[str, ...]:
    return tuple(
        await db.scalars(
            select(AlertRecipient.email)
            .where(AlertRecipient.tenant_id == tenant_id)
            .order_by(AlertRecipient.email)
        )
    )


async def compose(
    db: AsyncSession, tenant_id: UUID, event: AlertEmailEvent, settings: Settings
) -> AlertText | None:
    """The email for one event, or None when nothing in it is still worth an email.

    Left out: ads Meta accepts again, alerts dismissed in the app and campaigns back on track,
    since the event was queued.
    """
    if event.kind is AlertEmailKind.TEST:
        return _test_text(settings)
    alerts = (
        await db.scalars(
            select(PolicyAlert)
            .where(
                PolicyAlert.tenant_id == tenant_id,
                PolicyAlert.id == any_(cast(event.policy_alert_ids, ARRAY(Uuid))),
                PolicyAlert.resolved_at.is_(None),
                PolicyAlert.dismissed_at.is_(None),
            )
            .order_by(PolicyAlert.ad_name, PolicyAlert.meta_ad_id)
        )
    ).all()
    campaigns = (
        await db.scalars(
            select(AdCampaign)
            .where(
                AdCampaign.tenant_id == tenant_id,
                AdCampaign.social_set_id == event.social_set_id,
                AdCampaign.ad_account_id == event.ad_account_id,
                _campaign_in(event.meta_campaign_ids),
                AdCampaign.pacing_state.in_(ALERT_STATES),
            )
            .order_by(AdCampaign.name, AdCampaign.meta_campaign_id)
        )
    ).all()
    if not alerts and not campaigns:
        return None
    return _ads_text(alerts, campaigns, event.ad_account_id or "unknown", settings)


def _clean(value: str) -> str:
    # Names and reasons are Meta's text: one line each, no control characters.
    return "".join(char for char in " ".join(value.split()) if char.isprintable())


def _count(number: int, singular: str) -> str:
    return f"{number} {singular}" if number == 1 else f"{number} {singular}s"


def _amount(currency: str, value: Decimal | None) -> str:
    return "unknown" if value is None else f"{currency} {value:,.2f}"


def _subject(words: str, settings: Settings) -> str:
    # Anything but production says so first, so a staging email is never taken for a real one.
    if settings.app_env == "production":
        return words
    return f"[{settings.app_env.capitalize()}] {words}"


def _link(settings: Settings, path: str) -> str:
    return f"{str(settings.web_app_url).rstrip('/')}{path}"


def _more(total: int) -> list[str]:
    return [f"- and {total - LISTED_MAX} more"] if total > LISTED_MAX else []


def _ads_text(
    alerts: Sequence[PolicyAlert],
    campaigns: Sequence[AdCampaign],
    ad_account_id: str,
    settings: Settings,
) -> AlertText:
    headlines: list[str] = []
    lines: list[str] = []
    if alerts:
        headlines.append(f"Meta rejected {_count(len(alerts), 'ad')}")
        lines += [f"Meta rejected {_count(len(alerts), 'ad')}:", ""]
        for alert in alerts[:LISTED_MAX]:
            lines.append(f"- {_clean(alert.ad_name)}")
            lines += [f"    Reason: {_clean(reason)}" for reason in alert.reasons]
            if not alert.reasons:
                lines.append("    Meta gave no reason.")
        lines += [*_more(len(alerts)), ""]
    if campaigns:
        words = f"{_count(len(campaigns), 'campaign')} spending ahead of budget"
        headlines.append(words)
        lines += [f"{words[0].upper()}{words[1:]}:", ""]
        for campaign in campaigns[:LISTED_MAX]:
            spent = _amount(campaign.currency, campaign.pacing_actual_spend)
            expected = _amount(campaign.currency, campaign.pacing_expected_spend)
            state = (
                "over its budget"
                if campaign.pacing_state is PacingState.OVER_BUDGET
                else "ahead of its budget"
            )
            lines.append(
                f"- {_clean(campaign.name)}: {state}. Spent {spent}, expected {expected} by now."
            )
        lines += [*_more(len(campaigns)), ""]
    lines += [
        f"Ad account: {ad_account_id}",
        f"Open the Ads page: {_link(settings, ADS_PATH)}",
        "",
        "You get this email because your address is on the NRC Marketing alert list.",
    ]
    return AlertText(_subject("; ".join(headlines), settings), "\n".join(lines))


def _test_text(settings: Settings) -> AlertText:
    return AlertText(
        _subject("Test alert from NRC Marketing", settings),
        "\n".join(
            [
                "This is a test. Nothing is wrong and you don't need to do anything.",
                "",
                "Alerts about rejected Meta ads and campaigns spending ahead of budget will come "
                "to this address.",
                "",
                f"Open the Ads page: {_link(settings, ADS_PATH)}",
            ]
        ),
    )
