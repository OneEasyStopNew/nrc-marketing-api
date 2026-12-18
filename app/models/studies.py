# Studies and their approved, marketing-safe snapshots.

from collections.abc import Mapping
from datetime import datetime
from typing import Final
from uuid import UUID, uuid4

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    String,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base
from app.models.enums import (
    Language,
    RecruitmentPhase,
    RecruitmentStatus,
    StudyRecordedVia,
    StudyWording,
    TitleSource,
    enum_column,
)

# Recruitment is over: no new drafts or generation. A future study may still be prepared.
RECRUITMENT_OVER: Final = frozenset({RecruitmentPhase.PAST, RecruitmentPhase.CLOSED})
# The refusal reason every advertising gate gives an internal draft study (NRC-72, option B).
STUDY_NOT_READY: Final = "STUDY_NOT_READY"


class Study(Base):
    __tablename__ = "studies"
    __table_args__ = (
        UniqueConstraint("tenant_id", "id"),
        # The source system's study id: the import finds the study by it, so one per tenant.
        Index(
            "uq_studies_tenant_id_external_ref",
            "tenant_id",
            "external_ref",
            unique=True,
            postgresql_where=text("external_ref IS NOT NULL"),
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    tenant_id: Mapped[UUID] = mapped_column(ForeignKey("tenants.id"))
    # The current title: the latest snapshot's. Each snapshot keeps the title it was approved with.
    title: Mapped[str] = mapped_column(String(300))
    external_ref: Mapped[str | None] = mapped_column(String(100))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class StudySnapshot(Base):
    # One immutable, approved version of a study's marketing facts. Never patient data.

    __tablename__ = "study_snapshots"
    __table_args__ = (
        UniqueConstraint("tenant_id", "id"),
        UniqueConstraint("study_id", "version"),
        ForeignKeyConstraint(["tenant_id", "study_id"], ["studies.tenant_id", "studies.id"]),
        # NULL on either side passes: a bound the source did not give stays unknown.
        CheckConstraint(
            "recruitment_ends_at > recruitment_starts_at", name="recruitment_dates_in_order"
        ),
        CheckConstraint("title_source IN ('source', 'inferred')", name="title_source_known"),
        CheckConstraint("recorded_via IN ('script', 'api', 'import')", name="recorded_via_known"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    tenant_id: Mapped[UUID]
    study_id: Mapped[UUID]
    version: Mapped[int]
    title: Mapped[str] = mapped_column(String(300))
    # Every snapshot written now carries its source's title; only the migration's backfill of
    # older snapshots writes INFERRED.
    title_source: Mapped[TitleSource] = mapped_column(
        enum_column(TitleSource), default=TitleSource.SOURCE
    )
    recruitment_status: Mapped[RecruitmentStatus] = mapped_column(enum_column(RecruitmentStatus))
    # The approved recruitment window, half-open: [starts_at, ends_at). Null means unknown.
    recruitment_starts_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    recruitment_ends_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    language: Mapped[Language] = mapped_column(enum_column(Language))
    facts: Mapped[dict[str, object]] = mapped_column(JSONB)
    source_ref: Mapped[str] = mapped_column(String(300))
    approved_by: Mapped[str] = mapped_column(String(200))
    approved_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    is_synthetic: Mapped[bool]
    # Who saved this snapshot and how (NRC-72): the caller's user id for the API and the CSV
    # import, none for the script. Null on snapshots stored before this was recorded.
    recorded_via: Mapped[StudyRecordedVia | None] = mapped_column(enum_column(StudyRecordedVia))
    recorded_by: Mapped[str | None] = mapped_column(String(200))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    def recruitment_phase(self, at: datetime) -> RecruitmentPhase:
        return recruitment_phase(
            self.recruitment_status, self.recruitment_starts_at, self.recruitment_ends_at, at
        )

    def missing_wording(self) -> list[StudyWording]:
        return missing_wording(self.facts)


class StudyImportRun(Base):
    # One committed eClinPro CSV import (NRC-72): who ran it, when, the file's sha256 (never its
    # content) and the row counts. Append-only: the API may only insert and read. A dry run
    # writes none; a run refused whole (a refused row, nothing saved) is still recorded.

    __tablename__ = "study_import_runs"
    __table_args__ = (
        Index("ix_study_import_runs_tenant_id_run_at", "tenant_id", "run_at"),
        CheckConstraint("file_sha256 ~ '^[0-9a-f]{64}$'", name="file_sha256_hex"),
        CheckConstraint(
            "created >= 0 AND new_version >= 0 AND unchanged >= 0 AND refused >= 0",
            name="counts_not_negative",
        ),
        CheckConstraint("refused_whole = (refused > 0)", name="refused_whole_when_refused"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, server_default=text("gen_random_uuid()"))
    tenant_id: Mapped[UUID] = mapped_column(ForeignKey("tenants.id"))
    run_by: Mapped[str] = mapped_column(String(200))
    run_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    file_sha256: Mapped[str] = mapped_column(String(64))
    created: Mapped[int]
    new_version: Mapped[int]
    unchanged: Mapped[int]
    refused: Mapped[int]
    refused_whole: Mapped[bool]


def missing_wording(facts: Mapping[str, object]) -> list[StudyWording]:
    """The approved wording these snapshot facts lack; empty when the study may advertise.

    A study imported without approved claims or required disclosures is an internal draft
    (NRC-72, option B): drafts may be written, but image generation, publishing and ads are
    refused with STUDY_NOT_READY until a later snapshot brings both. Required disclosures
    confirmed none (in facts.confirmed_none) are not missing: the study has none to show.
    """
    confirmed = facts.get("confirmed_none")
    if not isinstance(confirmed, list):
        confirmed = []
    return [
        wording
        for wording in StudyWording
        if not facts.get(wording.value) and wording.value not in confirmed
    ]


def recruitment_phase(
    status: RecruitmentStatus,
    starts_at: datetime | None,
    ends_at: datetime | None,
    at: datetime,
) -> RecruitmentPhase:
    """Read an approved status and recruitment window at one moment (aware datetimes).

    An explicit close wins over any dates. Otherwise the window is half-open: the start instant
    is active and the end instant is already past. A bound the source did not give is unknown,
    so it does not limit the window; the source's recruiting status stands for that side.
    """
    if status is RecruitmentStatus.CLOSED:
        return RecruitmentPhase.CLOSED
    if starts_at is not None and at < starts_at:
        return RecruitmentPhase.FUTURE
    if ends_at is not None and at >= ends_at:
        return RecruitmentPhase.PAST
    return RecruitmentPhase.ACTIVE
