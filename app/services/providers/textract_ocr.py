"""The Amazon Textract adapter for OCR (NRC-8). Runs only in workers.

Access comes from the default credential chain (the IAM role on servers). The client makes one
attempt: the job's backoff owns retries, and retries at both layers would multiply calls under
throttling. Errors carry the error code only, never botocore's text, which can echo the request.
"""

import asyncio
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, Final

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

if TYPE_CHECKING:
    from mypy_boto3_textract import TextractClient

from app.core.config import Settings
from app.services.providers.aws_errors import (
    EXPIRED_CREDENTIAL_ERRORS,
    MISSING_CREDENTIAL_ERRORS,
    is_transient_credential_error,
)
from app.services.providers.base import (
    ProviderConfigError,
    ProviderError,
    ProviderRateLimitedError,
    ProviderRejectedError,
    ProviderUnavailableError,
)
from app.services.providers.ocr import TEXTRACT_ENGINE_VERSION, OcrResult, parse_textract

_THROTTLED_CODES: Final = frozenset(
    {"ThrottlingException", "ProvisionedThroughputExceededException", "LimitExceededException"}
)
_UNAVAILABLE_CODES: Final = frozenset(
    {"InternalServerError", "ServiceUnavailableException", "RequestTimeoutException"}
)
_CONFIG_CODES: Final = frozenset(
    {"AccessDeniedException", "UnrecognizedClientException", "InvalidSignatureException"}
)
# The image itself can't be read; another try gives the same answer.
_REJECTED_CODES: Final = frozenset(
    {
        "InvalidParameterException",
        "BadDocumentException",
        "UnsupportedDocumentException",
        "DocumentTooLargeException",
        "InvalidS3ObjectException",
    }
)
_TOO_MANY_REQUESTS_STATUS: Final = 429
_SERVER_ERROR_STATUS: Final = 500


class TextractOcr:
    is_simulated = False
    engine_version = TEXTRACT_ENGINE_VERSION

    def __init__(self, *, client: TextractClient, call_budget_seconds: float) -> None:
        self._client = client
        self._call_budget_seconds = call_budget_seconds

    @classmethod
    def from_settings(cls, settings: Settings) -> TextractOcr:
        config = Config(
            connect_timeout=settings.ocr_timeout_seconds,
            read_timeout=settings.ocr_timeout_seconds,
            # One attempt: the job retries throttling and timeouts with its own backoff.
            retries={"total_max_attempts": 1, "mode": "standard"},
        )
        client = boto3.Session().client("textract", region_name=settings.aws_region, config=config)
        return cls(client=client, call_budget_seconds=settings.ocr_timeout_seconds)

    def __repr__(self) -> str:
        return "TextractOcr()"

    async def read(self, image: bytes) -> OcrResult:
        try:
            async with asyncio.timeout(self._call_budget_seconds):
                response = await asyncio.to_thread(self._detect, image)
        except TimeoutError:
            raise ProviderUnavailableError("The OCR service did not answer in time") from None
        return parse_textract(response)

    def _detect(self, image: bytes) -> Mapping[str, Any]:
        # Errors carry the error code only: botocore's own text can echo the request.
        try:
            response: Mapping[str, Any] = self._client.detect_document_text(
                Document={"Bytes": image}
            )
            return response
        except ClientError as error:
            raise _classify(error) from None
        except MISSING_CREDENTIAL_ERRORS:
            raise ProviderConfigError("OCR: AWS credentials or region missing") from None
        except EXPIRED_CREDENTIAL_ERRORS as error:
            if is_transient_credential_error(error):
                raise ProviderUnavailableError(
                    "OCR: AWS credentials temporarily unavailable"
                ) from None
            raise ProviderConfigError("OCR: AWS credentials missing or expired") from None
        except BotoCoreError:
            raise ProviderUnavailableError("The OCR service could not be reached") from None


def _classify(error: ClientError) -> ProviderError:
    code = str(error.response.get("Error", {}).get("Code", "Unknown"))
    status = int(error.response.get("ResponseMetadata", {}).get("HTTPStatusCode", 0))
    message = f"The OCR service failed ({code})"
    if code in _THROTTLED_CODES or status == _TOO_MANY_REQUESTS_STATUS:
        return ProviderRateLimitedError(message)
    if code in _UNAVAILABLE_CODES or status >= _SERVER_ERROR_STATUS:
        return ProviderUnavailableError(message)
    if code in _CONFIG_CODES:
        return ProviderConfigError(message)
    if code in _REJECTED_CODES:
        return ProviderRejectedError(message)
    return ProviderRejectedError(message)
