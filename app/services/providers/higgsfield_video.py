"""Higgsfield text-to-video adapter (NRC-10, V2).

The transport (auth, sends, error mapping, submit, estimate and status calls) is shared with the
image adapter through HiggsfieldApi. This module adds what differs for a clip: the request body
per pinned model, the price (rate times seconds, checked against Higgsfield's quote), the
`video.url` output and a bigger download.

Facts from the free probe and two paid clips (9 Dec 2026, `_context/tasks/NRC-10-video-models.md`):
- The body holds "prompt" and "duration" plus only the fields the model's schema lists, from its
  VideoRequestSpec: "resolution", "aspect_ratio" and the model's own audio switch (Kling `sound`
  "on" or "off", a boolean is refused; Wan 3.0 and Seedance `generate_audio` true or false).
- Most models answer /estimate with a pricing description (rates per second), not a dollar price;
  Kling 4.0 Flash quotes dollars. Billed amounts matched rate times seconds (Wan 2.6 5 s: 0.376,
  Kling 3.0 Std with sound 5 s: 0.5355), so the description is checked for the pinned rates and
  the price is rate times seconds.
- The status body holds `video.url` plus `status_url` and `cancel_url` on the API host, so the URL
  is read by name, never as the first URL in the body.
"""

from collections.abc import Awaitable, Callable, Iterable
from datetime import UTC, datetime
from decimal import Decimal
from typing import ClassVar

import httpx
from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationError, field_validator

from app.core.config import Settings
from app.models.enums import VideoAudioSupport
from app.services.providers.base import (
    FetchedVideo,
    OutputFetcher,
    ProviderConfigError,
    ProviderError,
    ProviderOutputError,
    ProviderOutputExpiredError,
    ProviderRejectedError,
    ProviderUnavailableError,
    StatusResult,
    SubmitResult,
    VideoRequest,
)
from app.services.providers.higgsfield import (
    HiggsfieldApi,
    HiggsfieldEstimateNotPricedError,
    SharedClients,
    build_shared_clients,
    higgsfield_credentials,
)
from app.services.providers.pinned_video_models import (
    PINNED_VIDEO_MODELS,
    PinnedVideoModel,
    clip_cost_usd,
    quote_states_rates,
)

# A dollar quote may be rounded to cents (0.28 for 0.094 x 3 s = 0.282); a rate change moves it by
# far more than half a cent at any allowed length, so this stays a rate check.
_QUOTE_ROUNDING_USD = Decimal("0.005")


class HiggsfieldQuoteChangedError(ProviderError):
    # The quote no longer states the pinned rates: the catalogue and the cost cap never saw the
    # new price, so the job fails closed, unbilled. Asking again gives the same answer.
    code: ClassVar[str] = "ESTIMATE_RATE_CHANGED"


class _VideoQuote(BaseModel):
    # /estimate answers {"usd": "<decimal>"} or {"type": "description", "pricing_description": ...}.
    model_config = ConfigDict(extra="ignore")
    usd: Decimal | None = Field(default=None, ge=0, allow_inf_nan=False)
    pricing_description: str | None = None

    @field_validator("usd", mode="before")
    @classmethod
    def _usd_is_a_decimal_string(cls, value: object) -> object:
        # Like the image estimate: a JSON number would be a change of contract.
        if value is not None and not isinstance(value, str):
            raise ValueError("usd must be a decimal string")
        return value


class HiggsfieldVideoProvider(HiggsfieldApi[FetchedVideo]):
    def _pinned(self) -> PinnedVideoModel:
        pinned = PINNED_VIDEO_MODELS.get(self.model)
        if pinned is None:
            raise ProviderConfigError(
                f"Model {self.model!r} has no approved settings in PINNED_VIDEO_MODELS"
            )
        return pinned

    def _body(self, request: VideoRequest) -> dict[str, object]:
        # Checked here so neither the estimate nor the submit is sent for a clip the model would
        # bill but shape differently, or refuse.
        pinned = self._pinned()
        if request.aspect_ratio not in pinned.aspect_ratios:
            raise ProviderRejectedError(
                f"The model does not accept aspect ratio {request.aspect_ratio!r}"
            )
        if not pinned.durations.allows(request.duration_seconds):
            raise ProviderRejectedError(
                f"The model does not accept a {request.duration_seconds} second clip"
            )
        if len(request.prompt) > pinned.max_prompt_chars:
            raise ProviderRejectedError(
                f"The prompt is longer than the model's {pinned.max_prompt_chars} characters"
            )
        if request.audio and pinned.audio is VideoAudioSupport.NONE:
            raise ProviderRejectedError("The model has no audio option")
        # Only the fields this model's schema lists (Higgsfield ignores any other without an
        # error, so an extra field would be lost silently and a wrong audio name would let the
        # model's default sound through).
        spec = pinned.spec
        body: dict[str, object] = {"prompt": request.prompt, "duration": request.duration_seconds}
        if spec.sends_resolution:
            body["resolution"] = pinned.resolution
        if spec.sends_aspect_ratio:
            body["aspect_ratio"] = request.aspect_ratio
        switch = spec.audio_switch
        if switch is not None:
            # A silent clip always sends the off value: left out, a model like Wan 3.0 or
            # Seedance makes sound by default.
            body[switch.field] = switch.on if request.audio else switch.off
        return body

    async def submit(self, request: VideoRequest) -> SubmitResult:
        return await self._submit_body(self._body(request), request.idempotency_key)

    async def estimate_cost_usd(self, request: VideoRequest) -> Decimal | None:
        pinned = self._pinned()
        content = await self._estimate_body(self._body(request))
        try:
            quote = _VideoQuote.model_validate_json(content)
        except ValidationError:
            raise ProviderUnavailableError(
                "Higgsfield returned an unreadable cost estimate"
            ) from None
        if quote.usd is not None:
            # A dollar quote (Kling 4.0 Flash: 0.094 a second, linear, 9 Dec 2026) is for this exact
            # request. It must equal the pinned rate times the seconds, or the catalogue and the
            # cost cap never saw this price: the job fails closed, like a changed rate text.
            expected = clip_cost_usd(pinned, request.duration_seconds, audio=request.audio)
            if abs(quote.usd - expected) > _QUOTE_ROUNDING_USD:
                raise HiggsfieldQuoteChangedError(
                    "Higgsfield's quote no longer matches the approved rate for this model"
                )
            return quote.usd
        text = quote.pricing_description
        if text is None:
            raise HiggsfieldEstimateNotPricedError(
                "Higgsfield quoted no price for this model, so it cannot run under the cost cap"
            )
        if not quote_states_rates(pinned, text):
            raise HiggsfieldQuoteChangedError(
                "Higgsfield's quote no longer states the approved rates for this model"
            )
        return clip_cost_usd(pinned, request.duration_seconds, audio=request.audio)

    async def get_status(self, provider_request_id: str) -> StatusResult:
        data = await self._status_of(provider_request_id)
        urls = (data.video.url,) if data.video is not None else ()
        return self._status_result(provider_request_id, data, urls, "video")

    async def fetch_output(self, result: StatusResult) -> FetchedVideo:
        if not result.output_urls:
            raise ProviderOutputError("Higgsfield result has no output video")
        if result.outputs_expire_at is not None and result.outputs_expire_at <= datetime.now(UTC):
            # Billed already; the worker ends the job FAILED OUTPUT_EXPIRED with charges kept.
            raise ProviderOutputExpiredError("Higgsfield output has expired")
        return await self._fetcher(
            result.output_urls[0], allowed_hosts=self._allowed_hosts, max_bytes=self._max_bytes
        )


def _now() -> datetime:
    return datetime.now(UTC)


def create_video_providers(
    settings: Settings, models: Iterable[str], *, shared: SharedClients | None = None
) -> dict[str, HiggsfieldVideoProvider]:
    """Live video providers for these models (duplicates once), on the image providers' clients.

    Pass the same `shared` the image providers use: one API client, closed once. Each clip is
    downloaded by the video fetcher, capped at VIDEO_MAX_OUTPUT_BYTES.
    """
    shared = shared or build_shared_clients(settings)
    try:
        key_id, key_secret = higgsfield_credentials(settings)
    except ValueError as error:
        raise ProviderConfigError(str(error)) from None
    close: Callable[[], Awaitable[None]] = shared.aclose
    fetcher: OutputFetcher[FetchedVideo] = shared.video_fetcher
    return {
        model: _video_provider(settings, shared.api, fetcher, key_id, key_secret, model, close)
        for model in dict.fromkeys(models)
    }


def _video_provider(
    settings: Settings,
    client: httpx.AsyncClient,
    fetcher: OutputFetcher[FetchedVideo],
    key_id: SecretStr,
    key_secret: SecretStr,
    model: str,
    close: Callable[[], Awaitable[None]],
) -> HiggsfieldVideoProvider:
    return HiggsfieldVideoProvider(
        client=client,
        base_url=settings.higgsfield_base_url,
        model=model,
        api_key_id=key_id,
        api_key_secret=key_secret,
        fetcher=fetcher,
        allowed_output_hosts=frozenset(h.lower() for h in settings.higgsfield_output_hosts),
        max_output_bytes=settings.video_max_output_bytes,
        close=close,
    )
