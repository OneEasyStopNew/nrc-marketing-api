# Contract between the connector worker and image-generation providers (simulator, Higgsfield).

from collections.abc import Awaitable
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from typing import Any, ClassVar, Final, Protocol

# Provider names stored as jobs.provider and provider_spend.provider (seeded by migration
# 440a8d5dba9a). Here, not in the adapter, so the API can name a provider without importing it.
HIGGSFIELD_NAME: Final = "higgsfield"


class ProviderJobStatus(StrEnum):
    QUEUED = "queued"
    IN_PROGRESS = "in_progress"
    COMPLETED = "completed"
    FAILED = "failed"
    # Content rejected by the provider (Higgsfield reports "nsfw").
    REJECTED = "rejected"
    CANCELED = "canceled"


TERMINAL_PROVIDER_STATUSES = frozenset(
    {
        ProviderJobStatus.COMPLETED,
        ProviderJobStatus.FAILED,
        ProviderJobStatus.REJECTED,
        ProviderJobStatus.CANCELED,
    }
)


@dataclass(frozen=True, slots=True)
class ImageRequest:
    prompt: str
    width_px: int
    height_px: int
    aspect_ratio: str
    # Stable per job and resent unchanged on every retry, so the provider never bills twice.
    idempotency_key: str


@dataclass(frozen=True, slots=True)
class VideoRequest:
    prompt: str
    aspect_ratio: str
    duration_seconds: int
    # Sound on; only a model with an audio switch takes it.
    audio: bool
    # Stable per job and resent unchanged on every retry, so the provider never bills twice.
    idempotency_key: str


@dataclass(frozen=True, slots=True)
class SubmitResult:
    provider_request_id: str
    status: ProviderJobStatus


@dataclass(frozen=True, slots=True)
class StatusResult:
    provider_request_id: str
    status: ProviderJobStatus
    output_urls: tuple[str, ...] = ()
    outputs_expire_at: datetime | None = None
    # Safe, provider-supplied reason for FAILED or REJECTED. Never contains credentials.
    failure_code: str | None = None
    # What the provider says the request cost, only when its response states it explicitly.
    actual_cost_usd: Decimal | None = None


@dataclass(frozen=True, slots=True)
class FetchedImage:
    content: bytes
    content_type: str
    # Where the bytes came from (provenance). None for the simulator. Never a signed URL.
    source_host: str | None


# A fetched clip: same shape (bytes, type, host); its container and streams are checked later
# by inspect_video, so the type is only what the provider's server declared.
FetchedVideo = FetchedImage


class OutputFetcher(Protocol):
    """Downloads one provider output URL with host allowlist, size cap and SSRF protection."""

    def __call__(
        self, url: str, *, allowed_hosts: frozenset[str], max_bytes: int
    ) -> Awaitable[FetchedImage]: ...


class ImageProvider(Protocol):
    """One image model behind one provider account. Implementations hold no per-job state."""

    name: str
    model: str
    is_simulated: bool

    async def estimate_cost_usd(self, request: ImageRequest) -> Decimal | None:
        """Price of submitting this exact request, in USD; None if the provider gave no price.

        Not billable. Raises a ProviderError subclass on failure.
        """
        ...

    async def submit(self, request: ImageRequest) -> SubmitResult:
        """Submit a generation. Raises a ProviderError subclass on failure."""
        ...

    async def get_status(self, provider_request_id: str) -> StatusResult: ...

    async def fetch_output(self, result: StatusResult) -> FetchedImage:
        """Download the first output of a COMPLETED result."""
        ...


class VideoProvider(Protocol):
    """One video model behind one provider account. Implementations hold no per-job state."""

    name: str
    model: str
    is_simulated: bool

    async def estimate_cost_usd(self, request: VideoRequest) -> Decimal | None:
        """Price of generating this exact clip, in USD; None if the provider gave no price."""
        ...

    async def submit(self, request: VideoRequest) -> SubmitResult:
        """Submit a generation. Raises a ProviderError subclass on failure."""
        ...

    async def get_status(self, provider_request_id: str) -> StatusResult: ...

    async def fetch_output(self, result: StatusResult) -> FetchedVideo:
        """Download the output of a COMPLETED result."""
        ...


class GenerationProvider(Protocol):
    """What the worker's generation handler needs from an image or a video provider.

    The request and the fetched output are `Any` here: the handler gets both from the kind's
    own builders (image or video) and only passes them back to the same provider.
    """

    name: str
    model: str
    is_simulated: bool

    async def estimate_cost_usd(self, request: Any) -> Decimal | None: ...

    async def submit(self, request: Any) -> SubmitResult: ...

    async def get_status(self, provider_request_id: str) -> StatusResult: ...

    async def fetch_output(self, result: StatusResult) -> Any: ...


class ProviderError(Exception):
    # Base for classified provider failures. Messages are safe to store and show.

    code: ClassVar[str] = "PROVIDER_ERROR"
    retryable: ClassVar[bool] = False

    def __init__(self, message: str, *, retry_after_seconds: float | None = None) -> None:
        self.message = message
        self.retry_after_seconds = retry_after_seconds
        super().__init__(message)


class ProviderConfigError(ProviderError):
    # Bad credentials, model not enabled for the account (401/404/423). Fix config, don't retry.
    code = "PROVIDER_CONFIG"


class ProviderRejectedError(ProviderError):
    # Invalid parameters or content rejected before any billable work. Not retryable.
    code = "PROVIDER_REJECTED"


class ProviderRateLimitedError(ProviderError):
    code = "PROVIDER_RATE_LIMITED"
    retryable = True


class ProviderUnavailableError(ProviderError):
    # The request certainly did not reach the provider (connect failure, 5xx before acceptance).
    code = "PROVIDER_UNAVAILABLE"
    retryable = True


class ProviderOutcomeUnknownError(ProviderError):
    # The request may have been accepted (timeout after sending, lost response). The job becomes
    # UNKNOWN and is reconciled by resending the same request with the same idempotency key.
    code = "PROVIDER_OUTCOME_UNKNOWN"


class ProviderOutputError(ProviderError):
    # The output could not be fetched safely (too large, wrong type, expired, unreachable).
    code = "PROVIDER_OUTPUT_INVALID"


class ProviderOutputUnavailableError(ProviderOutputError):
    # A transient failure fetching the output (timeout, network, HTTP 5xx or 429). The output
    # stays downloadable until it expires, so the fetch is retried rather than the job failed.
    code = "PROVIDER_OUTPUT_UNAVAILABLE"
    retryable = True


class ProviderOutputExpiredError(ProviderOutputError):
    # The provider's output expired before it was fetched. It billed the generation regardless.
    code = "OUTPUT_EXPIRED"


class ProviderOutputHostError(ProviderOutputError):
    # The output URL's host is not in the allowlist, so it is never fetched. Retryable: ops can
    # add the host (HIGGSFIELD_OUTPUT_HOSTS, then restart the worker) until the output expires.
    code = "OUTPUT_HOST_NOT_ALLOWED"
    retryable = True

    def __init__(self, host: str) -> None:
        # The host only, safe to log: the URL's path and query carry its signature.
        self.host = host
        super().__init__("The provider output host is not allowed")
