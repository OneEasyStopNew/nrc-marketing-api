# Approved recruitment dates round-trip from the snapshot import to the study reads (NRC-2).

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import httpx
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.db.session import bind_tenant
from app.models import MembershipStudy, OutboxEvent, StudySnapshot
from scripts.import_study_snapshot import (
    ImportOutcome,
    ImportResult,
    SnapshotDocument,
    import_snapshot,
    load_document,
)
from tests.conftest import AuthHeaders, World, _session, app_session

STUDIES = "/v1/marketing/studies"
SOURCE_ID = "SM-2026-0207"
# The source sends local offsets; the same instants in UTC are what must come back.
START_IST = "2026-11-02T08:00:00+05:30"
END_EDT = "2027-06-30T18:00:00-04:00"
START_UTC = datetime(2026, 11, 2, 2, 30, tzinfo=UTC)
END_UTC = datetime(2027, 6, 30, 22, 0, tzinfo=UTC)


def _source_ref(version: int) -> str:
    return f"study-management:{SOURCE_ID}:v{version}"


def _doc(**changes: Any) -> SnapshotDocument:
    # A labelled synthetic snapshot file, as the script reads it from disk.
    body: dict[str, Any] = {
        "external_ref": SOURCE_ID,
        "source_ref": _source_ref(1),
        "title": "[SYNTHETIC] Knee osteoarthritis study",
        "recruitment_status": "recruiting",
        "recruitment_starts_at": START_IST,
        "recruitment_ends_at": END_EDT,
        "language": "en",
        "facts": {
            "condition": "knee osteoarthritis",
            "eligibility_summary": "Adults aged 40 to 80 with knee pain from osteoarthritis.",
            "min_age": 40,
            "max_age": 80,
            "sites": ["Synthetic Site East"],
            "approved_claims": [
                {"key": "treatment", "text": "The study is testing an investigational treatment."}
            ],
            "required_disclosures": [
                {"key": "voluntary", "text": "This is a research study. Taking part is voluntary."}
            ],
        },
        "approved_by": "reviewer.synthetic@example.org",
        "approved_at": "2026-11-20T09:30:00+00:00",
        "is_synthetic": True,
    }
    body.update(changes)
    return load_document(json.dumps(body).encode())


@asynccontextmanager
async def _as_owner(connection: AsyncConnection) -> AsyncIterator[None]:
    # The client fixture runs requests as marketing_app; the import runs as the owner.
    await connection.execute(text("RESET ROLE"))
    try:
        yield
    finally:
        await connection.execute(text("SET LOCAL ROLE marketing_app"))


async def _import(
    connection: AsyncConnection, tenant_id: UUID, doc: SnapshotDocument, *, grant: str | None
) -> ImportOutcome:
    async with _as_owner(connection), _session(connection) as db:
        outcome = await import_snapshot(db, tenant_id, doc)
        if grant is not None:
            db.add(MembershipStudy(tenant_id=tenant_id, user_sub=grant, study_id=outcome.study_id))
        await db.commit()
    return outcome


async def _stored(connection: AsyncConnection, study_id: UUID) -> list[StudySnapshot]:
    async with _as_owner(connection), _session(connection) as db:
        return list(
            await db.scalars(
                select(StudySnapshot)
                .where(StudySnapshot.study_id == study_id)
                .order_by(StudySnapshot.version)
            )
        )


async def _events(connection: AsyncConnection) -> int:
    async with _as_owner(connection), _session(connection) as db:
        return await db.scalar(select(func.count()).select_from(OutboxEvent)) or 0


def _dates(snapshot: dict[str, Any]) -> tuple[datetime | None, datetime | None]:
    # The API sends UTC; a parsed value must keep a zero offset as well as the instant.
    values = (snapshot["recruitment_starts_at"], snapshot["recruitment_ends_at"])
    parsed = tuple(None if v is None else datetime.fromisoformat(v) for v in values)
    assert all(p is None or p.utcoffset() == UTC.utcoffset(None) for p in parsed)
    return parsed[0], parsed[1]


async def _reads(
    client: httpx.AsyncClient, headers: dict[str, str], study_id: UUID
) -> tuple[dict[str, Any], dict[str, Any], list[dict[str, Any]]]:
    one = await client.get(f"{STUDIES}/{study_id}", headers=headers)
    listed = await client.get(STUDIES, headers=headers)
    history = await client.get(f"{STUDIES}/{study_id}/snapshots", headers=headers)
    assert (one.status_code, listed.status_code, history.status_code) == (200, 200, 200)
    [item] = [i for i in listed.json()["items"] if i["study_id"] == str(study_id)]
    return one.json()["latest_snapshot"], item["latest_snapshot"], history.json()["items"]


async def test_dates_given_in_local_offsets_are_stored_and_read_back_as_the_same_utc_instants(
    client: httpx.AsyncClient, connection: AsyncConnection, world: World, auth: AuthHeaders
) -> None:
    outcome = await _import(connection, world.a.tenant_id, _doc(), grant="creator-a")

    [stored] = await _stored(connection, outcome.study_id)
    one, listed, [history] = await _reads(
        client, auth("creator-a", world.a.tenant_id), outcome.study_id
    )

    assert (stored.recruitment_starts_at, stored.recruitment_ends_at) == (START_UTC, END_UTC)
    assert stored.recruitment_starts_at is not None
    assert stored.recruitment_starts_at.utcoffset() == UTC.utcoffset(None)
    assert _dates(one) == _dates(listed) == _dates(history) == (START_UTC, END_UTC)


async def test_changed_dates_make_a_new_version_and_the_old_version_keeps_its_dates(
    client: httpx.AsyncClient, connection: AsyncConnection, world: World, auth: AuthHeaders
) -> None:
    first = await _import(connection, world.a.tenant_id, _doc(), grant="creator-a")
    moved = await _import(
        connection,
        world.a.tenant_id,
        _doc(
            source_ref=_source_ref(2),
            recruitment_starts_at="2026-12-01T09:00:00+05:30",
            recruitment_ends_at="2027-09-30T23:59:59+00:00",
        ),
        grant=None,
    )
    new_start = datetime(2026, 12, 1, 3, 30, tzinfo=UTC)
    new_end = datetime(2027, 9, 30, 23, 59, 59, tzinfo=UTC)

    stored = await _stored(connection, first.study_id)
    one, listed, history = await _reads(
        client, auth("creator-a", world.a.tenant_id), first.study_id
    )

    assert (moved.result, moved.study_id, moved.version) == (
        ImportResult.NEW_VERSION,
        first.study_id,
        2,
    )
    assert [(s.version, s.recruitment_starts_at, s.recruitment_ends_at) for s in stored] == [
        (1, START_UTC, END_UTC),
        (2, new_start, new_end),
    ]
    assert _dates(one) == _dates(listed) == (new_start, new_end)
    assert [(s["version"], *_dates(s)) for s in history] == [
        (2, new_start, new_end),
        (1, START_UTC, END_UTC),
    ]


async def test_a_source_without_dates_stores_and_reads_back_null_for_both(
    client: httpx.AsyncClient, connection: AsyncConnection, world: World, auth: AuthHeaders
) -> None:
    outcome = await _import(
        connection,
        world.a.tenant_id,
        _doc(recruitment_starts_at=None, recruitment_ends_at=None),
        grant="creator-a",
    )

    [stored] = await _stored(connection, outcome.study_id)
    one, listed, [history] = await _reads(
        client, auth("creator-a", world.a.tenant_id), outcome.study_id
    )

    assert (stored.recruitment_starts_at, stored.recruitment_ends_at) == (None, None)
    for snapshot in (one, listed, history):
        assert snapshot["recruitment_starts_at"] is None
        assert snapshot["recruitment_ends_at"] is None


async def test_reimporting_the_same_dates_changes_nothing_even_in_another_offset(
    connection: AsyncConnection, world: World
) -> None:
    first = await _import(connection, world.a.tenant_id, _doc(), grant=None)
    events = await _events(connection)

    again = await _import(connection, world.a.tenant_id, _doc(), grant=None)
    # The same instants written in UTC are the same content, not a change.
    same_in_utc = await _import(
        connection,
        world.a.tenant_id,
        _doc(recruitment_starts_at=START_UTC.isoformat(), recruitment_ends_at=END_UTC.isoformat()),
        grant=None,
    )

    assert {again.result, same_in_utc.result} == {ImportResult.UNCHANGED}
    assert {again.snapshot_id, same_in_utc.snapshot_id} == {first.snapshot_id}
    assert len(await _stored(connection, first.study_id)) == 1
    assert await _events(connection) == events


async def test_a_change_only_in_a_date_is_a_new_version(
    connection: AsyncConnection, world: World
) -> None:
    first = await _import(connection, world.a.tenant_id, _doc(), grant=None)

    end_moved = await _import(
        connection,
        world.a.tenant_id,
        _doc(source_ref=_source_ref(2), recruitment_ends_at="2027-07-31T18:00:00-04:00"),
        grant=None,
    )
    start_dropped = await _import(
        connection,
        world.a.tenant_id,
        _doc(source_ref=_source_ref(3), recruitment_starts_at=None),
        grant=None,
    )

    stored = await _stored(connection, first.study_id)
    assert (end_moved.result, start_dropped.result) == (
        ImportResult.NEW_VERSION,
        ImportResult.NEW_VERSION,
    )
    assert [(s.version, s.recruitment_starts_at, s.recruitment_ends_at) for s in stored] == [
        (1, START_UTC, END_UTC),
        (2, START_UTC, datetime(2027, 7, 31, 22, 0, tzinfo=UTC)),
        (3, None, END_UTC),
    ]


async def test_another_tenant_cannot_read_the_study_or_its_dates(
    client: httpx.AsyncClient, connection: AsyncConnection, world: World, auth: AuthHeaders
) -> None:
    outcome = await _import(connection, world.a.tenant_id, _doc(), grant="creator-a")
    other = auth("creator-b", world.b.tenant_id)

    one = await client.get(f"{STUDIES}/{outcome.study_id}", headers=other)
    history = await client.get(f"{STUDIES}/{outcome.study_id}/snapshots", headers=other)
    listed = await client.get(STUDIES, headers=other)
    # Tenant B's member naming tenant A is refused before any study is read.
    crossed = await client.get(
        f"{STUDIES}/{outcome.study_id}", headers=auth("creator-b", world.a.tenant_id)
    )

    # Below the API, row-level security hides the snapshot from the API role in tenant B.
    async with app_session(connection) as db:
        await bind_tenant(db, world.b.tenant_id)
        seen_by_b = await db.get(StudySnapshot, outcome.snapshot_id)

    assert (one.status_code, history.status_code) == (404, 404)
    assert str(outcome.study_id) not in listed.text
    assert crossed.status_code == 403
    assert seen_by_b is None
