# Higgsfield usage report client (NRC-42): httpx.MockTransport only, no network. Keys are
# synthetic.

import json
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from pydantic import SecretStr

from app.services.providers.base import (
    ProviderConfigError,
    ProviderOutputError,
    ProviderRateLimitedError,
    ProviderUnavailableError,
)
from app.services.providers.higgsfield_usage import HiggsfieldUsageClient, UsageRow, key_ref

KEY_ID = "synthetic-key-id"
OTHER_KEY = "another-synthetic-key"
START = datetime(2026, 12, 8, 0, tzinfo=UTC)
END = datetime(2026, 12, 10, 0, tzinfo=UTC)
HOUR = "2026-12-08T10:00:00Z"
SOUL = "higgsfield-ai/soul/v2/standard"


def _result(**fields: Any) -> dict[str, Any]:
    return {
        "model": SOUL,
        "unit": "generation",
        "quantity": "3",
        "unit_price": "0.0056",
        "cost": "0.0168",
        "currency": "USD",
        "auth_method": KEY_ID,
        **fields,
    }


def _page(*buckets: tuple[str, list[dict[str, Any]]], total: int | None = None) -> bytes:
    series = [{"bucket": hour, "results": results} for hour, results in buckets]
    body = {"time_series": series, "total": len(series) if total is None else total}
    return json.dumps({**body, "page": 1, "limit": 100}).encode()


def _client(
    handler: Callable[[httpx.Request], httpx.Response], max_pages: int = 3
) -> HiggsfieldUsageClient:
    return HiggsfieldUsageClient(
        client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        base_url="https://api.higgsfield.test/",
        api_key_id=SecretStr(KEY_ID),
        api_key_secret=SecretStr("synthetic-secret"),
        max_pages=max_pages,
    )


async def test_it_asks_for_hourly_buckets_per_key_and_reads_exact_amounts() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, content=_page((HOUR, [_result()])))

    report = await _client(handler).hourly_usage(START, END)

    assert report.rows == (
        UsageRow(
            hour=datetime(2026, 12, 8, 10, tzinfo=UTC),
            model=SOUL,
            quantity=3,
            unit_price_usd_micros=5_600,
            cost_usd_micros=16_800,
        ),
    )
    assert (report.skipped, report.buckets, report.key_ref) == (0, 1, key_ref(KEY_ID))
    request = seen[0]
    assert request.url.path == "/models/usage"
    assert request.url.params.get_list("expand") == ["time_series", "auth_method"]
    assert request.url.params["timeframe"] == "hour"
    assert request.url.params["start"] == "2026-12-08T00:00:00Z"
    assert request.url.params["end"] == "2026-12-10T00:00:00Z"
    assert (request.url.params["page"], request.url.params["limit"]) == ("1", "100")
    assert request.headers["Authorization"] == f"Key {KEY_ID}:synthetic-secret"


async def test_rows_of_other_keys_or_no_key_are_ignored_not_counted() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        rows = [_result(auth_method=OTHER_KEY), _result(auth_method=None), _result()]
        return httpx.Response(200, content=_page((HOUR, rows)))

    report = await _client(handler).hourly_usage(START, END)

    assert len(report.rows) == 1
    assert report.skipped == 0


@pytest.mark.parametrize(
    "fields",
    [
        {"currency": "EUR"},
        {"unit": "second"},
        {"quantity": "1.5"},
        {"quantity": "0"},
        {"quantity": "-2"},
        {"quantity": "lots"},
        {"cost": "0.0000001"},
        {"cost": "NaN"},
        {"cost": "Infinity"},
        {"unit_price": "-0.01"},
        {"model": ""},
        {"model": "m" * 101},
    ],
)
async def test_an_unreadable_row_of_our_key_is_counted_and_dropped(fields: dict[str, Any]) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=_page((HOUR, [_result(**fields), _result()])))

    report = await _client(handler).hourly_usage(START, END)

    assert (len(report.rows), report.skipped) == (1, 1)


async def test_a_bucket_off_the_hour_is_not_used() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=_page(("2026-12-08T10:30:00Z", [_result()])))

    report = await _client(handler).hourly_usage(START, END)

    assert (report.rows, report.skipped) == ((), 1)


async def test_a_model_name_at_the_column_size_is_kept() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=_page((HOUR, [_result(model="m" * 100)])))

    report = await _client(handler).hourly_usage(START, END)

    assert report.rows[0].model == "m" * 100


async def test_it_reads_every_page() -> None:
    pages: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        pages.append(request.url.params["page"])
        hour = "2026-12-08T10:00:00Z" if request.url.params["page"] == "1" else HOUR
        return httpx.Response(200, content=_page((hour, [_result()]), total=150))

    report = await _client(handler).hourly_usage(START, END)

    assert pages == ["1", "2"]
    assert len(report.rows) == 2


async def test_a_report_longer_than_the_page_cap_fails_rather_than_half_reads() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=_page((HOUR, [_result()]), total=1_000))

    with pytest.raises(ProviderOutputError, match="USAGE_RECONCILE_MAX_PAGES"):
        await _client(handler, max_pages=2).hourly_usage(START, END)


async def test_an_empty_page_ends_the_report() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200, content=_page(total=500))

    report = await _client(handler).hourly_usage(START, END)

    assert (calls, report.rows, report.buckets) == (1, (), 0)


@pytest.mark.parametrize(
    ("response", "error", "match"),
    [
        (httpx.Response(401), ProviderConfigError, "HTTP 401"),
        (httpx.Response(429, headers={"Retry-After": "5"}), ProviderRateLimitedError, "rate"),
        (httpx.Response(503), ProviderUnavailableError, "HTTP 503"),
        (httpx.Response(200, content=b"not json"), ProviderOutputError, "unreadable"),
        (
            httpx.Response(200, content=b'{"time_series": [], "total": -1}'),
            ProviderOutputError,
            "unreadable",
        ),
        (
            # A bucket time without an offset.
            httpx.Response(200, content=_page(("2026-12-08T10:00:00", []))),
            ProviderOutputError,
            "unreadable",
        ),
    ],
)
async def test_provider_errors_fail_the_fetch(
    response: httpx.Response, error: type[Exception], match: str
) -> None:
    with pytest.raises(error, match=match):
        await _client(lambda request: response).hourly_usage(START, END)


async def test_a_dropped_connection_is_unavailable_without_the_url() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out", request=request)

    with pytest.raises(ProviderUnavailableError, match="usage report request failed") as caught:
        await _client(handler).hourly_usage(START, END)
    assert caught.value.__cause__ is None


@pytest.mark.parametrize(
    ("start", "end"), [(END, START), (START, START), (START, START + timedelta(days=32))]
)
async def test_a_range_outside_one_hour_to_31_days_is_refused(
    start: datetime, end: datetime
) -> None:
    with pytest.raises(ProviderConfigError, match="31 days"):
        await _client(lambda request: httpx.Response(200)).hourly_usage(start, end)


def test_the_key_is_only_ever_shown_as_a_fingerprint() -> None:
    client = _client(lambda request: httpx.Response(200))

    assert len(client.key_ref) == 16
    assert KEY_ID not in client.key_ref
    assert KEY_ID not in repr(client)
    assert key_ref(KEY_ID) != key_ref(OTHER_KEY)
