"""Per-check spend cap for policy validation (NRC-26, Prabhu's go-live caps of 10 Dec 2026).

Before every live model call (text judge, its fallback, the suggestion step, the image judge) and
every OCR page, the worst case is priced: the prompt's input tokens, estimated from its size,
plus the call's whole output allowance, at that model's list price. A call above
VALIDATION_MAX_COST_USD_PER_CHECK, or with a model that has no price here, is never made: it
raises ValidationCostLimitError and the run is stored needing review (never PASS). After a call
the cost from the reported usage (or the estimate, when none is reported) goes to the job's
SpendRecorder, which writes a validation_spend row.

Simulated judges and OCR are never wrapped: they cost nothing and are never capped. No boto3
here, so the API process may import the price table.
"""

import logging
import math
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from decimal import ROUND_CEILING, Decimal
from types import MappingProxyType
from typing import Final

from app.models.enums import ValidationSpendPurpose
from app.services.providers.base import (
    ProviderError,
    ProviderOutputError,
    ProviderUnavailableError,
)
from app.services.providers.ocr import OcrProvider, OcrResult
from app.services.providers.text_judge import (
    CLAUDE_HAIKU_5_5_MODEL_ID,
    CLAUDE_SONNET_4_6_MODEL_ID,
    CLAUDE_SONNET_5_5_MODEL_ID,
    GPT_OSS_120B_MODEL_ID,
    MISTRAL_LARGE_3_MODEL_ID,
    NOVA_LITE_MODEL_ID,
    NOVA_PRO_MODEL_ID,
    FallbackTextJudge,
    JudgeReply,
    JudgeRequest,
    TextJudge,
)
from app.services.spend import usd_micros

logger = logging.getLogger(__name__)

TEXTRACT_MODEL_ID: Final = "textract"
# Tokens per UTF-8 byte of prompt, rounded up. English runs near 4 characters a token, so a
# third of the bytes overestimates it; accented and CJK text (2-3 bytes a character) stays near
# its real count. Plus a fixed allowance for the message framing.
_BYTES_PER_TOKEN: Final = 3
_FRAMING_TOKENS: Final = 50
# Claude scales an image to about 1.15 megapixels, at most about 1,600 tokens (Anthropic vision
# docs, Dec 2026). Others publish no cap we found: priced at a cautious 10,000.
CLAUDE_IMAGE_TOKENS: Final = 1_600
UNKNOWN_IMAGE_TOKENS: Final = 10_000


@dataclass(frozen=True, slots=True)
class TokenPrice:
    # USD per million tokens, which is also micro-USD per token.
    input_usd_per_mtok: Decimal
    output_usd_per_mtok: Decimal
    # The most input tokens one image adds to a call.
    image_tokens: int = UNKNOWN_IMAGE_TOKENS


# On-demand list prices, us-east-1. Every model in SUPPORTED_BEDROCK_JUDGE_MODEL_IDS has one
# (tests/test_validation_cost.py); a model without one is refused, never called unpriced.
MODEL_PRICES: Final[Mapping[str, TokenPrice]] = MappingProxyType(
    {
        # Mistral list price, $0.50/$1.50 (mistral.ai/pricing, Dec 2026); Bedrock bills it at
        # list per Prabhu's Cost Explorer check of 10 Dec 2026.
        MISTRAL_LARGE_3_MODEL_ID: TokenPrice(Decimal("0.50"), Decimal("1.50")),
        # Anthropic list $3/$15 (claude.com/pricing, Nov 2026) plus Bedrock's 10% premium on
        # regional (us.) inference profiles for Claude 4.5 and later: $3.30/$16.50.
        CLAUDE_SONNET_4_6_MODEL_ID: TokenPrice(
            Decimal("3.30"), Decimal("16.50"), CLAUDE_IMAGE_TOKENS
        ),
        # Anthropic list $2/$10 and $0.10/$0.50 (Nov 2026), plus the same 10% us. premium.
        CLAUDE_SONNET_5_5_MODEL_ID: TokenPrice(
            Decimal("2.20"), Decimal("11.00"), CLAUDE_IMAGE_TOKENS
        ),
        CLAUDE_HAIKU_5_5_MODEL_ID: TokenPrice(
            Decimal("0.11"), Decimal("0.55"), CLAUDE_IMAGE_TOKENS
        ),
        # AWS Bedrock pricing page, Amazon Nova and OpenAI open-weight models (Dec 2026).
        NOVA_LITE_MODEL_ID: TokenPrice(Decimal("0.06"), Decimal("0.24")),
        NOVA_PRO_MODEL_ID: TokenPrice(Decimal("0.80"), Decimal("3.20")),
        GPT_OSS_120B_MODEL_ID: TokenPrice(Decimal("0.15"), Decimal("0.60")),
    }
)
# Amazon Textract DetectDocumentText, first million pages a month: $1.50 per 1,000 pages (AWS
# Textract pricing, Dec 2026). Prabhu's bill shows about $0.0008; the list price is the cap's.
TEXTRACT_USD_PER_PAGE: Final = Decimal("0.0015")
# One synchronous DetectDocumentText call reads one page (an image is one page).
_PAGES_PER_IMAGE: Final = 1


class ValidationCostLimitError(ProviderError):
    # The call was not made: its worst case is above the per-check cap, or it has no price.
    code = "VALIDATION_COST_LIMIT"
    retryable = False


@dataclass(frozen=True, slots=True)
class SpendEntry:
    # One paid call, as a validation_spend row records it (the worker adds tenant and job).
    purpose: ValidationSpendPurpose
    model_id: str
    estimate_usd_micros: int
    cost_usd_micros: int
    usage_reported: bool
    input_tokens: int | None = None
    output_tokens: int | None = None
    pages: int | None = None


SpendRecorder = Callable[[SpendEntry], Awaitable[None]]


def input_tokens_estimate(request: JudgeRequest, price: TokenPrice) -> int:
    size = len(request.system.encode()) + len(request.user.encode())
    tokens = math.ceil(size / _BYTES_PER_TOKEN) + _FRAMING_TOKENS
    return tokens + (price.image_tokens if request.image is not None else 0)


def tokens_usd_micros(price: TokenPrice, input_tokens: int, output_tokens: int) -> int:
    micros = input_tokens * price.input_usd_per_mtok + output_tokens * price.output_usd_per_mtok
    return int(micros.to_integral_value(rounding=ROUND_CEILING))


def estimate_usd_micros(model_id: str, request: JudgeRequest) -> int | None:
    """The worst-case cost of one call, or None when the model has no price."""
    price = MODEL_PRICES.get(model_id)
    if price is None:
        return None
    return tokens_usd_micros(
        price, input_tokens_estimate(request, price), request.max_output_tokens
    )


def ocr_estimate_usd_micros() -> int:
    return usd_micros(TEXTRACT_USD_PER_PAGE * _PAGES_PER_IMAGE)


class CostCappedJudge:
    """One live model behind the per-check cap: priced before the call, recorded after."""

    is_simulated = False

    def __init__(self, inner: TextJudge, cap_usd_micros: int, record: SpendRecorder) -> None:
        self.inner = inner
        self._cap = cap_usd_micros
        self._record = record

    @property
    def model_id(self) -> str:
        return self.inner.model_id

    def __repr__(self) -> str:
        return f"CostCappedJudge({self.inner!r}, cap_usd_micros={self._cap})"

    async def judge(self, request: JudgeRequest) -> JudgeReply:
        estimate = estimate_usd_micros(self.model_id, request)
        if estimate is None or estimate > self._cap:
            # Ids and amounts only: never the prompt.
            logger.warning(
                "validation call refused model=%s purpose=%s estimate_usd_micros=%s cap=%s",
                self.model_id,
                request.purpose,
                estimate,
                self._cap,
            )
            raise ValidationCostLimitError(
                f"The {request.purpose} call to {self.model_id} is above the per-check cost cap"
                if estimate is not None
                else f"No price is known for {self.model_id}, so its cost can't be capped"
            )
        purpose = ValidationSpendPurpose(request.purpose)
        try:
            reply = await self.inner.judge(request)
        except ProviderUnavailableError, ProviderOutputError:
            # A timeout or an unreadable answer may still be billed: count the worst case.
            await self._record(SpendEntry(purpose, self.model_id, estimate, estimate, False))
            raise
        await self._record(_entry(purpose, reply, estimate))
        return reply


def _entry(purpose: ValidationSpendPurpose, reply: JudgeReply, estimate: int) -> SpendEntry:
    # The reply names the model that answered, so a fallback's call is priced at its own rate.
    price = MODEL_PRICES.get(reply.model_id)
    if price is None or reply.input_tokens is None or reply.output_tokens is None:
        return SpendEntry(purpose, reply.model_id, estimate, estimate, False)
    cost = tokens_usd_micros(price, reply.input_tokens, reply.output_tokens)
    return SpendEntry(
        purpose,
        reply.model_id,
        estimate,
        cost,
        True,
        input_tokens=reply.input_tokens,
        output_tokens=reply.output_tokens,
    )


class CostCappedOcr:
    """Live OCR behind the per-check cap: one page priced before the read, recorded after."""

    is_simulated = False

    def __init__(self, inner: OcrProvider, cap_usd_micros: int, record: SpendRecorder) -> None:
        self.inner = inner
        self.engine_version = inner.engine_version
        self._cap = cap_usd_micros
        self._record = record

    def __repr__(self) -> str:
        return f"CostCappedOcr({self.inner!r}, cap_usd_micros={self._cap})"

    async def read(self, image: bytes) -> OcrResult:
        estimate = ocr_estimate_usd_micros()
        if estimate > self._cap:
            logger.warning(
                "validation OCR refused estimate_usd_micros=%s cap=%s", estimate, self._cap
            )
            raise ValidationCostLimitError("The OCR page is above the per-check cost cap")
        try:
            result = await self.inner.read(image)
        except ProviderUnavailableError, ProviderOutputError:
            await self._record(_ocr_entry(estimate, _PAGES_PER_IMAGE, reported=False))
            raise
        await self._record(_ocr_entry(estimate, result.pages, reported=True))
        return result


def _ocr_entry(estimate: int, pages: int, *, reported: bool) -> SpendEntry:
    return SpendEntry(
        ValidationSpendPurpose.OCR,
        TEXTRACT_MODEL_ID,
        estimate,
        usd_micros(TEXTRACT_USD_PER_PAGE * pages),
        reported,
        pages=pages,
    )


def capped_judge(
    judge: TextJudge | None, cap_usd_micros: int, record: SpendRecorder
) -> TextJudge | None:
    """The judge with every live model behind the cap (a fallback's model at its own price).
    A simulated judge, or none, is returned as it is."""
    if judge is None or judge.is_simulated:
        return judge
    if isinstance(judge, FallbackTextJudge):
        return FallbackTextJudge(
            CostCappedJudge(judge.primary, cap_usd_micros, record),
            CostCappedJudge(judge.fallback, cap_usd_micros, record),
        )
    return CostCappedJudge(judge, cap_usd_micros, record)


def capped_ocr(
    ocr: OcrProvider | None, cap_usd_micros: int, record: SpendRecorder
) -> OcrProvider | None:
    if ocr is None or ocr.is_simulated:
        return ocr
    return CostCappedOcr(ocr, cap_usd_micros, record)
