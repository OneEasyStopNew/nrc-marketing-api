"""Recruitment results: the manual import, and reads (NRC-54, NRC-63).

NRC Connect's recruitment module is the system of record and writes the totals itself
(app.services.recruitment_stages). Until it does, an admin may import the same totals by hand:
a CSV file, or the same rows as JSON, with exactly the columns campaign_code, date, lead,
contacted, screened, enrolled, not_eligible and lost. The import is off unless
RECRUITMENT_IMPORT_ENABLED is set.

A file with any other column is refused whole, and a column whose name looks like patient data
is named as such (the NRC-72 studies importer's check). A malformed file (not CSV, no header, a
row of the wrong length, no or too many rows) is refused whole too. Each readable row then goes
to the one writer (app.services.recruitment_writer) with source manual_import, which skips rows
whose code is on no ad run in the tenant and refuses the run for any other row problem.
"""

import csv
import hashlib
import io
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Final
from uuid import UUID

from sqlalchemy import ColumnElement, and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.access import TenantContext
from app.core.config import Settings
from app.core.errors import RecruitmentFileRejectedError, RecruitmentImportDisabledError
from app.models import (
    AdDailyMetric,
    AdRun,
    RecruitmentResult,
    RecruitmentResultImport,
    Study,
)
from app.models.ad_spend import MetricLevel
from app.models.recruitment_results import ImportVia, ResultSource, StageGroup
from app.schemas.ad_spend import RecruitmentFigures
from app.schemas.recruitment_results import (
    MAX_COUNT,
    MAX_CSV_BYTES,
    MAX_IMPORT_ROWS,
    RESULT_COLUMNS,
    Cell,
    RecruitmentCounts,
    RecruitmentImportPage,
    RecruitmentImportQuery,
    RecruitmentImportRead,
    RecruitmentImportReport,
    RecruitmentImportRequest,
    RecruitmentResultPage,
    RecruitmentResultQuery,
    RecruitmentResultRead,
    RecruitmentSummaryQuery,
    RecruitmentSummaryRead,
    SiteRecruitmentRead,
    StudyRecruitmentRead,
)
from app.services import recruitment_figures
from app.services.ad_runs import visible_runs
from app.services.paging import newest_first_page
from app.services.recruitment_writer import (
    TotalsRow,
    UnreadableRow,
    WriteRun,
    counts_of,
    record_refused_file,
    write_totals,
)

CSV_MEDIA_TYPES: Final = frozenset({"text/csv", "application/csv"})
# A header with one of these words (or containing one of the phrases) is patient data, never a
# total: the file is refused and the column named. The same lists as NRC-72's studies importer.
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
_CODE: Final = re.compile(r"[A-Za-z0-9_-]{1,64}", re.ASCII)
_DATE: Final = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", re.ASCII)
_COUNT: Final = re.compile(r"[0-9]{1,9}", re.ASCII)


@dataclass(frozen=True, slots=True)
class _Refusal:
    reason: str
    message: str
    details: Mapping[str, object] = field(default_factory=dict)


class _FileRefused(Exception):
    def __init__(self, refusal: _Refusal) -> None:
        super().__init__(refusal.message)
        self.refusal = refusal


def _header(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", name.strip().lower()).strip("_")


def _looks_like_patient_data(header: str) -> bool:
    words = set(header.split("_"))
    return bool(words & _PATIENT_WORDS) or any(phrase in header for phrase in _PATIENT_PHRASES)


def _check_columns(raw_headers: Sequence[str]) -> list[str]:
    """The headers, normalized, when they are exactly the agreed columns.

    Raises:
        _FileRefused: a patient-data, unknown, repeated or missing column.
    """
    headers = [_header(name) for name in raw_headers]
    allowed = set(RESULT_COLUMNS)
    patient = sorted({h for h in headers if h not in allowed and _looks_like_patient_data(h)})
    unknown = sorted({h for h in headers if h not in allowed and h not in patient})
    duplicate = sorted({h for h in headers if headers.count(h) > 1})
    missing = [h for h in RESULT_COLUMNS if h not in headers]
    if patient or unknown or duplicate or missing:
        raise _FileRefused(
            _Refusal(
                reason="PATIENT_DATA_COLUMNS" if patient else "COLUMNS_NOT_AGREED",
                message="The file has columns that look like patient data. Send totals only."
                if patient
                else "The file's columns must be exactly: " + ", ".join(RESULT_COLUMNS) + ".",
                details={
                    "patient_data_columns": patient,
                    "unknown_columns": unknown,
                    "duplicate_columns": duplicate,
                    "missing_columns": missing,
                },
            )
        )
    return headers


def _bounded(rows: list[tuple[int, dict[str, str]]]) -> list[tuple[int, dict[str, str]]]:
    if not rows:
        raise _FileRefused(_Refusal("EMPTY", "The file has no rows."))
    if len(rows) > MAX_IMPORT_ROWS:
        raise _FileRefused(
            _Refusal("TOO_MANY_ROWS", f"The file has more than {MAX_IMPORT_ROWS} rows; split it.")
        )
    return rows


def _read_csv(raw: bytes) -> list[tuple[int, dict[str, str]]]:
    if len(raw) > MAX_CSV_BYTES:
        raise _FileRefused(
            _Refusal("TOO_LARGE", f"The file is larger than {MAX_CSV_BYTES // 1024} KiB.")
        )
    try:
        text = raw.decode("utf-8-sig")
        records = list(csv.reader(io.StringIO(text, newline=""), strict=True))
    except (UnicodeDecodeError, csv.Error) as err:
        raise _FileRefused(_Refusal("NOT_CSV", "The file is not a readable UTF-8 CSV.")) from err
    if not records or not any(cell.strip() for cell in records[0]):
        raise _FileRefused(_Refusal("NO_HEADER", "The file has no header row."))
    headers = _check_columns(records[0])
    rows: list[tuple[int, dict[str, str]]] = []
    for number, record in enumerate(records[1:], start=2):
        if not any(cell.strip() for cell in record):
            continue
        if len(record) != len(headers):
            raise _FileRefused(
                _Refusal(
                    "ROW_LENGTH",
                    f"Row {number} has {len(record)} cells; the header has {len(headers)}.",
                    {"row": number},
                )
            )
        rows.append((number, {h: cell.strip() for h, cell in zip(headers, record, strict=True)}))
    return _bounded(rows)


def _cell(value: Cell) -> str:
    return "" if value is None else str(value).strip()


def _json_rows(body: RecruitmentImportRequest) -> list[tuple[int, dict[str, str]]]:
    keys = list(dict.fromkeys(key for row in body.rows for key in row))
    _check_columns(keys)
    rows = []
    for number, row in enumerate(body.rows, start=1):
        cells = {_header(key): _cell(value) for key, value in row.items()}
        missing = [column for column in RESULT_COLUMNS if column not in cells]
        if missing:
            raise _FileRefused(
                _Refusal(
                    "ROW_LENGTH",
                    f"Row {number} has no {', '.join(missing)}.",
                    {"row": number, "missing_columns": missing},
                )
            )
        rows.append((number, cells))
    return _bounded(rows)


def _parse(number: int, cells: Mapping[str, str]) -> TotalsRow | UnreadableRow:
    reasons: list[str] = []
    code_cell = cells["campaign_code"]
    # A cell that isn't a code is never echoed: it could hold anything.
    code = code_cell if _CODE.fullmatch(code_cell) else None
    if code is None:
        reasons.append("campaign_code must be 1 to 64 letters, digits, '-' or '_'")
    day: date | None = None
    if _DATE.fullmatch(cells["date"]):
        try:
            day = date.fromisoformat(cells["date"])
        except ValueError:
            reasons.append("date is not a real date")
    else:
        reasons.append("date must be YYYY-MM-DD")
    values: dict[str, int] = {}
    for group in StageGroup:
        cell = cells[group.value]
        if _COUNT.fullmatch(cell) and int(cell) <= MAX_COUNT:
            values[group.value] = int(cell)
        else:
            reasons.append(f"{group.value} must be a whole number from 0 to {MAX_COUNT}")
    counts = RecruitmentCounts(**values) if len(values) == len(StageGroup) else None
    if reasons or code is None or day is None or counts is None:
        return UnreadableRow(number, code, day, counts, tuple(reasons))
    return TotalsRow(number, code, day, counts)


def _check_enabled(settings: Settings) -> None:
    if not settings.recruitment_import_enabled:
        raise RecruitmentImportDisabledError(
            "The recruitment results import is switched off: NRC Connect's recruitment module "
            "sends these totals. Ask for RECRUITMENT_IMPORT_ENABLED if a manual import is needed."
        )


def _run(ctx: TenantContext, *, via: ImportVia, label: str, dry_run: bool, digest: str) -> WriteRun:
    return WriteRun(
        tenant_id=ctx.tenant_id,
        actor=ctx.principal.sub,
        source=ResultSource.MANUAL_IMPORT,
        via=via,
        label=label,
        dry_run=dry_run,
        digest=digest,
    )


async def _refused(
    db: AsyncSession, run: WriteRun, refusal: _Refusal
) -> RecruitmentFileRejectedError:
    import_id = await record_refused_file(db, run, refusal.reason, refusal.details)
    return RecruitmentFileRejectedError(
        refusal.message,
        details={"reason": refusal.reason, **refusal.details, "import_id": str(import_id)},
    )


async def _write(
    db: AsyncSession, run: WriteRun, rows: Sequence[tuple[int, Mapping[str, str]]]
) -> RecruitmentImportReport:
    parsed = [_parse(number, cells) for number, cells in rows]
    return await write_totals(
        db,
        run,
        [row for row in parsed if isinstance(row, TotalsRow)],
        [row for row in parsed if isinstance(row, UnreadableRow)],
    )


async def import_csv(
    db: AsyncSession,
    ctx: TenantContext,
    raw: bytes,
    *,
    media_type: str,
    label: str,
    dry_run: bool,
    settings: Settings,
) -> RecruitmentImportReport:
    """Import a CSV upload. See the module docstring for the rules.

    Raises:
        RecruitmentImportDisabledError: RECRUITMENT_IMPORT_ENABLED is off; nothing is audited.
        RecruitmentFileRejectedError: not a CSV, or a refused column, row shape or row count.
            The run is audited and nothing is saved.
    """
    _check_enabled(settings)
    run = _run(
        ctx, via=ImportVia.CSV, label=label, dry_run=dry_run, digest=hashlib.sha256(raw).hexdigest()
    )
    try:
        if media_type not in CSV_MEDIA_TYPES:
            raise _FileRefused(
                _Refusal("NOT_CSV", "Send the file as text/csv.", {"content_type": media_type})
            )
        rows = _read_csv(raw)
    except _FileRefused as err:
        raise await _refused(db, run, err.refusal) from None
    return await _write(db, run, rows)


async def import_json(
    db: AsyncSession, ctx: TenantContext, body: RecruitmentImportRequest, settings: Settings
) -> RecruitmentImportReport:
    """Import rows sent as JSON: the same columns and rules as the CSV.

    Raises:
        RecruitmentImportDisabledError: RECRUITMENT_IMPORT_ENABLED is off; nothing is audited.
        RecruitmentFileRejectedError: a refused key, a row without one of the columns, or no or
            too many rows. The run is audited and nothing is saved.
    """
    _check_enabled(settings)
    canonical = json.dumps(body.rows, sort_keys=True, separators=(",", ":"), allow_nan=False)
    run = _run(
        ctx,
        via=ImportVia.JSON,
        label=body.label,
        dry_run=body.dry_run,
        digest=hashlib.sha256(canonical.encode()).hexdigest(),
    )
    try:
        rows = _json_rows(body)
    except _FileRefused as err:
        raise await _refused(db, run, err.refusal) from None
    return await _write(db, run, rows)


async def list_imports(
    db: AsyncSession, ctx: TenantContext, query: RecruitmentImportQuery
) -> RecruitmentImportPage:
    rows, next_before = await newest_first_page(
        db,
        select(RecruitmentResultImport).where(RecruitmentResultImport.tenant_id == ctx.tenant_id),
        created_at=RecruitmentResultImport.occurred_at,
        row_id=RecruitmentResultImport.id,
        sort_key=lambda row: (row[0].occurred_at, row[0].id),
        before=query.before,
        limit=query.limit,
    )
    page = [row[0] for row in rows]
    return RecruitmentImportPage(
        items=[
            RecruitmentImportRead(
                import_id=row.id,
                outcome=row.outcome,
                refusal_reason=row.refusal_reason,
                dry_run=row.dry_run,
                source=row.source,
                via=row.via,
                label=row.label,
                file_sha256=row.file_sha256,
                row_count=row.row_count,
                created=row.created_count,
                updated=row.updated_count,
                unchanged=row.unchanged_count,
                skipped=row.skipped_count,
                refused=row.refused_count,
                unknown_campaign_codes=_strings(row.details.get("unknown_campaign_codes")),
                actor=row.actor,
                occurred_at=row.occurred_at,
            )
            for row in page
        ],
        next_before=next_before,
    )


def _strings(value: object) -> list[str]:
    return [item for item in value if isinstance(item, str)] if isinstance(value, list) else []


def _visible_codes(ctx: TenantContext) -> ColumnElement[bool]:
    return RecruitmentResult.campaign_code.in_(
        select(AdRun.campaign_code).where(*visible_runs(ctx), AdRun.campaign_code.is_not(None))
    )


async def list_results(
    db: AsyncSession, ctx: TenantContext, query: RecruitmentResultQuery
) -> RecruitmentResultPage:
    # The stored totals of the codes on ad runs ctx can see, by day then code.
    statement = select(RecruitmentResult).where(
        RecruitmentResult.tenant_id == ctx.tenant_id,
        RecruitmentResult.result_date.between(query.from_date, query.to_date),
        _visible_codes(ctx),
    )
    if query.campaign_code is not None:
        statement = statement.where(RecruitmentResult.campaign_code == query.campaign_code)
    if query.cursor is not None:
        day, _, code = query.cursor.partition(".")
        after = date.fromisoformat(day)
        statement = statement.where(
            or_(
                RecruitmentResult.result_date > after,
                and_(
                    RecruitmentResult.result_date == after, RecruitmentResult.campaign_code > code
                ),
            )
        )
    rows = list(
        await db.scalars(
            statement.order_by(
                RecruitmentResult.result_date, RecruitmentResult.campaign_code
            ).limit(query.limit + 1)
        )
    )
    page = rows[: query.limit]
    last = page[-1] if page and len(rows) > query.limit else None
    return RecruitmentResultPage(
        items=[
            RecruitmentResultRead(
                campaign_code=row.campaign_code,
                date=row.result_date,
                counts=counts_of(row),
                source=row.source,
                version=row.version,
                recorded_by=row.recorded_by,
                recorded_at=row.recorded_at,
                import_id=row.import_id,
            )
            for row in page
        ],
        next_cursor=f"{last.result_date.isoformat()}.{last.campaign_code}" if last else None,
    )


@dataclass(slots=True)
class _Group:
    currency: str
    label: str
    runs: int = 0
    codes: set[str] = field(default_factory=set)
    spend: Decimal | None = None


def _add_run(group: _Group, code: str, spend: Decimal | None) -> None:
    group.runs += 1
    group.codes.add(code)
    if spend is not None:
        group.spend = spend if group.spend is None else group.spend + spend


async def summary(
    db: AsyncSession, ctx: TenantContext, query: RecruitmentSummaryQuery
) -> RecruitmentSummaryRead:
    """Per study and per site (the run's site preset): spend and NRC's totals for the window.

    Spend is each run's ad over the window's days; recruitment adds the distinct codes of the
    group's runs, so a code shared by two runs counts once.
    """
    window = (query.from_date, query.to_date)
    spend_by_run = (
        select(
            AdDailyMetric.meta_object_id.label("ad_id"),
            AdDailyMetric.ad_account_id.label("ad_account_id"),
            AdDailyMetric.social_set_id.label("social_set_id"),
            func.sum(AdDailyMetric.spend).label("spend"),
        )
        .where(
            AdDailyMetric.tenant_id == ctx.tenant_id,
            AdDailyMetric.level == MetricLevel.AD,
            AdDailyMetric.metric_date.between(*window),
        )
        .group_by(
            AdDailyMetric.meta_object_id, AdDailyMetric.ad_account_id, AdDailyMetric.social_set_id
        )
        .subquery()
    )
    statement = (
        select(
            AdRun.study_id,
            Study.title,
            AdRun.site_key,
            AdRun.site_label,
            AdRun.currency,
            AdRun.campaign_code,
            spend_by_run.c.spend,
        )
        .join(Study, and_(Study.tenant_id == AdRun.tenant_id, Study.id == AdRun.study_id))
        .outerjoin(
            spend_by_run,
            and_(
                spend_by_run.c.ad_id == AdRun.meta_ad_id,
                spend_by_run.c.ad_account_id == AdRun.meta_ad_account_id,
                spend_by_run.c.social_set_id == AdRun.social_set_id,
            ),
        )
        .where(*visible_runs(ctx), AdRun.campaign_code.is_not(None))
        .order_by(AdRun.study_id, AdRun.site_key, AdRun.currency)
    )
    if query.study_id is not None:
        statement = statement.where(AdRun.study_id == query.study_id)
    runs = (await db.execute(statement)).all()
    studies: dict[tuple[UUID, str], _Group] = {}
    sites: dict[tuple[str, str], _Group] = {}
    for run in runs:
        study = studies.setdefault((run.study_id, run.currency), _Group(run.currency, run.title))
        _add_run(study, run.campaign_code, run.spend)
        site = sites.setdefault((run.site_key, run.currency), _Group(run.currency, run.site_label))
        _add_run(site, run.campaign_code, run.spend)
    every_code = {run.campaign_code for run in runs}
    by_code = await recruitment_figures.totals_by_code(db, ctx.tenant_id, every_code, window)

    def recruitment(group: _Group) -> RecruitmentFigures:
        totals = recruitment_figures.combined(by_code, group.codes)
        return recruitment_figures.figures(totals, group.spend)

    return RecruitmentSummaryRead(
        from_date=query.from_date,
        to_date=query.to_date,
        studies=[
            StudyRecruitmentRead(
                study_id=study_id,
                title=group.label,
                currency=currency,
                ad_runs=group.runs,
                recruitment=recruitment(group),
            )
            for (study_id, currency), group in studies.items()
        ],
        sites=[
            SiteRecruitmentRead(
                site_key=site_key,
                site_label=group.label,
                currency=currency,
                ad_runs=group.runs,
                recruitment=recruitment(group),
            )
            for (site_key, currency), group in sorted(sites.items())
        ],
    )
