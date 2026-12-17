"""Sends the queued alert emails on the connector worker (NRC-100).

"alert_email.send" outbox events (app.services.alert_emails) reach AlertEmailHandler. It reads the
tenant's recipients and the rows the event names, ends its transaction, and sends one email.

A failed or unanswered send is tried again, on purpose. NRC-29's rule against blind repeats after
a timeout guards paid generations (charged twice) and publishing (posted twice), and still holds
there. A repeated alert email does neither, while one that is never sent can leave a rejected ad
unnoticed, and SES cannot say whether a call without an answer was accepted. Tries stop at
WORKER_EVENT_MAX_ATTEMPTS. The alert in the app is there whatever happens to the email.
"""

import logging
from typing import TYPE_CHECKING, Final

from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from app.services import alert_emails
from app.services.alert_emails import AlertEmailEvent
from app.services.providers.ses_email import (
    EmailMessage,
    EmailRefusedError,
    EmailRetryableError,
    EmailSender,
)

if TYPE_CHECKING:
    from app.workers.connector import LeasedEvent, Step

logger = logging.getLogger(__name__)

# Logged code: the payload is not one this version writes.
EVENT_MALFORMED: Final = "EVENT_MALFORMED"
# Waits between tries: 1, 5, 25, then 60 minutes, so the default five tries cover about an hour and
# a half. The worker's own backoff starts at seconds, and the alert is already marked as emailed:
# tries that end within a minute would lose it to any longer SES outage.
_FIRST_WAIT_SECONDS: Final = 60.0
_WAIT_FACTOR: Final = 5.0
_LONGEST_WAIT_SECONDS: Final = 3600.0
# The wait is at its longest well before this; the cap keeps the power finite.
_MAX_EXPONENT: Final = 10


def retry_wait_seconds(attempt: int) -> float:
    exponent = min(max(attempt - 1, 0), _MAX_EXPONENT)
    return min(_LONGEST_WAIT_SECONDS, _FIRST_WAIT_SECONDS * _WAIT_FACTOR**exponent)


class AlertEmailHandler:
    # The EventHandler for "alert_email.send" (registered in the connector). sender is None when
    # ALERT_EMAIL_MODE is off: events are then closed unsent, so switching it on later does not
    # send a backlog of old alerts.

    def __init__(self, sender: EmailSender | None) -> None:
        self._sender = sender

    async def handle(self, db: AsyncSession, event: LeasedEvent, step: Step) -> float | None:
        if self._sender is None:
            logger.info("alert email skipped, sending is off event=%s", event.id)
            return None
        try:
            alert = AlertEmailEvent.model_validate(event.payload)
        except ValidationError:
            # Not logged with the error: pydantic repeats the input.
            logger.error("alert email not sent event=%s code=%s", event.id, EVENT_MALFORMED)
            return None
        recipients = await alert_emails.recipients(db, event.tenant_id)
        if not recipients:
            logger.warning(
                "alert email skipped, no recipients event=%s tenant=%s", event.id, event.tenant_id
            )
            return None
        content = await alert_emails.compose(db, event.tenant_id, alert, step.settings)
        if content is None:
            logger.info("alert email skipped, nothing open any more event=%s", event.id)
            return None
        # No transaction stays open while SES answers.
        await step.heartbeat(db)
        await db.commit()
        message = EmailMessage(subject=content.subject, text=content.text, bcc=recipients)
        try:
            message_id = await self._sender.send(message)
        except EmailRefusedError as error:
            logger.error("alert email not sent event=%s code=%s", event.id, error.ses_code)
            return None
        except EmailRetryableError as error:
            if event.attempts >= step.settings.worker_event_max_attempts:
                logger.error("alert email not sent event=%s code=%s", event.id, error.ses_code)
                return None
            logger.warning("alert email retried event=%s code=%s", event.id, error.ses_code)
            return retry_wait_seconds(event.attempts)
        logger.info(
            "alert email sent event=%s tenant=%s kind=%s recipients=%s ses_message=%s",
            event.id,
            event.tenant_id,
            alert.kind.value,
            len(recipients),
            message_id,
        )
        return None

    async def give_up(self, db: AsyncSession, event: LeasedEvent, code: str) -> None:
        # The worker crashed on it too often. The alert stays in the app.
        logger.error("alert email not sent event=%s code=%s", event.id, code)
