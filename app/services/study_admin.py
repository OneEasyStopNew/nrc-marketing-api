"""Studies from the app (NRC-72): create, edit (a new snapshot) and import an eClinPro CSV.

Every path goes through app.services.study_import.save_snapshot, the same rules as the import
script: one snapshot per save, snapshots never change, approved wording keeps its version while
its text is unchanged. A study created here is given to every active member of the tenant, as
scripts.grant_access does. Each snapshot records who saved it and how (recorded_by,
recorded_via), next to who approved its facts.
"""

import csv
import hashlib
import io
import json
import logging
import re
from collections.abc import Mapping
from datetime import UTC, date, datetime
from typing import Final
from uuid import UUID, uuid4

from pydantic import ValidationError
from pydantic_core import ErrorDetails
from sqlalchemy import literal, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.access import TenantContext
from app.core.errors import NotFoundError, StudyFileRejectedError, StudySnapshotRefusedError
from app.models import Membership, MembershipStudy, Study, StudyImportRun, StudySnapshot
from app.models.enums import OptionalStudyFact, StudyRecordedVia, StudyWording
from app.models.studies import missing_wording
from app.schemas.study_admin import (
    StudyCreate,
    StudyImportReport,
    StudyImportRequest,
    StudyImportRow,
    StudyImportRowResult,
    StudyImportRunPage,
    StudyImportRunRead,
    StudySaved,
    StudySaveResult,
    StudySnapshotWrite,
)
from app.schemas.tenancy import unknown_facts
from app.services.paging import newest_first_page
from app.services.study_import import (
    DRAFTS_ALLOWED,
    ImportOutcome,
    ImportResult,
    SaveExpectation,
    SnapshotDocument,
    SnapshotImportRefusedError,
    StudyAlreadyExistsError,
    save_snapshot,
)

logger = logging.getLogger(__name__)

STUDY_NOT_FOUND: Final = "Study not found."
MAX_IMPORT_ROWS: Final = 500
# A CSV cell holding this (any case) marks an optional fact confirmed none; an empty cell is
# unknown.
CSV_NONE: Final = "none"
REQUIRED_COLUMNS: Final = (
    "external_ref",
    "title",
    "recruitment_status",
    "condition",
    "eligibility_summary",
    "sites",
)
OPTIONAL_COLUMNS: Final = (
    "approved_claims",
    "language",
    "recruitment_starts_at",
    "recruitment_ends_at",
    "min_age",
    "max_age",
    "required_disclosures",
    "compensation_statement",
    "contact_url",
    "protocol_number",
    "sponsor",
    "source_ref",
)
FACT_COLUMNS: Final = (
    "condition",
    "eligibility_summary",
    "compensation_statement",
    "contact_url",
    "protocol_number",
    "sponsor",
)
# A header with one of these words (or containing one of the phrases) is patient data, never a
# study fact: the file is refused and the column named, so the person exporting can drop it.
_PATIENT_WORDS: Final = frozenset(
    {
        "name",
        "initials",
        "dob",
        "birth",
        "birthday",
        "phone",
        "mobile",
        "email",
        "address",
        "street",
        "city",
        "zip",
        "zipcode",
        "postal",
        "postcode",
        "subject",
        "subjects",
        "patient",
        "patients",
        "volunteer",
        "volunteers",
        "participant",
        "participants",
        "mrn",
        "ssn",
    }
)
_PATIENT_PHRASES: Final = ("date_of_birth", "medical_record", "e_mail", "social_security")
_DATE_ONLY: Final = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_MONTH_ONLY: Final = re.compile(r"^\d{4}-\d{2}$")
# ClinicalTrials.gov writes ages as "18 Years" or "6 Months"; we store whole years.
_AGE_IN_YEARS: Final = re.compile(r"^(\d+)\s*years?$", re.IGNORECASE)
_AGE_UNDER_A_YEAR: Final = re.compile(r"^\d+\s*(months?|weeks?|days?)$", re.IGNORECASE)


async def create_study(db: AsyncSession, ctx: TenantContext, body: StudyCreate) -> StudySaved:
    """Create a study with snapshot version 1 and give it to the tenant's active members.

    Raises:
        StudySnapshotRefusedError: a study with this source id already exists, or an optional
            fact is unknown.
    """
    external_ref = body.external_ref or f"app-{uuid4().hex[:12]}"
    doc = await _document(db, ctx.tenant_id, external_ref, body)
    _refuse_unknown_facts(doc)
    try:
        outcome = await save_snapshot(
            db,
            ctx.tenant_id,
            doc,
            recorded_via=StudyRecordedVia.API,
            recorded_by=ctx.principal.sub,
            expect=SaveExpectation.NEW_STUDY,
        )
    except StudyAlreadyExistsError as err:
        raise StudySnapshotRefusedError(
            str(err), details={"reason": "STUDY_EXISTS", "external_ref": external_ref}
        ) from err
    await _give_to_members(db, ctx.tenant_id, outcome.study_id)
    await db.commit()
    _log(ctx, "created", outcome, external_ref)
    return _saved(outcome, external_ref)


async def add_snapshot(
    db: AsyncSession, ctx: TenantContext, study_id: UUID, body: StudySnapshotWrite
) -> StudySaved:
    """Save edited facts as the study's next snapshot version (or report them unchanged).

    Raises:
        NotFoundError: the study is not the caller's to see.
        StudySnapshotRefusedError: the study has no source id, holds synthetic snapshots, or the
            source version was already used for other facts, or an optional fact is unknown.
    """
    if study_id not in ctx.study_ids:
        raise NotFoundError(STUDY_NOT_FOUND)
    study = await db.scalar(
        select(Study).where(Study.tenant_id == ctx.tenant_id, Study.id == study_id)
    )
    if study is None:
        raise NotFoundError(STUDY_NOT_FOUND)
    if study.external_ref is None:
        raise StudySnapshotRefusedError(
            "This study has no source id, so it can only be changed by the import script.",
            details={"reason": "NO_SOURCE_ID"},
        )
    doc = await _document(db, ctx.tenant_id, study.external_ref, body)
    _refuse_unknown_facts(doc)
    try:
        outcome = await save_snapshot(
            db,
            ctx.tenant_id,
            doc,
            recorded_via=StudyRecordedVia.API,
            recorded_by=ctx.principal.sub,
            expect=SaveExpectation.EXISTING_STUDY,
        )
    except SnapshotImportRefusedError as err:
        raise StudySnapshotRefusedError(
            str(err), details={"reason": "SOURCE_VERSION_REFUSED"}
        ) from err
    await db.commit()
    _log(ctx, outcome.result.value, outcome, study.external_ref)
    return _saved(outcome, study.external_ref)


async def import_csv(
    db: AsyncSession, ctx: TenantContext, body: StudyImportRequest
) -> StudyImportReport:
    """Check every row of an eClinPro CSV; with commit, save them all or nothing.

    Raises:
        StudyFileRejectedError: the file can't be read, or has an unknown, patient-data, missing
            or repeated column. Nothing is saved.
    """
    rows = _read_csv(body.csv)
    report: list[StudyImportRow] = []
    seen: set[str] = set()
    for number, values in rows:
        external_ref = values.get("external_ref") or None
        title = values.get("title") or None
        reasons: list[str] = []
        doc: SnapshotDocument | None = None
        if external_ref is not None and external_ref in seen:
            reasons.append(f"external_ref {external_ref!r} is on an earlier row of this file")
        else:
            if external_ref is not None:
                seen.add(external_ref)
            doc, reasons = await _row_document(db, ctx.tenant_id, values, body)
        if doc is None:
            report.append(_refused(number, external_ref, title, reasons))
            continue
        try:
            async with db.begin_nested():
                outcome = await save_snapshot(
                    db,
                    ctx.tenant_id,
                    doc,
                    recorded_via=StudyRecordedVia.IMPORT,
                    recorded_by=ctx.principal.sub,
                )
                if outcome.result is ImportResult.CREATED:
                    await _give_to_members(db, ctx.tenant_id, outcome.study_id)
        except SnapshotImportRefusedError as err:
            report.append(_refused(number, external_ref, title, [str(err)]))
            continue
        missing = _missing_wording(doc)
        report.append(
            StudyImportRow(
                row=number,
                external_ref=doc.external_ref,
                title=doc.title,
                result=StudyImportRowResult(outcome.result.value),
                version=outcome.version,
                study_id=outcome.study_id,
                internal_draft=bool(missing),
                missing_wording=missing,
                reasons=[],
            )
        )

    counts = {result: 0 for result in StudyImportRowResult}
    for row in report:
        counts[row.result] += 1
    refused = counts[StudyImportRowResult.REFUSED]
    committed = body.commit and refused == 0
    file_sha256 = hashlib.sha256(body.csv.encode()).hexdigest()
    if not committed:
        # A dry run, or a refused row: nothing is kept, and new studies have no id yet.
        await db.rollback()
        report = [
            row.model_copy(update={"study_id": None})
            if row.result is StudyImportRowResult.CREATED
            else row
            for row in report
        ]
    if body.commit:
        # Saved: the record commits with the studies. Refused whole: the rollback above kept
        # nothing, so the record commits alone, in its own transaction.
        db.add(_import_run(ctx, file_sha256, counts))
        await db.commit()
    logger.info(
        "study csv import",
        extra={
            "tenant_id": str(ctx.tenant_id),
            "user_sub": ctx.principal.sub,
            "committed": committed,
            "file_sha256": file_sha256,
            "rows": len(report),
            "refused": refused,
        },
    )
    return StudyImportReport(
        committed=committed,
        file_sha256=file_sha256,
        created=counts[StudyImportRowResult.CREATED],
        new_version=counts[StudyImportRowResult.NEW_VERSION],
        unchanged=counts[StudyImportRowResult.UNCHANGED],
        refused=refused,
        internal_drafts=sum(row.internal_draft for row in report),
        rows=report,
    )


async def list_import_runs(
    db: AsyncSession, ctx: TenantContext, *, before: datetime | None, limit: int
) -> StudyImportRunPage:
    page, next_cursor = await newest_first_page(
        db,
        select(StudyImportRun).where(StudyImportRun.tenant_id == ctx.tenant_id),
        created_at=StudyImportRun.run_at,
        row_id=StudyImportRun.id,
        sort_key=lambda row: (row[0].run_at, row[0].id),
        before=before,
        limit=limit,
    )
    return StudyImportRunPage(
        items=[StudyImportRunRead.model_validate(row[0]) for row in page], next_cursor=next_cursor
    )


def _import_run(
    ctx: TenantContext, file_sha256: str, counts: Mapping[StudyImportRowResult, int]
) -> StudyImportRun:
    refused = counts[StudyImportRowResult.REFUSED]
    return StudyImportRun(
        tenant_id=ctx.tenant_id,
        run_by=ctx.principal.sub,
        file_sha256=file_sha256,
        created=counts[StudyImportRowResult.CREATED],
        new_version=counts[StudyImportRowResult.NEW_VERSION],
        unchanged=counts[StudyImportRowResult.UNCHANGED],
        refused=refused,
        refused_whole=refused > 0,
    )


def _saved(outcome: ImportOutcome, external_ref: str) -> StudySaved:
    return StudySaved(
        result=StudySaveResult(outcome.result.value),
        study_id=outcome.study_id,
        study_snapshot_id=outcome.snapshot_id,
        version=outcome.version,
        external_ref=external_ref,
    )


def _log(ctx: TenantContext, action: str, outcome: ImportOutcome, external_ref: str) -> None:
    logger.info(
        "study saved",
        extra={
            "tenant_id": str(ctx.tenant_id),
            "user_sub": ctx.principal.sub,
            "action": action,
            "study_id": str(outcome.study_id),
            "external_ref": external_ref,
            "version": outcome.version,
        },
    )


def _refused(
    number: int, external_ref: str | None, title: str | None, reasons: list[str]
) -> StudyImportRow:
    return StudyImportRow(
        row=number,
        external_ref=external_ref,
        title=title,
        result=StudyImportRowResult.REFUSED,
        version=None,
        study_id=None,
        internal_draft=False,
        missing_wording=[],
        reasons=reasons,
    )


def _missing_wording(doc: SnapshotDocument) -> list[StudyWording]:
    return missing_wording(
        {
            StudyWording.APPROVED_CLAIMS.value: doc.facts.approved_claims,
            StudyWording.REQUIRED_DISCLOSURES.value: doc.facts.required_disclosures,
            "confirmed_none": doc.facts.confirmed_none,
        }
    )


def _unknown_facts(doc: SnapshotDocument) -> list[str]:
    # Unknown required disclosures are let in: the study is then an internal draft (option B).
    return [
        fact.value
        for fact in unknown_facts(doc.facts.model_dump())
        if fact is not OptionalStudyFact.REQUIRED_DISCLOSURES
    ]


def _unknown_facts_message(unknown: list[str]) -> str:
    return (
        f"These facts are unknown: {', '.join(unknown)}. Give each a value, or mark it "
        "confirmed none when the study has none."
    )


def _refuse_unknown_facts(doc: SnapshotDocument) -> None:
    # A rule must never meet a fact nobody filled in, so such a snapshot is not saved.
    if unknown := _unknown_facts(doc):
        raise StudySnapshotRefusedError(
            _unknown_facts_message(unknown),
            details={"reason": "UNKNOWN_FACTS", "unknown_facts": unknown},
        )


async def _give_to_members(db: AsyncSession, tenant_id: UUID, study_id: UUID) -> None:
    # As scripts.grant_access does for its members: every active member may use the new study.
    await db.execute(
        insert(MembershipStudy)
        .from_select(
            ["tenant_id", "user_sub", "study_id"],
            select(Membership.tenant_id, Membership.user_sub, literal(study_id)).where(
                Membership.tenant_id == tenant_id, Membership.is_active.is_(True)
            ),
        )
        .on_conflict_do_nothing()
    )


async def _document(
    db: AsyncSession, tenant_id: UUID, external_ref: str, body: StudySnapshotWrite
) -> SnapshotDocument:
    fields = body.model_dump(mode="json", exclude={"source_ref", "external_ref"})
    content = {"external_ref": external_ref, **fields, "is_synthetic": False}
    source_ref = body.source_ref or await _derived_source_ref(
        db, tenant_id, external_ref, "app", content
    )
    return SnapshotDocument.model_validate({**content, "source_ref": source_ref})


async def _derived_source_ref(
    db: AsyncSession,
    tenant_id: UUID,
    external_ref: str,
    prefix: str,
    content: Mapping[str, object],
) -> str:
    """A source version from the content: the same facts saved again are unchanged.

    Facts changed back to an earlier version's get a new source version (the version number is
    added), since an earlier source version can't become the latest again.
    """
    canonical = json.dumps(content, sort_keys=True, default=str, separators=(",", ":"))
    base = f"{prefix}:{hashlib.sha256(canonical.encode()).hexdigest()[:32]}"
    snapshots = list(
        await db.execute(
            select(StudySnapshot.version, StudySnapshot.source_ref)
            .join(Study, Study.id == StudySnapshot.study_id)
            .where(Study.tenant_id == tenant_id, Study.external_ref == external_ref)
            .order_by(StudySnapshot.version.desc())
        )
    )
    if not snapshots or snapshots[0].source_ref == base:
        return base
    if any(row.source_ref == base for row in snapshots):
        return f"{base}:v{snapshots[0].version + 1}"
    return base


def _header(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", name.strip().lower()).strip("_")


def _looks_like_patient_data(header: str) -> bool:
    words = set(header.split("_"))
    return bool(words & _PATIENT_WORDS) or any(phrase in header for phrase in _PATIENT_PHRASES)


def _read_csv(text: str) -> list[tuple[int, dict[str, str]]]:
    text = text.removeprefix("﻿")
    try:
        records = list(csv.reader(io.StringIO(text), strict=True))
    except csv.Error as err:
        raise StudyFileRejectedError(
            f"The file is not a readable CSV: {err}.", details={"reason": "NOT_CSV"}
        ) from err
    if not records or not any(cell.strip() for cell in records[0]):
        raise StudyFileRejectedError("The file has no header row.", details={"reason": "NO_HEADER"})
    headers = [_header(cell) for cell in records[0]]
    allowed = set(REQUIRED_COLUMNS) | set(OPTIONAL_COLUMNS)
    patient = sorted({h for h in headers if h not in allowed and _looks_like_patient_data(h)})
    unknown = sorted({h for h in headers if h not in allowed and h not in patient})
    duplicate = sorted({h for h in headers if headers.count(h) > 1})
    missing = [h for h in REQUIRED_COLUMNS if h not in headers]
    if patient or unknown or duplicate or missing:
        details: dict[str, object] = {
            "patient_data_columns": patient,
            "unknown_columns": unknown,
            "duplicate_columns": duplicate,
            "missing_columns": missing,
        }
        message = (
            "The file has columns that look like patient data. Export study facts only."
            if patient
            else "The file's columns are not the agreed study columns."
        )
        raise StudyFileRejectedError(message, details=details)
    rows: list[tuple[int, dict[str, str]]] = []
    for number, record in enumerate(records[1:], start=2):
        if not any(cell.strip() for cell in record):
            continue
        if len(record) != len(headers):
            raise StudyFileRejectedError(
                f"Row {number} has {len(record)} cells; the header has {len(headers)}.",
                details={"reason": "ROW_LENGTH", "row": number},
            )
        rows.append((number, {h: cell.strip() for h, cell in zip(headers, record, strict=True)}))
    if not rows:
        raise StudyFileRejectedError("The file has no study rows.", details={"reason": "EMPTY"})
    if len(rows) > MAX_IMPORT_ROWS:
        raise StudyFileRejectedError(
            f"The file has more than {MAX_IMPORT_ROWS} studies; split it.",
            details={"reason": "TOO_MANY_ROWS"},
        )
    return rows


def _list(cell: str) -> list[str]:
    return [item.strip() for item in re.split(r"[;\n]", cell) if item.strip()]


def _wordings(column: str, cell: str, reasons: list[str]) -> list[dict[str, str]]:
    wordings = []
    for number, line in enumerate((ln for ln in cell.splitlines() if ln.strip()), start=1):
        key, sep, wording = line.partition(":")
        if not sep or not key.strip() or not wording.strip():
            reasons.append(f"{column} line {number} must be 'key: text'")
            continue
        wordings.append({"key": key.strip(), "text": wording.strip()})
    return wordings


def _age(column: str, cell: str, reasons: list[str]) -> int | None:
    if not cell:
        return None
    if years := _AGE_IN_YEARS.match(cell):
        return int(years.group(1))
    if _AGE_UNDER_A_YEAR.match(cell):
        reasons.append(f"{column} must be in whole years; write 0 for an age under one year")
        return None
    if not cell.isdigit():
        reasons.append(f"{column} must be a whole number of years")
        return None
    return int(cell)


def _when(column: str, cell: str, reasons: list[str]) -> str | None:
    if not cell:
        return None
    if _MONTH_ONLY.match(cell):
        reasons.append(f"{column} needs a day: write YYYY-MM-DD, or leave it empty when unknown")
        return None
    if _DATE_ONLY.match(cell):
        try:
            return datetime.combine(date.fromisoformat(cell), datetime.min.time(), UTC).isoformat()
        except ValueError:
            reasons.append(f"{column} is not a real date")
            return None
    return cell


def check_row(
    values: Mapping[str, str], body: StudyImportRequest
) -> tuple[SnapshotDocument | None, list[str]]:
    """Check one CSV row without the database: the document it makes, or why it is refused.

    The source version is a placeholder ("pending") unless the row gives one; import_csv derives
    the real one from the checked content. A row without approved claims or required
    disclosures is accepted and saved as an internal draft (NRC-72, option B). A row leaving
    another optional fact unknown (an empty cell, not "none") is refused.
    """
    content, reasons = _row_content(values, body)
    if reasons:
        return None, reasons
    return _validated({**content, "source_ref": values.get("source_ref") or "pending"})


def _row_content(
    values: Mapping[str, str], body: StudyImportRequest
) -> tuple[dict[str, object], list[str]]:
    reasons: list[str] = []
    confirmed = sorted(
        fact.value for fact in OptionalStudyFact if values.get(fact.value, "").lower() == CSV_NONE
    )
    values = {**values, **dict.fromkeys(confirmed, "")}
    facts: dict[str, object] = {column: values.get(column) or None for column in FACT_COLUMNS}
    facts["confirmed_none"] = confirmed
    facts |= {
        "min_age": _age("min_age", values.get("min_age", ""), reasons),
        "max_age": _age("max_age", values.get("max_age", ""), reasons),
        "sites": _list(values.get("sites", "")),
        "approved_claims": _wordings("approved_claims", values.get("approved_claims", ""), reasons),
        "required_disclosures": _wordings(
            "required_disclosures", values.get("required_disclosures", ""), reasons
        ),
    }
    content: dict[str, object] = {
        "external_ref": values.get("external_ref") or None,
        "title": values.get("title") or None,
        "recruitment_status": (values.get("recruitment_status") or "").lower() or None,
        "recruitment_starts_at": _when(
            "recruitment_starts_at", values.get("recruitment_starts_at", ""), reasons
        ),
        "recruitment_ends_at": _when(
            "recruitment_ends_at", values.get("recruitment_ends_at", ""), reasons
        ),
        "language": (values.get("language") or "en").lower(),
        "facts": facts,
        "approved_by": body.approved_by,
        "approved_at": body.approved_at.isoformat(),
        "is_synthetic": False,
    }
    return content, reasons


def _validated(content: Mapping[str, object]) -> tuple[SnapshotDocument | None, list[str]]:
    try:
        doc = SnapshotDocument.model_validate(content, context={DRAFTS_ALLOWED: True})
    except ValidationError as err:
        return None, [_reason(error) for error in err.errors()]
    if unknown := _unknown_facts(doc):
        return None, [f"{_unknown_facts_message(unknown)} In the file, write {CSV_NONE!r}."]
    return doc, []


async def _row_document(
    db: AsyncSession, tenant_id: UUID, values: dict[str, str], body: StudyImportRequest
) -> tuple[SnapshotDocument | None, list[str]]:
    content, reasons = _row_content(values, body)
    if reasons:
        return None, reasons
    # Validated once without the source version, so the derived one hashes checked content.
    checked, reasons = _validated({**content, "source_ref": "pending"})
    if checked is None:
        return None, reasons
    source_ref = values.get("source_ref") or await _derived_source_ref(
        db,
        tenant_id,
        checked.external_ref,
        "eclinpro",
        checked.model_dump(mode="json", exclude={"source_ref"}),
    )
    return _validated({**content, "source_ref": source_ref})


def _reason(error: ErrorDetails) -> str:
    location = ".".join(str(part) for part in error["loc"])
    message = error["msg"].removeprefix("Value error, ")
    return f"{location}: {message}" if location else message
