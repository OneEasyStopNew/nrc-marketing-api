"""Restricted import of approved study snapshots (scripts.import_study_snapshot, NRC-2)."""

import hashlib
import importlib.util
import json
from collections.abc import AsyncIterator, Iterable
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import ModuleType
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from pydantic import ValidationError
from sqlalchemy import Connection, select, text
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession

from app.db.session import TenantSession, bind_tenant
from app.models import MembershipStudy, OutboxEvent, Study, StudySnapshot
from app.models.enums import Language, RecruitmentStatus, TitleSource
from app.schemas.tenancy import MAX_IRB_TERMS, ApprovedWording, StudyFacts
from app.services import study_import as importer
from app.services.domain_events import STUDY_CHANGED_EVENT
from scripts.grant_access import UnknownTenantError
from scripts.import_study_snapshot import (
    MAX_FILE_BYTES,
    ImportResult,
    SnapshotDocument,
    SnapshotFileError,
    SnapshotImportRefusedError,
    import_snapshot,
    load_document,
)
from tests.conftest import ROOT, AuthHeaders, SeededTenant, World, _session, seed_tenant

SOURCE_ID = "SM-2026-0142"


def _file(**changes: Any) -> dict[str, Any]:
    # A labelled synthetic snapshot file; tests change one thing at a time.
    body: dict[str, Any] = {
        "external_ref": SOURCE_ID,
        "source_ref": f"study-management:{SOURCE_ID}:v7",
        "title": "[SYNTHETIC] Blood pressure study",
        "recruitment_status": "recruiting",
        "language": "en",
        "facts": {
            "condition": "high blood pressure",
            "eligibility_summary": "Adults aged 18 to 75 who have been told they have high "
            "blood pressure.",
            "min_age": 18,
            "max_age": 75,
            "sites": ["Synthetic Site North"],
            "approved_claims": [
                {"key": "treatment", "text": "The study is testing an investigational treatment."}
            ],
            "required_disclosures": [
                {"key": "voluntary", "text": "This is a research study. Taking part is voluntary."}
            ],
            "compensation_statement": None,
            "contact_url": "https://example.org/synthetic-bp-study",
        },
        "approved_by": "reviewer.synthetic@example.org",
        "approved_at": "2026-11-20T09:30:00+00:00",
        "is_synthetic": True,
    }
    body.update(changes)
    return body


def _doc(**changes: Any) -> SnapshotDocument:
    return load_document(json.dumps(_file(**changes)).encode())


def _owner_session(conn: AsyncConnection) -> AsyncSession:
    return AsyncSession(
        bind=conn,
        join_transaction_mode="create_savepoint",
        expire_on_commit=False,
        sync_session_class=TenantSession,
    )


async def _tenant(db: AsyncSession) -> SeededTenant:
    return await seed_tenant(db, name="Import", members={}, with_policy=False)


async def _snapshots(db: AsyncSession, study_id: UUID) -> list[StudySnapshot]:
    return list(
        await db.scalars(
            select(StudySnapshot)
            .where(StudySnapshot.study_id == study_id)
            .order_by(StudySnapshot.version)
        )
    )


async def test_a_new_source_study_is_created_with_snapshot_version_1(
    connection: AsyncConnection,
) -> None:
    async with _owner_session(connection) as db:
        tenant = await _tenant(db)

        outcome = await import_snapshot(db, tenant.tenant_id, _doc())

        study = await db.get(Study, outcome.study_id)
        [snapshot] = await _snapshots(db, outcome.study_id)
    assert (outcome.result, outcome.version) == (ImportResult.CREATED, 1)
    assert study is not None
    assert (study.external_ref, study.title) == (SOURCE_ID, "[SYNTHETIC] Blood pressure study")
    assert snapshot.id == outcome.snapshot_id
    assert snapshot.source_ref == f"study-management:{SOURCE_ID}:v7"
    assert snapshot.approved_by == "reviewer.synthetic@example.org"
    assert snapshot.approved_at == datetime(2026, 11, 20, 9, 30, tzinfo=UTC)
    assert snapshot.is_synthetic is True
    assert snapshot.facts["approved_claims"] == [
        "The study is testing an investigational treatment."
    ]


async def test_importing_the_same_source_version_again_changes_nothing(
    connection: AsyncConnection,
) -> None:
    async with _owner_session(connection) as db:
        tenant = await _tenant(db)
        first = await import_snapshot(db, tenant.tenant_id, _doc())

        again = await import_snapshot(db, tenant.tenant_id, _doc())

        snapshots = await _snapshots(db, first.study_id)
    assert again.result is ImportResult.UNCHANGED
    assert (again.study_id, again.snapshot_id, again.version) == (
        first.study_id,
        first.snapshot_id,
        1,
    )
    assert len(snapshots) == 1


async def test_a_new_source_version_adds_the_next_snapshot_and_keeps_the_old_one(
    connection: AsyncConnection,
) -> None:
    async with _owner_session(connection) as db:
        tenant = await _tenant(db)
        first = await import_snapshot(db, tenant.tenant_id, _doc())

        closed = await import_snapshot(
            db,
            tenant.tenant_id,
            _doc(
                source_ref=f"study-management:{SOURCE_ID}:v8",
                recruitment_status="closed",
                title="[SYNTHETIC] Blood pressure study (closed)",
            ),
        )

        study = await db.get(Study, first.study_id)
        snapshots = await _snapshots(db, first.study_id)
    assert (closed.result, closed.study_id, closed.version) == (
        ImportResult.NEW_VERSION,
        first.study_id,
        2,
    )
    assert [(s.version, s.recruitment_status.value) for s in snapshots] == [
        (1, "recruiting"),
        (2, "closed"),
    ]
    assert study is not None
    assert study.title == "[SYNTHETIC] Blood pressure study (closed)"


@pytest.mark.parametrize(
    "changes",
    [
        {"recruitment_status": "closed"},
        {"approved_by": "someone.else@example.org"},
        {"title": "[SYNTHETIC] Renamed study"},
        {"recruitment_starts_at": "2026-11-02T00:00:00+00:00"},
        {"recruitment_ends_at": "2027-06-30T00:00:00+00:00"},
    ],
    ids=["status", "approver", "title", "start-date", "end-date"],
)
async def test_a_source_version_cannot_change_its_content(
    connection: AsyncConnection, changes: dict[str, Any]
) -> None:
    async with _owner_session(connection) as db:
        tenant = await _tenant(db)
        first = await import_snapshot(db, tenant.tenant_id, _doc())

        with pytest.raises(SnapshotImportRefusedError, match="imported with different content"):
            await import_snapshot(db, tenant.tenant_id, _doc(**changes))

        [snapshot] = await _snapshots(db, first.study_id)
    assert snapshot.recruitment_status.value == "recruiting"


async def test_an_older_source_version_cannot_roll_the_study_back(
    connection: AsyncConnection,
) -> None:
    async with _owner_session(connection) as db:
        tenant = await _tenant(db)
        await import_snapshot(db, tenant.tenant_id, _doc())
        await import_snapshot(
            db,
            tenant.tenant_id,
            _doc(source_ref=f"study-management:{SOURCE_ID}:v8", recruitment_status="closed"),
        )

        with pytest.raises(SnapshotImportRefusedError, match="older than the latest"):
            await import_snapshot(db, tenant.tenant_id, _doc())


async def test_synthetic_and_real_snapshots_never_share_a_study(
    connection: AsyncConnection,
) -> None:
    async with _owner_session(connection) as db:
        tenant = await _tenant(db)
        await import_snapshot(db, tenant.tenant_id, _doc())

        with pytest.raises(SnapshotImportRefusedError, match="never share a study"):
            await import_snapshot(
                db,
                tenant.tenant_id,
                _doc(
                    source_ref=f"study-management:{SOURCE_ID}:v8",
                    title="Blood pressure study",
                    is_synthetic=False,
                ),
            )


async def test_the_same_source_id_in_another_tenant_is_a_separate_study(
    connection: AsyncConnection,
) -> None:
    async with _owner_session(connection) as db:
        one = await _tenant(db)
        other = await seed_tenant(db, name="Other", members={}, with_policy=False)

        first = await import_snapshot(db, one.tenant_id, _doc())
        second = await import_snapshot(db, other.tenant_id, _doc())

    assert second.result is ImportResult.CREATED
    assert second.study_id != first.study_id


async def test_one_source_id_names_one_study_per_tenant(connection: AsyncConnection) -> None:
    # The import looks studies up by source id, so the database keeps it unique per tenant.
    async with _owner_session(connection) as db:
        tenant = await _tenant(db)
        await bind_tenant(db, tenant.tenant_id)
        db.add(Study(tenant_id=tenant.tenant_id, title="[SYNTHETIC] A", external_ref=SOURCE_ID))
        await db.flush()
        db.add(Study(tenant_id=tenant.tenant_id, title="[SYNTHETIC] B", external_ref=SOURCE_ID))

        with pytest.raises(IntegrityError, match="uq_studies_tenant_id_external_ref"):
            await db.flush()


async def test_an_unknown_tenant_is_refused(connection: AsyncConnection) -> None:
    async with _owner_session(connection) as db:
        with pytest.raises(UnknownTenantError, match="no tenant with id"):
            await import_snapshot(db, uuid4(), _doc())


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"facts": {**_file()["facts"], "patient_name": "x"}}, "extra_forbidden"),
        ({"facts": {**_file()["facts"], "min_age": 80}}, "min_age must not be greater"),
        ({"facts": {**_file()["facts"], "approved_claims": []}}, "at least 1 item"),
        (
            {"facts": {**_file()["facts"], "approved_claims": [{"key": "a", "text": "   "}]}},
            "must not be blank",
        ),
        (
            {"facts": {**_file()["facts"], "approved_claims": ["The study is testing it."]}},
            "model_type",
        ),
        (
            {"facts": {**_file()["facts"], "approved_claims": [{"key": "Claim 1", "text": "x"}]}},
            "string_pattern_mismatch",
        ),
        (
            {
                "facts": {
                    **_file()["facts"],
                    "required_disclosures": [
                        {"key": "same", "text": "One."},
                        {"key": "same", "text": "Two."},
                    ],
                }
            },
            "keys must be unique",
        ),
        ({"facts": {**_file()["facts"], "sites": ["North\u200bSite"]}}, "control characters"),
        ({"facts": {**_file()["facts"], "contact_url": "http://example.org"}}, "https URL"),
        ({"approved_at": "2026-11-20T09:30:00"}, "timezone"),
        (
            {"approved_at": (datetime.now(UTC) + timedelta(days=1)).isoformat()},
            "must not be in the future",
        ),
        ({"title": "Blood pressure study"}, "exactly when is_synthetic is true"),
        ({"title": "[SYNTHETIC] Real study", "is_synthetic": False}, "exactly when"),
        ({"is_synthetic": "yes"}, "valid boolean"),
        ({"external_ref": "SM  0142"}, "string_pattern_mismatch"),
        ({"external_ref": "SM\t0142"}, "string_pattern_mismatch"),
        ({"approved_by": ""}, "at least 1 character"),
        ({"source_ref": None}, "string_type"),
        ({"language": "fr"}, "enum"),
        (
            {
                "recruitment_starts_at": "2027-01-01T00:00:00+00:00",
                "recruitment_ends_at": "2026-12-01T00:00:00+00:00",
            },
            "recruitment_ends_at must be after recruitment_starts_at",
        ),
        (
            {
                "recruitment_starts_at": "2027-01-01T00:00:00+00:00",
                "recruitment_ends_at": "2027-01-01T00:00:00+00:00",
            },
            "recruitment_ends_at must be after recruitment_starts_at",
        ),
        ({"recruitment_starts_at": "2027-01-01T00:00:00"}, "timezone"),
        ({"recruitment_ends_at": "2027-01-01"}, "timezone"),
    ],
    ids=[
        "unknown-fact",
        "ages-reversed",
        "no-claims",
        "blank-claim",
        "claim-without-key",
        "bad-key",
        "duplicate-key",
        "control-char",
        "plain-http",
        "naive-approval",
        "future-approval",
        "unlabelled-synthetic",
        "labelled-real",
        "non-bool-flag",
        "double-space-in-source-id",
        "tab-in-source-id",
        "no-approver",
        "no-source-version",
        "unsupported-language",
        "dates-inverted",
        "dates-equal",
        "naive-start",
        "date-without-time",
    ],
)
def test_an_invalid_file_is_refused(changes: dict[str, Any], message: str) -> None:
    with pytest.raises(ValidationError, match=message):
        _doc(**changes)


@pytest.mark.parametrize(
    ("raw", "message"),
    [
        (b'{"external_ref": "A", "external_ref": "B"}', "duplicate keys"),
        (b'{"facts": {"min_age": NaN}}', "NaN is not valid JSON"),
        (b"\xff\xfe", "not valid UTF-8 JSON"),
        (b"{" + b" " * MAX_FILE_BYTES + b"}", "larger than"),
    ],
    ids=["duplicate-key", "nan", "not-utf8", "too-large"],
)
def test_a_file_that_is_not_strict_json_is_refused(raw: bytes, message: str) -> None:
    with pytest.raises(SnapshotFileError, match=message):
        load_document(raw)


@asynccontextmanager
async def _as_owner(connection: AsyncConnection) -> AsyncIterator[None]:
    # The client fixture runs requests as marketing_app; the import runs as the owner.
    await connection.execute(text("RESET ROLE"))
    try:
        yield
    finally:
        await connection.execute(text("SET LOCAL ROLE marketing_app"))


async def test_an_imported_study_is_listed_once_granted_and_takes_drafts(
    client: httpx.AsyncClient, connection: AsyncConnection, world: World, auth: AuthHeaders
) -> None:
    async with _as_owner(connection), _session(connection) as db:
        outcome = await import_snapshot(db, world.a.tenant_id, _doc())
        db.add(
            MembershipStudy(
                tenant_id=world.a.tenant_id, user_sub="creator-a", study_id=outcome.study_id
            )
        )
        await db.commit()

    listed = await client.get("/v1/marketing/studies", headers=auth("creator-a", world.a.tenant_id))
    draft = await client.post(
        "/v1/marketing/creatives",
        headers=auth("creator-a", world.a.tenant_id, **{"Idempotency-Key": uuid4().hex}),
        json={
            "study_id": str(outcome.study_id),
            "prompt": "Invite adults with high blood pressure to learn about the study.",
            "language": "en",
            "channel": "facebook",
            "post_format": "feed_image",
        },
    )

    [item] = [i for i in listed.json()["items"] if i["study_id"] == str(outcome.study_id)]
    assert item["availability"] == "recruiting"
    assert item["external_ref"] == SOURCE_ID
    assert item["latest_snapshot"]["source_ref"] == f"study-management:{SOURCE_ID}:v7"
    assert draft.status_code == 201, draft.text
    assert draft.json()["study_snapshot_id"] == str(outcome.snapshot_id)


async def test_the_api_role_cannot_change_or_remove_studies_or_snapshots(
    connection: AsyncConnection, world: World
) -> None:
    # The API adds studies and snapshots (NRC-72) but never changes a snapshot, a study's source
    # id or another tenant's studies, and never deletes either.
    refused = [
        ("UPDATE study_snapshots SET title = 'x'", {}, "permission denied"),
        ("DELETE FROM study_snapshots", {}, "permission denied"),
        ("UPDATE studies SET external_ref = 'x'", {}, "permission denied"),
        ("DELETE FROM studies", {}, "permission denied"),
        (
            "INSERT INTO studies (id, tenant_id, title) VALUES (:id, :t, 'x')",
            {"id": uuid4(), "t": world.b.tenant_id},
            "row-level security",
        ),
    ]
    for statement, params, error in refused:
        async with _session(connection) as db:
            await bind_tenant(db, world.a.tenant_id)
            with pytest.raises(DBAPIError, match=error):
                await db.execute(text(statement), params)


# Approval records for claims and disclosures (Firoz's request for the policy checks).

_VOLUNTARY = "This is a research study. Taking part is voluntary."


def _facts(**changes: Any) -> dict[str, Any]:
    return {**_file()["facts"], **changes}


def _records(snapshot: StudySnapshot) -> dict[str, ApprovedWording]:
    facts = StudyFacts.model_validate(snapshot.facts)
    return {
        record.key: record
        for record in [*facts.approved_claim_records, *facts.required_disclosure_records]
    }


async def test_each_claim_and_disclosure_is_stored_with_its_approval(
    connection: AsyncConnection,
) -> None:
    async with _owner_session(connection) as db:
        tenant = await _tenant(db)
        outcome = await import_snapshot(db, tenant.tenant_id, _doc())
        [snapshot] = await _snapshots(db, outcome.study_id)

    records = _records(snapshot)
    voluntary = records["voluntary"]
    assert (voluntary.text, voluntary.language, voluntary.version) == (_VOLUNTARY, "en", 1)
    assert voluntary.text_sha256 == hashlib.sha256(_VOLUNTARY.encode()).hexdigest()
    assert voluntary.approved_by == "reviewer.synthetic@example.org"
    assert voluntary.approved_at == datetime(2026, 11, 20, 9, 30, tzinfo=UTC)
    assert records["treatment"].version == 1
    # The plain texts stay, for readers that only need the wording.
    assert snapshot.facts["required_disclosures"] == [_VOLUNTARY]


async def test_unchanged_wording_keeps_its_approval_and_changed_wording_gets_the_next_version(
    connection: AsyncConnection,
) -> None:
    async with _owner_session(connection) as db:
        tenant = await _tenant(db)
        first = await import_snapshot(db, tenant.tenant_id, _doc())
        await import_snapshot(
            db,
            tenant.tenant_id,
            _doc(
                source_ref=f"study-management:{SOURCE_ID}:v8",
                approved_by="legal.synthetic@example.org",
                approved_at="2026-11-25T08:00:00+00:00",
                facts=_facts(
                    required_disclosures=[
                        {"key": "voluntary", "text": "This is research. Joining is voluntary."},
                        {"key": "no-cost", "text": "There is no cost to take part."},
                    ]
                ),
            ),
        )
        old, new = await _snapshots(db, first.study_id)

    before, after = _records(old), _records(new)
    # Same text: the record is carried over as it was, approval included.
    assert after["treatment"] == before["treatment"]
    # Changed text: next version, approved by this file's approver.
    assert after["voluntary"].version == 2
    assert after["voluntary"].approved_by == "legal.synthetic@example.org"
    assert after["voluntary"].approved_at == datetime(2026, 11, 25, 8, tzinfo=UTC)
    assert after["no-cost"].version == 1
    # The earlier snapshot never changes.
    assert before["voluntary"].version == 1
    assert before["voluntary"].text == _VOLUNTARY


async def test_a_wording_dropped_and_brought_back_continues_its_versions(
    connection: AsyncConnection,
) -> None:
    async with _owner_session(connection) as db:
        tenant = await _tenant(db)
        first = await import_snapshot(db, tenant.tenant_id, _doc())
        for version, disclosures in (
            ("v8", []),
            ("v9", [{"key": "voluntary", "text": _VOLUNTARY}]),
            ("v10", [{"key": "voluntary", "text": "Taking part is voluntary."}]),
        ):
            await import_snapshot(
                db,
                tenant.tenant_id,
                _doc(
                    source_ref=f"study-management:{SOURCE_ID}:{version}",
                    facts=_facts(required_disclosures=disclosures),
                ),
            )
        v7, v8, v9, v10 = await _snapshots(db, first.study_id)

    assert "voluntary" not in _records(v8)
    assert _records(v9)["voluntary"] == _records(v7)["voluntary"]
    assert _records(v10)["voluntary"].version == 2


async def test_reimporting_a_source_version_with_new_wording_is_refused(
    connection: AsyncConnection,
) -> None:
    async with _owner_session(connection) as db:
        tenant = await _tenant(db)
        await import_snapshot(db, tenant.tenant_id, _doc())

        with pytest.raises(SnapshotImportRefusedError, match="different content"):
            await import_snapshot(
                db,
                tenant.tenant_id,
                _doc(facts=_facts(required_disclosures=[{"key": "other", "text": _VOLUNTARY}])),
            )


_IRB_FACT_KEYS = ("sponsor", "irb_terms", "irb_review_every_post")
_IRB_FACTS = {
    "sponsor": "Globex Therapeutics",
    "irb_terms": ["Zorvelex"],
    "irb_review_every_post": True,
}


async def test_a_snapshot_stored_before_the_irb_facts_can_be_imported_again(
    connection: AsyncConnection, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A snapshot stored before NRC-67 has none of the three keys (the database refuses to edit
    # a stored one, so the first import is made in the old shape). Running the same file again
    # must still change nothing: a source version never changes, and re-running is safe.
    current = importer.stored_facts

    def before_nrc_67(doc: SnapshotDocument, *, earlier: Iterable[StudySnapshot]) -> dict[str, Any]:
        return {k: v for k, v in current(doc, earlier=earlier).items() if k not in _IRB_FACT_KEYS}

    async with _owner_session(connection) as db:
        tenant = await _tenant(db)
        with monkeypatch.context() as old:
            old.setattr(importer, "stored_facts", before_nrc_67)
            first = await import_snapshot(db, tenant.tenant_id, _doc())
        [stored] = await _snapshots(db, first.study_id)
        assert not set(_IRB_FACT_KEYS) & set(stored.facts)

        again = await import_snapshot(db, tenant.tenant_id, _doc())

    assert (again.result, again.version) == (ImportResult.UNCHANGED, 1)


async def test_the_irb_facts_are_stored_when_given_and_default_when_left_out(
    connection: AsyncConnection,
) -> None:
    async with _owner_session(connection) as db:
        tenant = await _tenant(db)
        plain = await import_snapshot(db, tenant.tenant_id, _doc())
        given = await import_snapshot(
            db,
            tenant.tenant_id,
            _doc(external_ref="SM-2026-0143", facts=_facts(**_IRB_FACTS)),
        )
        [plain_snapshot] = await _snapshots(db, plain.study_id)
        [given_snapshot] = await _snapshots(db, given.study_id)

    left_out = StudyFacts.model_validate(plain_snapshot.facts)
    stored = StudyFacts.model_validate(given_snapshot.facts)
    assert (left_out.sponsor, left_out.irb_terms, left_out.irb_review_every_post) == (
        None,
        [],
        False,
    )
    assert (stored.sponsor, stored.irb_terms, stored.irb_review_every_post) == (
        "Globex Therapeutics",
        ["Zorvelex"],
        True,
    )


async def test_changing_the_irb_setting_needs_a_new_source_version(
    connection: AsyncConnection,
) -> None:
    async with _owner_session(connection) as db:
        tenant = await _tenant(db)
        first = await import_snapshot(db, tenant.tenant_id, _doc())
        facts = _facts(irb_review_every_post=True)

        with pytest.raises(SnapshotImportRefusedError, match="different content"):
            await import_snapshot(db, tenant.tenant_id, _doc(facts=facts))
        newer = await import_snapshot(
            db,
            tenant.tenant_id,
            _doc(source_ref=f"study-management:{SOURCE_ID}:v8", facts=facts),
        )
        snapshots = await _snapshots(db, first.study_id)

    assert (newer.result, newer.version) == (ImportResult.NEW_VERSION, 2)
    assert [StudyFacts.model_validate(s.facts).irb_review_every_post for s in snapshots] == [
        False,
        True,
    ]


@pytest.mark.parametrize(
    ("facts", "message"),
    [
        ({"sponsor": "  "}, "must not be blank"),
        ({"irb_terms": ["Zorvelex", " "]}, "must not be blank"),
        ({"irb_terms": [f"Term {n}" for n in range(MAX_IRB_TERMS + 1)]}, "at most 50 items"),
        ({"irb_terms": ["x" * 201]}, "at most 200 characters"),
        ({"irb_review_every_post": "maybe"}, "valid boolean"),
    ],
    ids=["blank-sponsor", "blank-term", "too-many-terms", "long-term", "non-bool-setting"],
)
def test_an_invalid_irb_fact_is_refused(facts: dict[str, Any], message: str) -> None:
    with pytest.raises(ValidationError, match=message):
        _doc(facts=_facts(**facts))


def _stored(**changes: Any) -> dict[str, Any]:
    record = ApprovedWording.approve(
        "voluntary",
        _VOLUNTARY,
        Language.EN,
        approved_by="reviewer.synthetic@example.org",
        approved_at=datetime(2026, 11, 20, tzinfo=UTC),
    ).model_dump(mode="json")
    facts: dict[str, Any] = {
        **_file()["facts"],
        "approved_claims": [],
        "approved_claim_records": [],
        "required_disclosures": [_VOLUNTARY],
        "required_disclosure_records": [record],
    }
    facts.update(changes)
    return facts


def test_stored_facts_with_matching_records_are_read() -> None:
    facts = StudyFacts.model_validate(_stored())

    assert facts.required_disclosure_records[0].key == "voluntary"


@pytest.mark.parametrize(
    "changes",
    [
        {"required_disclosures": ["Something else."]},
        {"required_disclosure_records": []},
        {"required_disclosures": [_VOLUNTARY, _VOLUNTARY]},
    ],
    ids=["other-text", "missing-record", "extra-text"],
)
def test_stored_facts_whose_records_disagree_with_the_texts_are_refused(
    changes: dict[str, Any],
) -> None:
    with pytest.raises(ValidationError, match="same texts, in the same order"):
        StudyFacts.model_validate(_stored(**changes))


def test_a_record_whose_hash_does_not_match_its_text_is_refused() -> None:
    record = {**_stored()["required_disclosure_records"][0], "text_sha256": "0" * 64}

    with pytest.raises(ValidationError, match="text_sha256 does not match"):
        StudyFacts.model_validate(_stored(required_disclosure_records=[record]))


def test_a_key_used_twice_in_stored_records_is_refused() -> None:
    record = _stored()["required_disclosure_records"][0]

    with pytest.raises(ValidationError, match="has a key more than once"):
        StudyFacts.model_validate(
            _stored(
                required_disclosures=[_VOLUNTARY, _VOLUNTARY],
                required_disclosure_records=[record, record],
            )
        )


def _backfill_module() -> Any:
    # The migration's own copy of the logic (a migration never imports app code that changes).
    versions = Path(__file__).parents[1] / "migrations" / "versions"
    path = next(versions.glob("*_study_wording_approvals.py"))
    spec = importlib.util.spec_from_file_location("wording_backfill", path)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_backfill_keys_existing_wording_by_position_and_versions_changes() -> None:
    backfill = _backfill_module()
    old = {"approved_claims": ["Claim."], "required_disclosures": [_VOLUNTARY]}
    new = {"approved_claims": ["Claim."], "required_disclosures": ["Changed.", "Added."]}

    first, latest = backfill.with_records(
        old,
        language="en",
        approved_by="first@example.org",
        approved_at=datetime(2026, 11, 1, tzinfo=UTC),
        previous={},
    )
    second, _ = backfill.with_records(
        new,
        language="en",
        approved_by="second@example.org",
        approved_at=datetime(2026, 11, 2, tzinfo=UTC),
        previous=latest,
    )

    StudyFacts.model_validate({**_file()["facts"], **first})
    facts = StudyFacts.model_validate({**_file()["facts"], **second})
    assert [(c.key, c.version, c.approved_by) for c in facts.approved_claim_records] == [
        ("claim-1", 1, "first@example.org")
    ]
    assert [(d.key, d.version, d.approved_by) for d in facts.required_disclosure_records] == [
        ("disclosure-1", 2, "second@example.org"),
        ("disclosure-2", 1, "second@example.org"),
    ]


def test_the_backfill_gives_the_same_wording_in_another_language_a_new_approval() -> None:
    # Two older snapshots with identical claim and disclosure text, approved in different
    # languages by different people. The second must not inherit the first one's approval.
    backfill = _backfill_module()
    facts = {"approved_claims": ["Claim."], "required_disclosures": [_VOLUNTARY]}

    first, latest = backfill.with_records(
        facts,
        language="en",
        approved_by="first@example.org",
        approved_at=datetime(2026, 11, 1, tzinfo=UTC),
        previous={},
    )
    second, _ = backfill.with_records(
        facts,
        language="es",
        approved_by="second@example.org",
        approved_at=datetime(2026, 11, 2, tzinfo=UTC),
        previous=latest,
    )

    records = [*second["approved_claim_records"], *second["required_disclosure_records"]]
    assert [(r["key"], r["version"], r["language"], r["approved_by"]) for r in records] == [
        ("claim-1", 2, "es", "second@example.org"),
        ("disclosure-1", 2, "es", "second@example.org"),
    ]
    assert {r["approved_at"] for r in records} == {"2026-11-02T00:00:00+00:00"}
    assert [r["text_sha256"] for r in records] == [
        r["text_sha256"]
        for r in (*first["approved_claim_records"], *first["required_disclosure_records"])
    ]


async def test_each_snapshot_keeps_the_title_it_was_approved_with(
    connection: AsyncConnection,
) -> None:
    async with _owner_session(connection) as db:
        tenant = await _tenant(db)
        first = await import_snapshot(db, tenant.tenant_id, _doc())
        await import_snapshot(
            db,
            tenant.tenant_id,
            _doc(source_ref=f"study-management:{SOURCE_ID}:v8", title="[SYNTHETIC] BP study"),
        )

        study = await db.get(Study, first.study_id)
        snapshots = await _snapshots(db, first.study_id)
    assert [(s.version, s.title, s.title_source) for s in snapshots] == [
        (1, "[SYNTHETIC] Blood pressure study", TitleSource.SOURCE),
        (2, "[SYNTHETIC] BP study", TitleSource.SOURCE),
    ]
    assert study is not None
    assert study.title == "[SYNTHETIC] BP study"


async def test_recruitment_dates_are_stored_as_given_and_absent_ones_stay_unknown(
    connection: AsyncConnection,
) -> None:
    async with _owner_session(connection) as db:
        tenant = await _tenant(db)
        no_dates = await import_snapshot(db, tenant.tenant_id, _doc())
        open_ended = await import_snapshot(
            db,
            tenant.tenant_id,
            _doc(
                source_ref=f"study-management:{SOURCE_ID}:v8",
                recruitment_starts_at="2026-11-02T08:00:00+05:30",
            ),
        )
        bounded = await import_snapshot(
            db,
            tenant.tenant_id,
            _doc(
                source_ref=f"study-management:{SOURCE_ID}:v9",
                recruitment_starts_at="2026-11-02T08:00:00+05:30",
                recruitment_ends_at="2027-06-30T00:00:00+00:00",
            ),
        )

        snapshots = {s.version: s for s in await _snapshots(db, no_dates.study_id)}
    start = datetime(2026, 11, 2, 2, 30, tzinfo=UTC)
    assert (no_dates.version, open_ended.version, bounded.version) == (1, 2, 3)
    assert [(s.recruitment_starts_at, s.recruitment_ends_at) for s in snapshots.values()] == [
        (None, None),
        (start, None),
        (start, datetime(2027, 6, 30, tzinfo=UTC)),
    ]


async def test_the_database_refuses_an_end_not_after_the_start(
    connection: AsyncConnection,
) -> None:
    # The file check refuses it first; the constraint keeps any other writer honest.
    async with _owner_session(connection) as db:
        tenant = await _tenant(db)
        await bind_tenant(db, tenant.tenant_id)
        moment = datetime(2027, 1, 1, tzinfo=UTC)
        db.add(
            StudySnapshot(
                tenant_id=tenant.tenant_id,
                study_id=tenant.study_id,
                version=2,
                title="[SYNTHETIC] Open study",
                recruitment_status=RecruitmentStatus.RECRUITING,
                recruitment_starts_at=moment,
                recruitment_ends_at=moment,
                language=Language.EN,
                facts={},
                source_ref="synthetic:test-fixture:v2",
                approved_by="synthetic-fixture",
                approved_at=datetime(2026, 11, 20, tzinfo=UTC),
                is_synthetic=True,
            )
        )

        with pytest.raises(IntegrityError, match="ck_study_snapshots_recruitment_dates_in_order"):
            await db.flush()


async def test_a_rename_leaves_history_and_pinned_drafts_with_the_approved_title(
    client: httpx.AsyncClient, connection: AsyncConnection, world: World, auth: AuthHeaders
) -> None:
    # v1 is approved as "Blood pressure study", a draft is pinned to it, then v2 renames the
    # study and closes it with an approved end date. Every read of v1 keeps the v1 title.
    async with _as_owner(connection), _session(connection) as db:
        v1 = await import_snapshot(db, world.a.tenant_id, _doc())
        db.add(
            MembershipStudy(tenant_id=world.a.tenant_id, user_sub="creator-a", study_id=v1.study_id)
        )
        await db.commit()
    headers = auth("creator-a", world.a.tenant_id)
    draft = await client.post(
        "/v1/marketing/creatives",
        headers=auth("creator-a", world.a.tenant_id, **{"Idempotency-Key": uuid4().hex}),
        json={
            "study_id": str(v1.study_id),
            "prompt": "Invite adults with high blood pressure to learn about the study.",
            "language": "en",
            "channel": "facebook",
            "post_format": "feed_image",
        },
    )
    async with _as_owner(connection), _session(connection) as db:
        v2 = await import_snapshot(
            db,
            world.a.tenant_id,
            _doc(
                source_ref=f"study-management:{SOURCE_ID}:v8",
                title="[SYNTHETIC] Hypertension study",
                recruitment_status="closed",
                recruitment_starts_at="2026-11-02T00:00:00+00:00",
                recruitment_ends_at="2026-11-25T00:00:00+00:00",
            ),
        )
        await db.commit()

    study = await client.get(f"/v1/marketing/studies/{v1.study_id}", headers=headers)
    history = await client.get(f"/v1/marketing/studies/{v1.study_id}/snapshots", headers=headers)
    pinned = await client.get(f"/v1/marketing/creatives/{draft.json()['id']}", headers=headers)
    context = await client.get("/v1/marketing/context", headers=headers)

    assert draft.status_code == 201, draft.text
    assert study.json()["title"] == "[SYNTHETIC] Hypertension study"
    assert study.json()["availability"] == "closed"
    assert study.json()["latest_snapshot"]["study_title"] == "[SYNTHETIC] Hypertension study"
    titles = {s["snapshot_id"]: s["study_title"] for s in history.json()["items"]}
    assert titles == {
        str(v2.snapshot_id): "[SYNTHETIC] Hypertension study",
        str(v1.snapshot_id): "[SYNTHETIC] Blood pressure study",
    }
    # The draft stays on v1, and v1 still reads with its own title and no invented dates.
    assert pinned.status_code == 200
    assert pinned.json()["study_snapshot_id"] == str(v1.snapshot_id)
    [v1_read] = [s for s in history.json()["items"] if s["snapshot_id"] == str(v1.snapshot_id)]
    assert (v1_read["recruitment_starts_at"], v1_read["recruitment_ends_at"]) == (None, None)
    [in_context] = [s for s in context.json()["studies"] if s["study_id"] == str(v1.study_id)]
    assert in_context["study_title"] == "[SYNTHETIC] Hypertension study"


def _title_migration() -> ModuleType:
    # The file name starts with a date, so it cannot be imported by name.
    path = next((ROOT / "migrations" / "versions").glob("*_5711036cd794_*.py"))
    spec = importlib.util.spec_from_file_location("snapshot_title_migration", path)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


async def _rerun_title_migration(connection: AsyncConnection) -> None:
    # Takes the snapshots back to before per-snapshot titles and runs the real upgrade on them,
    # inside the test's transaction (Postgres DDL is transactional, so it is rolled back too).
    migration = _title_migration()

    def rerun(sync_connection: Connection) -> None:
        with Operations.context(MigrationContext.configure(sync_connection)):
            migration.downgrade()
            migration.upgrade()

    async with _as_owner(connection):
        await connection.run_sync(rerun)


async def _renamed_before_the_migration(
    connection: AsyncConnection, world: World
) -> tuple[UUID, UUID]:
    # v1 is imported as "Blood pressure study"; before titles were kept per snapshot, a later
    # import renamed the study, which is all the migration can see.
    async with _as_owner(connection), _session(connection) as db:
        v1 = await import_snapshot(db, world.a.tenant_id, _doc())
        db.add(
            MembershipStudy(tenant_id=world.a.tenant_id, user_sub="creator-a", study_id=v1.study_id)
        )
        await db.commit()
    async with _as_owner(connection):
        await connection.execute(
            text("SELECT set_config('app.tenant_id', :t, true)"), {"t": str(world.a.tenant_id)}
        )
        await connection.execute(
            text("UPDATE studies SET title = '[SYNTHETIC] Hypertension study' WHERE id = :id"),
            {"id": v1.study_id},
        )
    await _rerun_title_migration(connection)
    return v1.study_id, v1.snapshot_id


async def test_snapshots_stored_before_per_snapshot_titles_are_marked_inferred(
    client: httpx.AsyncClient, connection: AsyncConnection, world: World, auth: AuthHeaders
) -> None:
    study_id, v1_id = await _renamed_before_the_migration(connection, world)
    headers = auth("creator-a", world.a.tenant_id)

    history = await client.get(f"/v1/marketing/studies/{study_id}/snapshots", headers=headers)
    context = await client.get("/v1/marketing/context", headers=headers)

    # The migration only had the study's current title: v1 shows it, marked as inferred.
    [v1_read] = history.json()["items"]
    assert (v1_read["snapshot_id"], v1_read["study_title"], v1_read["study_title_source"]) == (
        str(v1_id),
        "[SYNTHETIC] Hypertension study",
        "inferred",
    )
    # Every snapshot stored before the migration is inferred, the seeded ones included.
    assert {s["study_title_source"] for s in context.json()["studies"]} == {"inferred"}


async def test_a_snapshot_imported_after_the_migration_has_its_source_title(
    client: httpx.AsyncClient, connection: AsyncConnection, world: World, auth: AuthHeaders
) -> None:
    study_id, v1_id = await _renamed_before_the_migration(connection, world)
    async with _as_owner(connection), _session(connection) as db:
        v2 = await import_snapshot(
            db,
            world.a.tenant_id,
            _doc(source_ref=f"study-management:{SOURCE_ID}:v8", title="[SYNTHETIC] BP study"),
        )
        await db.commit()
    headers = auth("creator-a", world.a.tenant_id)

    study = await client.get(f"/v1/marketing/studies/{study_id}", headers=headers)
    history = await client.get(f"/v1/marketing/studies/{study_id}/snapshots", headers=headers)

    assert study.json()["latest_snapshot"]["study_title_source"] == "source"
    assert [
        (s["snapshot_id"], s["study_title"], s["study_title_source"])
        for s in history.json()["items"]
    ] == [
        (str(v2.snapshot_id), "[SYNTHETIC] BP study", "source"),
        (str(v1_id), "[SYNTHETIC] Hypertension study", "inferred"),
    ]


async def test_reimporting_a_source_version_does_not_compare_or_change_an_inferred_title(
    connection: AsyncConnection, world: World
) -> None:
    # The file's title differs from the inferred one, which never came from the source: that is
    # not a change of content. The other fields are still compared.
    study_id, v1_id = await _renamed_before_the_migration(connection, world)
    async with _as_owner(connection), _session(connection) as db:
        again = await import_snapshot(db, world.a.tenant_id, _doc())
        with pytest.raises(SnapshotImportRefusedError, match="imported with different content"):
            await import_snapshot(db, world.a.tenant_id, _doc(recruitment_status="closed"))

        [v1] = await _snapshots(db, study_id)
    assert (again.result, again.snapshot_id) == (ImportResult.UNCHANGED, v1_id)
    assert (v1.title, v1.title_source) == ("[SYNTHETIC] Hypertension study", TitleSource.INFERRED)


async def test_the_database_refuses_an_unknown_title_source(
    connection: AsyncConnection, world: World
) -> None:
    async with _as_owner(connection):
        await connection.execute(
            text("SELECT set_config('app.tenant_id', :t, true)"), {"t": str(world.a.tenant_id)}
        )
        with pytest.raises(IntegrityError, match="ck_study_snapshots_title_source_known"):
            async with connection.begin_nested():
                await connection.execute(
                    text("UPDATE study_snapshots SET title_source = 'guessed' WHERE id = :id"),
                    {"id": world.a.snapshot_id},
                )


async def test_each_new_snapshot_writes_one_study_changed_event(
    connection: AsyncConnection,
) -> None:
    async with _owner_session(connection) as db:
        tenant = await _tenant(db)
        first = await import_snapshot(db, tenant.tenant_id, _doc())
        await import_snapshot(db, tenant.tenant_id, _doc())  # unchanged: no event
        second = await import_snapshot(
            db, tenant.tenant_id, _doc(source_ref=f"study-management:{SOURCE_ID}:v8")
        )

        events = list(
            await db.scalars(
                select(OutboxEvent)
                .where(OutboxEvent.event_type == STUDY_CHANGED_EVENT)
                .order_by(OutboxEvent.payload["snapshot_version"].as_integer())
            )
        )
    assert all(event.job_id is None for event in events)
    common = {
        "event_version": 1,
        "tenant_id": str(tenant.tenant_id),
        "study_id": str(first.study_id),
    }
    assert [
        {key: value for key, value in event.payload.items() if key != "traceparent"}
        for event in events
    ] == [
        {
            **common,
            "study_snapshot_id": str(first.snapshot_id),
            "snapshot_version": 1,
            "change": "created",
        },
        {
            **common,
            "study_snapshot_id": str(second.snapshot_id),
            "snapshot_version": 2,
            "change": "new_version",
        },
    ]
