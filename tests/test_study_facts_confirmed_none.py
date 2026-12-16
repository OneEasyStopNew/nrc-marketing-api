# Known, confirmed none or unknown: the optional study facts the rules read (no database).

from datetime import UTC, datetime
from typing import Any

import pytest
from pydantic import ValidationError

from app.models.enums import OptionalStudyFact, StudyWording
from app.models.studies import missing_wording
from app.schemas.study_admin import StudyImportRequest
from app.schemas.tenancy import StudyFacts
from app.services.study_admin import check_row
from app.services.study_import import SnapshotFacts, stored_facts

BODY = StudyImportRequest(
    csv="unused",
    approved_by="irb.office@nrc-research.example",
    approved_at=datetime(2026, 12, 1, 15, tzinfo=UTC),
)


def _row(**cells: str) -> dict[str, str]:
    # Made-up study facts, never a real eClinPro row.
    row = {
        "external_ref": "ECP-401001",
        "title": "Migraine prevention study",
        "recruitment_status": "Recruiting",
        "condition": "migraine",
        "eligibility_summary": "Adults 18 to 65 with frequent migraines.",
        "sites": "NRC Orlando",
        "approved_claims": "investigational: Tests an investigational medicine.",
        "required_disclosures": "voluntary: Taking part is voluntary.",
        "compensation_statement": "Up to $300 for time and travel.",
        "contact_url": "https://example.org/migraine-study",
        "min_age": "18",
        "max_age": "65",
    }
    return row | cells


def _facts(**changes: Any) -> dict[str, Any]:
    facts: dict[str, Any] = {
        "condition": "migraine",
        "eligibility_summary": "Adults 18 to 65.",
        "sites": ["NRC Orlando"],
        "approved_claims": [{"key": "investigational", "text": "Tests a medicine."}],
        "required_disclosures": [],
    }
    return facts | changes


def test_a_fully_known_row_is_accepted_with_nothing_confirmed_none() -> None:
    doc, reasons = check_row(_row(), BODY)

    assert reasons == []
    assert doc is not None
    stored = StudyFacts.model_validate(stored_facts(doc, earlier=[]))
    assert (stored.confirmed_none, stored.unknown_facts()) == ([], [])


def test_none_in_a_cell_is_confirmed_none_and_survives_storing() -> None:
    row = _row(
        compensation_statement="none",
        contact_url="NONE",
        required_disclosures="None",
        min_age="none",
        max_age="none",
    )

    doc, reasons = check_row(row, BODY)

    assert reasons == []
    assert doc is not None
    stored = StudyFacts.model_validate(stored_facts(doc, earlier=[]))
    assert stored.confirmed_none == sorted(OptionalStudyFact)
    assert (stored.contact_url, stored.compensation_statement) == (None, None)
    assert (stored.min_age, stored.max_age, stored.required_disclosures) == (None, None, [])
    assert stored.unknown_facts() == []
    # Disclosures confirmed none are not missing, so the study is not an internal draft.
    assert missing_wording(stored.model_dump()) == []


def test_an_empty_cell_is_unknown_and_the_row_is_refused_naming_it() -> None:
    doc, reasons = check_row(_row(contact_url="", max_age=""), BODY)

    assert doc is None
    assert reasons == [
        "These facts are unknown: contact_url, max_age. Give each a value, or mark it confirmed "
        "none when the study has none. In the file, write 'none'."
    ]


def test_a_missing_column_is_unknown_too() -> None:
    row = _row()
    del row["compensation_statement"]

    doc, reasons = check_row(row, BODY)

    assert doc is None
    assert "compensation_statement" in reasons[0]


def test_unknown_disclosures_still_make_an_internal_draft() -> None:
    # Option B (NRC-72): no claims or disclosures yet is a draft, not a refused row.
    doc, reasons = check_row(_row(approved_claims="", required_disclosures=""), BODY)

    assert reasons == []
    assert doc is not None
    stored = StudyFacts.model_validate(stored_facts(doc, earlier=[]))
    assert stored.unknown_facts() == [OptionalStudyFact.REQUIRED_DISCLOSURES]
    assert missing_wording(stored.model_dump()) == list(StudyWording)


def test_a_fact_with_a_value_can_not_be_confirmed_none() -> None:
    facts = _facts(contact_url="https://example.org/s", confirmed_none=["contact_url"])

    with pytest.raises(ValidationError, match="contact_url has a value"):
        SnapshotFacts.model_validate(facts)


def test_confirmed_none_is_stored_once_and_sorted() -> None:
    facts = SnapshotFacts.model_validate(
        _facts(confirmed_none=["max_age", "contact_url", "max_age"])
    )

    assert facts.confirmed_none == [OptionalStudyFact.CONTACT_URL, OptionalStudyFact.MAX_AGE]


def test_a_snapshot_stored_before_confirmed_none_reads_its_empty_facts_as_unknown() -> None:
    # What staging holds today: no confirmed_none key. 0 is a known age, not an empty one.
    old = {
        **_facts(approved_claims=[]),
        "approved_claim_records": [],
        "required_disclosure_records": [],
        "min_age": 0,
    }

    facts = StudyFacts.model_validate(old)

    assert facts.confirmed_none == []
    assert facts.unknown_facts() == [
        OptionalStudyFact.CONTACT_URL,
        OptionalStudyFact.COMPENSATION_STATEMENT,
        OptionalStudyFact.REQUIRED_DISCLOSURES,
        OptionalStudyFact.MAX_AGE,
    ]
