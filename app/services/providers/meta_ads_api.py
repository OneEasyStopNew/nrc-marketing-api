"""Meta Marketing API calls that create and change ads (NRC-52). Server-side only.

Calls (Graph/Marketing API, version META_GRAPH_VERSION; see docs/ads.md for the doc links):

- POST act_{id}/campaigns   name, objective, special_ad_categories=[],
                            is_adset_budget_sharing_enabled=false, status=PAUSED
- POST act_{id}/adsets      name, campaign_id, daily_budget | lifetime_budget, start_time,
                            end_time, billing_event=IMPRESSIONS, optimization_goal,
                            bid_strategy=LOWEST_COST_WITHOUT_CAP, targeting, status=PAUSED
- POST act_{id}/adcreatives name, object_story_id, url_tags (campaign code)
- POST act_{id}/ads         name, adset_id, creative={"creative_id"}, status=PAUSED
- GET  act_{id}/{edge}      filtering on name: finds an object whose create answer was lost
- POST {id}                 status=ACTIVE|PAUSED, or daily_budget/lifetime_budget
- GET  {id}                 status, effective_status, daily_budget, lifetime_budget

Money is in the currency's basic unit (cents for USD), as Meta takes it. The token goes in the
Authorization header with appsecret_proof; no exception or log line carries it.
"""

import hashlib
import hmac
import json
import logging
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from types import MappingProxyType
from typing import Any, Final, Literal, Protocol

import httpx
from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationError

from app.core.config import Settings
from app.models.ad_runs import AdStep, BudgetType

logger = logging.getLogger(__name__)

MetaStatus = Literal["ACTIVE", "PAUSED"]

# Graph error codes. Throttling (application, user, ad account, business use case) is a refusal
# that is safe to retry later; Meta did not apply the call.
RATE_LIMIT_CODES: Final = frozenset({4, 17, 32, 613, 80000, 80003, 80004, 80014})
# 1 unknown error, 2 service temporarily unavailable: Meta may have applied the call.
UNCERTAIN_CODES: Final = frozenset({1, 2})
TOKEN_INVALID_CODES: Final = frozenset({102, 190})
EDGES: Final[Mapping[AdStep, str]] = MappingProxyType(
    {
        AdStep.CAMPAIGN: "campaigns",
        AdStep.AD_SET: "adsets",
        AdStep.CREATIVE: "adcreatives",
        AdStep.AD: "ads",
    }
)
# Names are unique per run ("NRC-<run id> <step>"): one page of matches is plenty.
_LOOKUP_LIMIT: Final = "25"
_GRAPH_ID: Final = r"^[0-9]{1,64}$"


class MetaAdsError(Exception):
    """A Marketing API failure. code/subcode are Meta's; message is Meta's text, never a token.

    maybe_applied: the request may have reached Meta and been applied (timeout after sending,
    an unreadable answer, Meta's "unknown error"). The caller must look the outcome up, never
    resend blindly. Otherwise Meta certainly did not apply it.
    """

    def __init__(
        self,
        message: str,
        *,
        code: int | None = None,
        subcode: int | None = None,
        maybe_applied: bool = False,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.subcode = subcode
        self.maybe_applied = maybe_applied

    @property
    def rate_limited(self) -> bool:
        return self.code in RATE_LIMIT_CODES

    @property
    def token_invalid(self) -> bool:
        return self.code in TOKEN_INVALID_CODES

    @property
    def retryable(self) -> bool:
        # Worth sending again later: no answer, not reachable, throttled or Meta's transient
        # errors. Anything else is Meta's definitive refusal.
        return (
            self.maybe_applied
            or self.code is None
            or self.rate_limited
            or self.code in UNCERTAIN_CODES
        )


@dataclass(frozen=True, slots=True)
class CampaignSpec:
    name: str
    objective: str


@dataclass(frozen=True, slots=True)
class AdSetSpec:
    name: str
    campaign_id: str
    budget_type: BudgetType
    budget_amount: int
    start_at: datetime
    end_at: datetime
    optimization_goal: str
    latitude: Decimal
    longitude: Decimal
    radius_miles: int
    age_min: int
    age_max: int

    def targeting(self) -> dict[str, object]:
        # Radius around the site only; no interests or behaviours (NRC-53 checks audiences).
        # advantage_audience 0: Meta must not widen the age range or the area (v23.0+ needs it
        # set explicitly when age is given).
        return {
            "geo_locations": {
                "custom_locations": [
                    {
                        "latitude": float(self.latitude),
                        "longitude": float(self.longitude),
                        "radius": self.radius_miles,
                        "distance_unit": "mile",
                    }
                ]
            },
            "age_min": self.age_min,
            "age_max": self.age_max,
            "targeting_automation": {"advantage_audience": 0},
        }


@dataclass(frozen=True, slots=True)
class LinkAdSpec:
    """NRC-63: a link ad, a copy of the approved post with a link and an Apply button.

    Meta can't add a link or a button to an existing Facebook post (docs/ads.md), so the
    creative carries its own unpublished Page post: object_story_spec.link_data.
    """

    page_id: str
    link: str
    message: str | None
    # Short-lived signed URL of the approved image; Meta fetches it once. Never logged.
    picture_url: str | None
    call_to_action: str = "APPLY_NOW"


@dataclass(frozen=True, slots=True)
class CreativeSpec:
    name: str
    object_story_id: str
    # Query string Meta adds to links clicked from the ad (the campaign code), or None.
    url_tags: str | None
    # NRC-63: set for a link ad; the creative is then built from it, not from object_story_id.
    link: LinkAdSpec | None = None


@dataclass(frozen=True, slots=True)
class AdSpec:
    name: str
    ad_set_id: str
    creative_id: str


@dataclass(frozen=True, slots=True)
class MetaObjectState:
    status: str
    effective_status: str
    daily_budget: int | None
    lifetime_budget: int | None


class MetaAdsApi(Protocol):
    """What NRC-52 asks of the Marketing API. Every create sends status PAUSED."""

    @property
    def simulated(self) -> bool: ...

    async def create_campaign(
        self, token: SecretStr, account_id: str, spec: CampaignSpec
    ) -> str: ...

    async def create_ad_set(self, token: SecretStr, account_id: str, spec: AdSetSpec) -> str: ...

    async def create_creative(
        self, token: SecretStr, account_id: str, spec: CreativeSpec
    ) -> str: ...

    async def create_ad(self, token: SecretStr, account_id: str, spec: AdSpec) -> str: ...

    async def find_by_name(
        self, token: SecretStr, account_id: str, step: AdStep, name: str
    ) -> str | None: ...

    async def set_status(self, token: SecretStr, object_id: str, status: MetaStatus) -> None: ...

    async def set_budget(
        self, token: SecretStr, ad_set_id: str, budget_type: BudgetType, amount: int
    ) -> None: ...

    async def read_object(self, token: SecretStr, object_id: str) -> MetaObjectState: ...


class _Meta(BaseModel):
    model_config = ConfigDict(extra="ignore")


class _Created(_Meta):
    id: str = Field(pattern=_GRAPH_ID)


class _Named(_Meta):
    id: str = Field(pattern=_GRAPH_ID)
    name: str = ""


class _NamedList(_Meta):
    data: list[_Named] = []


class _ObjectBody(_Meta):
    status: str = Field(default="", max_length=32)
    effective_status: str = Field(default="", max_length=32)
    daily_budget: str | None = Field(default=None, pattern=r"^[0-9]{1,20}$")
    lifetime_budget: str | None = Field(default=None, pattern=r"^[0-9]{1,20}$")


class _ErrorDetails(_Meta):
    message: str = ""
    code: int | None = None
    error_subcode: int | None = None


class _ErrorBody(_Meta):
    error: _ErrorDetails | None = None


def _parse[M: _Meta](model: type[M], body: dict[str, Any]) -> M:
    try:
        return model.model_validate(body)
    except ValidationError:
        # Validation errors echo input values; keep only the shape's name.
        raise MetaAdsError(
            f"Meta answered with an unexpected {model.__name__}", maybe_applied=True
        ) from None


def _budget_field(budget_type: BudgetType) -> str:
    return "daily_budget" if budget_type is BudgetType.DAILY else "lifetime_budget"


def _optional_int(value: str | None) -> int | None:
    # Meta answers "0" for the budget kind an ad set does not use.
    return int(value) if value not in (None, "0") else None


class HttpMetaAdsApi:
    """The live Marketing API. Constructed only when ADS_MODE=live."""

    def __init__(
        self, http: httpx.AsyncClient, *, graph_base_url: str, version: str, app_secret: SecretStr
    ) -> None:
        self._http = http
        self._base = f"{graph_base_url.rstrip('/')}/{version}"
        self._app_secret = app_secret

    @property
    def simulated(self) -> bool:
        return False

    def _auth(self, token: SecretStr) -> tuple[dict[str, str], str]:
        secret = self._app_secret.get_secret_value().encode()
        proof = hmac.new(secret, token.get_secret_value().encode(), hashlib.sha256).hexdigest()
        return {"Authorization": f"Bearer {token.get_secret_value()}"}, proof

    async def _call(
        self,
        method: Literal["GET", "POST"],
        path: str,
        params: Mapping[str, str],
        token: SecretStr,
    ) -> dict[str, Any]:
        headers, proof = self._auth(token)
        payload = {**params, "appsecret_proof": proof}
        url = f"{self._base}/{path}"
        try:
            if method == "GET":
                response = await self._http.get(url, params=payload, headers=headers)
            else:
                response = await self._http.post(url, data=payload, headers=headers)
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout) as exc:
            # Never connected: nothing reached Meta. str(exc) can carry the URL; keep the type.
            raise MetaAdsError(f"Meta not reachable ({type(exc).__name__})") from None
        except httpx.HTTPError as exc:
            # Sent, or partly sent, and no answer: Meta may have applied it.
            raise MetaAdsError(
                f"Meta answer lost ({type(exc).__name__})", maybe_applied=method == "POST"
            ) from None
        try:
            body = response.json()
        except ValueError:
            raise MetaAdsError(
                f"Meta answered {response.status_code} without JSON",
                maybe_applied=method == "POST",
            ) from None
        if not isinstance(body, dict):
            raise MetaAdsError("Meta answered with an unexpected body", maybe_applied=True)
        error = _parse(_ErrorBody, body).error
        if response.is_error or error is not None:
            details = error or _ErrorDetails()
            uncertain = details.code in UNCERTAIN_CODES or (
                details.code is None and response.status_code >= 500
            )
            raise MetaAdsError(
                (details.message or f"Meta answered {response.status_code}")[:300],
                code=details.code,
                subcode=details.error_subcode,
                maybe_applied=uncertain and method == "POST",
            )
        return body

    async def _create(
        self, token: SecretStr, account_id: str, step: AdStep, params: Mapping[str, str]
    ) -> str:
        body = await self._call("POST", f"act_{account_id}/{EDGES[step]}", params, token)
        return _parse(_Created, body).id

    async def create_campaign(self, token: SecretStr, account_id: str, spec: CampaignSpec) -> str:
        # No special ad category: Meta has none for health or clinical trials (docs/ads.md).
        return await self._create(
            token,
            account_id,
            AdStep.CAMPAIGN,
            {
                "name": spec.name,
                "objective": spec.objective,
                "special_ad_categories": "[]",
                "is_adset_budget_sharing_enabled": "false",
                "status": "PAUSED",
            },
        )

    async def create_ad_set(self, token: SecretStr, account_id: str, spec: AdSetSpec) -> str:
        return await self._create(
            token,
            account_id,
            AdStep.AD_SET,
            {
                "name": spec.name,
                "campaign_id": spec.campaign_id,
                _budget_field(spec.budget_type): str(spec.budget_amount),
                "start_time": str(int(spec.start_at.timestamp())),
                "end_time": str(int(spec.end_at.timestamp())),
                "billing_event": "IMPRESSIONS",
                "optimization_goal": spec.optimization_goal,
                "bid_strategy": "LOWEST_COST_WITHOUT_CAP",
                "targeting": json.dumps(spec.targeting(), allow_nan=False),
                "status": "PAUSED",
            },
        )

    async def create_creative(self, token: SecretStr, account_id: str, spec: CreativeSpec) -> str:
        params = {"name": spec.name}
        if spec.link is None:
            params["object_story_id"] = spec.object_story_id
        else:
            params["object_story_spec"] = json.dumps(link_story_spec(spec.link))
        if spec.url_tags is not None:
            params["url_tags"] = spec.url_tags
        return await self._create(token, account_id, AdStep.CREATIVE, params)

    async def create_ad(self, token: SecretStr, account_id: str, spec: AdSpec) -> str:
        return await self._create(
            token,
            account_id,
            AdStep.AD,
            {
                "name": spec.name,
                "adset_id": spec.ad_set_id,
                "creative": json.dumps({"creative_id": spec.creative_id}),
                "status": "PAUSED",
            },
        )

    async def find_by_name(
        self, token: SecretStr, account_id: str, step: AdStep, name: str
    ) -> str | None:
        filtering = [{"field": "name", "operator": "EQUAL", "value": name}]
        body = await self._call(
            "GET",
            f"act_{account_id}/{EDGES[step]}",
            {"fields": "id,name", "filtering": json.dumps(filtering), "limit": _LOOKUP_LIMIT},
            token,
        )
        # Matched again here: the filter is not in every edge's reference.
        return next((item.id for item in _parse(_NamedList, body).data if item.name == name), None)

    async def set_status(self, token: SecretStr, object_id: str, status: MetaStatus) -> None:
        await self._call("POST", object_id, {"status": status}, token)

    async def set_budget(
        self, token: SecretStr, ad_set_id: str, budget_type: BudgetType, amount: int
    ) -> None:
        await self._call("POST", ad_set_id, {_budget_field(budget_type): str(amount)}, token)

    async def read_object(self, token: SecretStr, object_id: str) -> MetaObjectState:
        body = _parse(
            _ObjectBody,
            await self._call(
                "GET",
                object_id,
                {"fields": "status,effective_status,daily_budget,lifetime_budget"},
                token,
            ),
        )
        return MetaObjectState(
            status=body.status,
            effective_status=body.effective_status,
            daily_budget=_optional_int(body.daily_budget),
            lifetime_budget=_optional_int(body.lifetime_budget),
        )


def link_story_spec(link: LinkAdSpec) -> dict[str, object]:
    """object_story_spec for a link ad: link_data with the approved caption and image, and a
    call to action whose link must equal link_data.link (Meta's rule)."""
    data: dict[str, object] = {
        "link": link.link,
        "call_to_action": {"type": link.call_to_action, "value": {"link": link.link}},
    }
    if link.message:
        data["message"] = link.message
    if link.picture_url:
        data["picture"] = link.picture_url
    return {"page_id": link.page_id, "link_data": data}


@dataclass
class SimulatedObject:
    step: AdStep
    account_id: str
    name: str
    status: str
    daily_budget: int | None = None
    lifetime_budget: int | None = None
    spec: object | None = None


@dataclass
class SimulatedMetaAds:
    """A labelled stand-in for the Marketing API (ADS_MODE=simulator, never production; and the
    base of the test fake). Objects live in memory; nothing reaches Meta or spends money. Ids
    start with 9000 like the publishing simulator's."""

    objects: dict[str, SimulatedObject] = field(default_factory=dict)
    _counter: int = 0

    @property
    def simulated(self) -> bool:
        return True

    def _new(self, account_id: str, step: AdStep, name: str, spec: object) -> str:
        self._counter += 1
        object_id = f"9000{self._counter:011d}"
        self.objects[object_id] = SimulatedObject(step, account_id, name, "PAUSED", spec=spec)
        return object_id

    async def create_campaign(self, token: SecretStr, account_id: str, spec: CampaignSpec) -> str:
        return self._new(account_id, AdStep.CAMPAIGN, spec.name, spec)

    async def create_ad_set(self, token: SecretStr, account_id: str, spec: AdSetSpec) -> str:
        object_id = self._new(account_id, AdStep.AD_SET, spec.name, spec)
        self._apply_budget(self.objects[object_id], spec.budget_type, spec.budget_amount)
        return object_id

    async def create_creative(self, token: SecretStr, account_id: str, spec: CreativeSpec) -> str:
        return self._new(account_id, AdStep.CREATIVE, spec.name, spec)

    async def create_ad(self, token: SecretStr, account_id: str, spec: AdSpec) -> str:
        return self._new(account_id, AdStep.AD, spec.name, spec)

    async def find_by_name(
        self, token: SecretStr, account_id: str, step: AdStep, name: str
    ) -> str | None:
        return next(
            (
                object_id
                for object_id, item in self.objects.items()
                if item.step is step and item.account_id == account_id and item.name == name
            ),
            None,
        )

    def _get(self, object_id: str) -> SimulatedObject:
        found = self.objects.get(object_id)
        if found is None:
            raise MetaAdsError("Unsupported post request (simulated)", code=100)
        return found

    async def set_status(self, token: SecretStr, object_id: str, status: MetaStatus) -> None:
        self._get(object_id).status = status

    @staticmethod
    def _apply_budget(item: SimulatedObject, budget_type: BudgetType, amount: int) -> None:
        if budget_type is BudgetType.DAILY:
            item.daily_budget = amount
        else:
            item.lifetime_budget = amount

    async def set_budget(
        self, token: SecretStr, ad_set_id: str, budget_type: BudgetType, amount: int
    ) -> None:
        self._apply_budget(self._get(ad_set_id), budget_type, amount)

    async def read_object(self, token: SecretStr, object_id: str) -> MetaObjectState:
        item = self._get(object_id)
        return MetaObjectState(
            status=item.status,
            effective_status=item.status,
            daily_budget=item.daily_budget,
            lifetime_budget=item.lifetime_budget,
        )

    def count(self, step: AdStep) -> int:
        return sum(1 for item in self.objects.values() if item.step is step)


def build_meta_ads_api(settings: Settings, http: httpx.AsyncClient) -> MetaAdsApi | None:
    """The Marketing API for ADS_MODE: None when off (or live without META_APP_SECRET), the
    labelled simulator (settings refuse it in production), or the live API."""
    if settings.ads_mode == "simulator":
        logger.warning("ADS_MODE=simulator: ads are SIMULATED, nothing is sent to Meta")
        return SimulatedMetaAds()
    if settings.ads_mode == "live" and settings.meta_app_secret is not None:
        return HttpMetaAdsApi(
            http,
            graph_base_url=str(settings.meta_graph_base_url),
            version=settings.meta_graph_version,
            app_secret=settings.meta_app_secret,
        )
    return None
