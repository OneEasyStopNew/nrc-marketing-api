# The Pegasus video judge adapter (NRC-9): request, response parsing, errors, the version check and
# the cost estimate. Fakes of the AWS clients written from the evaluation's live calls (2 and 3 Dec
# 2026); no network and no real AWS response.

import io
import json
from decimal import Decimal
from typing import Any, cast

import pytest
from botocore.exceptions import (
    ClientError,
    ConnectTimeoutError,
    NoCredentialsError,
    ReadTimeoutError,
)

from app.services.providers.base import (
    ProviderConfigError,
    ProviderOutputError,
    ProviderRateLimitedError,
    ProviderRejectedError,
    ProviderUnavailableError,
)
from app.services.providers.pegasus import (
    CHARS_PER_TOKEN,
    MAX_REPLY_BYTES,
    MAX_REPLY_CHARS,
    PEGASUS_PRICES,
    PegasusVideoJudge,
    estimate_cost_usd,
)
from app.services.providers.video import (
    PEGASUS_1_5_MODEL_ID,
    SUPPORTED_BEDROCK_VIDEO_MODEL_IDS,
    CostKind,
    JudgePrompt,
    VideoLocation,
    VideoResponseLostError,
    VideoVersionChangedError,
)

VERSION = "3sL4kqtJlcpXroDTDmJ.rmSpXd3dIN.ZA"
VIDEO = VideoLocation(
    bucket="nrc-test-media",
    key="uploads/2026/12/0b1d2f6e-1111-4222-8333-444455556666.mp4",
    s3_version_id=VERSION,
    bucket_owner="123456789012",
)
PROMPT = JudgePrompt(
    system="SYSTEM TEXT", user="USER TEXT", rule_ids=("R-1",), max_output_tokens=4000
)
MAX_SECONDS = 90
MAX_MS = MAX_SECONDS * 1000
ANSWER = '{"results": []}'


def _client_error(code: str, status: int = 400) -> ClientError:
    response: Any = {
        "Error": {"Code": code, "Message": "secret request text"},
        "ResponseMetadata": {"HTTPStatusCode": status},
    }
    return ClientError(response, "Op")


class FakeS3:
    def __init__(self, version: str | None = VERSION, error: Exception | None = None) -> None:
        self.version = version
        self.error = error
        self.heads: list[dict[str, Any]] = []

    def head_object(self, **kwargs: Any) -> dict[str, Any]:
        self.heads.append(kwargs)
        if self.error is not None:
            raise self.error
        return {} if self.version is None else {"VersionId": self.version}


class FakeBedrock:
    def __init__(self, body: bytes | Exception | None = None) -> None:
        self.body: bytes | Exception = (
            json.dumps({"message": ANSWER, "finishReason": "stop"}).encode()
            if body is None
            else body
        )
        self.calls: list[dict[str, Any]] = []

    def invoke_model(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(kwargs)
        if isinstance(self.body, Exception):
            raise self.body
        return {"body": io.BytesIO(self.body)}


def _judge(
    bedrock: FakeBedrock, s3: FakeS3 | None = None, *, budget: float = 5.0
) -> PegasusVideoJudge:
    return PegasusVideoJudge(
        model_id=PEGASUS_1_5_MODEL_ID,
        bedrock_client=cast(Any, bedrock),
        s3_client=cast(Any, s3 or FakeS3()),
        max_output_tokens=3000,
        call_budget_seconds=budget,
        max_duration_ms=MAX_MS,
    )


async def test_the_request_and_the_reply_follow_the_verified_call() -> None:
    bedrock, s3 = FakeBedrock(), FakeS3()

    reply = await _judge(bedrock, s3).judge(VIDEO, PROMPT, duration_ms=10_000)

    [call] = bedrock.calls
    assert call["modelId"] == PEGASUS_1_5_MODEL_ID
    body = json.loads(call["body"])
    assert body == {
        "inputPrompt": "SYSTEM TEXT\n\nUSER TEXT",
        # The smaller of the prompt's cap and the setting's.
        "maxOutputTokens": 3000,
        "mediaSource": {"s3Location": {"uri": VIDEO.s3_uri, "bucketOwner": "123456789012"}},
        "temperature": 0,
    }
    assert reply.raw == ANSWER
    assert reply.stop_reason == "stop"
    assert reply.model_id == PEGASUS_1_5_MODEL_ID
    assert reply.attempts == 1
    assert reply.is_simulated is False
    assert s3.heads == [{"Bucket": "nrc-test-media", "Key": VIDEO.key}]


async def test_the_cost_is_a_decimal_marked_estimated() -> None:
    reply = await _judge(FakeBedrock()).judge(VIDEO, PROMPT, duration_ms=10_000)

    tokens = -(-len(ANSWER) // CHARS_PER_TOKEN)
    assert reply.estimated_output_tokens == tokens
    assert reply.cost_kind is CostKind.ESTIMATED
    assert isinstance(reply.cost_usd, Decimal)
    # 10 s at $0.00049 per second, plus the answer's tokens at $7.50 per million.
    assert reply.cost_usd == Decimal("0.0049") + Decimal(tokens) * Decimal("7.50") / 1_000_000


def test_every_supported_video_model_has_a_price() -> None:
    assert set(PEGASUS_PRICES) == SUPPORTED_BEDROCK_VIDEO_MODEL_IDS
    cost = estimate_cost_usd(PEGASUS_1_5_MODEL_ID, 1500, 100)
    assert cost == Decimal("0.00049") * Decimal("1.5") + Decimal("0.00075")


def test_the_estimate_before_the_call_prices_the_video_and_the_longest_answer() -> None:
    estimate = _judge(FakeBedrock()).estimate_cost_usd(duration_ms=60_000, max_output_tokens=4000)

    # 60 s at $0.00049 per second, plus 4000 answer tokens at $7.50 per million.
    assert estimate == Decimal("0.0294") + Decimal("0.03")


async def test_a_clip_at_the_duration_limit_is_judged_and_one_millisecond_over_is_not() -> None:
    bedrock = FakeBedrock()

    await _judge(bedrock).judge(VIDEO, PROMPT, duration_ms=MAX_MS)
    assert len(bedrock.calls) == 1

    with pytest.raises(ProviderRejectedError, match="longer than 90 seconds"):
        await _judge(bedrock).judge(VIDEO, PROMPT, duration_ms=MAX_MS + 1)
    assert len(bedrock.calls) == 1


@pytest.mark.parametrize("duration_ms", [0, -5])
async def test_a_clip_without_a_duration_is_refused_before_any_call(duration_ms: int) -> None:
    bedrock, s3 = FakeBedrock(), FakeS3()

    with pytest.raises(ProviderRejectedError, match="no duration"):
        await _judge(bedrock, s3).judge(VIDEO, PROMPT, duration_ms=duration_ms)

    assert bedrock.calls == []
    assert s3.heads == []


async def test_an_empty_prompt_is_refused_before_any_call() -> None:
    bedrock = FakeBedrock()
    empty = JudgePrompt(system="  ", user="x", rule_ids=("R-1",), max_output_tokens=100)

    with pytest.raises(ProviderRejectedError, match="prompt is empty"):
        await _judge(bedrock).judge(VIDEO, empty, duration_ms=1000)

    assert bedrock.calls == []


async def test_a_replaced_video_is_refused_before_the_paid_call() -> None:
    bedrock = FakeBedrock()

    with pytest.raises(VideoVersionChangedError, match="not the version"):
        await _judge(bedrock, FakeS3(version="another-version")).judge(
            VIDEO, PROMPT, duration_ms=1000
        )

    assert bedrock.calls == []


async def test_a_bucket_that_reports_no_version_fails_the_check() -> None:
    bedrock = FakeBedrock()

    with pytest.raises(VideoVersionChangedError, match="not the version"):
        await _judge(bedrock, FakeS3(version=None)).judge(VIDEO, PROMPT, duration_ms=1000)

    assert bedrock.calls == []


@pytest.mark.parametrize("code", ["404", "NoSuchKey", "NotFound"])
async def test_a_deleted_video_is_refused_before_the_paid_call(code: str) -> None:
    bedrock = FakeBedrock()
    s3 = FakeS3(error=_client_error(code, 404))

    with pytest.raises(VideoVersionChangedError, match="gone") as caught:
        await _judge(bedrock, s3).judge(VIDEO, PROMPT, duration_ms=1000)

    assert caught.value.retryable is False
    assert bedrock.calls == []


async def test_a_storage_outage_in_the_check_is_retryable_and_pays_nothing() -> None:
    bedrock = FakeBedrock()
    s3 = FakeS3(error=_client_error("SlowDown", 503))

    with pytest.raises(ProviderRateLimitedError, match="SlowDown"):
        await _judge(bedrock, s3).judge(VIDEO, PROMPT, duration_ms=1000)

    assert bedrock.calls == []


@pytest.mark.parametrize(
    "body",
    [
        b'{"message": null, "finishReason": "stop"}',
        b'{"finishReason": "stop"}',
        b'{"message": "ok", "finishReason": null}',
        b'{"message": 5}',
        b'{"message": "a", "message": "b"}',
        b'{"message": NaN}',
        b"not json",
        b"\xff\xfe",
        b"[]",
    ],
)
async def test_a_reply_that_is_not_the_documented_shape_is_a_provider_output_error(
    body: bytes,
) -> None:
    with pytest.raises(ProviderOutputError, match="video model reply") as caught:
        await _judge(FakeBedrock(body)).judge(VIDEO, PROMPT, duration_ms=1000)

    assert caught.value.retryable is False


async def test_an_oversize_reply_is_refused_not_read_whole() -> None:
    with pytest.raises(ProviderOutputError, match="too large"):
        await _judge(FakeBedrock(b"x" * (MAX_REPLY_BYTES + 10))).judge(
            VIDEO, PROMPT, duration_ms=1000
        )


async def test_a_message_at_the_length_limit_is_read_and_one_over_is_refused() -> None:
    at_limit = json.dumps({"message": "a" * MAX_REPLY_CHARS}).encode()
    over = json.dumps({"message": "a" * (MAX_REPLY_CHARS + 1)}).encode()

    reply = await _judge(FakeBedrock(at_limit)).judge(VIDEO, PROMPT, duration_ms=1000)
    assert len(reply.raw) == MAX_REPLY_CHARS

    with pytest.raises(ProviderOutputError, match="video model reply"):
        await _judge(FakeBedrock(over)).judge(VIDEO, PROMPT, duration_ms=1000)


async def test_extra_fields_in_the_reply_are_ignored() -> None:
    body = json.dumps({"message": ANSWER, "finishReason": "stop", "new_field": [1]}).encode()

    reply = await _judge(FakeBedrock(body)).judge(VIDEO, PROMPT, duration_ms=1000)

    assert reply.raw == ANSWER


async def test_a_missing_finish_reason_is_no_stop_reason() -> None:
    body = json.dumps({"message": ANSWER}).encode()

    reply = await _judge(FakeBedrock(body)).judge(VIDEO, PROMPT, duration_ms=1000)

    assert reply.stop_reason is None


@pytest.mark.parametrize(
    ("error", "expected", "retryable"),
    [
        (_client_error("ThrottlingException", 429), ProviderRateLimitedError, True),
        (_client_error("Whatever", 429), ProviderRateLimitedError, True),
        (_client_error("ModelTimeoutException", 408), ProviderUnavailableError, True),
        (_client_error("ServiceUnavailableException", 503), ProviderUnavailableError, True),
        (_client_error("Whatever", 500), ProviderUnavailableError, True),
        (_client_error("ValidationException", 400), ProviderRejectedError, False),
        (_client_error("AccessDeniedException", 403), ProviderConfigError, False),
        (_client_error("ResourceNotFoundException", 404), ProviderConfigError, False),
        (_client_error("ModelErrorException", 424), ProviderRejectedError, False),
        (ConnectTimeoutError(endpoint_url="https://x"), ProviderUnavailableError, True),
        (NoCredentialsError(), ProviderConfigError, False),
    ],
)
async def test_each_error_maps_to_retry_or_give_up(
    error: Exception, expected: type[Exception], retryable: bool
) -> None:
    bedrock = FakeBedrock(error)

    with pytest.raises(expected, match=r"failed \(|credentials|could not be reached") as caught:
        await _judge(bedrock).judge(VIDEO, PROMPT, duration_ms=1000)

    assert caught.value.retryable is retryable  # type: ignore[attr-defined]  # ProviderError
    # The provider's own text can echo the prompt: only the code is kept.
    assert "secret request text" not in str(caught.value)
    assert len(bedrock.calls) == 1


async def test_a_read_timeout_is_never_repeated_inside_the_call() -> None:
    bedrock = FakeBedrock(ReadTimeoutError(endpoint_url="https://x"))

    with pytest.raises(VideoResponseLostError, match="got no answer") as caught:
        await _judge(bedrock).judge(VIDEO, PROMPT, duration_ms=1000)

    # The service may have run and billed it: the job's retry policy decides, once.
    assert len(bedrock.calls) == 1
    assert caught.value.retryable is True
    assert caught.value.code == "PROVIDER_RESPONSE_LOST"


async def test_a_call_past_its_budget_is_a_lost_response_not_a_repeat() -> None:
    import time

    class Slow(FakeBedrock):
        def invoke_model(self, **kwargs: Any) -> dict[str, Any]:
            self.calls.append(kwargs)
            time.sleep(0.3)
            return {"body": io.BytesIO(self.body if isinstance(self.body, bytes) else b"")}

    bedrock = Slow()

    with pytest.raises(VideoResponseLostError, match="did not answer in time"):
        await _judge(bedrock, budget=0.05).judge(VIDEO, PROMPT, duration_ms=1000)

    assert len(bedrock.calls) == 1


def test_an_unsupported_model_is_a_config_error() -> None:
    with pytest.raises(ProviderConfigError, match="not a supported model"):
        PegasusVideoJudge(
            model_id="amazon.nova-pro-v1:0",
            bedrock_client=cast(Any, FakeBedrock()),
            s3_client=cast(Any, FakeS3()),
            max_output_tokens=100,
            call_budget_seconds=1,
            max_duration_ms=1000,
        )


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("bucket", "AB"),
        ("bucket", "Bad_Bucket"),
        ("key", ""),
        ("key", "/leading"),
        ("key", "has\nnewline"),
        ("key", "k" * 1025),
        ("s3_version_id", ""),
        ("s3_version_id", "bad\x00id"),
        ("bucket_owner", "1234"),
        ("bucket_owner", "12345678901a"),
    ],
)
def test_a_malformed_location_is_refused_when_it_is_built(field: str, value: str) -> None:
    fields = {
        "bucket": "nrc-test-media",
        "key": "uploads/a.mp4",
        "s3_version_id": "v1",
        "bucket_owner": "123456789012",
    }
    fields[field] = value

    with pytest.raises(ProviderRejectedError, match="video location"):
        VideoLocation(**fields)


def test_a_key_of_exactly_the_limit_is_accepted() -> None:
    location = VideoLocation("nrc-test-media", "k" * 1024, "v1", "123456789012")

    assert location.s3_uri == f"s3://nrc-test-media/{'k' * 1024}"
