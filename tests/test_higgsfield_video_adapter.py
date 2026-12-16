# Higgsfield video adapter tests: httpx.MockTransport only, no network.

import asyncio
import hashlib
import json
import os
import tempfile
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import SecretStr

from app.services.fetch import SafeVideoFetcher
from app.services.providers.base import (
    FetchedVideo,
    ProviderConfigError,
    ProviderJobStatus,
    ProviderOutputError,
    ProviderOutputExpiredError,
    ProviderRejectedError,
    ProviderUnavailableError,
    StatusResult,
    VideoRequest,
)
from app.services.providers.higgsfield import HiggsfieldEstimateNotPricedError
from app.services.providers.higgsfield_video import (
    HiggsfieldQuoteChangedError,
    HiggsfieldVideoProvider,
)
from app.services.providers.pinned_video_models import PINNED_VIDEO_MODELS
from tests.clips import fetched_clip

KLING = "kling-video/v3.0/std/text-to-video"
WAN = "wan/v2.6/text-to-video"
SEEDANCE = "bytedance/seedance-2.5/text-to-video"
FLASH = "kling-video/v4.0-flash/text-to-video"
REQUEST_ID = "d7e6c0f3-6699-4f6c-bb45-2ad7fd9158ff"
OUTPUT_URL = "https://cdn.example.com/signed/clip.mp4?sig=SIGNEDTOKEN"
Handler = Callable[[httpx.Request], httpx.Response]


class RecordingFetcher:
    def __init__(self) -> None:
        self.calls: list[tuple[str, frozenset[str], int]] = []

    async def __call__(
        self, url: str, *, allowed_hosts: frozenset[str], max_bytes: int
    ) -> FetchedVideo:
        self.calls.append((url, allowed_hosts, max_bytes))
        return fetched_clip(b"mp4", source_host="cdn.example.com")


def make(
    handler: Handler, model: str = KLING, fetcher: RecordingFetcher | None = None
) -> HiggsfieldVideoProvider:
    return HiggsfieldVideoProvider(
        client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        base_url="https://api.higgsfield.ai/",
        model=model,
        api_key_id=SecretStr("kid-123"),
        api_key_secret=SecretStr("ksecret-456"),
        fetcher=fetcher or RecordingFetcher(),
        allowed_output_hosts=frozenset({"cdn.example.com"}),
        max_output_bytes=5678,
    )


def clip(
    *,
    seconds: int = 5,
    audio: bool = False,
    ratio: str = "16:9",
    prompt: str = "A parent and child read at a kitchen table.",
) -> VideoRequest:
    return VideoRequest(
        prompt=prompt,
        aspect_ratio=ratio,
        duration_seconds=seconds,
        audio=audio,
        idempotency_key="job-key-1",
    )


def rate_text(model: str) -> str:
    pinned = PINNED_VIDEO_MODELS[model]
    rates = [pinned.usd_per_second, pinned.usd_per_second_with_audio]
    rows = " ".join(f"${rate}" for rate in rates if rate is not None)
    return f"Standard rates in USD per second of output video: {rows}"


def description(model: str) -> Handler:
    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, json={"type": "description", "pricing_description": rate_text(model)}
        )

    return handler


async def test_submit_sends_the_pinned_body_and_the_key() -> None:
    seen: list[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        return httpx.Response(200, json={"status": "queued", "request_id": REQUEST_ID})

    result = await make(handler, WAN).submit(clip(seconds=10))

    assert result.provider_request_id == REQUEST_ID
    assert result.status is ProviderJobStatus.QUEUED
    sent = seen[0]
    assert str(sent.url) == f"https://api.higgsfield.ai/{WAN}"
    assert sent.headers["Idempotency-Key"] == "job-key-1"
    # Wan 2.6 has no audio field and no aspect_ratio field in its schema: neither is sent.
    assert json.loads(sent.content) == {
        "prompt": "A parent and child read at a kitchen table.",
        "resolution": "720p",
        "duration": 10,
    }


@pytest.mark.parametrize(("audio", "sound"), [(True, "on"), (False, "off")])
async def test_a_model_with_an_audio_switch_gets_sound_on_or_off(audio: bool, sound: str) -> None:
    seen: list[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        return httpx.Response(200, json={"status": "queued", "request_id": REQUEST_ID})

    await make(handler, KLING).submit(clip(audio=audio))

    # A string, not a boolean: Kling refuses a boolean.
    assert json.loads(seen[0].content)["sound"] == sound


@pytest.mark.parametrize(
    ("model", "request_", "message"),
    [
        (KLING, clip(ratio="4:5"), "aspect ratio"),
        (KLING, clip(seconds=16), "second clip"),
        (KLING, clip(seconds=2), "second clip"),
        (WAN, clip(seconds=7), "second clip"),
        (WAN, clip(audio=True), "no audio option"),
        (KLING, clip(prompt="x" * 2501), "longer than"),
        (WAN, clip(ratio="9:16"), "aspect ratio"),
    ],
)
async def test_a_clip_outside_the_pinned_limits_is_refused_before_any_request(
    model: str, request_: VideoRequest, message: str
) -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        raise AssertionError("must not be sent")

    provider = make(handler, model)
    with pytest.raises(ProviderRejectedError, match=message):
        await provider.submit(request_)
    with pytest.raises(ProviderRejectedError, match=message):
        await provider.estimate_cost_usd(request_)


async def test_a_prompt_of_exactly_the_limit_is_sent() -> None:
    sent: list[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        sent.append(req)
        return httpx.Response(200, json={"status": "queued", "request_id": REQUEST_ID})

    limit = PINNED_VIDEO_MODELS[KLING].max_prompt_chars
    await make(handler).submit(clip(prompt="x" * limit))
    assert len(sent) == 1


async def test_an_unpinned_model_never_submits() -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        raise AssertionError("must not be sent")

    with pytest.raises(ProviderConfigError, match="PINNED_VIDEO_MODELS"):
        await make(handler, "pixverse/v6/text-to-video").submit(clip())


@pytest.mark.parametrize(
    ("model", "seconds", "audio", "expected"),
    [
        (KLING, 5, True, Decimal("0.5355")),
        (KLING, 5, False, Decimal("0.3570")),
        (WAN, 5, False, Decimal("0.3760")),
        (SEEDANCE, 9, False, Decimal("2.3823")),
    ],
)
async def test_the_price_is_the_pinned_rate_times_seconds_when_the_quote_states_it(
    model: str, seconds: int, audio: bool, expected: Decimal
) -> None:
    price = await make(description(model), model).estimate_cost_usd(
        clip(seconds=seconds, audio=audio)
    )
    # Decimal rates: no float rounding, so it equals what Higgsfield billed (9 Dec).
    assert price == expected


async def test_a_dollar_quote_is_the_price() -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"usd": "0.470"})

    assert await make(handler, FLASH).estimate_cost_usd(clip(seconds=5)) == Decimal("0.470")


@pytest.mark.parametrize(
    ("seconds", "quoted", "fails"),
    [
        (3, "0.282", False),
        (20, "1.880", False),
        # Rounded to cents: still the pinned rate.
        (3, "0.28", False),
        (5, "0.47", False),
        (5, "0.480", True),
        (5, "0.000", True),
    ],
)
async def test_a_dollar_quote_must_equal_the_pinned_rate_times_the_seconds(
    seconds: int, quoted: str, fails: bool
) -> None:
    # Kling 4.0 Flash quotes dollars (0.094 a second): a quote off that rate means the catalogue
    # and the cost cap never saw the price, so the job fails closed instead of running on it.
    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"usd": quoted})

    provider = make(handler, FLASH)
    if fails:
        with pytest.raises(HiggsfieldQuoteChangedError, match="no longer matches"):
            await provider.estimate_cost_usd(clip(seconds=seconds))
    else:
        assert await provider.estimate_cost_usd(clip(seconds=seconds)) == Decimal(quoted)


async def test_cancel_posts_to_the_cancel_route_on_the_api_host_with_the_key() -> None:
    seen: list[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        return httpx.Response(202)

    await make(handler).cancel(REQUEST_ID)

    assert [(r.method, str(r.url)) for r in seen] == [
        ("POST", f"https://api.higgsfield.ai/requests/{REQUEST_ID}/cancel")
    ]
    # Built from the configured base URL, never from a cancel_url in a response.
    assert seen[0].headers["Authorization"] == "Key kid-123:ksecret-456"


async def test_cancel_of_a_request_that_started_is_refused_not_retried() -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"detail": "request is already processing"})

    with pytest.raises(ProviderRejectedError) as raised:
        await make(handler).cancel(REQUEST_ID)
    assert raised.value.retryable is False


async def test_cancel_refuses_a_request_id_that_is_not_a_uuid() -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        raise AssertionError("nothing is sent for a malformed id")

    with pytest.raises(ProviderOutputError, match="invalid format"):
        await make(handler).cancel("../other/route")


async def test_a_quote_without_the_pinned_rate_fails_closed() -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        text = "Standard rates in USD per second of output video: $0.9999"
        return httpx.Response(200, json={"type": "description", "pricing_description": text})

    with pytest.raises(HiggsfieldQuoteChangedError, match="approved rates") as raised:
        await make(handler, WAN).estimate_cost_usd(clip())

    assert raised.value.code == "ESTIMATE_RATE_CHANGED"
    assert not raised.value.retryable


async def test_a_quote_with_neither_a_price_nor_rates_is_not_priced() -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"type": "description"})

    with pytest.raises(HiggsfieldEstimateNotPricedError, match="no price"):
        await make(handler, WAN).estimate_cost_usd(clip())


@pytest.mark.parametrize("content", [b"not json", b"[]", b'{"usd": "-1"}', b'{"usd": 0.5}'])
async def test_an_unreadable_quote_is_retryable(content: bytes) -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=content)

    with pytest.raises(ProviderUnavailableError, match="unreadable") as raised:
        await make(handler, WAN).estimate_cost_usd(clip())
    assert raised.value.retryable


def status_handler(body: dict[str, Any]) -> Handler:
    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=body)

    return handler


async def test_the_output_url_is_the_video_url_not_the_first_url_in_the_body() -> None:
    body = {
        "status": "completed",
        "request_id": REQUEST_ID,
        # The API-host links come first and must never be fetched as the output.
        "status_url": "https://api.higgsfield.ai/requests/x/status",
        "cancel_url": "https://api.higgsfield.ai/requests/x/cancel",
        "video": {"url": OUTPUT_URL},
        "expires_at": (datetime.now(UTC) + timedelta(days=7)).isoformat(),
    }
    fetcher = RecordingFetcher()
    provider = make(status_handler(body), fetcher=fetcher)

    result = await provider.get_status(REQUEST_ID)
    fetched = await provider.fetch_output(result)

    assert result.status is ProviderJobStatus.COMPLETED
    assert result.output_urls == (OUTPUT_URL,)
    assert fetched.content_type == "video/mp4"
    # The size cap is the video one given at construction, and the host list the same allowlist.
    assert fetcher.calls == [(OUTPUT_URL, frozenset({"cdn.example.com"}), 5678)]


async def test_a_completed_clip_without_a_video_is_an_output_error() -> None:
    body = {"status": "completed", "request_id": REQUEST_ID, "images": [{"url": OUTPUT_URL}]}
    with pytest.raises(ProviderOutputError, match="without an output video"):
        await make(status_handler(body)).get_status(REQUEST_ID)


async def test_a_failed_clip_has_no_output_and_a_safe_code() -> None:
    body = {"status": "failed", "request_id": REQUEST_ID, "error": "Generation failed: secret"}
    result = await make(status_handler(body)).get_status(REQUEST_ID)
    assert result.status is ProviderJobStatus.FAILED
    assert result.output_urls == ()
    assert result.failure_code == "provider_failed"


async def test_an_expired_output_is_never_fetched() -> None:
    fetcher = RecordingFetcher()
    result = StatusResult(
        provider_request_id=REQUEST_ID,
        status=ProviderJobStatus.COMPLETED,
        output_urls=(OUTPUT_URL,),
        outputs_expire_at=datetime.now(UTC) - timedelta(seconds=1),
    )
    with pytest.raises(ProviderOutputExpiredError, match="expired"):
        await make(status_handler({}), fetcher=fetcher).fetch_output(result)
    assert fetcher.calls == []


async def test_every_pinned_model_builds_a_body() -> None:
    # A new catalogue row must have a body the adapter can send, so it fails here, not in a worker.
    for model, pinned in PINNED_VIDEO_MODELS.items():
        provider = make(description(model), model)
        seconds = pinned.durations.allowed()[0]
        body = provider._body(clip(seconds=seconds))
        assert body["prompt"]
        assert ("resolution" in body) == pinned.spec.sends_resolution


async def test_the_video_fetcher_takes_mp4_only() -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"content-type": "image/png"}, content=b"x")

    async def resolver(_: str) -> list[str]:
        return ["93.184.216.34"]

    fetcher = SafeVideoFetcher(
        httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        timeout_seconds=5,
        resolver=resolver,
    )
    with pytest.raises(ProviderOutputError, match="not an MP4"):
        await fetcher(OUTPUT_URL, allowed_hosts=frozenset({"cdn.example.com"}), max_bytes=100)


async def test_the_video_fetcher_streams_an_mp4_to_a_file_without_decoding_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))

    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"content-type": "video/mp4"}, content=b"mp4-bytes")

    async def resolver(_: str) -> list[str]:
        return ["93.184.216.34"]

    fetcher = SafeVideoFetcher(
        httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        timeout_seconds=5,
        resolver=resolver,
    )
    fetched = await fetcher(OUTPUT_URL, allowed_hosts=frozenset({"cdn.example.com"}), max_bytes=100)
    # Streamed to a file with its size and hash taken on the way, never held as bytes.
    assert fetched.path.read_bytes() == b"mp4-bytes"
    assert fetched.size_bytes == len(b"mp4-bytes")
    assert fetched.sha256_hex == hashlib.sha256(b"mp4-bytes").hexdigest()
    assert fetched.source_host == "cdn.example.com"
    fetched.discard()
    assert not fetched.path.parent.exists()
    with pytest.raises(ProviderOutputError, match="exceeds the size limit"):
        await fetcher(OUTPUT_URL, allowed_hosts=frozenset({"cdn.example.com"}), max_bytes=5)
    # The partial file of the refused download is gone too.
    assert await asyncio.to_thread(os.listdir, tmp_path) == []
