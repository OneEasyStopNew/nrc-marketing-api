# Studies from the app (NRC-72): create, edit as a new snapshot, and the eClinPro CSV import.

import hashlib
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection

from app.db.session import bind_tenant
from app.models import Membership, MembershipStudy
from app.services.domain_events import STUDY_CHANGED_EVENT
from tests.conftest import AuthHeaders, World, app_session, owner_session, owner_sql

STUDIES = "/v1/marketing/studies"
IMPORT = f"{STUDIES}/import"
IMPORTS = f"{STUDIES}/imports"
APPROVER = "irb.office@nrc-research.example"
APPROVED_AT = "2026-12-01T15:00:00+00:00"
CSV_HEADER = (
    "External Ref,Title,Recruitment Status,Condition,Eligibility Summary,Sites,"
    "Approved Claims,Required Disclosures,Protocol Number,Sponsor,Recruitment Starts At,"
    "Compensation Statement,Contact URL,Min Age,Max Age\n"
)


def _study(**changes: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "external_ref": "ECP-301001",
        "title": "Migraine prevention study",
        "recruitment_status": "recruiting",
        "facts": {
            "condition": "migraine",
            "eligibility_summary": "Adults 18 to 65 with four or more migraine days a month.",
            "min_age": 18,
            "max_age": 65,
            "sites": ["NRC Orlando"],
            "approved_claims": [
                {"key": "investigational", "text": "The study tests an investigational medicine."}
            ],
            "required_disclosures": [{"key": "voluntary", "text": "Taking part is voluntary."}],
            "protocol_number": "MIG-302",
            "sponsor": "Synthetic Pharma",
            "confirmed_none": ["compensation_statement", "contact_url"],
        },
        "approved_by": APPROVER,
        "approved_at": APPROVED_AT,
    }
    body.update(changes)
    return body


def _edit(body: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in body.items() if k != "external_ref"}


def _row(
    ref: str,
    title: str,
    claims: str = "investigational: Tests an investigational medicine.",
    disclosures: str = "voluntary: Taking part is voluntary.",
    *,
    compensation: str = "none",
    contact: str = "None",
    ages: str = "18,65",
) -> str:
    # compensation and contact default to the "none" marker, in either case.
    return (
        f'{ref},{title},Recruiting,migraine,Adults 18 to 65.,"NRC Orlando; NRC Tampa",'
        f'"{claims}",{disclosures},MIG-{ref[-3:]},Synthetic Pharma,'
        f"2026-12-01,{compensation},{contact},{ages}\n"
    )


def _with(line: str, cells: str) -> str:
    return line.rstrip("\n") + f",{cells}\n"


def _csv(*rows: str, header: str = CSV_HEADER) -> str:
    return header + "".join(rows)


THREE = _csv(
    _row("ECP-301101", "Migraine study"),
    _row("ECP-301102", "Asthma study"),
    _row("ECP-301103", "Psoriasis study"),
)


@pytest.fixture
async def admin(connection: AsyncConnection, world: World, auth: AuthHeaders) -> dict[str, str]:
    async with owner_session(connection, world.a.tenant_id) as db:
        db.add(Membership(tenant_id=world.a.tenant_id, user_sub="admin-a", roles=["admin"]))
        await db.flush()
        db.add(
            MembershipStudy(
                tenant_id=world.a.tenant_id, user_sub="admin-a", study_id=world.a.study_id
            )
        )
    return auth("admin-a", world.a.tenant_id)


async def _listed(client: httpx.AsyncClient, headers: dict[str, str]) -> dict[str, dict[str, Any]]:
    page = await client.get(STUDIES, headers=headers, params={"limit": 100})
    assert page.status_code == 200, page.text
    return {item["external_ref"]: item for item in page.json()["items"] if item["external_ref"]}


async def _snapshots(connection: AsyncConnection, world: World) -> list[Any]:
    return await owner_sql(
        connection,
        world.a.tenant_id,
        "SELECT st.external_ref, s.version, s.recorded_via, s.recorded_by, s.source_ref "
        "FROM study_snapshots s JOIN studies st ON st.id = s.study_id "
        "WHERE st.external_ref IS NOT NULL ORDER BY st.external_ref, s.version",
    )


async def _footprint(connection: AsyncConnection, tenant_id: UUID) -> tuple[Any, ...]:
    # The owner sees every tenant, so each count names the tenant.
    # Everything a study save writes: studies (and their titles), snapshots, study.changed
    # events and the members given each study. Equal before and after means nothing was saved.
    [row] = await owner_sql(
        connection,
        tenant_id,
        "SELECT (SELECT count(*) FROM studies WHERE tenant_id = :t) AS studies, "
        "(SELECT string_agg(external_ref || '=' || title, '|' ORDER BY external_ref) "
        " FROM studies WHERE tenant_id = :t AND external_ref IS NOT NULL) AS titles, "
        "(SELECT count(*) FROM study_snapshots WHERE tenant_id = :t) AS snapshots, "
        "(SELECT count(*) FROM outbox_events WHERE tenant_id = :t AND event_type = :event) "
        " AS events, "
        "(SELECT count(*) FROM membership_studies WHERE tenant_id = :t) AS grants",
        {"t": tenant_id, "event": STUDY_CHANGED_EVENT},
    )
    return tuple(row)


async def test_an_admin_creates_a_study_the_members_can_use(
    client: httpx.AsyncClient,
    connection: AsyncConnection,
    world: World,
    auth: AuthHeaders,
    admin: dict[str, str],
) -> None:
    created = await client.post(STUDIES, headers=admin, json=_study())

    assert created.status_code == 201, created.text
    body = created.json()
    assert body["result"] == "created"
    assert body["version"] == 1
    assert body["external_ref"] == "ECP-301001"
    listed = await _listed(client, auth("creator-a", world.a.tenant_id))
    study = listed["ECP-301001"]
    assert study["study_id"] == body["study_id"]
    assert study["availability"] == "recruiting"
    facts = study["latest_snapshot"]["facts"]
    assert facts["protocol_number"] == "MIG-302"
    assert facts["sponsor"] == "Synthetic Pharma"
    assert study["latest_snapshot"]["is_synthetic"] is False
    [row] = await _snapshots(connection, world)
    assert (row.recorded_via, row.recorded_by) == ("api", "admin-a")
    # Another tenant's members never see it.
    other = await _listed(client, auth("creator-b", world.b.tenant_id))
    assert "ECP-301001" not in other


async def test_only_an_admin_saves_studies(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders, admin: dict[str, str]
) -> None:
    creator = auth("creator-a", world.a.tenant_id)
    created = await client.post(STUDIES, headers=creator, json=_study())
    imported = await client.post(
        IMPORT,
        headers=creator,
        json={"csv": THREE, "approved_by": APPROVER, "approved_at": APPROVED_AT},
    )
    edited = await client.post(
        f"{STUDIES}/{world.a.study_id}/snapshots", headers=creator, json=_edit(_study())
    )

    assert [created.status_code, imported.status_code, edited.status_code] == [403, 403, 403]


async def test_a_source_id_with_a_study_is_refused_and_synthetic_titles_are_not_saved(
    client: httpx.AsyncClient, admin: dict[str, str]
) -> None:
    first = await client.post(STUDIES, headers=admin, json=_study())
    again = await client.post(STUDIES, headers=admin, json=_study(title="Another title"))
    synthetic = await client.post(
        STUDIES, headers=admin, json=_study(external_ref="ECP-9", title="[SYNTHETIC] x")
    )
    future = await client.post(
        STUDIES,
        headers=admin,
        json=_study(external_ref="ECP-10", approved_at="2999-01-01T00:00:00+00:00"),
    )
    no_claims = await client.post(
        STUDIES,
        headers=admin,
        json=_study(external_ref="ECP-11", facts={**_study()["facts"], "approved_claims": []}),
    )

    assert first.status_code == 201, first.text
    assert again.status_code == 409, again.text
    assert again.json()["code"] == "STUDY_SNAPSHOT_REFUSED"
    assert again.json()["details"]["reason"] == "STUDY_EXISTS"
    assert [synthetic.status_code, future.status_code, no_claims.status_code] == [422, 422, 422]


async def test_a_study_without_a_source_id_gets_one(
    client: httpx.AsyncClient, admin: dict[str, str]
) -> None:
    body = _study()
    del body["external_ref"]
    created = await client.post(STUDIES, headers=admin, json=body)

    assert created.status_code == 201, created.text
    assert created.json()["external_ref"].startswith("app-")


async def test_an_edit_is_a_new_version_and_drafts_keep_their_snapshot(
    client: httpx.AsyncClient,
    connection: AsyncConnection,
    world: World,
    auth: AuthHeaders,
    admin: dict[str, str],
) -> None:
    created = (await client.post(STUDIES, headers=admin, json=_study())).json()
    study_id = created["study_id"]
    draft = await client.post(
        "/v1/marketing/creatives",
        headers=auth("creator-a", world.a.tenant_id, **{"Idempotency-Key": uuid4().hex}),
        json={
            "study_id": study_id,
            "prompt": "Invite adults with migraine to learn about the study.",
            "language": "en",
            "channel": "facebook",
            "post_format": "feed_image",
        },
    )
    assert draft.status_code == 201, draft.text
    url = f"{STUDIES}/{study_id}/snapshots"
    changed = _edit(_study(title="Migraine prevention study (new sites)"))
    changed["facts"] = {**changed["facts"], "sites": ["NRC Orlando", "NRC Tampa"]}

    edited = await client.post(url, headers=admin, json=changed)
    same = await client.post(url, headers=admin, json=changed)
    back = await client.post(url, headers=admin, json=_edit(_study()))

    assert edited.status_code == 201, edited.text
    assert (edited.json()["result"], edited.json()["version"]) == ("new_version", 2)
    assert same.status_code == 200, same.text
    assert (same.json()["result"], same.json()["version"]) == ("unchanged", 2)
    # Facts changed back to version 1's are a new version, never a rollback.
    assert (back.json()["result"], back.json()["version"]) == ("new_version", 3)
    pinned = await client.get(
        f"/v1/marketing/creatives/{draft.json()['id']}",
        headers=auth("creator-a", world.a.tenant_id),
    )
    assert pinned.json()["study_snapshot_id"] == created["study_snapshot_id"]
    versions = [(r.version, r.recorded_via) for r in await _snapshots(connection, world)]
    assert versions == [(1, "api"), (2, "api"), (3, "api")]


async def test_every_save_from_the_app_leaves_who_when_and_what(
    client: httpx.AsyncClient, connection: AsyncConnection, world: World, admin: dict[str, str]
) -> None:
    # The audit trail is the snapshot (who, how, when, approved by) plus its study.changed event.
    created = (await client.post(STUDIES, headers=admin, json=_study())).json()
    url = f"{STUDIES}/{created['study_id']}/snapshots"
    edited = (await client.post(url, headers=admin, json=_edit(_study(title="New")))).json()
    await client.post(url, headers=admin, json=_edit(_study(title="New")))  # unchanged
    imported = (await client.post(IMPORT, headers=admin, json=_import(THREE, commit=True))).json()

    saved = await owner_sql(
        connection,
        world.a.tenant_id,
        "SELECT s.id, s.version, s.recorded_via, s.recorded_by, s.approved_by, s.created_at, "
        "e.payload ->> 'change' AS change "
        "FROM study_snapshots s "
        "JOIN outbox_events e ON e.event_type = :event "
        " AND (e.payload ->> 'study_snapshot_id')::uuid = s.id "
        "WHERE s.tenant_id = :t AND s.recorded_via IS NOT NULL",
        {"event": STUDY_CHANGED_EVENT, "t": world.a.tenant_id},
    )

    # Create, edit and 3 imported rows, one event each; the unchanged save adds none.
    trail = sorted((r.recorded_via, r.version, r.change) for r in saved)
    assert trail == [
        ("api", 1, "created"),
        ("api", 2, "new_version"),
        ("import", 1, "created"),
        ("import", 1, "created"),
        ("import", 1, "created"),
    ]
    by_id = {str(row.id): row.change for row in saved}
    assert by_id[created["study_snapshot_id"]] == "created"
    assert by_id[edited["study_snapshot_id"]] == "new_version"
    assert imported["created"] == 3
    assert all(r.recorded_by == "admin-a" and r.approved_by == APPROVER for r in saved)
    assert all(r.created_at is not None for r in saved)


async def test_edits_need_a_study_the_admin_can_see_with_a_source_id(
    client: httpx.AsyncClient, world: World, admin: dict[str, str]
) -> None:
    # The seeded synthetic study has no source id; tenant B's study is not tenant A's.
    seeded = await client.post(
        f"{STUDIES}/{world.a.study_id}/snapshots", headers=admin, json=_edit(_study())
    )
    other = await client.post(
        f"{STUDIES}/{world.b.study_id}/snapshots", headers=admin, json=_edit(_study())
    )
    missing = await client.post(
        f"{STUDIES}/{uuid4()}/snapshots", headers=admin, json=_edit(_study())
    )

    assert seeded.status_code == 409, seeded.text
    assert seeded.json()["details"]["reason"] == "NO_SOURCE_ID"
    assert [other.status_code, missing.status_code] == [404, 404]


def _import(csv: str, *, commit: bool = False) -> dict[str, Any]:
    return {"csv": csv, "approved_by": APPROVER, "approved_at": APPROVED_AT, "commit": commit}


async def test_a_csv_is_checked_then_committed_and_a_rerun_is_unchanged(
    client: httpx.AsyncClient,
    connection: AsyncConnection,
    world: World,
    auth: AuthHeaders,
    admin: dict[str, str],
) -> None:
    before = await _footprint(connection, world.a.tenant_id)
    dry = await client.post(IMPORT, headers=admin, json=_import(THREE))
    assert dry.status_code == 200, dry.text
    assert await _footprint(connection, world.a.tenant_id) == before

    committed = await client.post(IMPORT, headers=admin, json=_import(THREE, commit=True))
    saved = await _footprint(connection, world.a.tenant_id)
    rerun = await client.post(IMPORT, headers=admin, json=_import(THREE, commit=True))

    # The commit adds 3 studies, 3 snapshots and 3 events; the unchanged rerun adds nothing.
    assert (saved[0] - before[0], saved[2] - before[2], saved[3] - before[3]) == (3, 3, 3)
    assert saved[4] > before[4]
    assert await _footprint(connection, world.a.tenant_id) == saved
    report = dry.json()
    assert (report["committed"], report["created"], report["refused"]) == (False, 3, 0)
    assert [row["row"] for row in report["rows"]] == [2, 3, 4]
    assert all(row["study_id"] is None and row["version"] == 1 for row in report["rows"])
    assert (committed.json()["committed"], committed.json()["created"]) == (True, 3)
    assert (rerun.json()["committed"], rerun.json()["unchanged"]) == (True, 3)
    assert committed.json()["file_sha256"] == dry.json()["file_sha256"]
    listed = await _listed(client, auth("creator-a", world.a.tenant_id))
    study = listed["ECP-301102"]
    assert study["title"] == "Asthma study"
    facts = study["latest_snapshot"]["facts"]
    assert facts["sites"] == ["NRC Orlando", "NRC Tampa"]
    assert facts["approved_claim_records"][0]["key"] == "investigational"
    assert facts["protocol_number"] == "MIG-102"
    assert study["latest_snapshot"]["recruitment_starts_at"].startswith("2026-12-01T00:00:00")
    rows = await _snapshots(connection, world)
    assert {(r.version, r.recorded_via, r.recorded_by) for r in rows} == {(1, "import", "admin-a")}


async def test_a_dry_run_over_saved_studies_writes_nothing(
    client: httpx.AsyncClient, connection: AsyncConnection, world: World, admin: dict[str, str]
) -> None:
    await client.post(IMPORT, headers=admin, json=_import(THREE, commit=True))
    before = await _footprint(connection, world.a.tenant_id)
    changed = _csv(
        _row("ECP-301101", "Migraine study"),
        _row("ECP-301102", "Asthma study (adults)"),
        _row("ECP-301104", "Eczema study"),
    )

    dry = await client.post(IMPORT, headers=admin, json=_import(changed))

    assert dry.status_code == 200, dry.text
    assert dry.json()["committed"] is False
    assert [(r["result"], r["version"]) for r in dry.json()["rows"]] == [
        ("unchanged", 1),
        ("new_version", 2),
        ("created", 1),
    ]
    # No new study, snapshot, title, study.changed event or member grant.
    assert await _footprint(connection, world.a.tenant_id) == before


async def test_a_changed_row_is_a_new_version(
    client: httpx.AsyncClient, admin: dict[str, str]
) -> None:
    await client.post(IMPORT, headers=admin, json=_import(THREE, commit=True))
    changed = _csv(
        _row("ECP-301101", "Migraine study"),
        _row("ECP-301102", "Asthma study (adults)"),
        _row("ECP-301103", "Psoriasis study"),
    )

    report = (await client.post(IMPORT, headers=admin, json=_import(changed, commit=True))).json()

    assert [(r["result"], r["version"]) for r in report["rows"]] == [
        ("unchanged", 1),
        ("new_version", 2),
        ("unchanged", 1),
    ]


@pytest.mark.parametrize(
    ("column", "key"),
    [
        ("Patient Name", "patient_data_columns"),
        ("Date of Birth", "patient_data_columns"),
        ("Phone", "patient_data_columns"),
        ("Subject ID", "patient_data_columns"),
        ("MRN", "patient_data_columns"),
        ("Budget", "unknown_columns"),
    ],
)
async def test_a_csv_with_patient_data_or_unknown_columns_is_refused(
    client: httpx.AsyncClient,
    connection: AsyncConnection,
    world: World,
    admin: dict[str, str],
    column: str,
    key: str,
) -> None:
    header = CSV_HEADER.rstrip("\n") + f",{column}\n"
    csv = _csv(
        *(r.rstrip("\n") + ",x\n" for r in THREE.splitlines(keepends=True)[1:]), header=header
    )

    refused = await client.post(IMPORT, headers=admin, json=_import(csv, commit=True))

    assert refused.status_code == 422, refused.text
    assert refused.json()["code"] == "STUDY_FILE_REJECTED"
    expected = column.lower().replace(" ", "_")
    assert refused.json()["details"][key] == [expected]
    assert await _snapshots(connection, world) == []


async def test_a_refused_row_saves_nothing(
    client: httpx.AsyncClient, connection: AsyncConnection, world: World, admin: dict[str, str]
) -> None:
    csv = _csv(
        _row("ECP-301101", "Migraine study"),
        _row("ECP-301102", "Asthma study", claims=""),
        _row("ECP-301103", "Psoriasis study", claims="no key here"),
        _row("ECP-301101", "Migraine study again"),
    )
    before = await _footprint(connection, world.a.tenant_id)

    report = (await client.post(IMPORT, headers=admin, json=_import(csv, commit=True))).json()

    assert report["committed"] is False
    assert await _footprint(connection, world.a.tenant_id) == before
    # A row without claims is not refused (it would be an internal draft); the others are.
    assert [r["result"] for r in report["rows"]] == ["created", "created", "refused", "refused"]
    assert (report["rows"][1]["internal_draft"], report["rows"][1]["reasons"]) == (True, [])
    assert report["rows"][2]["reasons"] == ["approved_claims line 1 must be 'key: text'"]
    assert "earlier row" in report["rows"][3]["reasons"][0]
    assert await _snapshots(connection, world) == []


async def test_a_row_without_claims_or_disclosures_is_imported_as_an_internal_draft(
    client: httpx.AsyncClient, admin: dict[str, str]
) -> None:
    # Option B (NRC-72): no eClinPro study has approved claims yet, so a row without them (or
    # without disclosures) comes in as an internal draft instead of refusing the file.
    csv = _csv(
        _row("ECP-301201", "Migraine study"),
        _row("ECP-301202", "Asthma study", claims=""),
        _row("ECP-301203", "Psoriasis study", claims="", disclosures=""),
    )

    report = (await client.post(IMPORT, headers=admin, json=_import(csv, commit=True))).json()
    listed = await _listed(client, admin)
    draft_id = report["rows"][1]["study_id"]
    promoted = await client.post(
        f"{STUDIES}/{draft_id}/snapshots",
        headers=admin,
        json=_edit(_study(title="Asthma study")),
    )
    after = await client.get(f"{STUDIES}/{draft_id}", headers=admin)

    assert (report["committed"], report["created"], report["internal_drafts"]) == (True, 3, 2)
    assert [(r["internal_draft"], r["missing_wording"]) for r in report["rows"]] == [
        (False, []),
        (True, ["approved_claims"]),
        (True, ["approved_claims", "required_disclosures"]),
    ]
    assert [listed[ref]["internal_draft"] for ref in ("ECP-301201", "ECP-301202")] == [
        False,
        True,
    ]
    assert listed["ECP-301203"]["missing_wording"] == ["approved_claims", "required_disclosures"]
    assert listed["ECP-301202"]["latest_snapshot"]["facts"]["approved_claims"] == []
    # Approved claims arrive as a new snapshot: the study is no longer a draft.
    assert promoted.status_code == 201, promoted.text
    assert (after.json()["internal_draft"], after.json()["missing_wording"]) == (False, [])


async def test_confirmed_none_round_trips_through_the_api_and_the_csv(
    client: httpx.AsyncClient, admin: dict[str, str]
) -> None:
    csv = _csv(
        _row("ECP-301301", "Asthma study", disclosures="none", ages="12,none"),
        _row(
            "ECP-301302",
            "Eczema study",
            compensation="$50 a visit",
            contact="https://example.org/eczema-study",
            ages="18,80",
        ),
    )

    created = await client.post(STUDIES, headers=admin, json=_study())
    imported = (await client.post(IMPORT, headers=admin, json=_import(csv, commit=True))).json()
    listed = await _listed(client, admin)

    assert created.status_code == 201, created.text
    assert imported["committed"] is True, imported
    api_facts = listed["ECP-301001"]["latest_snapshot"]["facts"]
    assert api_facts["confirmed_none"] == ["compensation_statement", "contact_url"]
    assert (api_facts["contact_url"], api_facts["compensation_statement"]) == (None, None)
    csv_facts = listed["ECP-301301"]["latest_snapshot"]["facts"]
    assert csv_facts["confirmed_none"] == [
        "compensation_statement",
        "contact_url",
        "max_age",
        "required_disclosures",
    ]
    assert (csv_facts["min_age"], csv_facts["max_age"]) == (12, None)
    # Disclosures confirmed none: the study has none to show, so it is not an internal draft.
    assert (imported["rows"][0]["internal_draft"], listed["ECP-301301"]["internal_draft"]) == (
        False,
        False,
    )
    known = listed["ECP-301302"]["latest_snapshot"]["facts"]
    assert known["confirmed_none"] == []
    assert known["contact_url"] == "https://example.org/eczema-study"


async def test_a_snapshot_with_an_unknown_fact_is_refused_and_a_fully_known_one_saves(
    client: httpx.AsyncClient, connection: AsyncConnection, world: World, admin: dict[str, str]
) -> None:
    unknown_facts = {k: v for k, v in _study()["facts"].items() if k != "confirmed_none"}
    known = (await client.post(STUDIES, headers=admin, json=_study())).json()
    before = await _footprint(connection, world.a.tenant_id)

    created = await client.post(
        STUDIES, headers=admin, json=_study(external_ref="ECP-301401", facts=unknown_facts)
    )
    edited = await client.post(
        f"{STUDIES}/{known['study_id']}/snapshots",
        headers=admin,
        json=_edit(_study(facts={**unknown_facts, "max_age": None})),
    )
    both = await client.post(
        STUDIES,
        headers=admin,
        json=_study(
            external_ref="ECP-301402",
            facts={**_study()["facts"], "contact_url": "https://example.org/migraine-study"},
        ),
    )
    imported = await client.post(
        IMPORT,
        headers=admin,
        json=_import(_csv(_row("ECP-301403", "Gout study", contact="", ages=",65")), commit=True),
    )

    assert created.status_code == 409, created.text
    assert created.json()["code"] == "STUDY_SNAPSHOT_REFUSED"
    assert created.json()["details"] == {
        "reason": "UNKNOWN_FACTS",
        "unknown_facts": ["contact_url", "compensation_statement"],
    }
    assert edited.status_code == 409, edited.text
    assert edited.json()["details"]["unknown_facts"] == [
        "contact_url",
        "compensation_statement",
        "max_age",
    ]
    # A fact can't have a value and be confirmed none at once.
    assert both.status_code == 422, both.text
    report = imported.json()
    assert (report["committed"], report["refused"]) == (False, 1)
    assert "contact_url, min_age" in report["rows"][0]["reasons"][0]
    assert await _footprint(connection, world.a.tenant_id) == before
    # Every optional fact given a value saves as before.
    full = _study(external_ref="ECP-301404")
    full["facts"] = {
        **unknown_facts,
        "compensation_statement": "Up to $300 for time and travel.",
        "contact_url": "https://example.org/migraine-study",
    }
    saved = await client.post(STUDIES, headers=admin, json=full)
    assert saved.status_code == 201, saved.text


async def test_real_eclinpro_rows_import_with_registry_ages_and_spaced_protocols(
    client: httpx.AsyncClient, admin: dict[str, str]
) -> None:
    # Shapes from the real eClinPro and ClinicalTrials.gov data: "515-PNEUMO PCV", "18 Years".
    csv = _csv(
        _row("515-PNEUMO PCV", "Pneumococcal vaccine study", ages="18 Years,none"),
        _row("ECP-301102", "Asthma study", ages="12 years,80"),
    )

    report = (await client.post(IMPORT, headers=admin, json=_import(csv, commit=True))).json()

    assert report["committed"] is True, report
    assert [r["external_ref"] for r in report["rows"]] == ["515-PNEUMO PCV", "ECP-301102"]


@pytest.mark.parametrize(
    ("ages", "ends_at", "reason"),
    [
        (
            "6 Months,65",
            "",
            "min_age must be in whole years; write 0 for an age under one year",
        ),
        ("N/A,65", "", "min_age must be a whole number of years"),
        (
            "18,65",
            "2027-12",
            "recruitment_ends_at needs a day: write YYYY-MM-DD, or leave it empty when unknown",
        ),
    ],
)
async def test_registry_cells_we_cannot_store_exactly_are_refused_with_a_clear_reason(
    client: httpx.AsyncClient, admin: dict[str, str], ages: str, ends_at: str, reason: str
) -> None:
    csv = _csv(
        _with(_row("ECP-301101", "Migraine study", ages=ages), ends_at),
        header=_with(CSV_HEADER, "Recruitment Ends At"),
    )

    report = (await client.post(IMPORT, headers=admin, json=_import(csv))).json()

    assert report["rows"][0]["reasons"] == [reason]


async def test_a_mixed_csv_over_saved_studies_is_refused_whole(
    client: httpx.AsyncClient, connection: AsyncConnection, world: World, admin: dict[str, str]
) -> None:
    await client.post(IMPORT, headers=admin, json=_import(THREE, commit=True))
    before = await _footprint(connection, world.a.tenant_id)
    # A valid edit and a valid new study, refused with the bad last row.
    mixed = _csv(
        _row("ECP-301102", "Asthma study (adults)"),
        _row("ECP-301104", "Eczema study"),
        _row("ECP-301105", "Gout study", claims="no key here"),
    )

    refused = await client.post(IMPORT, headers=admin, json=_import(mixed, commit=True))

    assert refused.status_code == 200, refused.text
    report = refused.json()
    assert (report["committed"], report["refused"]) == (False, 1)
    assert [r["result"] for r in report["rows"]] == ["new_version", "created", "refused"]
    assert report["rows"][1]["study_id"] is None
    assert await _footprint(connection, world.a.tenant_id) == before
    versions = {(r.external_ref, r.version) for r in await _snapshots(connection, world)}
    assert versions == {("ECP-301101", 1), ("ECP-301102", 1), ("ECP-301103", 1)}


async def test_another_tenant_can_not_read_edit_or_import_into_a_study(
    client: httpx.AsyncClient,
    connection: AsyncConnection,
    world: World,
    auth: AuthHeaders,
    admin: dict[str, str],
) -> None:
    async with owner_session(connection, world.b.tenant_id) as db:
        db.add(Membership(tenant_id=world.b.tenant_id, user_sub="admin-b", roles=["admin"]))
    admin_b = auth("admin-b", world.b.tenant_id)
    created = (await client.post(STUDIES, headers=admin, json=_study())).json()
    url = f"{STUDIES}/{created['study_id']}"
    a_before = await _footprint(connection, world.a.tenant_id)

    # Tenant B's admin: A's study is not found, and the same source id makes B's own study.
    read = await client.get(url, headers=admin_b)
    history = await client.get(f"{url}/snapshots", headers=admin_b)
    edit = await client.post(f"{url}/snapshots", headers=admin_b, json=_edit(_study()))
    imported = await client.post(
        IMPORT, headers=admin_b, json=_import(_csv(_row("ECP-301001", "B's study")), commit=True)
    )
    # Callers who are not members of tenant A are refused there.
    outsiders = [
        auth("admin-b", world.a.tenant_id),
        auth("not-a-member", world.a.tenant_id),
    ]
    refused = [
        response.status_code
        for headers in outsiders
        for response in (
            await client.get(url, headers=headers),
            await client.post(f"{url}/snapshots", headers=headers, json=_edit(_study())),
            await client.post(STUDIES, headers=headers, json=_study(external_ref="ECP-9")),
            await client.post(IMPORT, headers=headers, json=_import(THREE, commit=True)),
        )
    ]

    assert [read.status_code, history.status_code, edit.status_code] == [404, 404, 404]
    assert imported.status_code == 200, imported.text
    assert imported.json()["rows"][0]["result"] == "created"
    assert imported.json()["rows"][0]["study_id"] != created["study_id"]
    assert refused == [403] * 8
    assert await _footprint(connection, world.a.tenant_id) == a_before
    # A's new study went to exactly A's active members; B's members never got it.
    granted = await owner_sql(
        connection,
        world.a.tenant_id,
        "SELECT ms.user_sub, m.tenant_id FROM membership_studies ms "
        "JOIN memberships m ON m.tenant_id = ms.tenant_id AND m.user_sub = ms.user_sub "
        "WHERE ms.study_id = :id",
        {"id": created["study_id"]},
    )
    members = await owner_sql(
        connection,
        world.a.tenant_id,
        "SELECT user_sub FROM memberships WHERE is_active AND tenant_id = :t",
        {"t": world.a.tenant_id},
    )
    assert {row.user_sub for row in granted} == {row.user_sub for row in members}
    assert {row.tenant_id for row in granted} == {world.a.tenant_id}
    assert not {"admin-b", "creator-b"} & {row.user_sub for row in granted}
    listed_b = await _listed(client, auth("creator-b", world.b.tenant_id))
    assert listed_b["ECP-301001"]["study_id"] == imported.json()["rows"][0]["study_id"]


async def test_files_that_are_not_study_csvs_are_refused(
    client: httpx.AsyncClient, admin: dict[str, str]
) -> None:
    missing = await client.post(
        IMPORT, headers=admin, json=_import("External Ref,Title\nECP-1,x\n")
    )
    empty = await client.post(IMPORT, headers=admin, json=_import(CSV_HEADER))
    short = await client.post(IMPORT, headers=admin, json=_import(CSV_HEADER + "ECP-1,x\n"))

    assert missing.json()["details"]["missing_columns"] == [
        "recruitment_status",
        "condition",
        "eligibility_summary",
        "sites",
    ]
    assert empty.json()["details"]["reason"] == "EMPTY"
    assert short.json()["details"]["reason"] == "ROW_LENGTH"
    assert {missing.status_code, empty.status_code, short.status_code} == {422}


# The import run record (NRC-72): one append-only row per import sent with commit true.


async def _import_runs(connection: AsyncConnection, tenant_id: UUID) -> list[Any]:
    # As the owner, so the count names the tenant rather than trusting RLS.
    return await owner_sql(
        connection,
        tenant_id,
        "SELECT run_by, file_sha256, created, new_version, unchanged, refused, refused_whole "
        "FROM study_import_runs WHERE tenant_id = :t ORDER BY run_at, created DESC",
        {"t": tenant_id},
    )


async def test_each_committed_import_leaves_one_run_record_and_a_dry_run_none(
    client: httpx.AsyncClient, connection: AsyncConnection, world: World, admin: dict[str, str]
) -> None:
    dry = await client.post(IMPORT, headers=admin, json=_import(THREE))
    after_dry = await _import_runs(connection, world.a.tenant_id)
    await client.post(IMPORT, headers=admin, json=_import(THREE, commit=True))
    await client.post(IMPORT, headers=admin, json=_import(THREE, commit=True))

    listed = await client.get(IMPORTS, headers=admin)

    assert dry.status_code == 200, dry.text
    assert after_dry == []
    sha = hashlib.sha256(THREE.encode()).hexdigest()
    assert sha == dry.json()["file_sha256"]
    runs = await _import_runs(connection, world.a.tenant_id)
    assert [tuple(r) for r in runs] == [
        ("admin-a", sha, 3, 0, 0, 0, False),
        ("admin-a", sha, 0, 0, 3, 0, False),
    ]
    assert listed.status_code == 200, listed.text
    items = listed.json()["items"]
    assert sorted((i["created"], i["unchanged"], i["refused_whole"]) for i in items) == [
        (0, 3, False),
        (3, 0, False),
    ]
    assert {i["run_by"] for i in items} == {"admin-a"}
    assert {i["file_sha256"] for i in items} == {sha}
    assert listed.json()["next_cursor"] is None


async def test_an_import_refused_whole_is_recorded_alone(
    client: httpx.AsyncClient, connection: AsyncConnection, world: World, admin: dict[str, str]
) -> None:
    await client.post(IMPORT, headers=admin, json=_import(THREE, commit=True))
    before = await _footprint(connection, world.a.tenant_id)
    mixed = _csv(
        _row("ECP-301102", "Asthma study (adults)"),
        _row("ECP-301104", "Eczema study"),
        _row("ECP-301105", "Gout study", claims="no key here"),
    )
    # A file refused before any row is read (422) has no counts, so it writes no record.
    patient = CSV_HEADER.rstrip("\n") + ",Patient Name\n"

    refused = await client.post(IMPORT, headers=admin, json=_import(mixed, commit=True))
    rejected = await client.post(IMPORT, headers=admin, json=_import(patient, commit=True))

    assert refused.json()["committed"] is False
    assert rejected.status_code == 422, rejected.text
    # The studies rolled back; only the record of the refused run was committed.
    assert await _footprint(connection, world.a.tenant_id) == before
    runs = await _import_runs(connection, world.a.tenant_id)
    sha = hashlib.sha256(mixed.encode()).hexdigest()
    assert [tuple(r) for r in runs][1:] == [("admin-a", sha, 1, 1, 0, 1, True)]


async def test_another_tenant_can_not_see_or_change_import_runs(
    client: httpx.AsyncClient,
    connection: AsyncConnection,
    world: World,
    auth: AuthHeaders,
    admin: dict[str, str],
) -> None:
    async with owner_session(connection, world.b.tenant_id) as db:
        db.add(Membership(tenant_id=world.b.tenant_id, user_sub="admin-b", roles=["admin"]))
    await client.post(IMPORT, headers=admin, json=_import(THREE, commit=True))

    listed_b = await client.get(IMPORTS, headers=auth("admin-b", world.b.tenant_id))
    creator = await client.get(IMPORTS, headers=auth("creator-a", world.a.tenant_id))
    outsider = await client.get(IMPORTS, headers=auth("admin-b", world.a.tenant_id))
    seen: dict[UUID, int] = {}
    for tenant_id in (world.a.tenant_id, world.b.tenant_id):
        async with app_session(connection) as db:
            await bind_tenant(db, tenant_id)
            seen[tenant_id] = int(
                await db.scalar(text("SELECT count(*) FROM study_import_runs")) or 0
            )

    assert listed_b.status_code == 200, listed_b.text
    assert listed_b.json()["items"] == []
    assert (creator.status_code, outsider.status_code) == (403, 403)
    assert seen == {world.a.tenant_id: 1, world.b.tenant_id: 0}


async def test_the_api_role_can_not_change_or_remove_import_runs(
    client: httpx.AsyncClient, connection: AsyncConnection, world: World, admin: dict[str, str]
) -> None:
    await client.post(IMPORT, headers=admin, json=_import(THREE, commit=True))
    refused = [
        ("UPDATE study_import_runs SET refused_whole = true, refused = 1", {}, "permission denied"),
        ("DELETE FROM study_import_runs", {}, "permission denied"),
        (
            "INSERT INTO study_import_runs (tenant_id, run_by, file_sha256, created, new_version,"
            " unchanged, refused, refused_whole) VALUES (:t, 'x', :sha, 0, 0, 0, 0, false)",
            {"t": world.b.tenant_id, "sha": "0" * 64},
            "row-level security",
        ),
    ]
    for statement, params, error in refused:
        async with app_session(connection) as db:
            await bind_tenant(db, world.a.tenant_id)
            with pytest.raises(DBAPIError, match=error):
                await db.execute(text(statement), params)

    assert len(await _import_runs(connection, world.a.tenant_id)) == 1
