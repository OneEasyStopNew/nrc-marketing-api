import logging
import time
from typing import TYPE_CHECKING, Any, cast

import boto3
import pytest
from botocore.config import Config
from botocore.exceptions import (
    ConnectTimeoutError,
    EndpointConnectionError,
    NoCredentialsError,
    ReadTimeoutError,
)
from botocore.stub import Stubber

from app.core.config import Settings
from app.core.email_address import normalize_email_address
from app.services.providers.base import ProviderConfigError
from app.services.providers.ses_email import (
    MAX_RECIPIENTS,
    EmailMessage,
    EmailRefusedError,
    EmailRetryableError,
    SesEmailSender,
)

if TYPE_CHECKING:
    from mypy_boto3_sesv2 import SESV2Client

FROM = "alerts@example.org"
TIMEOUT = 5.0
# What SES puts in the message of a refusal: an address that must never reach an error or a log.
LEAKED = "patient.name@example.net"
# Written as code points so the source holds no invisible or look-alike characters.
LINE_SEPARATOR = chr(0x2028)
KELVIN_SIGN = chr(0x212A)


def _real_client() -> SESV2Client:
    # Dummy values: the stubber answers before any request leaves the process.
    return boto3.client(
        "sesv2",
        region_name="us-east-1",
        aws_access_key_id="test",
        aws_secret_access_key="test",  # noqa: S106
        config=Config(retries={"total_max_attempts": 1}),
    )


def _message(count: int = 2, subject: str = "Ad rejected", text: str = "Body ü é") -> EmailMessage:
    return EmailMessage(
        subject=subject,
        text=text,
        bcc=tuple(f"user{index}@example.com" for index in range(count)),
    )


class _FailingClient:
    # A client whose call raises (or blocks), for errors a stubber can't produce.

    def __init__(self, error: Exception | None = None, delay: float = 0.0) -> None:
        self._error = error
        self._delay = delay
        self.calls = 0

    def send_email(self, **_: Any) -> dict[str, str]:
        self.calls += 1
        time.sleep(self._delay)
        if self._error is not None:
            raise self._error
        return {"MessageId": "late"}


def _sender(client: object, timeout: float = TIMEOUT) -> SesEmailSender:
    return SesEmailSender(cast("SESV2Client", client), FROM, timeout)


async def test_accepted_sends_one_request_with_bcc_only_and_a_text_body() -> None:
    client = _real_client()
    message = _message(count=3, subject="Ad rejected", text="Meta says: reason ü")
    with Stubber(client) as stubber:
        stubber.add_response(
            "send_email",
            {"MessageId": "ses-id-1"},
            {
                "FromEmailAddress": FROM,
                "Destination": {"BccAddresses": list(message.bcc)},
                "Content": {
                    "Simple": {
                        "Subject": {"Data": "Ad rejected", "Charset": "UTF-8"},
                        "Body": {"Text": {"Data": "Meta says: reason ü", "Charset": "UTF-8"}},
                    }
                },
            },
        )
        assert await _sender(client).send(message) == "ses-id-1"
        stubber.assert_no_pending_responses()


@pytest.mark.parametrize("code", ["Throttling", "TooManyRequestsException"])
async def test_throttling_is_retryable(code: str) -> None:
    client = _real_client()
    with Stubber(client) as stubber:
        stubber.add_client_error("send_email", code, "slow down", http_status_code=400)
        with pytest.raises(EmailRetryableError, match=code) as raised:
            await _sender(client).send(_message())
    assert raised.value.retryable is True
    assert raised.value.ses_code == code


@pytest.mark.parametrize("code", ["ExpiredToken", "ExpiredTokenException"])
async def test_an_expired_role_token_is_retryable(code: str) -> None:
    # The role's credentials refresh by themselves; refusing would drop the alert for good.
    client = _real_client()
    with Stubber(client) as stubber:
        stubber.add_client_error("send_email", code, "expired", http_status_code=403)
        with pytest.raises(EmailRetryableError, match=code):
            await _sender(client).send(_message())


@pytest.mark.parametrize("code", ["LimitExceededException", "SendingPausedException"])
async def test_ses_quota_and_pause_are_retryable(code: str) -> None:
    client = _real_client()
    with Stubber(client) as stubber:
        stubber.add_client_error("send_email", code, "quota", http_status_code=400)
        with pytest.raises(EmailRetryableError, match=code):
            await _sender(client).send(_message())


async def test_a_5xx_is_retryable() -> None:
    client = _real_client()
    with Stubber(client) as stubber:
        stubber.add_client_error("send_email", "InternalFailure", "oops", http_status_code=500)
        with pytest.raises(EmailRetryableError, match="InternalFailure"):
            await _sender(client).send(_message())


@pytest.mark.parametrize(
    "code",
    [
        "MessageRejected",
        "MailFromDomainNotVerifiedException",
        "AccessDeniedException",
        "AccountSuspendedException",
        "BadRequestException",
    ],
)
async def test_a_definite_refusal_is_not_retryable_and_never_echoes_ses_text(
    code: str, caplog: pytest.LogCaptureFixture
) -> None:
    client = _real_client()
    with Stubber(client) as stubber, caplog.at_level(logging.DEBUG):
        stubber.add_client_error(
            "send_email",
            code,
            f"Email address is not verified: {LEAKED}",
            http_status_code=400,
        )
        with pytest.raises(EmailRefusedError, match=code) as raised:
            await _sender(client).send(_message(subject="Secret subject", text="Secret body"))
    assert raised.value.retryable is False
    # The SES address, the subject and the body appear in no error and no log line.
    shown = repr(raised.value) + str(raised.value) + caplog.text
    for secret in (LEAKED, "user0@example.com", "Secret subject", "Secret body"):
        assert secret not in shown
    assert f"code={code}" in caplog.text
    assert raised.value.__cause__ is None
    assert raised.value.__suppress_context__


async def test_a_call_past_the_timeout_is_retryable(caplog: pytest.LogCaptureFixture) -> None:
    slow = _FailingClient(delay=0.5)
    with caplog.at_level(logging.WARNING), pytest.raises(EmailRetryableError, match="Timeout"):
        await _sender(slow, timeout=0.05).send(_message())
    assert slow.calls == 1


@pytest.mark.parametrize(
    "error",
    [
        EndpointConnectionError(endpoint_url="https://email.example.invalid"),
        ConnectTimeoutError(endpoint_url="https://email.example.invalid"),
        ReadTimeoutError(endpoint_url="https://email.example.invalid"),
    ],
)
async def test_connection_errors_are_retryable(error: Exception) -> None:
    failing = _FailingClient(error)
    with pytest.raises(EmailRetryableError, match="Connection"):
        await _sender(failing).send(_message())
    assert failing.calls == 1


async def test_missing_credentials_are_retryable_configuration_trouble() -> None:
    with pytest.raises(EmailRetryableError, match="Credentials"):
        await _sender(_FailingClient(NoCredentialsError())).send(_message())


@pytest.mark.parametrize(
    ("count", "allowed"),
    [(0, False), (1, True), (MAX_RECIPIENTS, True), (MAX_RECIPIENTS + 1, False)],
)
async def test_recipient_count_is_bounded_before_any_call(count: int, allowed: bool) -> None:
    client = _real_client()
    with Stubber(client) as stubber:
        if allowed:
            stubber.add_response("send_email", {"MessageId": "ok"})
            assert await _sender(client).send(_message(count=count)) == "ok"
        else:
            # No response is queued: a call would raise from the stubber instead.
            with pytest.raises(EmailRefusedError, match="Recipients"):
                await _sender(client).send(_message(count=count))
        stubber.assert_no_pending_responses()


async def test_a_subject_with_line_breaks_is_sent_on_one_line() -> None:
    client = _real_client()
    with Stubber(client) as stubber:
        stubber.add_response(
            "send_email",
            {"MessageId": "ok"},
            {
                "FromEmailAddress": FROM,
                "Destination": {"BccAddresses": ["user0@example.com"]},
                "Content": {
                    "Simple": {
                        "Subject": {"Data": "Ad rejected Bcc: x@example.com", "Charset": "UTF-8"},
                        "Body": {"Text": {"Data": "b", "Charset": "UTF-8"}},
                    }
                },
            },
        )
        subject = f"Ad\r\nrejected{LINE_SEPARATOR} Bcc:\tx@example.com\n"
        await _sender(client).send(_message(count=1, subject=subject, text="b"))
        stubber.assert_no_pending_responses()


async def test_a_blank_subject_is_refused() -> None:
    with pytest.raises(EmailRefusedError, match="EmptySubject"):
        await _sender(_FailingClient()).send(_message(subject=" \r\n "))


def _live_settings(**overrides: Any) -> Settings:
    base: dict[str, Any] = {
        "database_url": "postgresql+asyncpg://u:p@localhost/db",
        "cognito_region": "ap-south-1",
        "cognito_user_pool_id": "ap-south-1_TESTPOOL",
        "cognito_client_ids": ("c",),
        "required_scope": "marketing/api",
        "alert_email_mode": "live",
        "alert_email_from_address": FROM,
        "web_app_url": "https://app.example.org",
    }
    return Settings(_env_file=None, **{**base, **overrides})


def test_from_settings_builds_a_client_with_one_attempt_and_the_settings_timeout() -> None:
    sender = SesEmailSender.from_settings(_live_settings(alert_email_timeout_seconds=8))
    # Private fields read on purpose: the sender is built from settings, not from a fake client.
    config = vars(sender._client.meta.config)
    assert config["retries"] == {"total_max_attempts": 1, "mode": "standard"}
    assert (config["connect_timeout"], config["read_timeout"]) == (4, 4)
    assert sender._timeout_seconds == 8
    assert sender._from_address == FROM


def test_from_settings_without_a_from_address_is_a_config_error() -> None:
    settings = _live_settings(alert_email_mode="off", alert_email_from_address=None)
    with pytest.raises(ProviderConfigError, match="ALERT_EMAIL_FROM_ADDRESS"):
        SesEmailSender.from_settings(settings)


@pytest.mark.parametrize(
    "bad",
    [
        "",
        "no-at-sign",
        "a@b",
        "Name <a@example.org>",
        '"a b"@example.org',
        "a@example.org\r\nBcc: x@example.org",
        "a@example.org\n",
        "a b@example.org",
        "a,b@example.org",
        "a@example.org,b@example.org",
        "ü@example.org",
        "a@exämple.org",
        ".a@example.org",
        "a..b@example.org",
        "a@-example.org",
        # str.lower() would turn the Kelvin sign into an ASCII "k".
        KELVIN_SIGN + "@example.org",
        "a@example.org" + "x" * 250,
    ],
)
def test_a_bad_address_is_refused_without_echoing_it(bad: str) -> None:
    with pytest.raises(ValueError, match="email address") as raised:
        normalize_email_address(bad)
    if bad:
        assert bad not in str(raised.value)


def test_an_address_is_lower_cased() -> None:
    assert normalize_email_address("Ops.Team+nrc@Example.ORG") == "ops.team+nrc@example.org"


def test_an_address_of_254_characters_is_accepted_and_255_is_not() -> None:
    local = "a" * 64
    domain = ".".join(["d" * 63, "d" * 63, "d" * 61])
    assert len(f"{local}@{domain}") == 254
    assert normalize_email_address(f"{local}@{domain}") == f"{local}@{domain}"
    with pytest.raises(ValueError, match="at most 254"):
        normalize_email_address(f"{local}@{domain}d")
