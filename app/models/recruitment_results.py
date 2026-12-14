"""Recruitment results per campaign code and day (NRC-54, NRC-63): how many people an ad's
campaign code (nrc_cc) brought to each stage group on one day.

NRC Connect's recruitment module is the system of record. Until it reports, an admin may import
the same totals by hand. Both go through one writer (app.services.recruitment_writer), which
stamps every row with its source.

Totals only. No name, contact detail, birth date, MRN or any other patient field is stored: a
row here is six counts for a code and a day. Every write run (dry runs and refused files too)
leaves a recruitment_result_imports row, and every change to a total adds a
recruitment_result_revisions row naming the run.
"""

from datetime import date, datetime
from enum import StrEnum
from typing import Final
from uuid import UUID, uuid4

from sqlalchemy import (
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    String,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base
from app.models.ad_runs import CAMPAIGN_CODE_MAX_CHARS
from app.models.enums import enum_column

RESULT_LABEL_MAX_CHARS: Final = 120
ACTOR_MAX_CHARS: Final = 128


class StageGroup(StrEnum):
    """The six groups NRC Connect's recruitment stages fall into. Each is also a count column.

    A count is how many people reached that group on the day. The groups are not a funnel on
    one day: someone enrolled today may have been a lead last week.
    """

    LEAD = "lead"
    CONTACTED = "contacted"
    SCREENED = "screened"
    ENROLLED = "enrolled"
    NOT_ELIGIBLE = "not_eligible"
    LOST = "lost"


class ResultSource(StrEnum):
    """Who wrote the totals: an admin's file now, the recruitment module later."""

    MANUAL_IMPORT = "manual_import"
    RECRUITMENT_MODULE = "recruitment_module"


class ImportVia(StrEnum):
    """How the figures came in: a CSV upload, rows in a JSON body, or the recruitment module."""

    CSV = "CSV"
    JSON = "JSON"
    MODULE = "MODULE"


class ImportOutcome(StrEnum):
    """What one write run did. Shown to the UI, so the values are part of the API.

    APPLIED: the totals were saved (a run whose rows all match the stored totals, or were all
    skipped, is APPLIED with nothing changed). DRY_RUN: checked and reported, nothing saved.
    REFUSED: the file or one of its rows was refused, nothing saved.
    """

    APPLIED = "APPLIED"
    DRY_RUN = "DRY_RUN"
    REFUSED = "REFUSED"


# Every stored count must hold these. Table-qualified names are not allowed in a CHECK.
_COUNTS_NOT_NEGATIVE: Final = " AND ".join(f"{group.value} >= 0" for group in StageGroup)
_SOURCE_KNOWN: Final = "source IN ({})".format(", ".join(f"'{s.value}'" for s in ResultSource))


class RecruitmentResultImport(Base):
    """One write run: who sent which totals, when, from which source, and what it did.

    Insert-only for the API. Refused column names, skipped campaign codes and row problems are
    kept in details so the run can be explained later; cell values are never stored.
    """

    __tablename__ = "recruitment_result_imports"
    __table_args__ = (
        UniqueConstraint("tenant_id", "id"),
        CheckConstraint(_SOURCE_KNOWN, name="source"),
        Index("ix_recruitment_result_imports_recent", "tenant_id", "occurred_at"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    tenant_id: Mapped[UUID] = mapped_column(ForeignKey("tenants.id"))
    source: Mapped[ResultSource] = mapped_column(enum_column(ResultSource))
    via: Mapped[ImportVia] = mapped_column(enum_column(ImportVia))
    dry_run: Mapped[bool]
    outcome: Mapped[ImportOutcome] = mapped_column(enum_column(ImportOutcome))
    # Why the whole file was refused (e.g. PATIENT_DATA_COLUMNS); null otherwise.
    refusal_reason: Mapped[str | None] = mapped_column(String(64))
    # The sender's own name for the figures (e.g. "December export"). Free text, never parsed.
    label: Mapped[str] = mapped_column(String(RESULT_LABEL_MAX_CHARS))
    file_sha256: Mapped[str] = mapped_column(String(64))
    row_count: Mapped[int] = mapped_column(Integer)
    created_count: Mapped[int] = mapped_column(Integer)
    updated_count: Mapped[int] = mapped_column(Integer)
    unchanged_count: Mapped[int] = mapped_column(Integer)
    skipped_count: Mapped[int] = mapped_column(Integer)
    refused_count: Mapped[int] = mapped_column(Integer)
    details: Mapped[dict[str, object]] = mapped_column(JSONB, server_default=text("'{}'::jsonb"))
    actor: Mapped[str] = mapped_column(String(ACTOR_MAX_CHARS))
    occurred_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class RecruitmentResult(Base):
    """The current totals of one campaign code on one day, as last written.

    A write replaces the day's totals (it never adds to them), so the same totals twice change
    nothing. version counts the changes; each one is in recruitment_result_revisions.
    """

    __tablename__ = "recruitment_results"
    __table_args__ = (
        UniqueConstraint("tenant_id", "id"),
        UniqueConstraint("tenant_id", "campaign_code", "result_date"),
        ForeignKeyConstraint(
            ["tenant_id", "import_id"],
            ["recruitment_result_imports.tenant_id", "recruitment_result_imports.id"],
        ),
        CheckConstraint(_COUNTS_NOT_NEGATIVE, name="counts_not_negative"),
        CheckConstraint(_SOURCE_KNOWN, name="source"),
        Index("ix_recruitment_results_day", "tenant_id", "result_date"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    tenant_id: Mapped[UUID] = mapped_column(ForeignKey("tenants.id"))
    campaign_code: Mapped[str] = mapped_column(String(CAMPAIGN_CODE_MAX_CHARS))
    # The ad account's reporting day (its time zone), the same days as the ad spend rows.
    result_date: Mapped[date] = mapped_column(Date)
    lead: Mapped[int] = mapped_column(Integer)
    contacted: Mapped[int] = mapped_column(Integer)
    screened: Mapped[int] = mapped_column(Integer)
    enrolled: Mapped[int] = mapped_column(Integer)
    not_eligible: Mapped[int] = mapped_column(Integer)
    lost: Mapped[int] = mapped_column(Integer)
    source: Mapped[ResultSource] = mapped_column(enum_column(ResultSource))
    import_id: Mapped[UUID]
    version: Mapped[int] = mapped_column(Integer, server_default=text("1"))
    recorded_by: Mapped[str] = mapped_column(String(ACTOR_MAX_CHARS))
    recorded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class RecruitmentResultRevision(Base):
    """One change to a day's totals: before and after, who, when, from which source and run.

    Insert-only for the API. previous_* are null for the day's first totals.
    """

    __tablename__ = "recruitment_result_revisions"
    __table_args__ = (
        ForeignKeyConstraint(
            ["tenant_id", "result_id"], ["recruitment_results.tenant_id", "recruitment_results.id"]
        ),
        # Named here: the generated name would pass Postgres's 63-character limit.
        ForeignKeyConstraint(
            ["tenant_id", "import_id"],
            ["recruitment_result_imports.tenant_id", "recruitment_result_imports.id"],
            name="fk_recruitment_result_revisions_import",
        ),
        CheckConstraint(_COUNTS_NOT_NEGATIVE, name="counts_not_negative"),
        CheckConstraint(_SOURCE_KNOWN, name="source"),
        Index("ix_recruitment_result_revisions_result", "tenant_id", "result_id", "version"),
        Index("ix_recruitment_result_revisions_import", "tenant_id", "import_id"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    tenant_id: Mapped[UUID] = mapped_column(ForeignKey("tenants.id"))
    result_id: Mapped[UUID]
    import_id: Mapped[UUID]
    campaign_code: Mapped[str] = mapped_column(String(CAMPAIGN_CODE_MAX_CHARS))
    result_date: Mapped[date] = mapped_column(Date)
    version: Mapped[int] = mapped_column(Integer)
    lead: Mapped[int] = mapped_column(Integer)
    contacted: Mapped[int] = mapped_column(Integer)
    screened: Mapped[int] = mapped_column(Integer)
    enrolled: Mapped[int] = mapped_column(Integer)
    not_eligible: Mapped[int] = mapped_column(Integer)
    lost: Mapped[int] = mapped_column(Integer)
    previous_lead: Mapped[int | None] = mapped_column(Integer)
    previous_contacted: Mapped[int | None] = mapped_column(Integer)
    previous_screened: Mapped[int | None] = mapped_column(Integer)
    previous_enrolled: Mapped[int | None] = mapped_column(Integer)
    previous_not_eligible: Mapped[int | None] = mapped_column(Integer)
    previous_lost: Mapped[int | None] = mapped_column(Integer)
    source: Mapped[ResultSource] = mapped_column(enum_column(ResultSource))
    recorded_by: Mapped[str] = mapped_column(String(ACTOR_MAX_CHARS))
    recorded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
