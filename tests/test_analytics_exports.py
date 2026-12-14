# Analytics exports (NRC-45): request -> connector worker -> ready -> download, the same figures
# as the read endpoints, spend kept apart, nulls left empty, tenant isolation, expiry, failure and
# idempotent retries. Seeded rows are synthetic; files go to the local SeaweedFS test bucket.

import csv
import hashlib
import io
import json
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy import func, insert, select, update
from sqlalchemy.ext.asyncio import AsyncConnection

from app.core.config import Settings, get_settings
from app.models import (
    AnalyticsExport,
    Creative,
    CreativeVersion,
    CreditReservation,
    Job,
    Membership,
    MembershipStudy,
    OutboxEvent,
)
from app.models.analytics_exports import ExportState
from app.models.enums import Channel, ExecutionState, Language, PostFormat
from app.models.jobs import ReservationState, SpendState
from app.services.analytics.exports import EXPORT_EVENT
from app.services.storage import ObjectStorage, StorageError, StoredObject
from app.workers.analytics_exports import AnalyticsExportHandler, ExportStore, sweep
from app.workers.connector import run_once
from tests.conftest import (
    BUCKET,
    AuthHeaders,
    SeededTenant,
    Sessions,
    World,
    as_tenant_owner,
    needs_seaweedfs,
    object_versions,
)

EXPORTS = "/v1/marketing/analytics/exports"
GENERATION = "/v1/marketing/analytics/generation"
VALIDATION = "/v1/marketing/analytics/validation"
SOCIAL = "/v1/marketing/analytics/social"
# A closed window in the past, so the seeded figures are final.
NOON = datetime(2026, 11, 10, 12, 0, tzinfo=UTC)
CLOSED = {"from_date": "2026-11-10", "to_date": "2026-11-10", "time_zone": "UTC"}

pytestmark = needs_seaweedfs


@pytest.fixture
async def members(connection: AsyncConnection, world: World) -> None:
    # admin-a (analytics and spend) in tenant A; admin-b in tenant B. reviewer-a (analytics, no
    # spend) and creator-a (no analytics) come with the world.
    for tenant, sub in ((world.a, "admin-a"), (world.b, "admin-b")):
        async with as_tenant_owner(connection, tenant.tenant_id):
            await connection.execute(
                insert(Membership).values(tenant_id=tenant.tenant_id, user_sub=sub, roles=["admin"])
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
    conn: AsyncConnection, tenant: SeededTenant, creative_id: UUID, **fields: Any
) -> None:
    job_id = uuid4()
    reservation = fields.pop("reservation", ReservationState.COMMITTED)
    async with as_tenant_owner(conn, tenant.tenant_id):
        await conn.execute(
            insert(Job).values(
                id=job_id,
                tenant_id=tenant.tenant_id,
                kind="image_generation",
                creative_id=creative_id,
                creative_version=1,
                study_snapshot_id=tenant.snapshot_id,
                study_snapshot_version=1,
                attempt_count=0,
                max_attempts=3,
                deadline_at=NOON + timedelta(hours=1),
                provider="simulator",
                model="simulator-v1",
                created_by="creator-a",
                created_at=NOON,
                updated_at=NOON,
                **{"state": ExecutionState.SUCCEEDED, **fields},
            )
        )
        await conn.execute(
            insert(CreditReservation).values(
                tenant_id=tenant.tenant_id,
                job_id=job_id,
                units_reserved=1,
                units_committed=1 if reservation is ReservationState.COMMITTED else 0,
                state=reservation,
                created_at=NOON,
                updated_at=NOON,
            )
        )


@pytest.fixture
async def seeded(connection: AsyncConnection, world: World, members: None) -> None:
    # Tenant A: one job whose provider reported its cost, one charged at its estimate only, one
    # failed. Tenant B: one job on the same day, never in A's figures.
    cid = await _seed_creative(connection, world.a)
    await _seed_job(
        connection,
        world.a,
        cid,
        completed_at=NOON + timedelta(seconds=10),
        provider_spend_state=SpendState.COMMITTED,
        provider_cost_estimate_usd_micros=94_000,
        provider_cost_actual_usd_micros=80_000,
    )
    await _seed_job(
        connection,
        world.a,
        cid,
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
        failure_code="PROVIDER_REJECTED",
        completed_at=NOON + timedelta(seconds=5),
        provider_spend_state=SpendState.RELEASED,
        provider_cost_estimate_usd_micros=94_000,
    )
    await _seed_job(connection, world.b, await _seed_creative(connection, world.b))


def _headers(auth: AuthHeaders, sub: str, tenant: SeededTenant, key: str | None = None) -> Any:
    return auth(sub, tenant.tenant_id, **{"Idempotency-Key": key or f"export-{uuid4().hex}"})


async def _request(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    sub: str,
    tenant: SeededTenant,
    *,
    key: str | None = None,
    **body: Any,
) -> httpx.Response:
    return await client.post(
        EXPORTS, headers=_headers(auth, sub, tenant, key), json={**CLOSED, **body}
    )


def _handlers(store: ExportStore) -> dict[str, Any]:
    return {EXPORT_EVENT: AnalyticsExportHandler(store)}


async def _work(sessions: Sessions, store: ExportStore, settings: Settings | None = None) -> int:
    # One connector pass over the export events only.
    return await run_once(
        sessions, {}, None, settings or get_settings(), event_handlers=_handlers(store)
    )


@pytest.fixture
def storage() -> ObjectStorage:
    return ObjectStorage(get_settings())


async def _ready(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    sessions: Sessions,
    storage: ObjectStorage,
    tenant: SeededTenant,
    sub: str = "admin-a",
    **body: Any,
) -> str:
    created = await _request(client, auth, sub, tenant, **body)
    assert created.status_code == 202, created.text
    assert await _work(sessions, storage) == 1
    return str(created.json()["export_id"])


async def _file(
    client: httpx.AsyncClient, auth: AuthHeaders, export_id: str, tenant: SeededTenant
) -> tuple[dict[str, Any], httpx.Response]:
    link = await client.get(
        f"{EXPORTS}/{export_id}/download", headers=auth("admin-a", tenant.tenant_id)
    )
    assert link.status_code == 200, link.text
    async with httpx.AsyncClient() as http:
        fetched = await http.get(link.json()["download_url"])
    assert fetched.status_code == 200
    return link.json(), fetched


def _rows(content: bytes) -> list[dict[str, str]]:
    return list(csv.DictReader(io.StringIO(content.decode("utf-8"))))


def _cell(
    rows: list[dict[str, str]], report: str, section: str, metric: str, item: str = ""
) -> str:
    found = [
        row["value"]
        for row in rows
        if (row["report"], row["section"], row["item"], row["metric"])
        == (report, section, item, metric)
    ]
    assert len(found) == 1, (report, section, item, metric, found)
    return found[0]


async def _object_key(connection: AsyncConnection, tenant: SeededTenant, export_id: str) -> str:
    async with as_tenant_owner(connection, tenant.tenant_id):
        key = await connection.scalar(
            select(AnalyticsExport.s3_key).where(AnalyticsExport.id == UUID(export_id))
        )
    assert key is not None
    return str(key)


# ---- Request, build, download


async def test_request_is_built_by_the_worker_and_downloaded(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    seeded: None,
    sessions: Sessions,
    storage: ObjectStorage,
) -> None:
    created = await _request(client, auth, "admin-a", world.a)

    assert created.status_code == 202, created.text
    body = created.json()
    assert body["state"] == "queued"
    assert body["includes_spend"] is True
    assert body["study_count"] == 2
    assert body["expires_at"] is None
    location = created.headers["Location"]
    assert location == f"{EXPORTS}/{body['export_id']}"
    early = await client.get(f"{location}/download", headers=auth("admin-a", world.a.tenant_id))
    assert early.status_code == 409
    assert early.json()["code"] == "ANALYTICS_EXPORT_NOT_READY"
    assert early.json()["details"] == {"state": "queued"}

    assert await _work(sessions, storage) == 1

    ready = (await client.get(location, headers=auth("admin-a", world.a.tenant_id))).json()
    assert ready["state"] == "ready"
    assert ready["failure_code"] is None
    assert datetime.fromisoformat(ready["expires_at"]) - datetime.fromisoformat(
        ready["completed_at"]
    ) == timedelta(seconds=get_settings().analytics_export_retention_seconds)
    link, fetched = await _file(client, auth, body["export_id"], world.a)
    assert link["file_name"] == "nrc-analytics-2026-11-10-to-2026-11-10.csv"
    assert link["size_bytes"] == len(fetched.content) == ready["size_bytes"]
    assert hashlib.sha256(fetched.content).hexdigest() == link["checksum_sha256"]
    assert "attachment" in fetched.headers.get("content-disposition", "")
    rows = _rows(fetched.content)
    assert list(rows[0]) == ["report", "section", "item", "metric", "value"]
    assert _cell(rows, "export", "export", "export_id") == body["export_id"]
    assert _cell(rows, "generation", "totals", "jobs") == "3"
    assert _cell(rows, "generation", "daily", "succeeded", item="2026-11-10") == "2"
    assert _cell(rows, "generation", "top_failure_codes", "jobs", item="PROVIDER_REJECTED") == "1"
    # Aggregates only: no person's id or name is in the file, the requester's included.
    assert b"admin-a" not in fetched.content
    assert b"creator-a" not in fetched.content


async def test_json_export_has_the_same_figures_as_the_read_endpoints(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    seeded: None,
    sessions: Sessions,
    storage: ObjectStorage,
) -> None:
    export_id = await _ready(client, auth, sessions, storage, world.a, format="json")

    _, fetched = await _file(client, auth, export_id, world.a)
    document = json.loads(fetched.content)
    assert document["export"]["export_id"] == export_id
    for report, path in (
        ("generation", GENERATION),
        ("validation", VALIDATION),
        ("social", SOCIAL),
    ):
        read = await client.get(path, headers=auth("admin-a", world.a.tenant_id), params=CLOSED)
        assert read.status_code == 200
        # Identical apart from when each was read.
        assert _without_as_of(document[report]) == _without_as_of(read.json()), report
    assert document["generation"]["totals"]["jobs"] == 3


def _without_as_of(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: _without_as_of(item) for key, item in value.items() if key != "as_of"}
    if isinstance(value, list):
        return [_without_as_of(item) for item in value]
    return value


async def test_csv_keeps_estimated_and_confirmed_spend_apart_and_nulls_empty(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    seeded: None,
    sessions: Sessions,
    storage: ObjectStorage,
) -> None:
    export_id = await _ready(client, auth, sessions, storage, world.a)

    _, fetched = await _file(client, auth, export_id, world.a)
    rows = _rows(fetched.content)
    # Provider-reported cost and pre-submit estimates are separate figures, never summed into
    # a "confirmed" total; confirmed billing is unavailable, not zero.
    assert _cell(rows, "generation", "spend", "provider_reported_usd") == "0.080000"
    assert _cell(rows, "generation", "spend", "estimate_only_usd") == "0.094000"
    assert _cell(rows, "generation", "spend", "ledger_committed_usd") == "0.174000"
    assert _cell(rows, "generation", "spend.confirmed_billed", "status") == "unavailable"
    assert _cell(rows, "generation", "spend.confirmed_billed", "depends_on") == "NRC-42"
    assert not [
        row for row in rows if row["section"] == "spend.confirmed_billed" and row["value"] == "0"
    ]
    # No validation run in the window: the rates are null, an empty cell, never 0.
    assert _cell(rows, "validation", "totals", "runs") == "0"
    for rate in ("pass_rate", "fail_rate", "needs_review_rate"):
        assert _cell(rows, "validation", "totals", rate) == ""
    # Per-post usage waits on NRC-42: unavailable with a reason, not zero. Engagement is live.
    assert _cell(rows, "social", "per_post_usage", "status") == "unavailable"
    assert _cell(rows, "social", "engagement", "status") == "available"


async def test_spend_is_left_out_for_a_requester_without_spend_read(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    seeded: None,
    sessions: Sessions,
    storage: ObjectStorage,
) -> None:
    created = await _request(client, auth, "reviewer-a", world.a, format="json")
    assert created.json()["includes_spend"] is False
    assert await _work(sessions, storage) == 1
    export_id = created.json()["export_id"]

    link = await client.get(
        f"{EXPORTS}/{export_id}/download", headers=auth("reviewer-a", world.a.tenant_id)
    )
    async with httpx.AsyncClient() as http:
        document = (await http.get(link.json()["download_url"])).json()
    assert document["generation"]["spend"]["reason"] == "NOT_PERMITTED"
    assert document["generation"]["totals"]["jobs"] == 3
    # Another member of the same tenant does not see someone else's export.
    other = await client.get(f"{EXPORTS}/{export_id}", headers=auth("admin-a", world.a.tenant_id))
    assert other.status_code == 404


# ---- Access


async def test_cross_tenant_exports_are_refused(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    seeded: None,
    sessions: Sessions,
    storage: ObjectStorage,
) -> None:
    export_id = await _ready(client, auth, sessions, storage, world.a)

    # A member of B, in B: the export does not exist there.
    for suffix in ("", "/download"):
        hidden = await client.get(
            f"{EXPORTS}/{export_id}{suffix}", headers=auth("admin-b", world.b.tenant_id)
        )
        assert hidden.status_code == 404
        # A member of B asking in A: not a member, refused.
        outsider = await client.get(
            f"{EXPORTS}/{export_id}{suffix}", headers=auth("admin-b", world.a.tenant_id)
        )
        assert outsider.status_code == 403
    refused = await _request(client, auth, "admin-b", world.a)
    assert refused.status_code == 403
    # A's study cannot be exported from B.
    foreign = await _request(client, auth, "admin-b", world.b, study_id=str(world.a.study_id))
    assert foreign.status_code == 404
    # B's own export counts only B's job.
    own = await _ready(client, auth, sessions, storage, world.b, sub="admin-b", format="json")
    link = await client.get(f"{EXPORTS}/{own}/download", headers=auth("admin-b", world.b.tenant_id))
    async with httpx.AsyncClient() as http:
        document = (await http.get(link.json()["download_url"])).json()
    assert document["generation"]["totals"]["jobs"] == 1


async def test_a_role_without_analytics_read_cannot_export(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, members: None
) -> None:
    response = await _request(client, auth, "creator-a", world.a)

    assert response.status_code == 403
    assert response.json()["code"] == "FORBIDDEN"


async def test_invalid_filters_are_refused_before_anything_is_queued(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, members: None
) -> None:
    backwards = await _request(client, auth, "admin-a", world.a, to_date="2026-11-01")
    unknown_zone = await _request(client, auth, "admin-a", world.a, time_zone="Mars/Olympus")
    bad_format = await _request(client, auth, "admin-a", world.a, format="xlsx")

    assert backwards.status_code == 422
    assert unknown_zone.status_code == 422
    assert unknown_zone.json()["code"] == "UNKNOWN_TIME_ZONE"
    assert bad_format.status_code == 422


# ---- Expiry, failure, retries, limits


async def test_expired_export_is_refused_and_swept_from_storage(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    connection: AsyncConnection,
    world: World,
    seeded: None,
    sessions: Sessions,
    storage: ObjectStorage,
) -> None:
    export_id = await _ready(client, auth, sessions, storage, world.a)
    key = await _object_key(connection, world.a, export_id)
    assert object_versions(BUCKET, key)
    async with as_tenant_owner(connection, world.a.tenant_id):
        await connection.execute(
            update(AnalyticsExport)
            .where(AnalyticsExport.id == UUID(export_id))
            .values(expires_at=func.now() - timedelta(seconds=1))
        )

    # Expired on access, before any sweep.
    state = await client.get(f"{EXPORTS}/{export_id}", headers=auth("admin-a", world.a.tenant_id))
    assert state.json()["state"] == "expired"
    gone = await client.get(
        f"{EXPORTS}/{export_id}/download", headers=auth("admin-a", world.a.tenant_id)
    )
    assert gone.status_code == 410
    assert gone.json()["code"] == "ANALYTICS_EXPORT_EXPIRED"

    report = await sweep(sessions, storage, get_settings())

    assert (report.expired, report.deleted, report.failed) == (1, 1, 0)
    assert object_versions(BUCKET, key) == []
    async with as_tenant_owner(connection, world.a.tenant_id):
        row = (
            await connection.execute(
                select(AnalyticsExport.state, AnalyticsExport.bytes_deleted_at).where(
                    AnalyticsExport.id == UUID(export_id)
                )
            )
        ).one()
    assert row.state is ExportState.EXPIRED
    assert row.bytes_deleted_at is not None
    # Nothing left to sweep.
    again = await sweep(sessions, storage, get_settings())
    assert (again.expired, again.deleted) == (0, 0)


class _BrokenStore:
    # Storage that is down: every write fails like an outage would.
    def __init__(self) -> None:
        self.calls = 0

    async def save_analytics_export(
        self, key: str, content: bytes, *, content_type: str
    ) -> StoredObject:
        self.calls += 1
        raise StorageError

    async def delete_analytics_export(self, key: str) -> bool:
        raise StorageError


async def _make_due(connection: AsyncConnection, tenant: SeededTenant) -> None:
    async with as_tenant_owner(connection, tenant.tenant_id):
        await connection.execute(
            update(OutboxEvent)
            .where(OutboxEvent.event_type == EXPORT_EVENT, OutboxEvent.processed_at.is_(None))
            .values(available_at=func.now() - timedelta(seconds=1))
        )


async def test_storage_outage_retries_then_fails_the_export(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    connection: AsyncConnection,
    world: World,
    seeded: None,
    sessions: Sessions,
) -> None:
    created = await _request(client, auth, "admin-a", world.a)
    export_id = created.json()["export_id"]
    broken = _BrokenStore()
    settings = get_settings().model_copy(update={"worker_event_max_attempts": 2})

    assert await _work(sessions, broken, settings) == 1
    waiting = await client.get(f"{EXPORTS}/{export_id}", headers=auth("admin-a", world.a.tenant_id))
    assert waiting.json()["state"] == "running"
    await _make_due(connection, world.a)
    assert await _work(sessions, broken, settings) == 1

    failed = (
        await client.get(f"{EXPORTS}/{export_id}", headers=auth("admin-a", world.a.tenant_id))
    ).json()
    assert broken.calls == 2
    assert (failed["state"], failed["failure_code"]) == ("failed", "STORAGE_UNAVAILABLE")
    refused = await client.get(
        f"{EXPORTS}/{export_id}/download", headers=auth("admin-a", world.a.tenant_id)
    )
    assert refused.status_code == 409
    assert refused.json()["details"] == {"state": "failed"}
    # A failed export no longer takes a place: a new request is accepted.
    assert (await _request(client, auth, "admin-a", world.a)).status_code == 202


async def test_a_crashed_run_is_given_up_after_the_attempt_cap(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    connection: AsyncConnection,
    world: World,
    seeded: None,
    sessions: Sessions,
    storage: ObjectStorage,
) -> None:
    created = await _request(client, auth, "admin-a", world.a)
    export_id = created.json()["export_id"]
    # The event was leased and its lease expired unfinished as many times as allowed.
    cap = get_settings().worker_event_max_attempts
    async with as_tenant_owner(connection, world.a.tenant_id):
        await connection.execute(
            update(OutboxEvent)
            .where(OutboxEvent.event_type == EXPORT_EVENT)
            .values(failed_attempts=cap)
        )

    assert await _work(sessions, storage) == 1

    failed = (
        await client.get(f"{EXPORTS}/{export_id}", headers=auth("admin-a", world.a.tenant_id))
    ).json()
    assert (failed["state"], failed["failure_code"]) == ("failed", "ATTEMPTS_EXHAUSTED")


async def test_retries_never_duplicate_the_export_or_its_file(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    connection: AsyncConnection,
    world: World,
    seeded: None,
    sessions: Sessions,
    storage: ObjectStorage,
) -> None:
    first = await _request(client, auth, "admin-a", world.a, key="export-retry-0001")
    again = await _request(client, auth, "admin-a", world.a, key="export-retry-0001")

    assert first.status_code == again.status_code == 202
    assert again.headers["Idempotent-Replayed"] == "true"
    assert again.json()["export_id"] == first.json()["export_id"]
    other_body = await _request(
        client, auth, "admin-a", world.a, key="export-retry-0001", format="json"
    )
    assert other_body.status_code == 409
    assert await _count(connection, world.a, AnalyticsExport) == 1
    assert await _count(connection, world.a, OutboxEvent) == 1

    assert await _work(sessions, storage) == 1
    export_id = first.json()["export_id"]
    key = await _object_key(connection, world.a, export_id)
    # The event is delivered again (at least once): the ready export is left as it is.
    async with as_tenant_owner(connection, world.a.tenant_id):
        await connection.execute(
            update(OutboxEvent)
            .where(OutboxEvent.event_type == EXPORT_EVENT)
            .values(processed_at=None, available_at=func.now() - timedelta(seconds=1))
        )
    assert await _work(sessions, storage) == 1

    async with as_tenant_owner(connection, world.a.tenant_id):
        attempts = await connection.scalar(
            select(AnalyticsExport.attempts).where(AnalyticsExport.id == UUID(export_id))
        )
    assert attempts == 1
    assert len(object_versions(BUCKET, key)) == 1


async def _count(connection: AsyncConnection, tenant: SeededTenant, model: type[Any]) -> int:
    async with as_tenant_owner(connection, tenant.tenant_id):
        value = await connection.scalar(
            select(func.count()).select_from(model).where(model.tenant_id == tenant.tenant_id)
        )
    return int(value or 0)


@pytest.fixture
def app_overrides() -> dict[Callable[..., object], Callable[..., object]]:
    limited = get_settings().model_copy(update={"analytics_export_max_active_per_tenant": 1})
    return {get_settings: lambda: limited}


async def test_a_tenant_may_have_only_so_many_exports_in_progress(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, members: None
) -> None:
    assert (await _request(client, auth, "admin-a", world.a)).status_code == 202

    second = await _request(client, auth, "admin-a", world.a)

    assert second.status_code == 429
    assert second.json()["code"] == "ANALYTICS_EXPORT_LIMIT_REACHED"
    assert second.json()["retryable"] is True
    # Another tenant has its own allowance.
    assert (await _request(client, auth, "admin-b", world.b)).status_code == 202


async def test_export_storage_never_touches_keys_outside_its_folder(
    storage: ObjectStorage,
) -> None:
    with pytest.raises(ValueError, match="outside the analytics export folder"):
        await storage.save_analytics_export("uploads/x.csv", b"x", content_type="text/csv")
    with pytest.raises(ValueError, match="outside the analytics export folder"):
        await storage.delete_analytics_export("generated-images/x.png")
