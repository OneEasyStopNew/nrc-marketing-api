"""The one writer of recruitment totals (NRC-54): every row in recruitment_results comes from here.

Callers: the manual import (app.services.recruitment_results, source manual_import) and NRC
Connect's recruitment module (app.services.recruitment_stages, source recruitment_module). The
input is counts per campaign code, day and stage group, and nothing else, so no patient data can
reach the tables.

Rules, the same for every caller:
- The day is the ad account's reporting day (its time zone, as the ad spend rows), and may not be
  after that account's today. reporting_days turns a moment into that day.
- A row whose campaign code is on no ad run in the tenant (an ad made outside the module) is
  skipped and listed; the rest go ahead.
- The same code and day twice in one run, or a day in the future, refuses the run: nothing saved.
- A row replaces the day's totals for its code (never adds), so the same run twice changes
  nothing. Every run leaves a recruitment_result_imports entry; every change adds a revision.
"""

import logging
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from typing import Final
from uuid import UUID, uuid4

from sqlalchemy import func, select, text, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import RecruitmentResult, RecruitmentResultImport, RecruitmentResultRevision
from app.models.recruitment_results import ImportOutcome, ImportVia, ResultSource, StageGroup
from app.schemas.recruitment_results import (
    ImportRowResult,
    RecruitmentCounts,
    RecruitmentImportReport,
    RecruitmentImportRow,
)

logger = logging.getLogger(__name__)

# First key of the transaction-scoped advisory lock that serializes writes per tenant, so two
# runs of the same day can't both read the old totals and lose one revision.
_WRITE_LOCK_NAMESPACE: Final = 54_001
# The audit keeps at most this many row problems (the report has them all).
_MAX_AUDITED_PROBLEMS: Final = 200
# asyncpg takes at most 32,767 parameters per statement: two per (code, day) key.
_KEYS_PER_QUERY: Final = 10_000
# Each moment's campaign code, its earliest ad run (a code may be shared) and that run's ad
# account time zone. No run: ad_run_id is null. A run whose ad account row is gone: UTC.
_REPORTING_DAYS = text(
    "SELECT m.n, z.ad_run_id,"
    " (m.at AT TIME ZONE COALESCE(z.tz, 'UTC'))::date AS day"
    " FROM unnest(CAST(:codes AS text[]), CAST(:ats AS timestamptz[]))"
    "   WITH ORDINALITY AS m(code, at, n)"
    " LEFT JOIN LATERAL ("
    "   SELECT r.id AS ad_run_id, a.timezone_name AS tz FROM ad_runs AS r"
    "   LEFT JOIN social_set_ad_accounts AS a ON a.tenant_id = r.tenant_id"
    "     AND a.social_set_id = r.social_set_id AND a.ad_account_id = r.meta_ad_account_id"
    "   WHERE r.tenant_id = :tenant_id AND r.campaign_code = m.code"
    "   ORDER BY r.created_at, r.id LIMIT 1"
    " ) AS z ON true"
    " ORDER BY m.n"
)


@dataclass(frozen=True, slots=True)
class WriteRun:
    # Who writes, from where, and how: one recruitment_result_imports entry.

    tenant_id: UUID
    actor: str
    source: ResultSource
    via: ImportVia
    label: str
    dry_run: bool
    digest: str


@dataclass(frozen=True, slots=True)
class TotalsRow:
    # One code's counts per stage group on one reporting day. line: its place in the input.

    line: int
    campaign_code: str
    day: date
    counts: RecruitmentCounts


@dataclass(frozen=True, slots=True)
class UnreadableRow:
    # A row the caller could not read (a bad cell). It refuses the run; reasons say why.

    line: int
    campaign_code: str | None
    day: date | None
    counts: RecruitmentCounts | None
    reasons: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class CodeDay:
    # The reporting day of one moment; ad_run_id is None when no ad run has the code.

    ad_run_id: UUID | None
    day: date


@dataclass(slots=True)
class _Checked:
    row: TotalsRow
    reasons: list[str] = field(default_factory=list)
    skipped: bool = False


async def reporting_days(
    db: AsyncSession, tenant_id: UUID, moments: Sequence[tuple[str, datetime]]
) -> list[CodeDay]:
    """The ad account's day of each (campaign code, aware moment), in the input's order.

    The day is worked out in the database with the account's time zone, as the ad spend sync
    does, so totals and spend share their days.
    """
    if not moments:
        return []
    rows = await db.execute(
        _REPORTING_DAYS,
        {
            "tenant_id": tenant_id,
            "codes": [code for code, _ in moments],
            "ats": [at for _, at in moments],
        },
    )
    return [CodeDay(row.ad_run_id, row.day) for row in rows]


def counts_of(result: RecruitmentResult) -> RecruitmentCounts:
    return RecruitmentCounts.model_validate(result)


async def _check(
    db: AsyncSession, tenant_id: UUID, rows: Sequence[TotalsRow], now: datetime
) -> tuple[list[_Checked], list[str]]:
    # A code and day twice, codes on no ad run (skipped) and days after the account's today.
    checked = [_Checked(row) for row in rows]
    first_line: dict[tuple[str, date], int] = {}
    for item in checked:
        key = (item.row.campaign_code, item.row.day)
        earlier = first_line.setdefault(key, item.row.line)
        if earlier != item.row.line:
            item.reasons.append(f"{key[0]} on {key[1].isoformat()} is also on row {earlier}")
    codes = sorted({row.campaign_code for row in rows})
    today = dict(
        zip(codes, await reporting_days(db, tenant_id, [(c, now) for c in codes]), strict=True)
    )
    for item in checked:
        code_today = today[item.row.campaign_code]
        if code_today.ad_run_id is None:
            item.skipped = True
            item.reasons.append(
                f"campaign code {item.row.campaign_code} is on no ad run here; row skipped"
            )
        elif item.row.day > code_today.day:
            item.reasons.append(f"date {item.row.day.isoformat()} is in the future")
    unknown = sorted(code for code, found in today.items() if found.ad_run_id is None)
    return checked, unknown


async def _stored(
    db: AsyncSession, tenant_id: UUID, keys: Collection[tuple[str, date]]
) -> dict[tuple[str, date], RecruitmentResult]:
    stored: dict[tuple[str, date], RecruitmentResult] = {}
    ordered = sorted(keys)
    for start in range(0, len(ordered), _KEYS_PER_QUERY):
        chunk = ordered[start : start + _KEYS_PER_QUERY]
        found = await db.scalars(
            select(RecruitmentResult).where(
                RecruitmentResult.tenant_id == tenant_id,
                tuple_(RecruitmentResult.campaign_code, RecruitmentResult.result_date).in_(chunk),
            )
        )
        stored |= {(row.campaign_code, row.result_date): row for row in found}
    return stored


def _row_report(
    item: _Checked, stored: Mapping[tuple[str, date], RecruitmentResult]
) -> RecruitmentImportRow:
    row = item.row
    current = stored.get((row.campaign_code, row.day))
    previous = counts_of(current) if current is not None and not item.reasons else None
    if item.skipped:
        result = ImportRowResult.SKIPPED
    elif item.reasons:
        result = ImportRowResult.REFUSED
    elif previous is None:
        result = ImportRowResult.CREATED
    elif previous == row.counts:
        result = ImportRowResult.UNCHANGED
    else:
        result = ImportRowResult.UPDATED
    return RecruitmentImportRow(
        row=row.line,
        campaign_code=row.campaign_code,
        date=row.day,
        result=result,
        counts=row.counts,
        previous=previous,
        reasons=item.reasons,
    )


def _unreadable_report(row: UnreadableRow) -> RecruitmentImportRow:
    return RecruitmentImportRow(
        row=row.line,
        campaign_code=row.campaign_code,
        date=row.day,
        result=ImportRowResult.REFUSED,
        counts=row.counts,
        previous=None,
        reasons=list(row.reasons),
    )


def _entry(run: WriteRun, outcome: ImportOutcome) -> RecruitmentResultImport:
    return RecruitmentResultImport(
        id=uuid4(),
        tenant_id=run.tenant_id,
        source=run.source,
        via=run.via,
        dry_run=run.dry_run,
        outcome=outcome,
        label=run.label,
        file_sha256=run.digest,
        row_count=0,
        created_count=0,
        updated_count=0,
        unchanged_count=0,
        skipped_count=0,
        refused_count=0,
        details={},
        actor=run.actor,
    )


def _log(entry: RecruitmentResultImport) -> None:
    logger.info(
        "recruitment results written",
        extra={
            "tenant_id": str(entry.tenant_id),
            "user_sub": entry.actor,
            "import_id": str(entry.id),
            "source": entry.source.value,
            "outcome": entry.outcome.value,
            "refusal_reason": entry.refusal_reason,
            "file_sha256": entry.file_sha256,
            "rows": entry.row_count,
            "skipped": entry.skipped_count,
            "refused": entry.refused_count,
        },
    )


async def record_refused_file(
    db: AsyncSession, run: WriteRun, reason: str, details: Mapping[str, object]
) -> UUID:
    """Audit a run refused whole before any row was read (e.g. PATIENT_DATA_COLUMNS).

    details holds column names and counts only, never cell values. Returns the entry's id.
    """
    entry = _entry(run, ImportOutcome.REFUSED)
    entry.refusal_reason = reason
    entry.details = {"reason": reason, **details}
    db.add(entry)
    await db.commit()
    _log(entry)
    return entry.id


async def write_totals(
    db: AsyncSession,
    run: WriteRun,
    rows: Sequence[TotalsRow],
    unreadable: Sequence[UnreadableRow] = (),
) -> RecruitmentImportReport:
    """Check and (unless a dry run or refused) save totals per code and day. See the module doc.

    The session must be bound to run.tenant_id. Commits the run's entry, and the totals when
    they are saved.
    """
    now = datetime.now(UTC)
    checked, unknown = await _check(db, run.tenant_id, rows, now)
    if not run.dry_run:
        # Held to the end of the transaction: writes of one tenant apply one at a time.
        await db.execute(
            select(
                func.pg_advisory_xact_lock(_WRITE_LOCK_NAMESPACE, func.hashtext(str(run.tenant_id)))
            )
        )
    stored = await _stored(db, run.tenant_id, {(r.campaign_code, r.day) for r in rows})
    report = sorted(
        [_row_report(item, stored) for item in checked]
        + [_unreadable_report(row) for row in unreadable],
        key=lambda item: item.row,
    )
    tally = dict.fromkeys(ImportRowResult, 0)
    for item in report:
        tally[item.result] += 1
    if tally[ImportRowResult.REFUSED]:
        outcome = ImportOutcome.REFUSED
    elif run.dry_run:
        outcome = ImportOutcome.DRY_RUN
    else:
        outcome = ImportOutcome.APPLIED
    entry = _entry(run, outcome)
    entry.row_count = len(report)
    entry.created_count = tally[ImportRowResult.CREATED]
    entry.updated_count = tally[ImportRowResult.UPDATED]
    entry.unchanged_count = tally[ImportRowResult.UNCHANGED]
    entry.skipped_count = tally[ImportRowResult.SKIPPED]
    entry.refused_count = tally[ImportRowResult.REFUSED]
    problems = [
        {"row": item.row, "reasons": item.reasons}
        for item in report
        if item.result is ImportRowResult.REFUSED
    ]
    entry.details = {
        "unknown_campaign_codes": unknown,
        "problems": problems[:_MAX_AUDITED_PROBLEMS],
    }
    db.add(entry)
    await db.flush()
    if outcome is ImportOutcome.APPLIED:
        _apply(db, run, entry.id, [item.row for item in checked if not item.skipped], stored, now)
    await db.commit()
    _log(entry)
    return RecruitmentImportReport(
        import_id=entry.id,
        outcome=outcome,
        dry_run=run.dry_run,
        applied=outcome is ImportOutcome.APPLIED,
        source=run.source,
        via=run.via,
        label=run.label,
        file_sha256=run.digest,
        row_count=len(report),
        created=entry.created_count,
        updated=entry.updated_count,
        unchanged=entry.unchanged_count,
        skipped=entry.skipped_count,
        refused=entry.refused_count,
        unknown_campaign_codes=unknown,
        rows=report,
    )


def _apply(
    db: AsyncSession,
    run: WriteRun,
    import_id: UUID,
    rows: Sequence[TotalsRow],
    stored: Mapping[tuple[str, date], RecruitmentResult],
    now: datetime,
) -> None:
    # Only rows whose totals change are written; each change adds a revision naming the run.
    for row in rows:
        current = stored.get((row.campaign_code, row.day))
        previous = counts_of(current) if current is not None else None
        if previous == row.counts:
            continue
        if current is None:
            current = RecruitmentResult(
                id=uuid4(),
                tenant_id=run.tenant_id,
                campaign_code=row.campaign_code,
                result_date=row.day,
                version=1,
            )
            db.add(current)
        else:
            current.version += 1
        counts = row.counts.model_dump()
        for group in StageGroup:
            setattr(current, group.value, counts[group.value])
        current.source = run.source
        current.import_id = import_id
        current.recorded_by = run.actor
        current.recorded_at = now
        before = previous.model_dump() if previous is not None else {}
        db.add(
            RecruitmentResultRevision(
                tenant_id=run.tenant_id,
                result_id=current.id,
                import_id=import_id,
                campaign_code=row.campaign_code,
                result_date=row.day,
                version=current.version,
                source=run.source,
                recorded_by=run.actor,
                recorded_at=now,
                **counts,
                **{f"previous_{group.value}": before.get(group.value) for group in StageGroup},
            )
        )
