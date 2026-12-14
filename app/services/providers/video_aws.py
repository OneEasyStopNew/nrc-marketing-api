"""What the Transcribe and Pegasus adapters share: clients, error mapping, the version check and a
strict JSON loader. Runs only in workers.

Every botocore error is turned into a ProviderError that carries the error code only: botocore's
own text can echo the request, which holds the prompt or the media location.
"""

import json
import re
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, Final, Literal, overload

import boto3
from botocore.config import Config
from botocore.exceptions import (
    BotoCoreError,
    ClientError,
    ConnectionClosedError,
    ReadTimeoutError,
)
from pydantic import BaseModel, ConfigDict, Field, ValidationError

if TYPE_CHECKING:
    from botocore.client import BaseClient
    from mypy_boto3_bedrock_runtime import BedrockRuntimeClient
    from mypy_boto3_s3 import S3Client
    from mypy_boto3_sts import STSClient
    from mypy_boto3_transcribe import TranscribeServiceClient

from app.core.config import Settings
from app.services.providers.aws_errors import (
    EXPIRED_CREDENTIAL_ERRORS,
    MISSING_CREDENTIAL_ERRORS,
    is_transient_credential_error,
)
from app.services.providers.base import (
    ProviderConfigError,
    ProviderError,
    ProviderOutputError,
    ProviderRateLimitedError,
    ProviderRejectedError,
    ProviderUnavailableError,
)
from app.services.providers.video import (
    MAX_VERSION_ID_CHARS,
    VideoLocation,
    VideoResponseLostError,
    VideoVersionChangedError,
)

_THROTTLED_CODES: Final = frozenset(
    {
        "ThrottlingException",
        "TooManyRequestsException",
        "ProvisionedThroughputExceededException",
        "RequestLimitExceeded",
        "SlowDown",
        # Transcribe's "too many requests" (its job limits). The input is bounded by the upload
        # limits, so this is the rate, not a file that is too long.
        "LimitExceededException",
    }
)
_UNAVAILABLE_CODES: Final = frozenset(
    {
        "ServiceUnavailableException",
        "ServiceUnavailable",
        "ModelNotReadyException",
        "ModelTimeoutException",
        "InternalServerException",
        "InternalFailure",
        "InternalFailureException",
        "InternalError",
        "RequestTimeout",
        "RequestTimeoutException",
    }
)
_CONFIG_CODES: Final = frozenset(
    {
        "AccessDenied",
        "AccessDeniedException",
        "UnrecognizedClientException",
        "InvalidSignatureException",
        "SignatureDoesNotMatch",
        "InvalidAccessKeyId",
        "ExpiredToken",
        "ExpiredTokenException",
        "ResourceNotFoundException",
        "NoSuchBucket",
    }
)
_MISSING_OBJECT_CODES: Final = frozenset({"404", "NoSuchKey", "NotFound"})
_TOO_MANY_REQUESTS_STATUS: Final = 429
_SERVER_ERROR_STATUS: Final = 500
_DENIED_STATUSES: Final = frozenset({401, 403})
_SAFE_CODE: Final = re.compile(r"[A-Za-z0-9_.]{1,64}")
# botocore errors after which the service may have received the request.
_MAY_HAVE_BEEN_SENT: Final = (ReadTimeoutError, ConnectionClosedError)


@overload
def build_client(
    service: Literal["bedrock-runtime"],
    settings: Settings,
    *,
    connect_timeout: float,
    read_timeout: float,
) -> BedrockRuntimeClient: ...


@overload
def build_client(
    service: Literal["s3"], settings: Settings, *, connect_timeout: float, read_timeout: float
) -> S3Client: ...


@overload
def build_client(
    service: Literal["transcribe"],
    settings: Settings,
    *,
    connect_timeout: float,
    read_timeout: float,
) -> TranscribeServiceClient: ...


@overload
def build_client(
    service: Literal["sts"], settings: Settings, *, connect_timeout: float, read_timeout: float
) -> STSClient: ...


def build_client(
    service: Literal["bedrock-runtime", "s3", "transcribe", "sts"],
    settings: Settings,
    *,
    connect_timeout: float,
    read_timeout: float,
) -> BaseClient:
    """A boto3 client that makes one attempt: the job's backoff owns retries, and retries at both
    layers would multiply calls under throttling. Real AWS only (no local endpoint): Transcribe
    and Bedrock can't reach a laptop's SeaweedFS. Each service the adapters use has an overload,
    so the client comes back typed with its stub."""
    config = Config(
        connect_timeout=connect_timeout,
        read_timeout=read_timeout,
        retries={"total_max_attempts": 1, "mode": "standard"},
    )
    return boto3.Session().client(service, region_name=settings.aws_region, config=config)


def error_code(error: ClientError) -> str:
    code = str(error.response.get("Error", {}).get("Code", "Unknown"))
    return code if _SAFE_CODE.fullmatch(code) else "Unknown"


def classify_client_error(error: ClientError, label: str) -> ProviderError:
    """Retryable only for throttling (429) and 5xx; a refused or invalid request never is."""
    code = error_code(error)
    status = int(error.response.get("ResponseMetadata", {}).get("HTTPStatusCode", 0))
    message = f"{label} failed ({code})"
    if code in _THROTTLED_CODES or status == _TOO_MANY_REQUESTS_STATUS:
        return ProviderRateLimitedError(message)
    if code in _UNAVAILABLE_CODES or status >= _SERVER_ERROR_STATUS:
        return ProviderUnavailableError(message)
    if code in _CONFIG_CODES or status in _DENIED_STATUSES:
        return ProviderConfigError(message)
    # ValidationException and every other refusal: the request itself was refused, so repeating
    # it (or sending it to another model) gives the same answer.
    return ProviderRejectedError(message)


@overload
def call_aws[T](
    fn: Callable[..., T],
    label: str,
    *,
    absorb: None = None,
    may_be_billed: bool = False,
    **kwargs: Any,
) -> T: ...


@overload
def call_aws[T](
    fn: Callable[..., T],
    label: str,
    *,
    absorb: frozenset[str],
    may_be_billed: bool = False,
    **kwargs: Any,
) -> T | None: ...


def call_aws[T](
    fn: Callable[..., T],
    label: str,
    *,
    absorb: frozenset[str] | None = None,
    may_be_billed: bool = False,
    **kwargs: Any,
) -> T | None:
    """Run one synchronous AWS call, mapping every failure to a ProviderError.

    absorb lists error codes the caller treats as an answer (a job that doesn't exist yet, a job
    that already exists): the call then returns None instead of raising.

    may_be_billed marks a call whose lost answer (a read timeout, a dropped connection) may still
    have cost money and can't be told apart from a call that never arrived: that is
    VideoResponseLostError, which the caller never repeats by itself. Other calls are plain
    unavailable errors.
    """
    try:
        return fn(**kwargs)
    except ClientError as error:
        if absorb is not None and error_code(error) in absorb:
            return None
        raise classify_client_error(error, label) from None
    except MISSING_CREDENTIAL_ERRORS:
        raise ProviderConfigError(f"{label}: AWS credentials or region missing") from None
    except EXPIRED_CREDENTIAL_ERRORS as error:
        if is_transient_credential_error(error):
            raise ProviderUnavailableError(
                f"{label}: AWS credentials temporarily unavailable"
            ) from None
        raise ProviderConfigError(f"{label}: AWS credentials missing or expired") from None
    except _MAY_HAVE_BEEN_SENT:
        if may_be_billed:
            raise VideoResponseLostError(f"{label} sent the request but got no answer") from None
        raise ProviderUnavailableError(f"{label} did not answer") from None
    except BotoCoreError:
        # Connect failures and timeouts: the request did not arrive.
        raise ProviderUnavailableError(f"{label} could not be reached") from None


class _Head(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True)
    # Absent on a bucket without versioning.
    VersionId: str = Field(default="", max_length=MAX_VERSION_ID_CHARS)


def confirm_pinned_version(s3: Any, video: VideoLocation) -> None:
    """Raise VideoVersionChangedError unless the object's current version is the pinned one.

    Transcribe and Pegasus read the key without a version id, so a replaced object would be
    judged under the old object's hash. This head_object runs before any paid call. A write
    between this check and the service's read is the residual window; it is acceptable because
    asset keys are never overwritten (every upload gets its own uuid key) and cleanup only
    deletes. A bucket without versioning, or a deleted object, fails the check.
    """
    try:
        response = call_aws(s3.head_object, "The storage check", Bucket=video.bucket, Key=video.key)
    except ProviderRejectedError as error:
        # call_aws keeps only the code in its message; a missing object is the version gone.
        if any(f"({code})" in error.message for code in _MISSING_OBJECT_CODES):
            raise VideoVersionChangedError("The stored video is gone") from None
        raise
    try:
        head = _Head.model_validate(response)
    except ValidationError:
        raise ProviderOutputError("The storage check is not in the expected shape") from None
    if head.VersionId != video.s3_version_id:
        raise VideoVersionChangedError("The stored video is not the version that was inspected")


class _Identity(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True)
    # Anchored: pydantic's pattern is a search, not a full match.
    Account: str = Field(pattern=r"^[0-9]{12}$")


def caller_account_id(settings: Settings) -> str:
    """The AWS account the worker's credentials belong to: the owner Bedrock expects to be named
    with the S3 location of the video (the bucket is in this account). Called once at start. One
    sts:GetCallerIdentity call, which needs no permission; the id is returned, never logged.

    Raises:
        ProviderError: the identity service could not be reached or answered something else.
    """
    client = build_client(
        "sts",
        settings,
        connect_timeout=settings.http_timeout_seconds,
        read_timeout=settings.http_timeout_seconds,
    )
    response = call_aws(client.get_caller_identity, "The identity service")
    return validated(_Identity, response, "identity reply").Account


class _StrictJsonError(Exception):
    # Raised inside json.loads' hooks and caught by load_strict_json only.
    pass


def _no_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    keys = [key for key, _ in pairs]
    if len(keys) != len(set(keys)):
        raise _StrictJsonError
    return dict(pairs)


def _no_constant(name: str) -> Any:
    raise _StrictJsonError


def load_strict_json(data: bytes, what: str) -> Any:
    """The JSON in data (already capped by the caller), refusing repeated keys and NaN or
    Infinity. Raises ProviderOutputError; the message never echoes the content."""
    try:
        return json.loads(
            data.decode("utf-8"), object_pairs_hook=_no_duplicate_keys, parse_constant=_no_constant
        )
    except UnicodeDecodeError, ValueError, RecursionError, _StrictJsonError:
        raise ProviderOutputError(f"The {what} is not valid JSON") from None


def validated[M: BaseModel](model: type[M], data: object, what: str) -> M:
    """data as the model, or ProviderOutputError. Not chained: pydantic's message echoes the input,
    which can hold the video's speech or text."""
    try:
        return model.model_validate(data)
    except ValidationError:
        raise ProviderOutputError(f"The {what} is not in the expected shape") from None
