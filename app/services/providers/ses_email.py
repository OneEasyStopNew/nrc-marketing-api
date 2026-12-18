"""Sends alert emails through Amazon SES v2 (NRC-100). Runs only in the connector worker, with its
IAM role: no keys.

One call sends one message to every recipient in Bcc, so there is no half-sent state. SES's own
error text can echo an address ("Email address is not verified: ..."), so it is never used: an
error carries the SES error code only, and neither a log line nor an error holds an address, the
subject or the body.
"""

import asyncio
import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final, Protocol

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

if TYPE_CHECKING:
    from mypy_boto3_sesv2 import SESV2Client

from app.core.config import Settings
from app.services.providers.aws_errors import (
    EXPIRED_CREDENTIAL_ERRORS,
    MISSING_CREDENTIAL_ERRORS,
)
from app.services.providers.base import ProviderConfigError, ProviderError
from app.services.providers.video_aws import classify_client_error, error_code

logger = logging.getLogger(__name__)

# SES accepts at most 50 recipients (To, Cc and Bcc together) in one message.
MAX_RECIPIENTS: Final = 50
_CHARSET: Final = "UTF-8"
# Answers that end by themselves, so a later attempt can succeed, on top of what video_aws calls
# retryable: the account's quota resets, sending is resumed, the role's token refreshes.
_PASSING_CODES: Final = frozenset(
    {
        "LimitExceededException",
        "SendingPausedException",
        # The plain throttling code AWS's query-style endpoints use; video_aws knows only
        # "ThrottlingException".
        "Throttling",
        "ExpiredToken",
        "ExpiredTokenException",
    }
)
_TIMEOUT_CODE: Final = "Timeout"
_CONNECTION_CODE: Final = "Connection"
_CREDENTIALS_CODE: Final = "Credentials"


@dataclass(frozen=True, slots=True)
class EmailMessage:
    subject: str
    text: str
    # Every recipient goes in Bcc only, so no recipient sees another.
    bcc: tuple[str, ...]


class EmailError(ProviderError):
    # `ses_code` is a short safe label (an SES error code, "Timeout", "Connection"); never text
    # taken from SES's message.

    def __init__(self, ses_code: str) -> None:
        self.ses_code = ses_code
        super().__init__(f"The email was not sent ({ses_code})")


class EmailRetryableError(EmailError):
    # Throttling, quota, 5xx, timeout, connection or credential trouble. The message may still
    # have been sent (a lost answer), so a retry can deliver the same email twice: accepted for
    # alerts (NRC-100 design), unlike a paid generation.
    code = "EMAIL_RETRYABLE"
    retryable = True


class EmailRefusedError(EmailError):
    # A definite answer that repeating won't change: identity not verified, access denied, a
    # rejected message or an account suspended.
    code = "EMAIL_REFUSED"


class EmailSender(Protocol):
    # Returns SES's message id.
    async def send(self, message: EmailMessage) -> str: ...


class SesEmailSender:
    def __init__(self, client: SESV2Client, from_address: str, timeout_seconds: float) -> None:
        self._client = client
        self._from_address = from_address
        self._timeout_seconds = timeout_seconds

    @classmethod
    def from_settings(cls, settings: Settings) -> SesEmailSender:
        # Build once at worker start: creating a client blocks, and a config error should stop
        # start-up, not the first email.
        if settings.alert_email_from_address is None:
            raise ProviderConfigError("ALERT_EMAIL_FROM_ADDRESS is not set")
        timeout = settings.alert_email_timeout_seconds
        # One SDK attempt: the event's backoff owns retries. Each socket wait is half the total,
        # so the thread ends before asyncio.timeout gives up on it (a thread can't be cancelled).
        config = Config(
            connect_timeout=timeout / 2,
            read_timeout=timeout / 2,
            retries={"total_max_attempts": 1, "mode": "standard"},
        )
        client = boto3.Session().client("sesv2", region_name=settings.aws_region, config=config)
        return cls(client, settings.alert_email_from_address, timeout)

    async def send(self, message: EmailMessage) -> str:
        subject = _one_line(message.subject)
        if not message.bcc:
            raise EmailRefusedError("NoRecipients")
        if len(message.bcc) > MAX_RECIPIENTS:
            raise EmailRefusedError("TooManyRecipients")
        if not subject:
            raise EmailRefusedError("EmptySubject")
        try:
            async with asyncio.timeout(self._timeout_seconds):
                return await asyncio.to_thread(self._send, subject, message)
        except TimeoutError:
            logger.warning("ses send timed out")
            raise EmailRetryableError(_TIMEOUT_CODE) from None

    def _send(self, subject: str, message: EmailMessage) -> str:
        try:
            response = self._client.send_email(
                FromEmailAddress=self._from_address,
                Destination={"BccAddresses": list(message.bcc)},
                Content={
                    "Simple": {
                        "Subject": {"Data": subject, "Charset": _CHARSET},
                        "Body": {"Text": {"Data": message.text, "Charset": _CHARSET}},
                    }
                },
            )
        except ClientError as error:
            raise _classify(error) from None
        except (*MISSING_CREDENTIAL_ERRORS, *EXPIRED_CREDENTIAL_ERRORS):
            # Retryable, not a refusal: a role that is not assumed yet or a credential agent that
            # restarts is fixed without a deploy, and refusing would drop the alert for good.
            # Attempts stop at WORKER_EVENT_MAX_ATTEMPTS either way.
            logger.warning("ses send failed code=%s", _CREDENTIALS_CODE)
            raise EmailRetryableError(_CREDENTIALS_CODE) from None
        except BotoCoreError:
            # Connect failures and read timeouts: the message may or may not have been sent.
            logger.warning("ses send failed code=%s", _CONNECTION_CODE)
            raise EmailRetryableError(_CONNECTION_CODE) from None
        return response.get("MessageId", "")


def _one_line(subject: str) -> str:
    # str.split() splits on every Unicode line break and space, so no CR or LF (header injection)
    # survives.
    return " ".join(subject.split())


def _classify(error: ClientError) -> EmailError:
    # Log the SES code first: an AccessDenied (missing IAM permission) must not look like
    # throttling on the first staging deploy.
    code = error_code(error)
    logger.warning("ses send failed code=%s", code)
    # video_aws's classification: throttling and 5xx are retryable, a denied or rejected request
    # is not. _PASSING_CODES adds what SES needs.
    classified = classify_client_error(error, "SES send")
    if classified.retryable or code in _PASSING_CODES:
        return EmailRetryableError(code)
    return EmailRefusedError(code)
