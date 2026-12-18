# Creating and editing studies in the app, and importing an eClinPro CSV export (NRC-72).

from datetime import UTC, datetime
from enum import StrEnum
from typing import Self
from uuid import UUID

from pydantic import AwareDatetime, Field, model_validator

from app.models.enums import Language, RecruitmentStatus, StudyWording
from app.schemas.common import ApiModel, RequestModel
from app.services.study_import import (
    SYNTHETIC_LABEL,
    Approver,
    ExternalRef,
    SnapshotFacts,
    SourceRef,
    Title,
)

MAX_IMPORT_CHARS = 1_000_000


class StudySnapshotWrite(RequestModel):
    """The approved facts of one snapshot. Saving them never changes an earlier snapshot."""

    title: Title
    recruitment_status: RecruitmentStatus
    recruitment_starts_at: AwareDatetime | None = Field(
        default=None, description="Approved start of recruitment; leave out when unknown."
    )
    recruitment_ends_at: AwareDatetime | None = Field(
        default=None,
        description="Approved end of recruitment; leave out for an open-ended or unknown end.",
    )
    language: Language = Language.EN
    facts: SnapshotFacts
    approved_by: Approver = Field(
        description="Who approved these facts (an e-mail address or a record id)."
    )
    approved_at: AwareDatetime = Field(description="When they were approved; not in the future.")
    source_ref: SourceRef | None = Field(
        default=None,
        description="The source version of these facts. Leave out to let the server derive one "
        "from the content, so saving the same facts twice is reported as unchanged.",
    )

    @model_validator(mode="after")
    def _checked(self) -> Self:
        if self.approved_at > datetime.now(UTC):
            raise ValueError("approved_at must not be in the future")
        if (
            self.recruitment_starts_at is not None
            and self.recruitment_ends_at is not None
            and self.recruitment_ends_at <= self.recruitment_starts_at
        ):
            raise ValueError("recruitment_ends_at must be after recruitment_starts_at")
        # Synthetic fixtures come only from the script; the app saves real studies.
        if self.title.startswith(SYNTHETIC_LABEL):
            raise ValueError(f"title must not start with {SYNTHETIC_LABEL!r}")
        return self


class StudyCreate(StudySnapshotWrite):
    external_ref: ExternalRef | None = Field(
        default=None,
        description="The study's protocol number in eClinPro (the key the import matches on). "
        "Leave out for a study that is not in eClinPro; the server then gives it one starting "
        "with 'app-'.",
    )


class StudySaveResult(StrEnum):
    CREATED = "created"
    NEW_VERSION = "new_version"
    UNCHANGED = "unchanged"


class StudySaved(ApiModel):
    result: StudySaveResult = Field(
        description="unchanged: the latest snapshot already has these facts; nothing was saved."
    )
    study_id: UUID
    study_snapshot_id: UUID
    version: int
    external_ref: str


class StudyImportRequest(RequestModel):
    """A CSV exported from eClinPro: one study per row, study facts only.

    Columns (header names, any order, case and spaces ignored): external_ref, title,
    recruitment_status, condition, eligibility_summary and sites are required; approved_claims,
    required_disclosures, language, recruitment_starts_at, recruitment_ends_at, min_age, max_age,
    compensation_statement, contact_url, protocol_number, sponsor and source_ref are optional.
    A row without approved claims or required disclosures is saved as an internal draft: image
    generation, publishing and ads are refused (STUDY_NOT_READY) until a later snapshot brings
    both. contact_url, compensation_statement, required_disclosures, min_age and max_age each
    take the word none for a study that has none (facts.confirmed_none); an empty cell or a
    missing column leaves the fact unknown, and a row with an unknown fact other than
    required_disclosures is refused. Any other column refuses the whole file, and a column that
    looks like patient data (name, birth date, phone, e-mail, address, subject, MRN) is named as
    such.
    """

    csv: str = Field(
        max_length=MAX_IMPORT_CHARS,
        description="The file's text. sites: one per line or separated by ';'. approved_claims "
        "and required_disclosures: one per line as 'key: text', the key staying the same "
        "across versions. Dates: YYYY-MM-DD (midnight UTC) or an ISO 8601 time with a zone. "
        "'none' in contact_url, compensation_statement, required_disclosures, min_age or max_age: "
        "the study has none; an empty cell is unknown.",
    )
    approved_by: Approver = Field(description="Who at NRC approved the facts in this file.")
    approved_at: AwareDatetime
    commit: bool = Field(
        default=False,
        description="false (the default) is a dry run: every row is checked and nothing is "
        "saved. true saves the file, only when no row is refused; otherwise nothing is saved.",
    )

    @model_validator(mode="after")
    def _approved_in_the_past(self) -> Self:
        if self.approved_at > datetime.now(UTC):
            raise ValueError("approved_at must not be in the future")
        return self


class StudyImportRowResult(StrEnum):
    CREATED = "created"
    NEW_VERSION = "new_version"
    UNCHANGED = "unchanged"
    REFUSED = "refused"


class StudyImportRow(ApiModel):
    row: int = Field(description="The row's number as a spreadsheet shows it; the header is 1.")
    external_ref: str | None
    title: str | None
    result: StudyImportRowResult
    version: int | None = Field(
        description="The snapshot version this row is (or would be) saved as; none if refused."
    )
    study_id: UUID | None = Field(
        description="None for a study a dry run would create, and for a refused row."
    )
    internal_draft: bool = Field(
        description="true when the row has no approved claims or no required disclosures: the "
        "study is (or would be) saved as an internal draft that cannot generate, publish or "
        "advertise yet. false for a refused row."
    )
    missing_wording: list[StudyWording] = Field(
        description="What an internal draft row lacks; empty otherwise."
    )
    reasons: list[str] = Field(description="Why the row is refused; empty otherwise.")


class StudyImportReport(ApiModel):
    committed: bool = Field(description="true only when the file was saved.")
    file_sha256: str
    created: int
    new_version: int
    unchanged: int
    refused: int
    internal_drafts: int = Field(
        description="Rows saved (or that a dry run would save) as internal drafts; they are "
        "also counted in created, new_version or unchanged."
    )
    rows: list[StudyImportRow]


class StudyImportRunRead(ApiModel):
    """One committed CSV import: who ran it, when, the file's sha256 and its row counts."""

    id: UUID
    run_by: str = Field(description="The user id of the admin who ran the import.")
    run_at: datetime
    file_sha256: str = Field(description="The sha256 of the file's text; the file is not kept.")
    created: int
    new_version: int
    unchanged: int
    refused: int
    refused_whole: bool = Field(
        description="true when a row was refused, so nothing in the file was saved."
    )


class StudyImportRunPage(ApiModel):
    items: list[StudyImportRunRead]
    next_cursor: datetime | None = Field(description="Pass as cursor for the next (older) page.")
