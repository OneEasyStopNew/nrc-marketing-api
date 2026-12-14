"""Recruitment results per campaign code and day (NRC-54, NRC-63): import, read and figures.

Totals only: per campaign code (the nrc_cc on the ad's clicks) and day, how many people reached
each stage group (lead, contacted, screened, enrolled, not_eligible, lost). Never a name, contact
detail, birth date or MRN: a file with such a column is refused. NRC Connect's recruitment
module is the system of record; the import is an admin's stop-gap until it reports. Money is a
decimal string in the ad account's currency.
"""

from datetime import date, datetime
from enum import StrEnum
from typing import Annotated, Final
from uuid import UUID

from pydantic import Field, StrictInt, StringConstraints

from app.models.recruitment_results import (
    RESULT_LABEL_MAX_CHARS,
    ImportOutcome,
    ImportVia,
    ResultSource,
    StageGroup,
)
from app.schemas.ad_runs import CampaignCode
from app.schemas.ad_spend import RecruitmentFigures, SpendWindowQuery
from app.schemas.common import ApiModel, RequestModel

# The agreed columns, in the order the template has them: the code, the day, one per group.
RESULT_COLUMNS: Final = ("campaign_code", "date", *(group.value for group in StageGroup))
MAX_IMPORT_ROWS: Final = 5000
MAX_CSV_BYTES: Final = 512 * 1024
MAX_COUNT: Final = 10_000_000
# A JSON row may name a few more keys than the agreed ones, so they can be refused by name.
_MAX_ROW_KEYS: Final = 24
_MAX_CELL_CHARS: Final = 200
# Cursor of the results list: "<date>.<campaign code>" of the last row.
RESULT_CURSOR_PATTERN: Final = r"^[0-9]{4}-[0-9]{2}-[0-9]{2}\.[A-Za-z0-9_-]{1,64}$"

ResultLabel = Annotated[
    str,
    StringConstraints(
        strip_whitespace=True,
        min_length=1,
        max_length=RESULT_LABEL_MAX_CHARS,
        pattern=r"^[^\x00-\x1f\x7f]+$",
    ),
]
ColumnName = Annotated[str, StringConstraints(max_length=_MAX_CELL_CHARS)]
Cell = Annotated[str, StringConstraints(max_length=_MAX_CELL_CHARS)] | StrictInt | None
Count = Annotated[int, Field(ge=0, le=MAX_COUNT)]


class RecruitmentImportRequest(RequestModel):
    """Recruitment totals as JSON: the same columns as the CSV, one object per row."""

    label: ResultLabel = Field(
        description="Your name for these figures, e.g. 'December export'. Shown in the history."
    )
    dry_run: bool = Field(
        default=True,
        description="true (the default) checks every row and reports what would change; "
        "nothing is saved. false saves the rows, only when no row is refused.",
    )
    rows: list[Annotated[dict[ColumnName, Cell], Field(max_length=_MAX_ROW_KEYS)]] = Field(
        max_length=MAX_IMPORT_ROWS,
        description="Each row has exactly campaign_code, date (YYYY-MM-DD, the ad account's "
        "day), lead, contacted, screened, enrolled, not_eligible and lost. Any other key refuses "
        "the whole request (422 RECRUITMENT_FILE_REJECTED).",
    )


class CsvImportQuery(RequestModel):
    label: ResultLabel = Field(description="Your name for these figures.")
    dry_run: bool = Field(default=True, description="true: check and report, save nothing.")


class ImportRowResult(StrEnum):
    CREATED = "created"
    UPDATED = "updated"
    UNCHANGED = "unchanged"
    # The campaign code is on no ad run in the tenant (an ad made outside the module).
    SKIPPED = "skipped"
    REFUSED = "refused"


class RecruitmentCounts(ApiModel):
    """How many people reached each stage group on one day. Counts only, nothing else."""

    lead: Count
    contacted: Count
    screened: Count
    enrolled: Count
    not_eligible: Count
    lost: Count


class RecruitmentImportRow(ApiModel):
    row: int = Field(
        description="CSV: the row number a spreadsheet shows (the header is 1). JSON and the "
        "recruitment module: the row's position, from 1."
    )
    campaign_code: str | None = Field(description="Null when the cell is not a valid code.")
    date: date | None
    result: ImportRowResult
    counts: RecruitmentCounts | None = Field(description="The row's totals; null if unreadable.")
    previous: RecruitmentCounts | None = Field(
        description="The stored totals this row replaces (updated, unchanged); null otherwise."
    )
    reasons: list[str] = Field(description="Why the row is refused or skipped; empty otherwise.")


class RecruitmentImportReport(ApiModel):
    import_id: UUID = Field(description="The audit entry of this run (GET .../imports).")
    outcome: ImportOutcome = Field(
        description="APPLIED (saved), DRY_RUN (checked, nothing saved) or REFUSED (a row was "
        "refused, nothing saved). Skipped rows never refuse a run."
    )
    dry_run: bool
    applied: bool = Field(description="true only when the totals were saved.")
    source: ResultSource = Field(
        description="manual_import (this import) or recruitment_module (NRC Connect)."
    )
    via: ImportVia
    label: str
    file_sha256: str = Field(description="SHA-256 of the file (CSV) or of the rows (JSON).")
    row_count: int
    created: int
    updated: int
    unchanged: int
    skipped: int
    refused: int
    unknown_campaign_codes: list[str] = Field(
        description="Codes on no ad run in the tenant (ads made outside the module). Their rows "
        "are skipped, not saved, and the rest of the file goes ahead."
    )
    rows: list[RecruitmentImportRow]


class RecruitmentImportRead(ApiModel):
    """One write run, as audited: an import (applied, dry run or refused) or a module write."""

    import_id: UUID
    outcome: ImportOutcome
    refusal_reason: str | None = Field(
        description="Why the whole file was refused, e.g. PATIENT_DATA_COLUMNS; null otherwise."
    )
    dry_run: bool
    source: ResultSource
    via: ImportVia
    label: str
    file_sha256: str
    row_count: int
    created: int
    updated: int
    unchanged: int
    skipped: int
    refused: int
    unknown_campaign_codes: list[str]
    actor: str = Field(
        description="Who wrote the totals: the token's sub, or the recruitment module."
    )
    occurred_at: datetime


class RecruitmentImportPage(ApiModel):
    items: list[RecruitmentImportRead]
    next_before: datetime | None


class RecruitmentImportQuery(RequestModel):
    before: datetime | None = Field(default=None, description="next_before from the last page.")
    limit: int = Field(default=50, ge=1, le=100)


class RecruitmentResultRead(ApiModel):
    campaign_code: str
    date: date
    counts: RecruitmentCounts
    source: ResultSource
    version: int = Field(description="1 for the day's first totals, then +1 per change.")
    recorded_by: str
    recorded_at: datetime
    import_id: UUID = Field(description="The run that set these totals (GET .../imports).")


class RecruitmentResultPage(ApiModel):
    items: list[RecruitmentResultRead]
    next_cursor: str | None


class RecruitmentResultQuery(SpendWindowQuery):
    campaign_code: CampaignCode | None = None
    cursor: str | None = Field(
        default=None, pattern=RESULT_CURSOR_PATTERN, description="next_cursor from the last page."
    )
    limit: int = Field(default=50, ge=1, le=100)


class RecruitmentSummaryQuery(SpendWindowQuery):
    study_id: UUID | None = Field(default=None, description="Only this study's ad runs.")


class StudyRecruitmentRead(ApiModel):
    study_id: UUID
    title: str
    currency: str
    ad_runs: int = Field(description="Ad runs of the study with a campaign code.")
    recruitment: RecruitmentFigures


class SiteRecruitmentRead(ApiModel):
    site_key: str = Field(description="The ad run's site preset (NRC-53).")
    site_label: str
    currency: str
    ad_runs: int
    recruitment: RecruitmentFigures


class RecruitmentSummaryRead(ApiModel):
    """Per study and per site: spend of their ad runs' ads and NRC's totals for their codes.

    A study (or site) whose runs spend in two currencies has one item per currency.
    """

    from_date: date
    to_date: date
    studies: list[StudyRecruitmentRead]
    sites: list[SiteRecruitmentRead]
