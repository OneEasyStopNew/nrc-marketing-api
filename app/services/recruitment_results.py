"""Recruitment results import and reads (NRC-54, NRC-63): NRC's totals per campaign code and day.

An import takes a CSV file or the same rows as JSON, with exactly the columns campaign_code,
date, leads, screened and enrolled. A file with any other column is refused whole, and a column
whose name looks like patient data is named as such (the NRC-72 studies importer's check). Each
row must have a known campaign code (on an ad run the importer can see), a real date not in the
future, and whole counts with enrolled <= screened <= leads.

All or nothing: with dry_run every row is checked and the report says what would change; without
it the rows are saved only when none is refused. A row replaces the day's totals for its code
(never adds to them), so the same file twice changes nothing. Every run, dry runs and refused
files included, leaves a recruitment_result_imports entry; every change adds a revision.
"""

import csv
import hashlib
import io
import json
import logging
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Final
from uuid import UUID, uuid4

from sqlalchemy import ColumnElement, and_, func, or_, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.access import TenantContext
from app.core.errors import RecruitmentFileRejectedError
from app.models import (
    AdDailyMetric,
    AdRun,
    RecruitmentResult,
    RecruitmentResultImport,
    RecruitmentResultRevision,
    Study,
)
from app.models.ad_spend import MetricLevel
from app.models.recruitment_results import ImportOutcome, ImportVia
from app.schemas.ad_spend import RecruitmentFigures
from app.schemas.recruitment_results import (
    MAX_COUNT,
    MAX_CSV_BYTES,
    MAX_IMPORT_ROWS,
    RESULT_COLUMNS,
    Cell,
    ImportRowResult,
    RecruitmentCounts,
    RecruitmentImportPage,
    RecruitmentImportQuery,
    RecruitmentImportRead,
    RecruitmentImportReport,
    RecruitmentImportRequest,
    RecruitmentImportRow,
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

logger = logging.getLogger(__name__)

CSV_MEDIA_TYPES: Final = frozenset({"text/csv", "application/csv"})
# First key of the transaction-scoped advisory lock that serializes imports per tenant, so two
# imports of the same day can't both read the old totals and lose one revision.
_IMPORT_LOCK_NAMESPACE: Final = 54_001
# The audit keeps at most this many row problems (the report has them all).
_MAX_AUDITED_PROBLEMS: Final = 200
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
_COUNT_COLUMNS: Final = ("leads", "screened", "enrolled")
# A day may run ahead of UTC (Pacific/Kiritimati is UTC+14), so "today" ends a day after UTC's.
_FUTURE_MARGIN: Final = timedelta(days=1)


@dataclass(frozen=True, slots=True)
class _Refusal:
    reason: str
    message: str
    details: Mapping[str, object] = field(default_factory=dict)


class _FileRefused(Exception):
    def __init__(self, refusal: _Refusal) -> None:
        super().__init__(refusal.message)
        self.refusal = refusal


@dataclass(slots=True)
class _Row:
    number: int
    code: str | None
    day: date | None
    counts: RecruitmentCounts | None
    reasons: list[str] = field(default_factory=list)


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


def _parse(number: int, cells: Mapping[str, str], today: date) -> _Row:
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
    if day is not None and day > today:
        reasons.append(f"date {day.isoformat()} is in the future")
    values: dict[str, int] = {}
    for column in _COUNT_COLUMNS:
        cell = cells[column]
        if _COUNT.fullmatch(cell) and int(cell) <= MAX_COUNT:
            values[column] = int(cell)
        else:
            reasons.append(f"{column} must be a whole number from 0 to {MAX_COUNT}")
    counts = RecruitmentCounts(**values) if len(values) == len(_COUNT_COLUMNS) else None
    if counts is not None:
        if counts.screened > counts.leads:
            reasons.append(f"screened ({counts.screened}) is more than leads ({counts.leads})")
        if counts.enrolled > counts.screened:
            reasons.append(
                f"enrolled ({counts.enrolled}) is more than screened ({counts.screened})"
            )
    return _Row(number, code, day, counts, reasons)


async def _known_codes(db: AsyncSession, ctx: TenantContext, codes: set[str]) -> set[str]:
    if not codes:
        return set()
    found = await db.scalars(
        select(AdRun.campaign_code)
        .where(*visible_runs(ctx), AdRun.campaign_code.in_(codes))
        .distinct()
    )
    return {code for code in found if code is not None}


async def _stored(
    db: AsyncSession, tenant_id: UUID, keys: set[tuple[str, date]]
) -> dict[tuple[str, date], RecruitmentResult]:
    stored: dict[tuple[str, date], RecruitmentResult] = {}
    # asyncpg takes at most 32,767 parameters per statement: two per key.
    ordered = sorted(keys)
    for start in range(0, len(ordered), 10_000):
        chunk = ordered[start : start + 10_000]
        found = await db.scalars(
            select(RecruitmentResult).where(
                RecruitmentResult.tenant_id == tenant_id,
                tuple_(RecruitmentResult.campaign_code, RecruitmentResult.result_date).in_(chunk),
            )
        )
        stored |= {(row.campaign_code, row.result_date): row for row in found}
    return stored


def _counts_of(result: RecruitmentResult) -> RecruitmentCounts:
    return RecruitmentCounts(leads=result.leads, screened=result.screened, enrolled=result.enrolled)


def _audit(
    ctx: TenantContext,
    *,
    via: ImportVia,
    source: str,
    dry_run: bool,
    digest: str,
    outcome: ImportOutcome,
) -> RecruitmentResultImport:
    return RecruitmentResultImport(
        id=uuid4(),
        tenant_id=ctx.tenant_id,
        via=via,
        dry_run=dry_run,
        outcome=outcome,
        source=source,
        file_sha256=digest,
        row_count=0,
        created_count=0,
        updated_count=0,
        unchanged_count=0,
        refused_count=0,
        details={},
        actor=ctx.principal.sub,
    )


async def _refuse_file(
    db: AsyncSession,
    ctx: TenantContext,
    refusal: _Refusal,
    *,
    via: ImportVia,
    source: str,
    dry_run: bool,
    digest: str,
) -> RecruitmentFileRejectedError:
    entry = _audit(
        ctx, via=via, source=source, dry_run=dry_run, digest=digest, outcome=ImportOutcome.REFUSED
    )
    entry.refusal_reason = refusal.reason
    entry.details = {"reason": refusal.reason, **refusal.details}
    db.add(entry)
    await db.commit()
    _log(ctx, entry)
    return RecruitmentFileRejectedError(
        refusal.message,
        details={"reason": refusal.reason, **refusal.details, "import_id": str(entry.id)},
    )


def _log(ctx: TenantContext, entry: RecruitmentResultImport) -> None:
    logger.info(
        "recruitment results import",
        extra={
            "tenant_id": str(ctx.tenant_id),
            "user_sub": ctx.principal.sub,
            "import_id": str(entry.id),
            "outcome": entry.outcome.value,
            "refusal_reason": entry.refusal_reason,
            "file_sha256": entry.file_sha256,
            "rows": entry.row_count,
            "refused": entry.refused_count,
        },
    )


async def import_csv(
    db: AsyncSession,
    ctx: TenantContext,
    raw: bytes,
    *,
    media_type: str,
    source: str,
    dry_run: bool,
) -> RecruitmentImportReport:
    """Import a CSV upload. See the module docstring for the rules.

    Raises:
        RecruitmentFileRejectedError: not a CSV, or a refused column, row shape or row count.
            The run is audited and nothing is saved.
    """
    digest = hashlib.sha256(raw).hexdigest()
    try:
        if media_type not in CSV_MEDIA_TYPES:
            raise _FileRefused(
                _Refusal("NOT_CSV", "Send the file as text/csv.", {"content_type": media_type})
            )
        rows = _read_csv(raw)
    except _FileRefused as err:
        raise await _refuse_file(
            db, ctx, err.refusal, via=ImportVia.CSV, source=source, dry_run=dry_run, digest=digest
        ) from None
    return await _import(
        db, ctx, rows, via=ImportVia.CSV, source=source, dry_run=dry_run, digest=digest
    )


async def import_json(
    db: AsyncSession, ctx: TenantContext, body: RecruitmentImportRequest
) -> RecruitmentImportReport:
    """Import rows sent as JSON: the same columns and rules as the CSV.

    Raises:
        RecruitmentFileRejectedError: a refused key, a row without one of the columns, or no or
            too many rows. The run is audited and nothing is saved.
    """
    canonical = json.dumps(body.rows, sort_keys=True, separators=(",", ":"), allow_nan=False)
    digest = hashlib.sha256(canonical.encode()).hexdigest()
    try:
        rows = _json_rows(body)
    except _FileRefused as err:
        raise await _refuse_file(
            db,
            ctx,
            err.refusal,
            via=ImportVia.JSON,
            source=body.source,
            dry_run=body.dry_run,
            digest=digest,
        ) from None
    return await _import(
        db, ctx, rows, via=ImportVia.JSON, source=body.source, dry_run=body.dry_run, digest=digest
    )


def _classify(
    parsed: Sequence[_Row], stored: Mapping[tuple[str, date], RecruitmentResult]
) -> list[RecruitmentImportRow]:
    report = []
    for row in parsed:
        previous = None
        if row.reasons or row.code is None or row.day is None or row.counts is None:
            result = ImportRowResult.REFUSED
        else:
            current = stored.get((row.code, row.day))
            previous = _counts_of(current) if current is not None else None
            if previous is None:
                result = ImportRowResult.CREATED
            elif previous == row.counts:
                result = ImportRowResult.UNCHANGED
            else:
                result = ImportRowResult.UPDATED
        report.append(
            RecruitmentImportRow(
                row=row.number,
                campaign_code=row.code,
                date=row.day,
                result=result,
                counts=row.counts,
                previous=previous,
                reasons=row.reasons,
            )
        )
    return report


async def _checked_rows(
    db: AsyncSession,
    ctx: TenantContext,
    rows: Sequence[tuple[int, Mapping[str, str]]],
    today: date,
) -> tuple[list[_Row], list[str]]:
    # Each row read and checked, then across rows: a code and day twice, and unknown codes.
    parsed = [_parse(number, cells, today) for number, cells in rows]
    first_row: dict[tuple[str, date], int] = {}
    for row in parsed:
        if row.code is None or row.day is None:
            continue
        earlier = first_row.setdefault((row.code, row.day), row.number)
        if earlier != row.number:
            row.reasons.append(f"{row.code} on {row.day.isoformat()} is also on row {earlier}")
    codes = {row.code for row in parsed if row.code is not None}
    unknown = codes - await _known_codes(db, ctx, codes)
    for row in parsed:
        if row.code in unknown:
            row.reasons.append(f"campaign code {row.code} is not on any ad run you can see")
    return parsed, sorted(unknown)


async def _import(
    db: AsyncSession,
    ctx: TenantContext,
    rows: Sequence[tuple[int, Mapping[str, str]]],
    *,
    via: ImportVia,
    source: str,
    dry_run: bool,
    digest: str,
) -> RecruitmentImportReport:
    now = datetime.now(UTC)
    parsed, unknown = await _checked_rows(db, ctx, rows, now.date() + _FUTURE_MARGIN)
    if not dry_run:
        # Held to the end of the transaction: imports of one tenant apply one at a time.
        await db.execute(
            select(
                func.pg_advisory_xact_lock(
                    _IMPORT_LOCK_NAMESPACE, func.hashtext(str(ctx.tenant_id))
                )
            )
        )
    keys = {(r.code, r.day) for r in parsed if r.code is not None and r.day is not None}
    stored = await _stored(db, ctx.tenant_id, keys)
    report = _classify(parsed, stored)
    counts = {result: 0 for result in ImportRowResult}
    for item in report:
        counts[item.result] += 1
    refused = counts[ImportRowResult.REFUSED]
    if refused:
        outcome = ImportOutcome.REFUSED
    elif dry_run:
        outcome = ImportOutcome.DRY_RUN
    else:
        outcome = ImportOutcome.APPLIED
    entry = _audit(ctx, via=via, source=source, dry_run=dry_run, digest=digest, outcome=outcome)
    entry.row_count = len(report)
    entry.created_count = counts[ImportRowResult.CREATED]
    entry.updated_count = counts[ImportRowResult.UPDATED]
    entry.unchanged_count = counts[ImportRowResult.UNCHANGED]
    entry.refused_count = refused
    problems = [{"row": item.row, "reasons": item.reasons} for item in report if item.reasons]
    entry.details = {
        "unknown_campaign_codes": unknown,
        "problems": problems[:_MAX_AUDITED_PROBLEMS],
    }
    db.add(entry)
    await db.flush()
    if outcome is ImportOutcome.APPLIED:
        _apply(db, ctx, entry, parsed, stored, source=source, now=now)
    await db.commit()
    _log(ctx, entry)
    return RecruitmentImportReport(
        import_id=entry.id,
        outcome=outcome,
        dry_run=dry_run,
        applied=outcome is ImportOutcome.APPLIED,
        via=via,
        source=source,
        file_sha256=digest,
        row_count=len(report),
        created=counts[ImportRowResult.CREATED],
        updated=counts[ImportRowResult.UPDATED],
        unchanged=counts[ImportRowResult.UNCHANGED],
        refused=refused,
        unknown_campaign_codes=unknown,
        rows=report,
    )


def _apply(
    db: AsyncSession,
    ctx: TenantContext,
    entry: RecruitmentResultImport,
    parsed: Sequence[_Row],
    stored: Mapping[tuple[str, date], RecruitmentResult],
    *,
    source: str,
    now: datetime,
) -> None:
    # Only rows whose totals change are written; each change adds a revision naming the import.
    for row in parsed:
        if row.code is None or row.day is None or row.counts is None:
            continue
        current = stored.get((row.code, row.day))
        previous = _counts_of(current) if current is not None else None
        if previous == row.counts:
            continue
        if current is None:
            current = RecruitmentResult(
                id=uuid4(),
                tenant_id=ctx.tenant_id,
                campaign_code=row.code,
                result_date=row.day,
                version=1,
            )
            db.add(current)
        else:
            current.version += 1
        current.leads = row.counts.leads
        current.screened = row.counts.screened
        current.enrolled = row.counts.enrolled
        current.source = source
        current.import_id = entry.id
        current.recorded_by = ctx.principal.sub
        current.recorded_at = now
        db.add(
            RecruitmentResultRevision(
                tenant_id=ctx.tenant_id,
                result_id=current.id,
                import_id=entry.id,
                campaign_code=row.code,
                result_date=row.day,
                version=current.version,
                leads=row.counts.leads,
                screened=row.counts.screened,
                enrolled=row.counts.enrolled,
                previous_leads=previous.leads if previous else None,
                previous_screened=previous.screened if previous else None,
                previous_enrolled=previous.enrolled if previous else None,
                source=source,
                recorded_by=ctx.principal.sub,
                recorded_at=now,
            )
        )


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
                via=row.via,
                source=row.source,
                file_sha256=row.file_sha256,
                row_count=row.row_count,
                created=row.created_count,
                updated=row.updated_count,
                unchanged=row.unchanged_count,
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
                leads=row.leads,
                screened=row.screened,
                enrolled=row.enrolled,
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
