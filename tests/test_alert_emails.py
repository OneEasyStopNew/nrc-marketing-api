# Alert emails on the connector worker (NRC-100): what each email says, who gets it, and what
# happens when SES refuses, throttles or does not answer. What the sync queues is tested in
# test_ad_spend.py, the SES call itself in test_ses_email.py. Everything here is synthetic and
# nothing is sent.

import logging
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, Final
from uuid import UUID, uuid4

import httpx
import pytest
from pydantic import HttpUrl
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession

from app.core.config import Settings, get_settings
from app.models import AdCampaign, AlertRecipient, OutboxEvent, PolicyAlert, SocialSet
from app.models.ad_spend import BudgetLevel, BudgetType, PacingState
from app.models.enums import PolicyAlertKind
from app.services.alert_emails import (
    ALERT_EMAIL_EVENT,
    LISTED_MAX,
    AlertEmailEvent,
    AlertEmailKind,
    queue_test,
)
from app.services.providers.ses_email import (
    EmailMessage,
    EmailRefusedError,
    EmailRetryableError,
)
from app.workers.alert_emails import AlertEmailHandler
from app.workers.connector import build_worker_handlers, run_once
from tests.conftest import Sessions, World, owner_session, owner_sql

NOW: Final = datetime(2026, 12, 17, 9, 0, tzinfo=UTC)
AD_ACCOUNT: Final = "900000000000001"
FIRST: Final = "first@nrc.example"
SECOND: Final = "second@nrc.example"


@dataclass
class FakeSender:
    # Records what SES would get; `answers` are raised in turn, then every send is accepted.
    answers: list[Exception] = field(default_factory=list)
    sent: list[EmailMessage] = field(default_factory=list)

    async def send(self, message: EmailMessage) -> str:
        self.sent.append(message)
        if self.answers:
            raise self.answers.pop(0)
        return "ses-message-1"


@pytest.fixture
def settings() -> Settings:
    return get_settings().model_copy(
        update={"app_env": "staging", "web_app_url": HttpUrl("https://app.nrc.example/")}
    )


async def _social_set(db: AsyncSession, tenant: UUID) -> UUID:
    set_id = uuid4()
    db.add(
        SocialSet(
            id=set_id,
            tenant_id=tenant,
            name=f"Synthetic {set_id}",
            name_key=str(set_id),
            created_by="admin",
        )
    )
    await db.flush()
    return set_id


def _alert(tenant: UUID, set_id: UUID, name: str, *reasons: str) -> PolicyAlert:
    return PolicyAlert(
        id=uuid4(),
        tenant_id=tenant,
        social_set_id=set_id,
        ad_account_id=AD_ACCOUNT,
        kind=PolicyAlertKind.META_AD_DISAPPROVED,
        meta_ad_id=str(uuid4().int)[:15],
        ad_name=name,
        reasons=list(reasons),
        opened_at=NOW,
        last_seen_at=NOW,
        email_queued_at=NOW,
    )


def _campaign(tenant: UUID, set_id: UUID, name: str, state: PacingState) -> AdCampaign:
    return AdCampaign(
        id=uuid4(),
        tenant_id=tenant,
        social_set_id=set_id,
        ad_account_id=AD_ACCOUNT,
        meta_campaign_id=str(uuid4().int)[:15],
        name=name,
        configured_status="ACTIVE",
        effective_status="ACTIVE",
        currency="USD",
        budget_type=BudgetType.DAILY,
        budget_level=BudgetLevel.CAMPAIGN,
        budget_amount=Decimal("50.00"),
        lifetime_spend=Decimal("80.00"),
        pacing_state=state,
        pacing_ratio=Decimal("3.2"),
        pacing_expected_spend=Decimal("1025.00"),
        pacing_actual_spend=Decimal("1280.50"),
        pacing_evaluated_at=NOW,
        first_seen_at=NOW,
        last_seen_at=NOW,
    )


async def _recipients(db: AsyncSession, tenant: UUID, *emails: str) -> None:
    db.add_all([AlertRecipient(tenant_id=tenant, email=e, created_by="ops") for e in emails])


def _event(
    tenant: UUID,
    set_id: UUID,
    alerts: Sequence[PolicyAlert] = (),
    campaigns: Sequence[AdCampaign] = (),
) -> OutboxEvent:
    payload = AlertEmailEvent(
        kind=AlertEmailKind.ADS,
        social_set_id=set_id,
        ad_account_id=AD_ACCOUNT,
        policy_alert_ids=[alert.id for alert in alerts],
        meta_campaign_ids=[campaign.meta_campaign_id for campaign in campaigns],
    )
    return OutboxEvent(
        tenant_id=tenant,
        job_id=None,
        event_type=ALERT_EMAIL_EVENT,
        payload=payload.model_dump(mode="json", exclude_none=True),
        attempts=0,
    )


async def _queue(
    connection: AsyncConnection, tenant: UUID, *names: str, to: Sequence[str] = (FIRST,)
) -> None:
    # One event about rejected ads of these names, with the tenant's recipients.
    async with owner_session(connection, tenant) as db:
        await _recipients(db, tenant, *to)
        set_id = await _social_set(db, tenant)
        alerts = [_alert(tenant, set_id, name, "policy: Rejected") for name in names]
        db.add_all([*alerts, _event(tenant, set_id, alerts)])


async def _work(
    sessions: Sessions, sender: FakeSender | None, settings: Settings, *, times: int = 1
) -> None:
    # The worker's own loop over alert email events only. The clock of a retry is the database's,
    # so a test that wants the next try first makes the event due (_due).
    for _ in range(times):
        await run_once(
            sessions,
            {},
            None,
            settings,
            event_handlers={ALERT_EMAIL_EVENT: AlertEmailHandler(sender)},
        )


async def _outbox(connection: AsyncConnection, tenant: UUID) -> Any:
    (row,) = await owner_sql(
        connection,
        tenant,
        "SELECT processed_at, attempts, available_at > clock_timestamp() AS waiting"
        ", EXTRACT(EPOCH FROM available_at - clock_timestamp())::int AS wait"
        " FROM outbox_events WHERE event_type = 'alert_email.send'",
    )
    return row


async def _due(connection: AsyncConnection, tenant: UUID) -> None:
    await owner_sql(
        connection,
        tenant,
        "UPDATE outbox_events SET available_at = clock_timestamp() - interval '1 second'"
        " WHERE event_type = 'alert_email.send'",
    )


async def test_one_email_names_the_rejected_ads_and_the_campaigns_for_every_recipient(
    connection: AsyncConnection, sessions: Sessions, world: World, settings: Settings
) -> None:
    tenant = world.a.tenant_id
    async with owner_session(connection, tenant) as db:
        await _recipients(db, tenant, SECOND, FIRST)
        set_id = await _social_set(db, tenant)
        alerts = [
            _alert(tenant, set_id, "Sleep study", "policy: Health claims", "facebook: Text: Bold"),
            # Meta's text is untrusted: line breaks and control characters never reach the email.
            _alert(tenant, set_id, "Knee\r\nBcc: x\u2028study\x07"),
        ]
        campaigns = [
            _campaign(tenant, set_id, "Awareness", PacingState.OVER_BUDGET),
            _campaign(tenant, set_id, "Leads", PacingState.AHEAD),
        ]
        db.add_all([*alerts, *campaigns, _event(tenant, set_id, alerts, campaigns)])
    sender = FakeSender()

    await _work(sessions, sender, settings)

    (message,) = sender.sent
    assert message.bcc == (FIRST, SECOND)
    assert message.subject == (
        "[Staging] Meta rejected 2 ads; 2 campaigns spending ahead of budget"
    )
    assert message.text.splitlines() == [
        "Meta rejected 2 ads:",
        "",
        "- Knee Bcc: x study",
        "    Meta gave no reason.",
        "- Sleep study",
        "    Reason: policy: Health claims",
        "    Reason: facebook: Text: Bold",
        "",
        "2 campaigns spending ahead of budget:",
        "",
        "- Awareness: over its budget. Spent USD 1,280.50, expected USD 1,025.00 by now.",
        "- Leads: ahead of its budget. Spent USD 1,280.50, expected USD 1,025.00 by now.",
        "",
        f"Ad account: {AD_ACCOUNT}",
        "Open the Ads page: https://app.nrc.example/marketing/ads",
        "",
        "You get this email because your address is on the NRC Marketing alert list.",
    ]
    assert (await _outbox(connection, tenant)).processed_at is not None


async def test_a_production_subject_has_no_environment_label(
    connection: AsyncConnection, sessions: Sessions, world: World, settings: Settings
) -> None:
    await _queue(connection, world.a.tenant_id, "Sleep study")
    sender = FakeSender()

    await _work(sessions, sender, settings.model_copy(update={"app_env": "production"}))

    assert [message.subject for message in sender.sent] == ["Meta rejected 1 ad"]


@pytest.mark.parametrize(
    ("count", "last"),
    [(LISTED_MAX, "    Reason: policy: Rejected"), (LISTED_MAX + 1, "- and 1 more")],
)
async def test_a_long_list_is_cut_and_counted(
    connection: AsyncConnection,
    sessions: Sessions,
    world: World,
    settings: Settings,
    count: int,
    last: str,
) -> None:
    await _queue(connection, world.a.tenant_id, *(f"Ad {n:02}" for n in range(count)))
    sender = FakeSender()

    await _work(sessions, sender, settings)

    (message,) = sender.sent
    lines = message.text.split("\n\n")[1].splitlines()
    assert sum(line.startswith("- Ad ") for line in lines) == LISTED_MAX
    assert lines[-1] == last
    assert message.subject == f"[Staging] Meta rejected {count} ads"


async def test_what_was_settled_before_sending_is_left_out(
    connection: AsyncConnection, sessions: Sessions, world: World, settings: Settings
) -> None:
    tenant = world.a.tenant_id
    async with owner_session(connection, tenant) as db:
        await _recipients(db, tenant, FIRST)
        set_id = await _social_set(db, tenant)
        accepted = _alert(tenant, set_id, "Accepted again")
        accepted.resolved_at = NOW + timedelta(minutes=1)
        back = _campaign(tenant, set_id, "Back on track", PacingState.ON_TRACK)
        dismissed = _alert(tenant, set_id, "Dismissed in the app")
        dismissed.dismissed_at, dismissed.dismissed_by = NOW, "admin-a"
        still = _alert(tenant, set_id, "Still rejected")
        db.add_all([accepted, back, dismissed, still])
        db.add(_event(tenant, set_id, [accepted, dismissed, still], [back]))
        db.add(_event(tenant, set_id, [accepted, dismissed], [back]))
    sender = FakeSender()

    await _work(sessions, sender, settings)

    # Two events, one email: the second had nothing left to say.
    (message,) = sender.sent
    assert message.subject == "[Staging] Meta rejected 1 ad"
    assert "Still rejected" in message.text
    assert "Accepted again" not in message.text
    assert "Dismissed in the app" not in message.text
    assert "Back on track" not in message.text


async def test_a_tenant_never_gets_another_tenants_alert_or_recipients(
    connection: AsyncConnection, sessions: Sessions, world: World, settings: Settings
) -> None:
    await _queue(connection, world.a.tenant_id, "Ad of A", to=[FIRST])
    await _queue(connection, world.b.tenant_id, "Ad of B", to=[SECOND])
    sender = FakeSender()

    await _work(sessions, sender, settings)

    assert {message.bcc: "Ad of A" in message.text for message in sender.sent} == {
        (FIRST,): True,
        (SECOND,): False,
    }


async def test_the_test_email_says_it_is_a_test(
    connection: AsyncConnection, sessions: Sessions, world: World, settings: Settings
) -> None:
    tenant = world.a.tenant_id
    async with owner_session(connection, tenant) as db:
        await _recipients(db, tenant, FIRST)
        queue_test(db, tenant)
    sender = FakeSender()

    await _work(sessions, sender, settings)

    (message,) = sender.sent
    assert (message.bcc, message.subject) == ((FIRST,), "[Staging] Test alert from NRC Marketing")
    assert message.text.startswith("This is a test.")


async def test_no_transaction_is_open_while_ses_answers(
    connection: AsyncConnection,
    sessions: Sessions,
    world: World,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    open_during_send: list[bool] = []
    seen: list[AsyncSession] = []
    original = AlertEmailHandler.handle

    async def recording(self: AlertEmailHandler, db: AsyncSession, *args: Any) -> float | None:
        seen.append(db)
        return await original(self, db, *args)

    @dataclass
    class WatchingSender(FakeSender):
        async def send(self, message: EmailMessage) -> str:
            open_during_send.append(seen[-1].in_transaction())
            return await super().send(message)

    monkeypatch.setattr(AlertEmailHandler, "handle", recording)
    await _queue(connection, world.a.tenant_id, "Sleep study")

    await _work(sessions, WatchingSender(), settings)

    assert open_during_send == [False]


@pytest.mark.parametrize("case", ["off", "no recipients", "malformed"])
async def test_an_event_that_cannot_be_sent_is_closed_not_left_waiting(
    connection: AsyncConnection,
    sessions: Sessions,
    world: World,
    settings: Settings,
    caplog: pytest.LogCaptureFixture,
    case: str,
) -> None:
    tenant = world.a.tenant_id
    await _queue(connection, tenant, "Sleep study", to=() if case == "no recipients" else [FIRST])
    if case == "malformed":
        await owner_sql(connection, tenant, 'UPDATE outbox_events SET payload = \'{"kind": "x"}\'')
    sender = FakeSender()

    with caplog.at_level(logging.INFO, logger="app.workers.alert_emails"):
        await _work(sessions, None if case == "off" else sender, settings)

    assert sender.sent == []
    assert (await _outbox(connection, tenant)).processed_at is not None
    expected = {
        "off": "sending is off",
        "no recipients": "no recipients",
        "malformed": "code=EVENT_MALFORMED",
    }[case]
    assert any(expected in record.getMessage() for record in caplog.records)


async def test_a_refusal_ends_it_and_is_logged_without_an_address(
    connection: AsyncConnection,
    sessions: Sessions,
    world: World,
    settings: Settings,
    caplog: pytest.LogCaptureFixture,
) -> None:
    tenant = world.a.tenant_id
    await _queue(connection, tenant, "Sleep study")
    sender = FakeSender(answers=[EmailRefusedError("MessageRejected")])

    with caplog.at_level(logging.DEBUG, logger="app"):
        await _work(sessions, sender, settings)

    assert (await _outbox(connection, tenant)).processed_at is not None
    assert any(
        "alert email not sent" in r.getMessage() and "code=MessageRejected" in r.getMessage()
        for r in caplog.records
    )
    assert FIRST not in caplog.text


async def test_a_send_without_an_answer_is_repeated_until_it_works(
    connection: AsyncConnection, sessions: Sessions, world: World, settings: Settings
) -> None:
    tenant = world.a.tenant_id
    await _queue(connection, tenant, "Sleep study")
    sender = FakeSender(answers=[EmailRetryableError("Timeout")])

    await _work(sessions, sender, settings)
    waiting = await _outbox(connection, tenant)
    assert (waiting.processed_at, waiting.waiting) == (None, True)

    await _due(connection, tenant)
    await _work(sessions, sender, settings, times=2)

    assert len(sender.sent) == 2
    assert sender.sent[0] == sender.sent[1]
    assert (await _outbox(connection, tenant)).processed_at is not None


async def test_the_default_tries_outlast_an_hour_long_outage(
    connection: AsyncConnection, sessions: Sessions, world: World, settings: Settings
) -> None:
    # The alert is already marked as emailed, so tries that end within a minute would lose it.
    tenant = world.a.tenant_id
    await _queue(connection, tenant, "Sleep study")
    sender = FakeSender(answers=[EmailRetryableError("SendingPausedException") for _ in range(9)])
    waits = []
    while (row := await _outbox(connection, tenant)).processed_at is None:
        waits.append(row.wait)
        await _due(connection, tenant)
        await _work(sessions, sender, settings)

    assert len(sender.sent) == settings.worker_event_max_attempts == 5
    # The first entry is the wait before the first try.
    assert [round(wait / 60) for wait in waits[1:]] == [1, 5, 25, 60]


async def test_repeats_stop_at_the_attempt_limit(
    connection: AsyncConnection,
    sessions: Sessions,
    world: World,
    settings: Settings,
    caplog: pytest.LogCaptureFixture,
) -> None:
    tenant = world.a.tenant_id
    limited = settings.model_copy(update={"worker_event_max_attempts": 3})
    await _queue(connection, tenant, "Sleep study")
    sender = FakeSender(answers=[EmailRetryableError("Throttled") for _ in range(10)])

    with caplog.at_level(logging.ERROR, logger="app.workers.alert_emails"):
        for _ in range(5):
            await _work(sessions, sender, limited)
            await _due(connection, tenant)

    assert len(sender.sent) == 3
    assert [r.getMessage().split(" code=")[1] for r in caplog.records] == ["Throttled"]


@pytest.mark.parametrize("mode", ["off", "live"])
async def test_the_running_worker_registers_the_handler_in_both_modes(
    settings: Settings, mode: str
) -> None:
    configured = settings.model_copy(
        update={"alert_email_mode": mode, "alert_email_from_address": "alerts@nrc.example"}
    )
    async with httpx.AsyncClient() as http:
        handler = build_worker_handlers(configured, http)[ALERT_EMAIL_EVENT]

    assert isinstance(handler, AlertEmailHandler)
    assert (handler._sender is not None) == (mode == "live")
