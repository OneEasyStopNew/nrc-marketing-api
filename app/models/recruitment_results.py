"""Recruitment results per campaign code and day (NRC-54, NRC-63): how many leads, screened and
enrolled people an ad's campaign code (nrc_cc) brought in, imported from NRC's figures.

Totals only. No name, contact detail, birth date, MRN or any other patient field is stored:
the importer refuses files with such columns, and a row here is three counts for a code and
a day. Every import run (dry runs and refused files too) leaves a recruitment_result_imports
row, and every change to a total adds a recruitment_result_revisions row naming the import.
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

RESULT_SOURCE_MAX_CHARS: Final = 120
ACTOR_MAX_CHARS: Final = 128
# Every stored count must hold these, so a total can never say more enrolled than screened.
_COUNTS_IN_ORDER: Final = (
    "leads >= 0 AND screened >= 0 AND enrolled >= 0 AND screened <= leads AND enrolled <= screened"
)


class ImportVia(StrEnum):
    """How the figures came in: a CSV file upload, or rows in a JSON body."""

    CSV = "CSV"
    JSON = "JSON"


class ImportOutcome(StrEnum):
    """What one import run did. Shown to the UI, so the values are part of the API.

    APPLIED: the totals were saved (a file whose rows all match the stored totals is APPLIED
    with nothing changed). DRY_RUN: checked and reported, nothing saved. REFUSED: the file or
    one of its rows was refused, nothing saved.
    """

    APPLIED = "APPLIED"
    DRY_RUN = "DRY_RUN"
    REFUSED = "REFUSED"


class RecruitmentResultImport(Base):
    """One import run: who sent which file, when, and what it did. Insert-only for the API.

    Refused column names, unknown campaign codes and row problems are kept in details so the
    run can be explained later; cell values are never stored, only codes and counts.
    """

    __tablename__ = "recruitment_result_imports"
    __table_args__ = (
        UniqueConstraint("tenant_id", "id"),
        Index("ix_recruitment_result_imports_recent", "tenant_id", "occurred_at"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    tenant_id: Mapped[UUID] = mapped_column(ForeignKey("tenants.id"))
    via: Mapped[ImportVia] = mapped_column(enum_column(ImportVia))
    dry_run: Mapped[bool]
    outcome: Mapped[ImportOutcome] = mapped_column(enum_column(ImportOutcome))
    # Why the whole file was refused (e.g. PATIENT_DATA_COLUMNS); null otherwise.
    refusal_reason: Mapped[str | None] = mapped_column(String(64))
    # Where the figures come from, as the importer labels them (e.g. "eClinPro export").
    source: Mapped[str] = mapped_column(String(RESULT_SOURCE_MAX_CHARS))
    file_sha256: Mapped[str] = mapped_column(String(64))
    row_count: Mapped[int] = mapped_column(Integer)
    created_count: Mapped[int] = mapped_column(Integer)
    updated_count: Mapped[int] = mapped_column(Integer)
    unchanged_count: Mapped[int] = mapped_column(Integer)
    refused_count: Mapped[int] = mapped_column(Integer)
    details: Mapped[dict[str, object]] = mapped_column(JSONB, server_default=text("'{}'::jsonb"))
    actor: Mapped[str] = mapped_column(String(ACTOR_MAX_CHARS))
    occurred_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class RecruitmentResult(Base):
    """The current totals of one campaign code on one day, as last imported.

    An import replaces the day's totals (it never adds to them), so sending the same file twice
    changes nothing. version counts the changes; each one is in recruitment_result_revisions.
    """

    __tablename__ = "recruitment_results"
    __table_args__ = (
        UniqueConstraint("tenant_id", "id"),
        UniqueConstraint("tenant_id", "campaign_code", "result_date"),
        ForeignKeyConstraint(
            ["tenant_id", "import_id"],
            ["recruitment_result_imports.tenant_id", "recruitment_result_imports.id"],
        ),
        CheckConstraint(_COUNTS_IN_ORDER, name="counts_in_order"),
        Index("ix_recruitment_results_day", "tenant_id", "result_date"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    tenant_id: Mapped[UUID] = mapped_column(ForeignKey("tenants.id"))
    campaign_code: Mapped[str] = mapped_column(String(CAMPAIGN_CODE_MAX_CHARS))
    # The day the people came in, in the ad account's time zone (the same days as ad spend).
    result_date: Mapped[date] = mapped_column(Date)
    leads: Mapped[int] = mapped_column(Integer)
    screened: Mapped[int] = mapped_column(Integer)
    enrolled: Mapped[int] = mapped_column(Integer)
    source: Mapped[str] = mapped_column(String(RESULT_SOURCE_MAX_CHARS))
    import_id: Mapped[UUID]
    version: Mapped[int] = mapped_column(Integer, server_default=text("1"))
    recorded_by: Mapped[str] = mapped_column(String(ACTOR_MAX_CHARS))
    recorded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class RecruitmentResultRevision(Base):
    """One change to a day's totals: before and after, who, when and via which import.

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
        CheckConstraint(_COUNTS_IN_ORDER, name="counts_in_order"),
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
    leads: Mapped[int] = mapped_column(Integer)
    screened: Mapped[int] = mapped_column(Integer)
    enrolled: Mapped[int] = mapped_column(Integer)
    previous_leads: Mapped[int | None] = mapped_column(Integer)
    previous_screened: Mapped[int | None] = mapped_column(Integer)
    previous_enrolled: Mapped[int | None] = mapped_column(Integer)
    source: Mapped[str] = mapped_column(String(RESULT_SOURCE_MAX_CHARS))
    recorded_by: Mapped[str] = mapped_column(String(ACTOR_MAX_CHARS))
    recorded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
