"""Validation-only commands racing on committed data, each request on its own connection."""

import asyncio
from collections.abc import AsyncIterator, Sequence
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from asgi_lifespan import LifespanManager
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPrivateKey
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.pool import NullPool

from app.api.deps import ContextProviderDep, ContextTimeoutDep, SettingsDep, get_signing_keys
from app.api.routes.client_creatives import get_validation_only_ports
from app.main import create_app
from app.models.validation_only import ProposalTarget
from app.schemas.validations import Finding
from app.services.validation_only.components import default_validators
from app.services.validation_only.ports import (
    CorrectionsUnavailable,
    ProposedCorrection,
    ValidationOnlyPorts,
    ValidationSubject,
)
from tests.conftest import (
    AuthHeaders,
    IntegrationEnv,
    SeededTenant,
    Sessions,
    StaticKeys,
    store_validations,
)

API = "/v1/marketing/client-creatives"
CLEAN = "Learn about a research study near you. Taking part is voluntary."
NO_DISCLOSURE = "Learn about a study near you."


class TwoCaptionFixes:
    """SIMULATED NRC-11: two different caption corrections for the same version."""

    name = "simulated-nrc11"
    available = True

    async def propose(
        self, db: AsyncSession, subject: ValidationSubject, findings: Sequence[Finding]
    ) -> list[ProposedCorrection]:
        return [
            ProposedCorrection(
                target=ProposalTarget.CAPTION,
                reason="Add the disclosure.",
                original_text=subject.caption,
                proposed_text=text_,
            )
            for text_ in (CLEAN, f"{CLEAN} Ask us how.")
        ]

    async def apply_to_media(
        self, db: AsyncSession, subject: ValidationSubject, correction: ProposedCorrection
    ) -> UUID:
        raise CorrectionsUnavailable("SIMULATED")


@pytest.fixture
async def http(
    committed_tenant: SeededTenant, signing_key: RSAPrivateKey
) -> AsyncIterator[httpx.AsyncClient]:
    async def ports(
        context_provider: ContextProviderDep,
        context_timeout: ContextTimeoutDep,
        settings: SettingsDep,
    ) -> ValidationOnlyPorts:
        return ValidationOnlyPorts(
            validators=default_validators(context_provider, context_timeout, settings),
            corrections=TwoCaptionFixes(),
        )

    app: FastAPI = create_app()
    app.dependency_overrides[get_signing_keys] = lambda: StaticKeys(signing_key)
    app.dependency_overrides[get_validation_only_ports] = ports
    async with (
        LifespanManager(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client,
    ):
        yield client


async def _count(
    test_env: IntegrationEnv, table: str, tenant: SeededTenant, where: str = "true"
) -> int:
    engine = create_async_engine(
        test_env.test_migration_database_url.get_secret_value(), poolclass=NullPool
    )
    async with engine.connect() as conn:
        # Table names and filters come from the tests below, never from input.
        value = await conn.scalar(
            text(f"SELECT count(*) FROM {table} WHERE tenant_id = :t AND {where}"),  # noqa: S608
            {"t": tenant.tenant_id},
        )
    await engine.dispose()
    return int(value or 0)


def _headers(
    auth: AuthHeaders, tenant: SeededTenant, *, key: str | None = None, version: int | None = None
) -> dict[str, str]:
    headers = auth("creator-a", tenant.tenant_id, **{"Idempotency-Key": key or uuid4().hex})
    if version is not None:
        headers["If-Match"] = f'"{version}"'
    return headers


async def _create(
    http: httpx.AsyncClient, auth: AuthHeaders, tenant: SeededTenant, key: str | None = None
) -> httpx.Response:
    return await http.post(
        API,
        headers=_headers(auth, tenant, key=key),
        json={
            "study_id": str(tenant.study_id),
            "language": "en",
            "channel": "facebook",
            "post_format": "feed_image",
            "caption": NO_DISCLOSURE,
        },
    )


async def _with_proposals(
    http: httpx.AsyncClient, auth: AuthHeaders, tenant: SeededTenant, worker: Sessions
) -> tuple[str, list[dict[str, Any]]]:
    created = await _create(http, auth, tenant)
    creative_id: str = created.json()["id"]
    report = await http.post(
        f"{API}/{creative_id}/validation-reports",
        headers=_headers(auth, tenant),
        json={"version": 1},
    )
    assert report.status_code == 201, report.text
    # Proposals need a finished report: the worker stores the caption's run, then a refresh.
    await store_validations(worker)
    refreshed = await http.post(
        f"{API}/{creative_id}/validation-reports/{report.json()['report_id']}/refresh",
        headers=_headers(auth, tenant),
        json={},
    )
    assert refreshed.status_code == 200, refreshed.text
    assert refreshed.json()["state"] == "SUCCEEDED", refreshed.text
    proposals = await http.post(
        f"{API}/{creative_id}/correction-proposals", headers=_headers(auth, tenant)
    )
    assert proposals.status_code == 201, proposals.text
    items: list[dict[str, Any]] = proposals.json()["items"]
    return creative_id, items


async def test_two_corrections_accepted_at_once_make_one_version(
    http: httpx.AsyncClient,
    committed_tenant: SeededTenant,
    signing_key: RSAPrivateKey,
    test_env: IntegrationEnv,
    committed_worker_sessions: Sessions,
) -> None:
    auth = AuthHeaders(signing_key)
    creative_id, items = await _with_proposals(
        http, auth, committed_tenant, committed_worker_sessions
    )

    responses = await asyncio.gather(
        *(
            http.post(
                f"{API}/{creative_id}/correction-proposals/{item['proposal_id']}/accept",
                headers=_headers(auth, committed_tenant, version=1),
                json={},
            )
            for item in items
        )
    )

    assert sorted(response.status_code for response in responses) == [200, 412]
    assert await _count(test_env, "client_creative_versions", committed_tenant) == 2
    accepted = await http.get(
        f"{API}/{creative_id}/correction-proposals",
        headers=_headers(auth, committed_tenant),
        params={"version": 1},
    )
    assert sorted(item["status"] for item in accepted.json()["items"]) == [
        "ACCEPTED",
        "SUPERSEDED",
    ]


async def test_one_correction_accepted_twice_at_once_applies_once(
    http: httpx.AsyncClient,
    committed_tenant: SeededTenant,
    signing_key: RSAPrivateKey,
    test_env: IntegrationEnv,
    committed_worker_sessions: Sessions,
) -> None:
    auth = AuthHeaders(signing_key)
    creative_id, items = await _with_proposals(
        http, auth, committed_tenant, committed_worker_sessions
    )
    path = f"{API}/{creative_id}/correction-proposals/{items[0]['proposal_id']}/accept"

    responses = await asyncio.gather(
        *(
            http.post(path, headers=_headers(auth, committed_tenant, version=1), json={})
            for _ in "ab"
        )
    )

    codes = sorted(response.status_code for response in responses)
    assert codes[0] == 200
    assert codes[1] in {409, 412}
    assert await _count(test_env, "client_creative_versions", committed_tenant) == 2
    accepts = "operation = 'accept_correction'"
    assert await _count(test_env, "usage_events", committed_tenant, accepts) == 1


async def test_duplicate_create_sent_at_once_stores_one_creative(
    http: httpx.AsyncClient,
    committed_tenant: SeededTenant,
    signing_key: RSAPrivateKey,
    test_env: IntegrationEnv,
) -> None:
    auth = AuthHeaders(signing_key)

    responses = await asyncio.gather(
        *(_create(http, auth, committed_tenant, key="nrc40-race-create") for _ in range(3))
    )

    assert {response.status_code for response in responses} == {201}
    assert len({response.json()["id"] for response in responses}) == 1
    assert await _count(test_env, "client_creatives", committed_tenant) == 1


async def test_two_manual_replacements_at_once_make_one_version(
    http: httpx.AsyncClient,
    committed_tenant: SeededTenant,
    signing_key: RSAPrivateKey,
    test_env: IntegrationEnv,
) -> None:
    auth = AuthHeaders(signing_key)
    creative_id = (await _create(http, auth, committed_tenant)).json()["id"]

    responses = await asyncio.gather(
        *(
            http.post(
                f"{API}/{creative_id}/versions",
                headers=_headers(auth, committed_tenant, version=1),
                json={"caption": caption},
            )
            for caption in (CLEAN, f"{CLEAN} Call us.")
        )
    )

    assert sorted(response.status_code for response in responses) == [201, 412]
    assert await _count(test_env, "client_creative_versions", committed_tenant) == 2
    assert await _count(test_env, "validation_reports", committed_tenant) == 1
