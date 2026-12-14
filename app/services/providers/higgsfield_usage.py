"""Higgsfield usage report client (NRC-42): GET /models/usage, hour by hour, for our key.

Checked 10 Dec 2026 against docs.higgsfield.ai "Usage and billing" (the OpenAPI spec doesn't
list this endpoint). Query: start and end (ISO 8601, at most 31 days), timeframe=hour,
expand=time_series and expand=auth_method (results per API key id), page and limit (at most
100, paging over buckets). Answer: {"time_series": [{"bucket": <UTC hour>, "results": [{"model",
"unit", "quantity", "unit_price", "cost", "currency", "auth_method"}]}], "total", "page",
"limit"}, the amounts as decimal strings. Completed generations only; the docs say it is not a
billing record and may lag.

Only the rows of the key this environment uses are kept (the key id is compared here and stored
only as a SHA-256 fingerprint, key_ref). A row of our key that can't be read exactly (not USD,
not a whole count of generations, more than six decimals, an hour not on the hour) is counted
and dropped, never rounded: a confirmation must be exact or not happen.
"""

import hashlib
import hmac
import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Annotated, Final

import httpx
from pydantic import AwareDatetime, BaseModel, Field, SecretStr, ValidationError

from app.core.config import Settings
from app.models.usage import KEY_REF_CHARS
from app.services.providers.base import (
    ProviderConfigError,
    ProviderOutputError,
    ProviderUnavailableError,
)
from app.services.providers.higgsfield import (
    build_api_client,
    higgsfield_credentials,
    raise_for_status,
)

logger = logging.getLogger(__name__)

# Protocol facts from the docs, not tunable.
PAGE_LIMIT: Final = 100
MAX_RANGE_DAYS: Final = 31
UNIT_GENERATION: Final = "generation"
CURRENCY_USD: Final = "USD"
MICROS_PER_USD: Final = Decimal(1_000_000)
MODEL_MAX_CHARS: Final = 100


def key_ref(key_id: str) -> str:
    # A stable, non-reversible label for the key in the database and logs.
    return hashlib.sha256(key_id.encode()).hexdigest()[:KEY_REF_CHARS]


class _Result(BaseModel):
    # Strings as the docs show them; each is checked in _row so one bad row drops only itself.
    model: str
    unit: str
    quantity: str
    unit_price: str
    cost: str
    currency: str
    auth_method: str | None = None


class _Bucket(BaseModel):
    bucket: AwareDatetime
    results: list[_Result]


class _Page(BaseModel):
    time_series: list[_Bucket]
    total: Annotated[int, Field(ge=0)]


@dataclass(frozen=True, slots=True)
class UsageRow:
    hour: datetime
    model: str
    quantity: int
    unit_price_usd_micros: int
    cost_usd_micros: int


@dataclass(frozen=True, slots=True)
class UsageReport:
    key_ref: str
    rows: tuple[UsageRow, ...]
    # Rows of our key that couldn't be read exactly.
    skipped: int
    # Hour buckets the report returned (any key).
    buckets: int


def _micros(value: str) -> int | None:
    # Exact micro-USD, or None: no rounding, no negatives, no NaN.
    try:
        amount = Decimal(value)
    except InvalidOperation:
        return None
    if not amount.is_finite() or amount < 0:
        return None
    micros = amount * MICROS_PER_USD
    if micros != micros.to_integral_value():
        return None
    return int(micros)


def _count(value: str) -> int | None:
    try:
        amount = Decimal(value)
    except InvalidOperation:
        return None
    if not amount.is_finite() or amount <= 0 or amount != amount.to_integral_value():
        return None
    return int(amount)


def _row(hour: datetime, result: _Result) -> UsageRow | None:
    quantity = _count(result.quantity)
    unit_price = _micros(result.unit_price)
    cost = _micros(result.cost)
    usable = (
        hour.minute == hour.second == hour.microsecond == 0
        and result.unit == UNIT_GENERATION
        and result.currency == CURRENCY_USD
        and 0 < len(result.model) <= MODEL_MAX_CHARS
        and quantity is not None
        and unit_price is not None
        and cost is not None
    )
    if not usable or quantity is None or unit_price is None or cost is None:
        return None
    return UsageRow(
        hour=hour,
        model=result.model,
        quantity=quantity,
        unit_price_usd_micros=unit_price,
        cost_usd_micros=cost,
    )


class HiggsfieldUsageClient:
    def __init__(
        self,
        *,
        client: httpx.AsyncClient,
        base_url: str,
        api_key_id: SecretStr,
        api_key_secret: SecretStr,
        max_pages: int,
    ) -> None:
        self._client = client
        self._base_url = base_url.rstrip("/")
        self._key_id = api_key_id
        self._authorization = SecretStr(
            f"Key {api_key_id.get_secret_value()}:{api_key_secret.get_secret_value()}"
        )
        self._max_pages = max_pages
        self.key_ref = key_ref(api_key_id.get_secret_value())

    @classmethod
    def from_settings(cls, settings: Settings) -> HiggsfieldUsageClient:
        try:
            key_id, key_secret = higgsfield_credentials(settings)
        except ValueError as error:
            raise ProviderConfigError(str(error)) from None
        return cls(
            client=build_api_client(settings),
            base_url=settings.higgsfield_base_url,
            api_key_id=key_id,
            api_key_secret=key_secret,
            max_pages=settings.usage_reconcile_max_pages,
        )

    def __repr__(self) -> str:
        return f"HiggsfieldUsageClient(key_ref={self.key_ref!r})"

    async def aclose(self) -> None:
        await self._client.aclose()

    async def hourly_usage(self, start: datetime, end: datetime) -> UsageReport:
        """Our key's usage per model and UTC hour in [start, end), every page.

        Raises:
            ProviderError: the report can't be fetched or read, or it is longer than the page
                cap (the caller then confirms nothing, rather than part of the range).
        """
        if end <= start or (end - start).days > MAX_RANGE_DAYS:
            raise ProviderConfigError("Usage report range must be 1 hour to 31 days")
        rows: list[UsageRow] = []
        skipped = buckets = 0
        for page in range(1, self._max_pages + 1):
            data = await self._page(start, end, page)
            buckets += len(data.time_series)
            for bucket in data.time_series:
                hour = bucket.bucket.astimezone(UTC)
                for result in bucket.results:
                    if not self._ours(result.auth_method):
                        continue
                    row = _row(hour, result)
                    if row is None:
                        skipped += 1
                        logger.warning(
                            "higgsfield usage row unusable key_ref=%s hour=%s",
                            self.key_ref,
                            hour.isoformat(),
                        )
                    else:
                        rows.append(row)
            if not data.time_series or page * PAGE_LIMIT >= data.total:
                return UsageReport(
                    key_ref=self.key_ref, rows=tuple(rows), skipped=skipped, buckets=buckets
                )
        raise ProviderOutputError(
            "Higgsfield usage report is longer than USAGE_RECONCILE_MAX_PAGES pages"
        )

    def _ours(self, auth_method: str | None) -> bool:
        if auth_method is None:
            return False
        return hmac.compare_digest(auth_method.encode(), self._key_id.get_secret_value().encode())

    async def _page(self, start: datetime, end: datetime, page: int) -> _Page:
        params: list[tuple[str, str | int | float | bool | None]] = [
            ("start", _iso(start)),
            ("end", _iso(end)),
            ("timeframe", "hour"),
            ("bound_to_timeframe", "true"),
            ("expand", "time_series"),
            ("expand", "auth_method"),
            ("page", page),
            ("limit", PAGE_LIMIT),
        ]
        try:
            response = await self._client.get(
                f"{self._base_url}/models/usage",
                params=params,
                headers={"Authorization": self._authorization.get_secret_value()},
            )
        # `from None` drops the httpx chain, whose text can embed the URL.
        except httpx.TransportError:
            raise ProviderUnavailableError("Higgsfield usage report request failed") from None
        raise_for_status(response, submit=False)
        try:
            return _Page.model_validate_json(response.content)
        except ValidationError:
            logger.warning("higgsfield usage report malformed status_code=%s", response.status_code)
            raise ProviderOutputError("Higgsfield returned an unreadable usage report") from None


def _iso(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
