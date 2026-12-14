"""Higgsfield image-generation adapter (NRC-10).

Verified on 9 Nov 2026 against the official docs (docs.higgsfield.ai): llms.txt, quickstart,
authentication index entry, api-reference/headers, api-reference/requests/get-request-status,
concepts/requests, concepts/idempotency, concepts/errors, concepts/rate-limits and openapi.json.
The docs publish no per-model page; the model catalog lives in the account console. The
only text-to-image request schema found is openapi.json "/higgsfield-ai/soul/standard"
(prompt, num_images, resolution 2K|4K, aspect_ratio enum), while the quickstart example uses
"higgsfield-ai/soul/v2/standard" with only a prompt. The models a job may use are therefore
configuration (HIGGSFIELD_MODEL, HIGGSFIELD_MODELS), each with approved settings in PINNED_MODELS
(app/services/providers/pinned_models.py). The body sent is {"prompt", "aspect_ratio"} plus
exactly that model's pinned params (F24); only an unpinned model probed by the smoke script's
estimate gets HIGGSFIELD_RESOLUTION instead, and submit refuses it.

Live run on 9 Nov 2026 with model "higgsfield-ai/soul/v2/standard": aspect_ratio 1:1 was
accepted, and the status response carries no cost field, so the cost recorded for a job is its
/estimate price. Free /estimate probes (10, 16 and 17 Nov 2026) gave each pinned model's
accepted aspect ratios and prompt limit. The remaining TODO(NRC-10) markers are what a live
account must still confirm.
"""

import json
import logging
import math
import re
from collections.abc import Awaitable, Callable, Iterable, Mapping
from datetime import UTC, datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Annotated, ClassVar, Final, Literal
from urllib.parse import urlsplit

import boto3
import httpx
from botocore.exceptions import BotoCoreError, ClientError
from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    Field,
    SecretStr,
    StringConstraints,
    ValidationError,
    ValidationInfo,
    ValidatorFunctionWrapHandler,
    WrapValidator,
)

from app.core.config import Settings
from app.services.fetch import SafeFetcher, SafeVideoFetcher, build_fetch_client
from app.services.providers.base import (
    HIGGSFIELD_NAME,
    INSUFFICIENT_BALANCE_CODE,
    FetchedImage,
    ImageRequest,
    OutputFetcher,
    ProviderConfigError,
    ProviderError,
    ProviderJobStatus,
    ProviderOutcomeUnknownError,
    ProviderOutputError,
    ProviderOutputExpiredError,
    ProviderRateLimitedError,
    ProviderRejectedError,
    ProviderUnavailableError,
    StatusResult,
    SubmitResult,
)
from app.services.providers.pinned_models import (
    PINNED_MODELS,
)

# Type stubs are a dev dependency only; never import them at runtime.
if TYPE_CHECKING:
    from mypy_boto3_secretsmanager import SecretsManagerClient

logger = logging.getLogger(__name__)

# The Secrets Manager secret's JSON entry; the same name as the setting it fills.
KEY_ENTRY_NAME: Final = "HIGGSFIELD_API_KEY"


# Protocol facts from the Higgsfield docs, not tunable: header and id formats.
_IDEMPOTENCY_KEY_RE = re.compile(r"^[\x21-\x7e]{1,255}$")
_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
_CREDENTIAL_RE = re.compile(r"^[\x21-\x7e]+$")
# Sanity bound on the provider's Retry-After; the job deadline (a setting) bounds retries anyway.
_MAX_RETRY_AFTER_SECONDS = 3600.0
# Documented 422 detail when a key is reused with different parameters (concepts/idempotency).
_IDEMPOTENCY_CONFLICT_TEXT = "idempotency-key was already used with different request parameters"

_HiggsfieldStatus = Literal["queued", "in_progress", "completed", "failed", "nsfw", "canceled"]
_STATUS_MAP: Final[Mapping[_HiggsfieldStatus, ProviderJobStatus]] = {
    "queued": ProviderJobStatus.QUEUED,
    "in_progress": ProviderJobStatus.IN_PROGRESS,
    "completed": ProviderJobStatus.COMPLETED,
    "failed": ProviderJobStatus.FAILED,
    "nsfw": ProviderJobStatus.REJECTED,
    "canceled": ProviderJobStatus.CANCELED,
}

# Provider error text is free-form and may echo user input, so only these codes are exposed.
_FAILURE_CODES = {
    ProviderJobStatus.FAILED: "provider_failed",
    ProviderJobStatus.REJECTED: "content_rejected",
}

_CONFIG_STATUSES = frozenset({401, 404})
# concepts/errors documents 403 as "Insufficient balance"; 402 is not documented but means
# Payment Required, so it is treated the same. Both are terminal: nothing was generated.
_BALANCE_STATUSES = frozenset({402, 403})

# Failures where the request provably never left this process.
_NOT_SENT_ERRORS = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)


def _decimal_string(value: object) -> object:
    # /estimate answers {"usd": "<decimal>"}; a JSON number would be a change of contract.
    if not isinstance(value, str):
        raise ValueError("usd must be a decimal string")
    return value


def _utc_if_naive(value: datetime | None) -> datetime | None:
    return value if value is None or value.tzinfo is not None else value.replace(tzinfo=UTC)


def _none_if_unreadable(
    value: object, handler: ValidatorFunctionWrapHandler, info: ValidationInfo
) -> object:
    # An optional field of a status response that cannot be read is dropped instead of failing
    # the whole response: a completed generation is billed and must still be fetched.
    try:
        return handler(value)
    except ValidationError:
        logger.warning("higgsfield status unreadable field=%s", info.field_name)
        return None


_RequestId = Annotated[str, StringConstraints(pattern=_REQUEST_ID_RE.pattern)]
_Usd = Annotated[Decimal, Field(ge=0, allow_inf_nan=False)]


class _SubmitResponse(BaseModel):
    request_id: _RequestId
    status: _HiggsfieldStatus


class _EstimateResponse(BaseModel):
    usd: Annotated[_Usd, BeforeValidator(_decimal_string)]


class _Image(BaseModel):
    url: str


class _StatusResponse(BaseModel):
    status: _HiggsfieldStatus
    images: Annotated[list[_Image] | None, WrapValidator(_none_if_unreadable)] = None
    # A video model's output (9 Dec 2026: {"video": {"url": ...}}); the status body also holds
    # status_url and cancel_url on the API host, so the URL is read by this name only.
    video: Annotated[_Image | None, WrapValidator(_none_if_unreadable)] = None
    # TODO(NRC-10): confirm with live account that timestamps always carry an offset; a naive
    # one is read as UTC.
    expires_at: Annotated[
        datetime | None, AfterValidator(_utc_if_naive), WrapValidator(_none_if_unreadable)
    ] = None
    # The live status response (9 Nov 2026) has no cost field, so the estimate is what gets
    # recorded. Should Higgsfield add one, it is read under the /estimate name.
    usd: Annotated[_Usd | None, WrapValidator(_none_if_unreadable)] = None


class HiggsfieldInsufficientBalanceError(ProviderConfigError):
    code: ClassVar[str] = INSUFFICIENT_BALANCE_CODE


class HiggsfieldIdempotencyConflictError(ProviderOutcomeUnknownError):
    # The key was already used with a different body, so the original request may be billed.
    code: ClassVar[str] = "PROVIDER_IDEMPOTENCY_CONFLICT"


class HiggsfieldEstimateNotPricedError(ProviderError):
    # A readable estimate with no usd (token-priced models answer with a pricing description).
    # Asking again gives the same answer, so the job fails at once, unbilled.
    code: ClassVar[str] = "ESTIMATE_NOT_PRICED"


def _has_no_usd(content: bytes) -> bool:
    # A JSON object without a usd field, as opposed to a body that can't be read at all.
    try:
        body = json.loads(content)
    except ValueError:
        return False
    return isinstance(body, dict) and "usd" not in body


class HiggsfieldApi[OutputT]:
    """The Higgsfield transport every model kind shares: auth, sends, error mapping and the
    submit, estimate and status calls. Image and video providers add their own bodies, prices and
    outputs on top, so a fix to retries, idempotency or error mapping lands once."""

    name = HIGGSFIELD_NAME
    is_simulated = False

    def __init__(
        self,
        *,
        client: httpx.AsyncClient,
        base_url: str,
        model: str,
        api_key_id: SecretStr,
        api_key_secret: SecretStr,
        fetcher: OutputFetcher[OutputT],
        allowed_output_hosts: frozenset[str],
        max_output_bytes: int,
        # Closes clients shared with other models' providers (create_providers); None means this
        # provider owns its client and fetcher and closes them itself.
        close: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        key_id = api_key_id.get_secret_value()
        key_secret = api_key_secret.get_secret_value()
        if not _CREDENTIAL_RE.fullmatch(key_id) or ":" in key_id:
            raise ProviderConfigError(
                "HIGGSFIELD_API_KEY key id is empty or contains invalid characters"
            )
        if not _CREDENTIAL_RE.fullmatch(key_secret):
            raise ProviderConfigError(
                "HIGGSFIELD_API_KEY key secret is empty or contains invalid characters"
            )
        parts = urlsplit(base_url)
        if parts.scheme != "https" or not parts.hostname:
            raise ProviderConfigError("HIGGSFIELD_BASE_URL must be an https URL")
        self.model = model.strip("/")
        self._client = client
        self._base_url = base_url.rstrip("/")
        self._authorization = SecretStr(f"Key {key_id}:{key_secret}")
        self._fetcher = fetcher
        self._allowed_hosts = allowed_output_hosts
        self._max_bytes = max_output_bytes
        self._close = close

    def __repr__(self) -> str:
        return f"{type(self).__name__}(model={self.model!r})"

    async def aclose(self) -> None:
        # Closes the API client and the output fetcher's client (worker shutdown).
        if self._close is not None:
            await self._close()
            return
        await self._client.aclose()
        close = getattr(self._fetcher, "aclose", None)
        if close is not None:
            await close()

    async def _submit_body(self, body: Mapping[str, object], idempotency_key: str) -> SubmitResult:
        if not _IDEMPOTENCY_KEY_RE.fullmatch(idempotency_key):
            raise ProviderRejectedError("Idempotency key must be 1-255 visible ASCII characters")
        response = await self._send(
            "POST",
            f"{self._base_url}/{self.model}",
            json=body,
            headers={"Idempotency-Key": idempotency_key},
            sent_unknown=True,
        )
        self._raise_for_status(response, submit=True)
        try:
            data = _SubmitResponse.model_validate_json(response.content)
        except ValidationError:
            logger.warning(
                "higgsfield submit malformed response status_code=%s", response.status_code
            )
            # Not chained: pydantic errors echo the input.
            raise ProviderOutcomeUnknownError(
                "Higgsfield returned an unreadable submit response"
            ) from None
        status = _STATUS_MAP[data.status]
        logger.info("higgsfield submitted request_id=%s status=%s", data.request_id, status.value)
        return SubmitResult(provider_request_id=data.request_id, status=status)

    async def _estimate_body(self, body: Mapping[str, object]) -> bytes:
        # Not a submission: no Idempotency-Key, and nothing billable can happen.
        response = await self._send(
            "POST",
            f"{self._base_url}/estimate/{self.model}",
            json=body,
            sent_unknown=False,
        )
        self._raise_for_status(response, submit=False)
        return response.content

    async def _status_of(self, provider_request_id: str) -> _StatusResponse:
        if not _REQUEST_ID_RE.fullmatch(provider_request_id):
            raise ProviderOutputError("Higgsfield request id has an invalid format")
        # The URL is rebuilt from base_url rather than trusting a returned status_url.
        url = f"{self._base_url}/requests/{provider_request_id}/status"
        response = await self._send("GET", url, sent_unknown=False)
        self._raise_for_status(response, submit=False, status_lookup=True)
        try:
            return _StatusResponse.model_validate_json(response.content)
        except ValidationError:
            logger.warning(
                "higgsfield status malformed request_id=%s status_code=%s",
                provider_request_id,
                response.status_code,
            )
            raise ProviderUnavailableError(
                "Higgsfield returned an unreadable status response"
            ) from None

    async def cancel(self, provider_request_id: str) -> None:
        # Higgsfield cancels a request only while it is queued: 202 with no body. Once it has
        # started the answer is 400, which maps to ProviderRejectedError, and the caller keeps
        # polling because the generation still completes and bills. The URL is rebuilt from
        # base_url, like the status URL, so the API key is never sent to a returned address.
        if not _REQUEST_ID_RE.fullmatch(provider_request_id):
            raise ProviderOutputError("Higgsfield request id has an invalid format")
        response = await self._send(
            "POST", f"{self._base_url}/requests/{provider_request_id}/cancel", sent_unknown=False
        )
        self._raise_for_status(response, submit=False, status_lookup=True)
        logger.info("higgsfield cancel accepted request_id=%s", provider_request_id)

    def _status_result(
        self, provider_request_id: str, data: _StatusResponse, urls: tuple[str, ...], what: str
    ) -> StatusResult:
        status = _STATUS_MAP[data.status]
        if status is ProviderJobStatus.COMPLETED and not urls:
            raise ProviderOutputError(f"Higgsfield completed the request without an output {what}")
        logger.info("higgsfield status request_id=%s status=%s", provider_request_id, status.value)
        return StatusResult(
            provider_request_id=provider_request_id,
            status=status,
            output_urls=urls if status is ProviderJobStatus.COMPLETED else (),
            outputs_expire_at=data.expires_at,
            failure_code=_FAILURE_CODES.get(status),
            actual_cost_usd=data.usd,
        )

    async def _send(
        self,
        method: str,
        url: str,
        *,
        sent_unknown: bool,
        json: Mapping[str, object] | None = None,
        headers: dict[str, str] | None = None,
    ) -> httpx.Response:
        all_headers = {"Authorization": self._authorization.get_secret_value()}
        all_headers.update(headers or {})
        try:
            return await self._client.request(method, url, json=json, headers=all_headers)
        # `from None` drops the httpx chain, whose text can embed the URL.
        except _NOT_SENT_ERRORS:
            raise ProviderUnavailableError("Could not connect to Higgsfield") from None
        except UnicodeError, httpx.InvalidURL:
            raise ProviderConfigError(
                "Higgsfield request could not be built; check HIGGSFIELD_* settings"
            ) from None
        except httpx.TransportError:
            if sent_unknown:
                raise ProviderOutcomeUnknownError(
                    "Higgsfield connection failed after the request was sent"
                ) from None
            raise ProviderUnavailableError("Higgsfield status request failed") from None

    def _raise_for_status(
        self, response: httpx.Response, *, submit: bool, status_lookup: bool = False
    ) -> None:
        raise_for_status(response, submit=submit, status_lookup=status_lookup)


def raise_for_status(
    response: httpx.Response, *, submit: bool, status_lookup: bool = False
) -> None:
    # Maps a Higgsfield error status to a ProviderError; shared with the usage report client.
    code = response.status_code
    if 200 <= code < 300:
        return
    logger.warning("higgsfield error status_code=%s", code)
    if code == 429:
        raise ProviderRateLimitedError(
            "Higgsfield rate limit reached", retry_after_seconds=_retry_after(response)
        )
    if code == 423:
        raise ProviderUnavailableError("Higgsfield model is temporarily blocked (HTTP 423)")
    if code in _BALANCE_STATUSES:
        raise HiggsfieldInsufficientBalanceError(
            f"Higgsfield account has insufficient balance or the key is disabled (HTTP {code})"
        )
    if code == 404 and status_lookup:
        raise ProviderConfigError("Higgsfield request was not found or has expired (HTTP 404)")
    if code == 422 and _IDEMPOTENCY_CONFLICT_TEXT in response.text.lower():
        raise HiggsfieldIdempotencyConflictError(
            "Higgsfield idempotency key was reused with different parameters"
        )
    if code in _CONFIG_STATUSES:
        raise ProviderConfigError(
            f"Higgsfield rejected the account or model configuration (HTTP {code})"
        )
    if code >= 500:
        if submit:
            raise ProviderOutcomeUnknownError(f"Higgsfield server error (HTTP {code})")
        raise ProviderUnavailableError(f"Higgsfield server error (HTTP {code})")
    raise ProviderRejectedError(f"Higgsfield rejected the request (HTTP {code})")


class HiggsfieldProvider(HiggsfieldApi[FetchedImage]):
    def __init__(
        self,
        *,
        client: httpx.AsyncClient,
        base_url: str,
        model: str,
        api_key_id: SecretStr,
        api_key_secret: SecretStr,
        fetcher: OutputFetcher[FetchedImage],
        allowed_output_hosts: frozenset[str],
        max_output_bytes: int,
        # Sent only to a model without pinned settings (the smoke script's estimate probe); a
        # pinned model always sends its own PINNED_MODELS params. Soul 2 takes 720p|1080p (else
        # 400 "is not one of"); width/height are silently ignored. None omits resolution.
        resolution: str | None = None,
        # Closes clients shared with other models' providers (create_providers); None means this
        # provider owns its client and fetcher and closes them itself.
        close: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        super().__init__(
            client=client,
            base_url=base_url,
            model=model,
            api_key_id=api_key_id,
            api_key_secret=api_key_secret,
            fetcher=fetcher,
            allowed_output_hosts=allowed_output_hosts,
            max_output_bytes=max_output_bytes,
            close=close,
        )
        self._resolution = resolution

    @classmethod
    def from_settings(
        cls,
        settings: Settings,
        client: httpx.AsyncClient,
        fetcher: OutputFetcher[FetchedImage],
        *,
        model: str | None = None,
        resolution: str | None = None,
        close: Callable[[], Awaitable[None]] | None = None,
    ) -> HiggsfieldProvider:
        # An empty HIGGSFIELD_OUTPUT_HOSTS fails closed (no output host is allowed); live mode
        # refuses to start without it (missing_live_settings).
        model = model or settings.higgsfield_model
        if not model:
            raise ProviderConfigError("Higgsfield is not configured; missing HIGGSFIELD_MODEL")
        try:
            api_key_id, api_key_secret = higgsfield_credentials(settings)
        except ValueError as error:
            raise ProviderConfigError(str(error)) from None
        return cls(
            client=client,
            base_url=settings.higgsfield_base_url,
            model=model,
            api_key_id=api_key_id,
            api_key_secret=api_key_secret,
            fetcher=fetcher,
            allowed_output_hosts=frozenset(h.lower() for h in settings.higgsfield_output_hosts),
            max_output_bytes=settings.max_generated_image_bytes,
            resolution=resolution if resolution is not None else settings.higgsfield_resolution,
            close=close,
        )

    async def submit(self, request: ImageRequest) -> SubmitResult:
        # Refused rather than left to Higgsfield: a model that silently ignores a parameter (as
        # every probed one does with width/height) would bill for an image of the wrong shape.
        # The free estimate stays allowed, since it is how a model's ratios are probed.
        if self.model not in PINNED_MODELS:
            raise ProviderConfigError(
                f"Model {self.model!r} has no approved settings in PINNED_MODELS"
            )
        return await self._submit_body(self._body(request), request.idempotency_key)

    def _body(self, request: ImageRequest) -> dict[str, str]:
        # Checked here so neither the estimate nor the submit is sent for an unsupported ratio.
        # An unprobed model only estimates (submit refuses it), so Higgsfield validates that.
        pinned = PINNED_MODELS.get(self.model)
        if pinned is None:
            # Unpinned models are only ever estimated (the smoke script's probe).
            body = {"prompt": request.prompt, "aspect_ratio": request.aspect_ratio}
            if self._resolution is not None:
                body["resolution"] = self._resolution
            return body
        if request.aspect_ratio not in pinned.aspect_ratios:
            raise ProviderRejectedError(
                f"The model does not accept aspect ratio {request.aspect_ratio!r}"
            )
        if len(request.prompt) > pinned.max_prompt_chars:
            raise ProviderRejectedError(
                f"The prompt is longer than the model's {pinned.max_prompt_chars} characters"
            )
        # Pinned settings last, so nothing can override them. The API takes no width/height;
        # sizing is by aspect_ratio (and the pinned resolution).
        return {"prompt": request.prompt, "aspect_ratio": request.aspect_ratio, **pinned.params}

    async def estimate_cost_usd(self, request: ImageRequest) -> Decimal | None:
        content = await self._estimate_body(self._body(request))
        try:
            return _EstimateResponse.model_validate_json(content).usd
        except ValidationError:
            if _has_no_usd(content):
                raise HiggsfieldEstimateNotPricedError(
                    "Higgsfield quoted no dollar price for this model, so it cannot run under "
                    "the per-image cost cap"
                ) from None
            raise ProviderUnavailableError(
                "Higgsfield returned an unreadable cost estimate"
            ) from None

    async def get_status(self, provider_request_id: str) -> StatusResult:
        data = await self._status_of(provider_request_id)
        urls = tuple(image.url for image in data.images or ())
        return self._status_result(provider_request_id, data, urls, "image")

    async def fetch_output(self, result: StatusResult) -> FetchedImage:
        if not result.output_urls:
            raise ProviderOutputError("Higgsfield result has no output image")
        if result.outputs_expire_at is not None and result.outputs_expire_at <= datetime.now(UTC):
            # Billed already; the worker ends the job FAILED OUTPUT_EXPIRED with charges kept.
            raise ProviderOutputExpiredError("Higgsfield output has expired")
        return await self._fetcher(
            result.output_urls[0], allowed_hosts=self._allowed_hosts, max_bytes=self._max_bytes
        )


def _retry_after(response: httpx.Response) -> float | None:
    value = response.headers.get("Retry-After")
    if value is not None:
        try:
            seconds = float(value)
        except ValueError:
            # HTTP-date form is not documented for Higgsfield; fall through to the body.
            seconds = -1.0
        if math.isfinite(seconds) and seconds >= 0:
            return min(seconds, _MAX_RETRY_AFTER_SECONDS)
    try:
        detail = response.json().get("detail")
        body_value = detail.get("retry_after_seconds") if isinstance(detail, dict) else None
    except ValueError, AttributeError:
        return None
    if (
        isinstance(body_value, int | float)
        and not isinstance(body_value, bool)
        and math.isfinite(body_value)
        and body_value >= 0
    ):
        return min(float(body_value), _MAX_RETRY_AFTER_SECONDS)
    return None


def build_api_client(settings: Settings) -> httpx.AsyncClient:
    """HTTP client for the Higgsfield API: https only, no proxies from the environment.

    Its timeout must end every call before the worker's lease on the job expires.
    """
    timeout = settings.http_timeout_seconds
    if timeout >= settings.worker_lease_seconds:
        raise ProviderConfigError("HTTP_TIMEOUT_SECONDS must be below WORKER_LEASE_SECONDS")
    return httpx.AsyncClient(
        timeout=httpx.Timeout(timeout),
        trust_env=False,
        follow_redirects=False,
        event_hooks={"request": [_require_https]},
    )


async def _require_https(request: httpx.Request) -> None:
    # Runs before anything is sent, so the key never travels over plain http.
    if request.url.scheme != "https":
        raise ProviderConfigError("Higgsfield requests must use https")


def create_provider(
    settings: Settings, *, model: str | None = None, resolution: str | None = None
) -> HiggsfieldProvider:
    """One live provider, with its own API client and SSRF-safe output fetcher.

    The smoke script uses it, and may pick an unpinned model and a resolution to probe its
    estimate. With no model, HIGGSFIELD_MODEL is used. Close it with aclose(). The worker builds
    all its providers at once with create_providers instead.
    """
    return HiggsfieldProvider.from_settings(
        settings,
        build_api_client(settings),
        SafeFetcher(build_fetch_client(), timeout_seconds=_fetch_timeout(settings)),
        model=model,
        resolution=resolution,
    )


def create_providers(
    settings: Settings, models: Iterable[str], *, shared: SharedClients | None = None
) -> dict[str, HiggsfieldProvider]:
    """Live providers for these models (duplicates once), sharing one API client and one fetcher.

    The worker calls this once (connector.build_providers): one connection pool per host instead
    of one per model. Each provider sends its own model's pinned settings. Closing any provider
    closes the shared clients; closing the others afterwards does nothing. Pass `shared` to give
    the video providers (higgsfield_video) the same API client.
    """
    shared = shared or build_shared_clients(settings)
    return {
        model: HiggsfieldProvider.from_settings(
            settings, shared.api, shared.fetcher, model=model, close=shared.aclose
        )
        for model in dict.fromkeys(models)
    }


def build_shared_clients(settings: Settings) -> SharedClients:
    timeout = _fetch_timeout(settings)
    return SharedClients(
        build_api_client(settings),
        SafeFetcher(build_fetch_client(), timeout_seconds=timeout),
        SafeVideoFetcher(build_fetch_client(), timeout_seconds=timeout),
    )


class SharedClients:
    # The clients every model's provider uses in the worker, closed once at shutdown.

    fetcher: SafeFetcher
    video_fetcher: SafeVideoFetcher

    def __init__(
        self, api: httpx.AsyncClient, fetcher: SafeFetcher, video_fetcher: SafeVideoFetcher
    ) -> None:
        self.api = api
        self.fetcher = fetcher
        self.video_fetcher = video_fetcher
        self._closed = False

    async def aclose(self) -> None:
        if self._closed:
            return
        self._closed = True
        await self.api.aclose()
        await self.fetcher.aclose()
        await self.video_fetcher.aclose()


def _fetch_timeout(settings: Settings) -> float:
    # Output downloads run under the worker's lease too.
    return min(settings.provider_output_fetch_timeout_seconds, settings.worker_lease_seconds / 2)


def higgsfield_credentials(settings: Settings) -> tuple[SecretStr, SecretStr]:
    """Split HIGGSFIELD_API_KEY into (key id, key secret) at the first ':'.

    Not a field validator, because pydantic echoes input values in its errors.

    Raises:
        ValueError: HIGGSFIELD_API_KEY is missing or malformed. The message never contains
            the value.
    """
    key = settings.higgsfield_api_key
    raw = key.get_secret_value() if key else ""
    key_id, separator, key_secret = raw.partition(":")
    if not separator or not key_id.strip() or not key_secret.strip():
        raise ValueError("HIGGSFIELD_API_KEY is missing or not in the form <key-id>:<key-secret>.")
    return SecretStr(key_id), SecretStr(key_secret)


def missing_live_settings(settings: Settings) -> list[str]:
    # What live mode lacks for Higgsfield; messages name settings, never values.
    problems: list[str] = []
    try:
        higgsfield_credentials(settings)
    except ValueError as error:
        problems.append(str(error))
    missing = [
        name
        for name, value in (
            ("HIGGSFIELD_MODEL", settings.higgsfield_model),
            ("HIGGSFIELD_OUTPUT_HOSTS", settings.higgsfield_output_hosts),
        )
        if not value
    ]
    if missing:
        problems.append(f"missing {', '.join(missing)}")
        return problems
    # Submit refuses an unpinned model, so start-up refuses it before any job is estimated.
    unpinned = [model for model in settings.enabled_image_models if model not in PINNED_MODELS]
    if unpinned:
        problems.append(f"not in PINNED_MODELS (probe them first): {', '.join(unpinned)}")
    # Settings already refuse a HIGGSFIELD_MODELS without the default or with duplicates.
    return problems


# Staging and production: the key comes from AWS Secrets Manager at worker startup.


class ProviderSecretError(RuntimeError):
    # Messages name the secret id and JSON keys, never the secret's content.
    pass


def with_higgsfield_key(settings: Settings, client: SecretsManagerClient | None = None) -> Settings:
    """Return settings that hold the Higgsfield key, reading it from Secrets Manager if needed.

    Only when HIGGSFIELD_SECRET_ID is set and HIGGSFIELD_API_KEY is not. The key stays in memory
    (a copy of the frozen settings); it is never written anywhere or logged. On servers the
    default credential chain (the pod's IAM role) authorizes the read; no access keys are used.

    Raises:
        ProviderSecretError: the secret cannot be read, is not JSON, or has no usable entry.
    """
    secret_id = settings.higgsfield_secret_id
    # An empty HIGGSFIELD_API_KEY= line in .env counts as not set.
    key = settings.higgsfield_api_key
    if not secret_id or (key is not None and key.get_secret_value()):
        return settings
    if client is None:
        client = boto3.Session().client("secretsmanager", region_name=settings.aws_region)
    try:
        response = client.get_secret_value(SecretId=secret_id)
    except BotoCoreError, ClientError:
        # Not chained: botocore messages can include request details.
        raise ProviderSecretError(f"Could not read secret {secret_id}.") from None
    try:
        data = json.loads(response.get("SecretString") or "")
    except ValueError:
        raise ProviderSecretError(f"Secret {secret_id} is not a JSON object.") from None
    if not isinstance(data, dict):
        raise ProviderSecretError(f"Secret {secret_id} is not a JSON object.")
    value = data.get(KEY_ENTRY_NAME)
    if not isinstance(value, str) or not value:
        raise ProviderSecretError(f"Secret {secret_id} has no {KEY_ENTRY_NAME} entry.")
    logger.info("higgsfield key loaded from secret=%s", secret_id)
    return settings.model_copy(update={"higgsfield_api_key": SecretStr(value)})
