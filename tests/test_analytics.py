# Analytics (NRC-45): generation, validation and social figures, scope, time zones and freshness.
# Seeded rows are synthetic; the end-to-end jobs run against the SIMULATED image provider.

import dataclasses
import json
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy import insert, text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.core.config import get_settings
from app.models import (
    Asset,
    Creative,
    CreativeVersion,
    CreditReservation,
    Job,
    Membership,
    MembershipStudy,
    PolicyBundle,
    ValidationRun,
)
from app.models.enums import (
    BundleLifecycleState,
    Channel,
    ExecutionState,
    Language,
    PostFormat,
)
from app.models.jobs import ReservationState, SpendState
from app.schemas.analytics import AnalyticsNetwork, CanonicalMetric, SpendByModel
from app.services.analytics.channel_metrics import CHANNEL_CAPABILITIES
from app.services.analytics.common import usd_from_micros
from app.workers.connector import run_once
from tests.conftest import (
    AuthHeaders,
    FakeSink,
    ScriptedProvider,
    SeededTenant,
    Sessions,
    World,
    _creative,
    _post_job,
    _spend,
    as_role,
    as_tenant_owner,
    store_validations,
)

GENERATION = "/v1/marketing/analytics/generation"
VALIDATION = "/v1/marketing/analytics/validation"
SOCIAL = "/v1/marketing/analytics/social"
# A closed window in the past, so the seeded figures are final.
DAY = date(2026, 11, 10)
NOON = datetime(2026, 11, 10, 12, 0, tzinfo=UTC)
CLOSED = {"from_date": "2026-11-10", "to_date": "2026-11-10", "time_zone": "UTC"}


@pytest.fixture
async def members(connection: AsyncConnection, world: World) -> None:
    # admin-a and publisher-a in tenant A (both studies); admin-b in tenant B.
    for tenant, sub, role in (
        (world.a, "admin-a", "admin"),
        (world.a, "publisher-a", "publisher"),
        (world.b, "admin-b", "admin"),
    ):
        async with as_tenant_owner(connection, tenant.tenant_id):
            await connection.execute(
                insert(Membership).values(tenant_id=tenant.tenant_id, user_sub=sub, roles=[role])
            )
            await connection.execute(
                insert(MembershipStudy),
                [
                    {"tenant_id": tenant.tenant_id, "user_sub": sub, "study_id": study}
                    for study in (tenant.study_id, tenant.closed_study_id)
                ],
            )


async def _seed_creative(conn: AsyncConnection, tenant: SeededTenant) -> UUID:
    creative_id = uuid4()
    async with as_tenant_owner(conn, tenant.tenant_id):
        await conn.execute(
            insert(Creative).values(
                id=creative_id,
                tenant_id=tenant.tenant_id,
                study_id=tenant.study_id,
                original_prompt="[SYNTHETIC] Invite adults to learn about the study.",
                current_version=1,
                created_by="creator-a",
            )
        )
        await conn.execute(
            insert(CreativeVersion).values(
                tenant_id=tenant.tenant_id,
                creative_id=creative_id,
                version=1,
                prompt="[SYNTHETIC] Invite adults to learn about the study.",
                study_snapshot_id=tenant.snapshot_id,
                language=Language.EN,
                channel=Channel.FACEBOOK,
                post_format=PostFormat.FEED_IMAGE,
                created_by="creator-a",
            )
        )
    return creative_id


async def _seed_job(
    conn: AsyncConnection,
    tenant: SeededTenant,
    creative_id: UUID,
    *,
    created_at: datetime = NOON,
    reservation: ReservationState | None = None,
    **fields: Any,
) -> UUID:
    job_id = uuid4()
    values: dict[str, Any] = {
        "id": job_id,
        "tenant_id": tenant.tenant_id,
        "kind": "image_generation",
        "creative_id": creative_id,
        "creative_version": 1,
        "study_snapshot_id": tenant.snapshot_id,
        "study_snapshot_version": 1,
        "state": ExecutionState.SUCCEEDED,
        "attempt_count": 0,
        "max_attempts": 3,
        "deadline_at": created_at + timedelta(hours=1),
        "provider": "simulator",
        "model": "simulator-v1",
        "created_by": "creator-a",
        "created_at": created_at,
        "updated_at": created_at,
        **fields,
    }
    async with as_tenant_owner(conn, tenant.tenant_id):
        await conn.execute(insert(Job).values(values))
        if reservation is not None:
            committed = 1 if reservation is ReservationState.COMMITTED else 0
            await conn.execute(
                insert(CreditReservation).values(
                    tenant_id=tenant.tenant_id,
                    job_id=job_id,
                    units_reserved=1,
                    units_committed=committed,
                    state=reservation,
                    created_at=created_at,
                    updated_at=created_at,
                )
            )
    return job_id


async def _seed_asset(conn: AsyncConnection, tenant: SeededTenant, job_id: UUID, cid: UUID) -> UUID:
    asset_id = uuid4()
    async with as_tenant_owner(conn, tenant.tenant_id):
        await conn.execute(
            insert(Asset).values(
                id=asset_id,
                tenant_id=tenant.tenant_id,
                creative_id=cid,
                creative_version=1,
                job_id=job_id,
                origin="generated",
                bucket="fake",
                s3_key=f"synthetic/{uuid4()}.png",
                mime_type="image/png",
                width_px=1080,
                height_px=1080,
                size_bytes=1024,
                checksum_sha256="0" * 64,
                created_by="creator-a",
                created_at=NOON,
            )
        )
    return asset_id


async def _with_policy(conn: AsyncConnection, tenant: SeededTenant) -> SeededTenant:
    # Tenant B is seeded without a policy; its own validation runs need one.
    bundle_id = uuid4()
    async with as_tenant_owner(conn, tenant.tenant_id):
        await conn.execute(
            insert(PolicyBundle).values(
                id=bundle_id,
                tenant_id=tenant.tenant_id,
                version=1,
                name="[SYNTHETIC] Tenant B policy",
                source_ref="synthetic:test-fixture",
                rules=[],
                is_synthetic=True,
                approved_by="synthetic-fixture",
                approved_at=NOON,
                lifecycle_state=BundleLifecycleState.ACTIVE,
            )
        )
    return dataclasses.replace(tenant, policy_bundle_id=bundle_id)


def _rule(rule_id: str, result: str, *, mandatory: bool = True) -> dict[str, object]:
    return {
        "rule_id": rule_id,
        "rule_version": 1,
        "mandatory": mandatory,
        "result": result,
        "reason": None,
    }


async def _seed_run(
    conn: AsyncConnection,
    tenant: SeededTenant,
    creative_id: UUID,
    outcome: str,
    *,
    created_at: datetime = NOON,
    input_kind: str = "brief",
    rules: list[dict[str, object]] | None = None,
    gaps: list[dict[str, object]] | None = None,
    asset_id: UUID | None = None,
    source_run_id: UUID | None = None,
) -> UUID:
    assert tenant.policy_bundle_id is not None
    run_id = uuid4()
    async with as_tenant_owner(conn, tenant.tenant_id):
        await conn.execute(
            insert(ValidationRun).values(
                id=run_id,
                asset_id=asset_id,
                source_run_id=source_run_id,
                tenant_id=tenant.tenant_id,
                creative_id=creative_id,
                creative_version=1,
                input_kind=input_kind,
                state=ExecutionState.SUCCEEDED,
                outcome=outcome,
                input_hash="0" * 64,
                policy_bundle_id=tenant.policy_bundle_id,
                policy_bundle_version=1,
                study_snapshot_version=1,
                context_manifest_id=None,
                result={
                    "gates": [],
                    "rule_results": rules or [],
                    "findings": [],
                    "coverage_gaps": gaps or [],
                },
                created_by="creator-a",
                created_at=created_at,
                evaluated_at=created_at,
            )
        )
    return run_id


async def _get(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    path: str,
    sub: str,
    tenant: SeededTenant,
    **params: str,
) -> httpx.Response:
    return await client.get(path, headers=auth(sub, tenant.tenant_id), params=params or CLOSED)


# ---- Generation


@pytest.fixture
async def seeded_jobs(connection: AsyncConnection, world: World, members: None) -> UUID:
    cid = await _seed_creative(connection, world.a)
    ok_fast = await _seed_job(
        connection,
        world.a,
        cid,
        reservation=ReservationState.COMMITTED,
        completed_at=NOON + timedelta(seconds=10),
        provider_spend_state=SpendState.COMMITTED,
        provider_cost_estimate_usd_micros=94_000,
        provider_cost_actual_usd_micros=80_000,
    )
    await _seed_asset(connection, world.a, ok_fast, cid)
    await _seed_job(
        connection,
        world.a,
        cid,
        reservation=ReservationState.COMMITTED,
        attempt_count=2,
        completed_at=NOON + timedelta(seconds=30),
        provider_spend_state=SpendState.COMMITTED,
        provider_cost_estimate_usd_micros=94_000,
    )
    await _seed_job(
        connection,
        world.a,
        cid,
        state=ExecutionState.FAILED,
        reservation=ReservationState.RELEASED,
        attempt_count=3,
        failure_code="PROVIDER_REJECTED",
        completed_at=NOON + timedelta(seconds=5),
        provider_spend_state=SpendState.RELEASED,
        provider_cost_estimate_usd_micros=94_000,
    )
    await _seed_job(
        connection,
        world.a,
        cid,
        state=ExecutionState.UNKNOWN,
        reservation=ReservationState.HELD,
        provider_spend_state=SpendState.RESERVED,
        provider_cost_estimate_usd_micros=94_000,
    )
    # Outside the window (the next UTC day): never counted.
    await _seed_job(connection, world.a, cid, created_at=NOON + timedelta(days=1))
    # Tenant B's job on the same day: never counted for tenant A.
    cid_b = await _seed_creative(connection, world.b)
    await _seed_job(connection, world.b, cid_b)
    await as_role(connection, "marketing_app")
    return cid


async def test_generation_counts_outcomes_attempts_durations_and_credits(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, seeded_jobs: UUID
) -> None:
    response = await _get(client, auth, GENERATION, "admin-a", world.a)

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["totals"] == {
        "jobs": 4,
        "succeeded": 2,
        "failed": 1,
        "cancelled": 0,
        "unknown": 1,
        "needs_review": 0,
        "in_progress": 0,
        "failed_attempts": 5,
        "jobs_with_failed_attempts": 2,
        "success_rate": pytest.approx(0.6667),
        "assets_generated": 1,
    }
    states = {row["state"]: row["jobs"] for row in body["by_state"]}
    assert states == {state.value: states[state.value] for state in ExecutionState}
    assert (states["SUCCEEDED"], states["FAILED"], states["UNKNOWN"]) == (2, 1, 1)
    assert body["durations"] == {
        "sample_jobs": 2,
        "mean_ms": 20_000,
        "p50_ms": 20_000,
        "p95_ms": 29_000,
        "max_ms": 30_000,
    }
    assert body["top_failure_codes"] == [{"failure_code": "PROVIDER_REJECTED", "jobs": 1}]
    assert body["by_model"] == [
        {
            "provider": "simulator",
            "model": "simulator-v1",
            "jobs": 4,
            "succeeded": 2,
            "failed": 1,
            "unknown": 1,
        }
    ]
    assert body["daily"] == [{"day": "2026-11-10", "jobs": 4, "succeeded": 2, "failed": 1}]
    assert body["credits"] == {
        "reservations": 4,
        "reserved": 0,
        "held": 1,
        "committed": 2,
        "released": 1,
        "units_reserved": 4,
        "units_committed": 2,
        "units_outstanding": 1,
    }


async def test_spend_keeps_reported_and_estimated_cost_apart(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, seeded_jobs: UUID
) -> None:
    spend = (await _get(client, auth, GENERATION, "admin-a", world.a)).json()["spend"]

    assert spend["status"] == "available"
    # Money is a decimal string with six places, never a JSON number.
    assert spend["ledger_committed_usd"] == "0.174000"
    assert (spend["provider_reported_usd"], spend["provider_reported_jobs"]) == ("0.080000", 1)
    assert (spend["estimate_only_usd"], spend["estimate_only_jobs"]) == ("0.094000", 1)
    assert (spend["reserved_usd"], spend["reserved_jobs"]) == ("0.094000", 1)
    assert (spend["released_jobs"], spend["unreserved_jobs"]) == (1, 0)
    assert spend["by_model"][0]["ledger_committed_usd"] == "0.174000"
    # Confirmed billing is never derived from estimates.
    assert spend["confirmed_billed"]["status"] == "unavailable"
    assert spend["confirmed_billed"]["depends_on"] == ["NRC-42"]
    # No generated image has passed an image check yet: no cost per usable output, not zero.
    assert spend["cost_per_usable_output"] == {
        "status": "available",
        "currency": "USD",
        "usable_outputs": 0,
        "cost_usd": None,
    }


async def test_cost_per_usable_output_counts_each_asset_by_its_latest_image_run(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    members: None,
    connection: AsyncConnection,
) -> None:
    cid = await _seed_creative(connection, world.a)
    assets = []
    for estimate in (100_000, 100_000, 100_001):
        job = await _seed_job(
            connection,
            world.a,
            cid,
            provider_spend_state=SpendState.COMMITTED,
            provider_cost_estimate_usd_micros=estimate,
        )
        assets.append(await _seed_asset(connection, world.a, job, cid))
    passed, corrected, regressed = assets
    later = NOON + timedelta(hours=1)
    # passed: PASS, then the same result copied for another request (one asset, not two).
    source = await _seed_run(connection, world.a, cid, "PASS", input_kind="image", asset_id=passed)
    await _seed_run(
        connection,
        world.a,
        cid,
        "PASS",
        input_kind="image",
        asset_id=passed,
        source_run_id=source,
        created_at=later,
    )
    # corrected: FAIL then PASS. regressed: PASS then FAIL, so it is not usable now. Image runs
    # after the window still count: the asset is judged by its latest check.
    await _seed_run(connection, world.a, cid, "FAIL", input_kind="image", asset_id=corrected)
    await _seed_run(
        connection,
        world.a,
        cid,
        "PASS",
        input_kind="image",
        asset_id=corrected,
        created_at=NOON + timedelta(days=2),
    )
    await _seed_run(connection, world.a, cid, "PASS", input_kind="image", asset_id=regressed)
    await _seed_run(
        connection, world.a, cid, "FAIL", input_kind="image", asset_id=regressed, created_at=later
    )
    # Tenant B's usable image is never tenant A's.
    tenant_b = await _with_policy(connection, world.b)
    cid_b = await _seed_creative(connection, tenant_b)
    job_b = await _seed_job(
        connection,
        tenant_b,
        cid_b,
        provider_spend_state=SpendState.COMMITTED,
        provider_cost_estimate_usd_micros=100_000,
    )
    asset_b = await _seed_asset(connection, tenant_b, job_b, cid_b)
    await _seed_run(connection, tenant_b, cid_b, "PASS", input_kind="image", asset_id=asset_b)
    await as_role(connection, "marketing_app")

    spend = (await _get(client, auth, GENERATION, "admin-a", world.a)).json()["spend"]

    assert spend["ledger_committed_usd"] == "0.300001"
    # 300,001 micro-USD over 2 usable outputs = 150,000.5, rounded half up.
    assert spend["cost_per_usable_output"] == {
        "status": "available",
        "currency": "USD",
        "usable_outputs": 2,
        "cost_usd": "0.150001",
    }
    body_b = (await _get(client, auth, GENERATION, "admin-b", world.b)).json()
    assert body_b["spend"]["cost_per_usable_output"]["usable_outputs"] == 1
    assert body_b["spend"]["cost_per_usable_output"]["cost_usd"] == "0.100000"


@pytest.mark.parametrize("sub", ["reviewer-a", "publisher-a"])
async def test_spend_is_unavailable_without_spend_read(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, seeded_jobs: UUID, sub: str
) -> None:
    body = (await _get(client, auth, GENERATION, sub, world.a)).json()

    assert body["spend"] == {
        "status": "unavailable",
        "reason": "NOT_PERMITTED",
        "message": "Provider spend is shown to tenant admins only.",
        "depends_on": [],
    }
    assert body["totals"]["jobs"] == 4


async def test_creator_role_cannot_read_analytics(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World
) -> None:
    for path in (GENERATION, VALIDATION, SOCIAL):
        response = await _get(client, auth, path, "creator-a", world.a)
        assert response.status_code == 403
        assert response.json()["code"] == "FORBIDDEN"


async def test_analytics_needs_a_token(client: httpx.AsyncClient, world: World) -> None:
    response = await client.get(
        GENERATION, headers={"X-Tenant-Id": str(world.a.tenant_id)}, params=CLOSED
    )

    assert response.status_code == 401


async def test_another_tenants_figures_are_refused_and_never_mixed(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, seeded_jobs: UUID
) -> None:
    # A member of B asking for A is refused outright.
    refused = await _get(client, auth, GENERATION, "admin-b", world.a)
    assert refused.status_code == 403
    # In B, only B's single job counts, never A's four.
    own = (await _get(client, auth, GENERATION, "admin-b", world.b)).json()
    assert own["totals"]["jobs"] == 1
    # A's study id from B is not found, not counted.
    foreign = await _get(
        client, auth, GENERATION, "admin-b", world.b, **CLOSED, study_id=str(world.a.study_id)
    )
    assert foreign.status_code == 404


async def test_study_filter_counts_only_that_study(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, seeded_jobs: UUID
) -> None:
    open_study = await _get(
        client, auth, GENERATION, "admin-a", world.a, **CLOSED, study_id=str(world.a.study_id)
    )
    closed_study = await _get(
        client,
        auth,
        GENERATION,
        "admin-a",
        world.a,
        **CLOSED,
        study_id=str(world.a.closed_study_id),
    )

    assert open_study.json()["totals"]["jobs"] == 4
    assert closed_study.json()["totals"]["jobs"] == 0


async def test_empty_window_has_null_rates_not_zero(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, members: None
) -> None:
    body = (await _get(client, auth, GENERATION, "admin-a", world.a)).json()
    validation = (await _get(client, auth, VALIDATION, "admin-a", world.a)).json()

    assert body["totals"]["jobs"] == 0
    assert body["totals"]["success_rate"] is None
    assert body["durations"]["p50_ms"] is None
    assert validation["totals"]["pass_rate"] is None
    assert validation["rules_with_issues"] == 0


# ---- Time zones and freshness


async def test_local_day_follows_the_requested_time_zone(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    members: None,
    connection: AsyncConnection,
) -> None:
    cid = await _seed_creative(connection, world.a)
    # 20:00 UTC on 30 Nov is 01:30 on 1 Dec in India.
    await _seed_job(connection, world.a, cid, created_at=datetime(2026, 11, 30, 20, tzinfo=UTC))
    await as_role(connection, "marketing_app")
    day = {"from_date": "2026-12-01", "to_date": "2026-12-01"}

    kolkata = (
        await _get(client, auth, GENERATION, "admin-a", world.a, **day, time_zone="Asia/Kolkata")
    ).json()
    utc = (await _get(client, auth, GENERATION, "admin-a", world.a, **day, time_zone="UTC")).json()

    assert kolkata["totals"]["jobs"] == 1
    assert kolkata["daily"] == [{"day": "2026-12-01", "jobs": 1, "succeeded": 1, "failed": 0}]
    assert kolkata["window"]["start_at"] == "2026-11-30T18:30:00Z"
    assert kolkata["window"]["end_at"] == "2026-12-01T18:30:00Z"
    assert utc["totals"]["jobs"] == 0


async def test_dst_end_day_is_twenty_five_hours_long(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    members: None,
    connection: AsyncConnection,
) -> None:
    cid = await _seed_creative(connection, world.a)
    # 23:30 local on 1 Nov 2026 in New York, after clocks went back (EST, UTC-5).
    await _seed_job(connection, world.a, cid, created_at=datetime(2026, 11, 2, 4, 30, tzinfo=UTC))
    await as_role(connection, "marketing_app")

    body = (
        await _get(
            client,
            auth,
            GENERATION,
            "admin-a",
            world.a,
            from_date="2026-11-01",
            to_date="2026-11-01",
            time_zone="America/New_York",
        )
    ).json()

    assert body["window"]["start_at"] == "2026-11-01T04:00:00Z"
    assert body["window"]["end_at"] == "2026-11-02T05:00:00Z"
    assert body["totals"]["jobs"] == 1


async def test_unsettled_jobs_and_open_periods_are_never_complete(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    members: None,
    connection: AsyncConnection,
) -> None:
    cid = await _seed_creative(connection, world.a)
    await _seed_job(
        connection,
        world.a,
        cid,
        state=ExecutionState.RUNNING,
        reservation=ReservationState.RESERVED,
        updated_at=NOON + timedelta(minutes=5),
    )
    await as_role(connection, "marketing_app")
    today = datetime.now(UTC).date()

    closed = (await _get(client, auth, GENERATION, "admin-a", world.a)).json()
    open_period = (
        await _get(
            client,
            auth,
            GENERATION,
            "admin-a",
            world.a,
            from_date=str(today),
            to_date=str(today + timedelta(days=1)),
            time_zone="UTC",
        )
    ).json()

    sources = {source["source"]: source for source in closed["sources"]}
    assert closed["window"]["period_closed"] is True
    assert sources["jobs"]["unsettled_records"] == 1
    assert sources["jobs"]["complete"] is False
    assert sources["jobs"]["latest_record_at"] == "2026-11-10T12:05:00Z"
    assert sources["credit_reservations"]["unsettled_records"] == 1
    assert sources["assets"] == {
        "status": "live",
        "source": "assets",
        "as_of": closed["window"]["as_of"],
        "latest_record_at": None,
        "unsettled_records": 0,
        "complete": True,
    }
    assert closed["totals"]["in_progress"] == 1
    assert open_period["window"]["period_closed"] is False
    assert all(source["complete"] is False for source in open_period["sources"])


async def test_settled_closed_period_is_complete(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, seeded_jobs: UUID
) -> None:
    body = (await _get(client, auth, GENERATION, "admin-a", world.a)).json()
    sources = {source["source"]: source for source in body["sources"]}

    # The UNKNOWN job (credits held) keeps jobs and credits open; assets are final.
    assert sources["jobs"]["complete"] is False
    assert sources["credit_reservations"]["complete"] is False
    assert sources["assets"]["complete"] is True
    assert datetime.fromisoformat(body["window"]["as_of"]) > NOON


@pytest.mark.parametrize(
    ("params", "code"),
    [
        ({**CLOSED, "time_zone": "Mars/Olympus_Mons"}, "UNKNOWN_TIME_ZONE"),
        ({**CLOSED, "time_zone": "UTC; DROP TABLE jobs"}, "VALIDATION_FAILED"),
        ({**CLOSED, "from_date": "2026-11-11"}, "VALIDATION_FAILED"),
        (
            {"from_date": "2025-01-01", "to_date": "2026-01-02", "time_zone": "UTC"},
            "VALIDATION_FAILED",
        ),
        ({"from_date": "2026-11-10", "to_date": "2026-11-10"}, "VALIDATION_FAILED"),
        ({**CLOSED, "limit": "5"}, "VALIDATION_FAILED"),
    ],
)
async def test_invalid_filters_are_rejected(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    members: None,
    params: dict[str, str],
    code: str,
) -> None:
    response = await client.get(
        GENERATION, headers=auth("admin-a", world.a.tenant_id), params=params
    )

    assert response.status_code == 422
    assert response.json()["code"] == code


async def test_longest_allowed_range_is_accepted(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, members: None
) -> None:
    response = await _get(
        client,
        auth,
        VALIDATION,
        "admin-a",
        world.a,
        from_date="2025-11-10",
        to_date="2026-11-10",
        time_zone="Asia/Kolkata",
    )

    assert response.status_code == 200
    assert len(response.json()["daily"]) == 366


async def test_responses_are_never_cached(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, members: None
) -> None:
    for path in (GENERATION, VALIDATION, SOCIAL):
        response = await _get(client, auth, path, "admin-a", world.a)
        assert response.status_code == 200
        assert response.headers["Cache-Control"] == "no-store"


# ---- Validation


async def test_validation_outcomes_rule_issues_coverage_and_corrections(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    members: None,
    connection: AsyncConnection,
) -> None:
    first, second, third = [await _seed_creative(connection, world.a) for _ in range(3)]
    # first: FAIL then PASS (corrected). second: PASS at once. third: NEEDS_REVIEW only.
    await _seed_run(
        connection,
        world.a,
        first,
        "FAIL",
        rules=[_rule("R-CURE", "FAIL"), _rule("R-COMP", "PASS")],
    )
    await _seed_run(
        connection,
        world.a,
        first,
        "PASS",
        created_at=NOON + timedelta(hours=1),
        rules=[_rule("R-CURE", "PASS")],
    )
    await _seed_run(connection, world.a, second, "PASS", rules=[_rule("R-COMP", "PASS")])
    await _seed_run(
        connection,
        world.a,
        third,
        "NEEDS_REVIEW",
        input_kind="text",
        rules=[_rule("R-CURE", "FAIL"), _rule("R-PAY", "UNABLE_TO_ASSESS", mandatory=False)],
        gaps=[{"rule_id": None, "reason": "Policy evidence was not gathered (GRAPH_MISSING)."}],
    )
    await as_role(connection, "marketing_app")

    body = (await _get(client, auth, VALIDATION, "reviewer-a", world.a)).json()

    assert body["totals"] == {
        "runs": 4,
        "finished": 4,
        "passed": 2,
        "failed": 1,
        "needs_review": 1,
        "pass_rate": 0.5,
        "fail_rate": 0.25,
        "needs_review_rate": 0.25,
    }
    kinds = {row["input_kind"]: row for row in body["by_input_kind"]}
    assert (kinds["brief"]["runs"], kinds["text"]["runs"]) == (3, 1)
    assert kinds["text"]["needs_review_rate"] == 1.0
    assert body["rule_issues"] == [
        {
            "rule_id": "R-CURE",
            "mandatory": True,
            "failed": 2,
            "needs_review": 0,
            "unable_to_assess": 0,
        },
        {
            "rule_id": "R-PAY",
            "mandatory": False,
            "failed": 0,
            "needs_review": 0,
            "unable_to_assess": 1,
        },
    ]
    assert body["rules_with_issues"] == 2
    assert body["coverage"] == {
        "runs_with_gaps": 1,
        "gaps_total": 1,
        # Seeded runs store no manifest, so every one of them lacks policy context.
        "runs_without_policy_context": 4,
        "by_rule": [{"rule_id": None, "gaps": 1}],
    }
    assert body["corrections"] == {
        "items_checked": 3,
        "passed_first_run": 1,
        "passed_after_correction": 1,
        "not_passed": 1,
        "revalidation_runs": 1,
    }
    assert body["daily"] == [
        {"day": "2026-11-10", "runs": 4, "passed": 2, "failed": 1, "needs_review": 1}
    ]
    assert body["sources"][0]["source"] == "validation_runs"
    assert body["sources"][0]["complete"] is True


async def test_image_validation_counts_zero_when_no_image_was_checked(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, members: None
) -> None:
    body = (await _get(client, auth, VALIDATION, "reviewer-a", world.a)).json()

    assert body["image"]["status"] == "available"
    assert (body["image"]["runs"], body["image"]["assets_checked"]) == (0, 0)
    assert body["image"]["pass_rate"] is None
    assert [row["input_kind"] for row in body["by_input_kind"]] == ["brief", "text"]


async def test_image_validation_counts_runs_and_each_asset_once(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    members: None,
    connection: AsyncConnection,
) -> None:
    cid = await _seed_creative(connection, world.a)
    first, second = [
        await _seed_asset(connection, world.a, await _seed_job(connection, world.a, cid), cid)
        for _ in range(2)
    ]
    later = NOON + timedelta(hours=1)
    # first: FAIL, then PASS, then that PASS copied for a second request. second: PASS, then
    # NEEDS_REVIEW (its latest), so it is checked but not passed.
    await _seed_run(connection, world.a, cid, "FAIL", input_kind="image", asset_id=first)
    source = await _seed_run(
        connection, world.a, cid, "PASS", input_kind="image", asset_id=first, created_at=later
    )
    await _seed_run(
        connection,
        world.a,
        cid,
        "PASS",
        input_kind="image",
        asset_id=first,
        source_run_id=source,
        created_at=later + timedelta(minutes=5),
    )
    await _seed_run(connection, world.a, cid, "PASS", input_kind="image", asset_id=second)
    await _seed_run(
        connection,
        world.a,
        cid,
        "NEEDS_REVIEW",
        input_kind="image",
        asset_id=second,
        created_at=later,
    )
    # A text run and tenant B's image run are not tenant A's image figures.
    await _seed_run(connection, world.a, cid, "PASS")
    tenant_b = await _with_policy(connection, world.b)
    cid_b = await _seed_creative(connection, tenant_b)
    asset_b = await _seed_asset(
        connection, tenant_b, await _seed_job(connection, tenant_b, cid_b), cid_b
    )
    await _seed_run(connection, tenant_b, cid_b, "PASS", input_kind="image", asset_id=asset_b)
    await as_role(connection, "marketing_app")

    body = (await _get(client, auth, VALIDATION, "reviewer-a", world.a)).json()

    assert body["image"] == {
        "status": "available",
        "input_kind": "image",
        "runs": 5,
        "finished": 5,
        "passed": 3,
        "failed": 1,
        "needs_review": 1,
        "pass_rate": 0.6,
        "fail_rate": 0.2,
        "needs_review_rate": 0.2,
        "assets_checked": 2,
        "assets_passed": 1,
        "reused_runs": 1,
    }
    assert body["totals"]["runs"] == 6
    # Corrections stay per brief and text item; image runs are not items there.
    assert body["corrections"]["items_checked"] == 1


# ---- Social


async def test_social_sections_without_data_are_zero_counts_or_unavailable(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, members: None
) -> None:
    # Live sections count nothing in an empty window; NRC-42's sections stay unavailable.
    # tests/test_social_analytics.py covers the figures.
    body = (await _get(client, auth, SOCIAL, "publisher-a", world.a)).json()

    assert body["approvals"]["status"] == "available"
    assert body["approvals"]["approved"] == 0
    assert body["publications"]["published"] == 0
    assert body["engagement"]["posts"] == []
    assert body["engagement"]["networks_collected"] == ["facebook", "instagram"]
    assert body["per_post_usage"]["depends_on"] == ["NRC-42"]
    assert body["cost_per_published_post"]["depends_on"] == ["NRC-42"]
    sources = {source["source"]: source["status"] for source in body["sources"]}
    assert sources == {
        "approvals": "live",
        "publications": "live",
        "social_insights": "live",
        "usage_ledger": "unavailable",
    }
    # No number anywhere in the unavailable sections.
    for section in ("per_post_usage", "cost_per_published_post"):
        assert not any(isinstance(value, int | float) for value in body[section].values())


async def test_every_network_maps_every_metric(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, members: None
) -> None:
    channels = (await _get(client, auth, SOCIAL, "publisher-a", world.a)).json()[
        "channel_capabilities"
    ]

    assert [channel["network"] for channel in channels] == [
        network.value for network in AnalyticsNetwork
    ]
    for channel in channels:
        assert [m["metric"] for m in channel["metrics"]] == [m.value for m in CanonicalMetric]
        assert channel["collecting"] is (channel["network"] in ("facebook", "instagram"))
        assert channel["docs"]
        for metric in channel["metrics"]:
            # Supported metrics name the provider field; unsupported ones name none.
            if metric["support"] in ("supported", "restricted"):
                assert metric["provider_metrics"]
            else:
                assert metric["provider_metrics"] == []


# ---- End to end: replays and the spend ledger (SIMULATED provider)


def _today_window() -> dict[str, str]:
    today = datetime.now(UTC).date()
    return {
        "from_date": str(today - timedelta(days=1)),
        "to_date": str(today + timedelta(days=1)),
        "time_zone": "UTC",
    }


async def _admin_generation(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World
) -> dict[str, Any]:
    response = await _get(client, auth, GENERATION, "admin-a", world.a, **_today_window())
    assert response.status_code == 200, response.text
    body: dict[str, Any] = response.json()
    return body


def _figures(body: dict[str, Any]) -> dict[str, Any]:
    # Everything but the read time.
    return {key: value for key, value in body.items() if key not in ("window", "sources")}


async def test_replays_and_redelivered_events_do_not_double_count(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    members: None,
    sessions: Sessions,
    connection: AsyncConnection,
) -> None:
    creative_id = await _creative(client, auth, world.a, sessions)
    key = uuid4().hex
    accepted = await _post_job(client, auth, world, creative_id, key=key)
    replayed = await _post_job(client, auth, world, creative_id, key=key)
    assert replayed.headers["Idempotent-Replayed"] == "true"
    provider = ScriptedProvider()
    # Below the $0.09 per-image cap (NRC-10), so the job reaches submit.
    provider.cost_usd = Decimal("0.084")
    sink = FakeSink()
    assert await run_once(sessions, {"simulator": provider}, sink, get_settings()) == 1
    before = await _admin_generation(client, auth, world)

    # The event is delivered again (e.g. a lease that expired after the work committed).
    await connection.execute(
        text("SELECT set_config('app.tenant_id', :t, true)"), {"t": str(world.a.tenant_id)}
    )
    await connection.execute(text("UPDATE outbox_events SET processed_at = NULL"))
    await run_once(sessions, {"simulator": provider}, sink, get_settings())
    await as_role(connection, "marketing_app")
    after = await _admin_generation(client, auth, world)

    assert accepted.json()["job_id"] == replayed.json()["job_id"]
    assert after["totals"]["jobs"] == 1
    assert after["totals"]["failed_attempts"] == 0
    assert after["totals"]["assets_generated"] == 1
    assert after["spend"]["ledger_committed_usd"] == "0.084000"
    assert _figures(after) == _figures(before)


async def test_validation_replay_counts_one_run(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, members: None, sessions: Sessions
) -> None:
    creative = await client.post(
        "/v1/marketing/creatives",
        headers=auth("creator-a", world.a.tenant_id, **{"Idempotency-Key": uuid4().hex}),
        json={
            "study_id": str(world.a.study_id),
            "prompt": "Invite adults with high blood pressure to learn about the study.",
            "language": "en",
            "channel": "facebook",
            "post_format": "feed_image",
        },
    )
    key = uuid4().hex
    body = {"creative_id": creative.json()["id"], "creative_version": 1, "input_kind": "brief"}
    for _ in range(2):
        sent = await client.post(
            "/v1/marketing/validations",
            headers=auth("creator-a", world.a.tenant_id, **{"Idempotency-Key": key}),
            json=body,
        )
        assert sent.status_code == 202
    # The worker stores the run (NRC-7); the replay joined the same job, so one run.
    assert await store_validations(sessions) == 1

    figures = (
        await _get(client, auth, VALIDATION, "reviewer-a", world.a, **_today_window())
    ).json()

    assert figures["totals"]["runs"] == 1
    assert figures["corrections"]["items_checked"] == 1


async def test_spend_reconciles_with_the_provider_spend_ledger(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    members: None,
    sessions: Sessions,
    connection: AsyncConnection,
) -> None:
    reserved_before, committed_before = await _spend(connection)
    await as_role(connection, "marketing_app")
    provider = ScriptedProvider()
    # Below the $0.09 per-image cap (NRC-10), so the job reaches submit.
    provider.cost_usd = Decimal("0.084")
    sink = FakeSink()
    estimate_only = await _creative(client, auth, world.a, sessions)
    assert (await _post_job(client, auth, world, estimate_only)).status_code == 202
    assert await run_once(sessions, {"simulator": provider}, sink, get_settings()) == 1
    # The second generation's provider states its cost.
    provider.actual_cost_usd = Decimal("0.081")
    reported = await _creative(
        client, auth, world.a, sessions, prompt="Adults 40-65 may be eligible."
    )
    assert (await _post_job(client, auth, world, reported)).status_code == 202
    assert await run_once(sessions, {"simulator": provider}, sink, get_settings()) == 1
    reserved_after, committed_after = await _spend(connection)
    await as_role(connection, "marketing_app")

    spend = (await _admin_generation(client, auth, world))["spend"]

    # Exact: the response's decimal USD equals the ledger's micro-USD delta, digit for digit.
    assert Decimal(spend["ledger_committed_usd"]) == Decimal(committed_after - committed_before) / (
        Decimal(1_000_000)
    )
    assert Decimal(spend["ledger_committed_usd"]) == Decimal("0.165")
    assert Decimal(spend["reserved_usd"]) == Decimal(reserved_after - reserved_before) == 0
    assert (spend["estimate_only_usd"], spend["estimate_only_jobs"]) == ("0.084000", 1)
    assert (spend["provider_reported_usd"], spend["provider_reported_jobs"]) == ("0.081000", 1)


async def test_range_indexes_exist(connection: AsyncConnection) -> None:
    names = set(
        (
            await connection.execute(
                text(
                    "SELECT indexname FROM pg_indexes"
                    " WHERE indexname IN ('ix_jobs_tenant_id_created_at',"
                    " 'ix_validation_runs_tenant_id_created_at')"
                )
            )
        ).scalars()
    )

    assert names == {"ix_jobs_tenant_id_created_at", "ix_validation_runs_tenant_id_created_at"}


def test_social_example_matches_the_capability_map() -> None:
    # The published example for NRC-46 must not drift from what the API serves.
    example_path = Path(__file__).resolve().parents[1] / "contracts" / "examples" / "analytics.json"
    example = json.loads(example_path.read_text(encoding="utf-8"))["social"]["body"]

    served = [capability.model_dump(mode="json") for capability in CHANNEL_CAPABILITIES.values()]

    assert example["channel_capabilities"] == served


@pytest.mark.parametrize(
    ("micros", "usd"),
    [
        (0, "0.000000"),
        (1, "0.000001"),
        (94_000, "0.094000"),
        (3_252_000, "3.252000"),
        (99_999_999_999_999, "99999999.999999"),
    ],
)
def test_micro_usd_becomes_an_exact_decimal_string(micros: int, usd: str) -> None:
    amount = usd_from_micros(micros)

    assert amount == Decimal(usd)
    assert str(amount) == usd
    assert (
        SpendByModel(
            provider="simulator",
            model="simulated-image-v1",
            ledger_committed_usd=amount,
            provider_reported_usd=amount,
            estimate_only_usd=amount,
            reserved_usd=amount,
        ).model_dump(mode="json")["ledger_committed_usd"]
        == usd
    )


def test_money_is_published_as_a_decimal_string() -> None:
    contract = json.loads(
        (Path(__file__).resolve().parents[1] / "contracts" / "openapi.json").read_text(
            encoding="utf-8"
        )
    )
    field = contract["components"]["schemas"]["GenerationSpend"]["properties"][
        "ledger_committed_usd"
    ]

    assert field["type"] == "string"
