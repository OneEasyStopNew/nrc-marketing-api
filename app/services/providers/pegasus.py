"""The TwelveLabs Pegasus 1.5 adapter for the video judge (NRC-9), through Bedrock InvokeModel.

Pegasus reads the video itself from its S3 location (verified by live calls on 2 and 3 Dec 2026:
the body below returned JSON text). It reports no token counts, so the cost is estimated here and
marked ESTIMATED. Runs only in workers; access comes from the default credential chain (the IAM
role on servers).

One call, never repeated by the adapter: after a read timeout or a dropped connection the service
may have run and billed the call, so the error is VideoResponseLostError and the job's retry
policy decides. A reply that fails verification is retried by app.services.video_judging, which
owns that loop.
"""

import asyncio
import json
import math
import time
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import TYPE_CHECKING, Any, Final

from pydantic import BaseModel, ConfigDict, Field

if TYPE_CHECKING:
    from mypy_boto3_bedrock_runtime import BedrockRuntimeClient
    from mypy_boto3_s3 import S3Client

from app.core.config import Settings
from app.services.providers.base import (
    ProviderConfigError,
    ProviderOutputError,
    ProviderRejectedError,
)
from app.services.providers.video import (
    PEGASUS_1_5_MODEL_ID,
    SUPPORTED_BEDROCK_VIDEO_MODEL_IDS,
    CostKind,
    JudgePrompt,
    VideoJudgeReply,
    VideoLocation,
    VideoResponseLostError,
)
from app.services.providers.video_aws import (
    build_client,
    call_aws,
    confirm_pinned_version,
    load_strict_json,
    validated,
)

# The answer is read through this cap: the model's own output cap (8,000 tokens) is far below it.
MAX_REPLY_BYTES: Final = 1_048_576
MAX_REPLY_CHARS: Final = 200_000
# One token is about this many characters of JSON text (the evaluation's figure): the answer's
# length in tokens is an estimate because Pegasus reports none.
CHARS_PER_TOKEN: Final = 3
_MS_PER_SECOND: Final = Decimal(1000)
_TOKENS_PER_PRICE_UNIT: Final = Decimal(1_000_000)
_MAX_CONNECT_TIMEOUT_SECONDS: Final = 10


@dataclass(frozen=True, slots=True)
class ModelPrice:
    video_usd_per_second: Decimal
    output_usd_per_million_tokens: Decimal


# On-demand, us-east-1, from the AWS price list files read on 2 Dec 2026
# (scripts/data/video_eval_prices.json): $0.00049 per input video second and $7.50 per million
# output tokens. Re-check before relying on it for a budget. Keyed by model id; every id in
# SUPPORTED_BEDROCK_VIDEO_MODEL_IDS has an entry (a test checks it).
PEGASUS_PRICES: Final[Mapping[str, ModelPrice]] = {
    PEGASUS_1_5_MODEL_ID: ModelPrice(Decimal("0.00049"), Decimal("7.50")),
}


def estimate_cost_usd(model_id: str, duration_ms: int, output_tokens: int) -> Decimal:
    """Video seconds times the per-second price, plus the output tokens at their price."""
    price = PEGASUS_PRICES[model_id]
    seconds = Decimal(duration_ms) / _MS_PER_SECOND
    return (
        seconds * price.video_usd_per_second
        + Decimal(output_tokens) * price.output_usd_per_million_tokens / _TOKENS_PER_PRICE_UNIT
    )


class _PegasusResponse(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True)
    message: str = Field(max_length=MAX_REPLY_CHARS)
    # Absent when the service gives no reason; an explicit null is refused.
    finishReason: str = Field(default="", max_length=64)


class PegasusVideoJudge:
    is_simulated = False

    def __init__(
        self,
        *,
        model_id: str,
        bedrock_client: BedrockRuntimeClient,
        s3_client: S3Client,
        max_output_tokens: int,
        call_budget_seconds: float,
        max_duration_ms: int,
    ) -> None:
        if model_id not in SUPPORTED_BEDROCK_VIDEO_MODEL_IDS or model_id not in PEGASUS_PRICES:
            raise ProviderConfigError(f"Video model {model_id} is not a supported model")
        self.model_id = model_id
        self._bedrock = bedrock_client
        self._s3 = s3_client
        self._max_output_tokens = max_output_tokens
        self._call_budget_seconds = call_budget_seconds
        self._max_duration_ms = max_duration_ms

    @classmethod
    def from_settings(cls, settings: Settings) -> PegasusVideoJudge:
        model_id = settings.bedrock_video_model_id
        if not model_id:
            raise ProviderConfigError("The video judge is not configured; missing model id")
        timeout = settings.video_model_timeout_seconds
        return cls(
            model_id=model_id,
            bedrock_client=build_client(
                "bedrock-runtime",
                settings,
                connect_timeout=min(timeout, _MAX_CONNECT_TIMEOUT_SECONDS),
                read_timeout=timeout,
            ),
            s3_client=build_client(
                "s3",
                settings,
                connect_timeout=settings.s3_connect_timeout_seconds,
                read_timeout=settings.s3_read_timeout_seconds,
            ),
            max_output_tokens=settings.video_model_max_output_tokens,
            call_budget_seconds=timeout,
            # The clip the upload limits accept: no other maximum is known for the model.
            max_duration_ms=settings.upload_video_max_seconds * int(_MS_PER_SECOND),
        )

    def __repr__(self) -> str:
        return f"PegasusVideoJudge(model_id={self.model_id!r})"

    def estimate_cost_usd(self, *, duration_ms: int, max_output_tokens: int) -> Decimal:
        return estimate_cost_usd(self.model_id, duration_ms, max_output_tokens)

    async def judge(
        self, video: VideoLocation, prompt: JudgePrompt, *, duration_ms: int
    ) -> VideoJudgeReply:
        # Everything that can be checked for free is checked before the first paid call.
        self._check_inputs(prompt, duration_ms)
        await asyncio.to_thread(confirm_pinned_version, self._s3, video)
        started = time.monotonic()
        try:
            # The thread can't be stopped: a call past the budget finishes unseen, and the job
            # retries later (never inside this call).
            async with asyncio.timeout(self._call_budget_seconds):
                reply = await asyncio.to_thread(self._invoke, video, prompt)
        except TimeoutError:
            raise VideoResponseLostError(
                f"Video model {self.model_id} did not answer in time"
            ) from None
        tokens = math.ceil(len(reply.message) / CHARS_PER_TOKEN)
        return VideoJudgeReply(
            raw=reply.message,
            stop_reason=reply.finishReason or None,
            model_id=self.model_id,
            attempts=1,
            latency_ms=round((time.monotonic() - started) * int(_MS_PER_SECOND)),
            cost_usd=estimate_cost_usd(self.model_id, duration_ms, tokens),
            cost_kind=CostKind.ESTIMATED,
            estimated_output_tokens=tokens,
            is_simulated=False,
        )

    def _check_inputs(self, prompt: JudgePrompt, duration_ms: int) -> None:
        if isinstance(duration_ms, bool) or not 0 < duration_ms <= self._max_duration_ms:
            raise ProviderRejectedError(
                f"The video is longer than {self._max_duration_ms // int(_MS_PER_SECOND)} "
                "seconds, or has no duration"
            )
        if not prompt.user.strip() or not prompt.system.strip() or prompt.max_output_tokens < 1:
            raise ProviderRejectedError("The video judge prompt is empty")

    def _invoke(self, video: VideoLocation, prompt: JudgePrompt) -> _PegasusResponse:
        # Runs in a worker thread. Pegasus has no system field: the instructions come first.
        body = {
            "inputPrompt": f"{prompt.system}\n\n{prompt.user}",
            "maxOutputTokens": min(prompt.max_output_tokens, self._max_output_tokens),
            "mediaSource": {"s3Location": {"uri": video.s3_uri, "bucketOwner": video.bucket_owner}},
            "temperature": 0,
        }
        label = f"Video model {self.model_id}"
        response = call_aws(
            self._bedrock.invoke_model,
            label,
            may_be_billed=True,
            modelId=self.model_id,
            body=json.dumps(body),
            contentType="application/json",
            accept="application/json",
        )
        stream = _ReplyStream.from_response(response)
        data = call_aws(stream.read, label, may_be_billed=True)
        if len(data) > MAX_REPLY_BYTES:
            raise ProviderOutputError("The video model's reply is too large")
        return validated(
            _PegasusResponse, load_strict_json(data, "video model reply"), "video model reply"
        )


class _ReplyStream:
    # The response body, read through the byte cap.
    def __init__(self, body: Any) -> None:
        self._body = body

    @classmethod
    def from_response(cls, response: object) -> _ReplyStream:
        body = response.get("body") if isinstance(response, Mapping) else None
        if body is None or not callable(getattr(body, "read", None)):
            raise ProviderOutputError("The video model's reply has no body")
        return cls(body)

    def read(self) -> bytes:
        try:
            data = self._body.read(MAX_REPLY_BYTES + 1)
        finally:
            close = getattr(self._body, "close", None)
            if callable(close):
                close()
        if not isinstance(data, bytes):
            raise ProviderOutputError("The video model's reply is not bytes")
        return data
