"""Save an approved study snapshot: the one code path for the import script and the API (NRC-72).

The rules (NRC-2): a study is found by its source id (external_ref); each save is one snapshot
version; snapshots never change; a source version (source_ref) is never imported twice with
different content and never rolled back; synthetic and real snapshots never share a study; an
approved claim or disclosure keeps its approval record while its text is unchanged. Marketing
only stores what it is given: it never fills in or changes a study fact. Study facts only, never
patient data.

Every snapshot records who saved it (recorded_by, the caller's user id; empty for the script)
and how (recorded_via: script, api or import), next to who approved the facts (approved_by).
"""

import json
import unicodedata
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from typing import Annotated, Final, Self
from uuid import UUID, uuid4

from pydantic import (
    AfterValidator,
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    HttpUrl,
    StrictBool,
    StringConstraints,
    ValidationInfo,
    field_validator,
    model_validator,
)
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Study, StudySnapshot
from app.models.enums import (
    Language,
    OptionalStudyFact,
    RecruitmentStatus,
    StudyRecordedVia,
    TitleSource,
)
from app.schemas.tenancy import (
    CONFIRMED_NONE_DESCRIPTION,
    MAX_IRB_TERMS,
    WORDING_KEY_PATTERN,
    ApprovedWording,
    StudyFacts,
    wording_sha256,
)
from app.services.domain_events import StudyChange, add_study_changed
from app.services.study_locks import lock_study_for_change

MAX_FILE_BYTES: Final = 256 * 1024
# Validation context key: the eClinPro CSV import may save a study without approved claims, as
# an internal draft (NRC-72, option B). The API and the script still need at least one.
DRAFTS_ALLOWED: Final = "drafts_allowed"
SYNTHETIC_LABEL: Final = "[SYNTHETIC]"
# Source ids and approvers: ASCII record ids or e-mail addresses, no spaces or control characters.
_REF_PATTERN: Final = r"^[A-Za-z0-9][A-Za-z0-9._:/@-]*$"
# eClinPro protocol numbers can hold a space ("515-PNEUMO PCV"): single spaces between parts only.
_EXTERNAL_REF_PATTERN: Final = r"^[A-Za-z0-9][A-Za-z0-9._:/@-]*(?: [A-Za-z0-9._:/@-]+)*$"


def _text(max_chars: int) -> Callable[[str], str]:
    # NFC for display text (PY-120), then the length, so normalizing can't push it past the limit.
    def clean(value: str) -> str:
        value = unicodedata.normalize("NFC", value).strip()
        if not value:
            raise ValueError("must not be blank")
        if len(value) > max_chars:
            raise ValueError(f"must be at most {max_chars} characters")
        if any(unicodedata.category(char) in ("Cc", "Cf") for char in value):
            raise ValueError("must not contain control characters")
        return value

    return clean


def _ref(max_chars: int, pattern: str = _REF_PATTERN) -> StringConstraints:
    return StringConstraints(
        strip_whitespace=True, min_length=1, max_length=max_chars, pattern=pattern
    )


ShortText = Annotated[str, AfterValidator(_text(200))]
LongText = Annotated[str, AfterValidator(_text(1000))]
Statement = Annotated[str, AfterValidator(_text(500))]
Title = Annotated[str, AfterValidator(_text(300))]
# The study's id at the source, the source version of its facts, and who approved them.
ExternalRef = Annotated[str, _ref(100, _EXTERNAL_REF_PATTERN)]
SourceRef = Annotated[str, _ref(300)]
Approver = Annotated[str, _ref(200)]


class Wording(BaseModel):
    """An approved claim or required disclosure in the file."""

    model_config = ConfigDict(extra="forbid")

    key: Annotated[str, StringConstraints(pattern=WORDING_KEY_PATTERN)] = Field(
        description="Keep the same key for this wording in every source version."
    )
    text: Statement


def _unique_keys(items: list[Wording]) -> list[Wording]:
    keys = [item.key for item in items]
    if len(set(keys)) != len(keys):
        raise ValueError(f"keys must be unique: {sorted({k for k in keys if keys.count(k) > 1})}")
    return items


Wordings = Annotated[list[Wording], AfterValidator(_unique_keys)]


def _https(value: HttpUrl) -> HttpUrl:
    if value.scheme != "https":
        raise ValueError("must be an https URL")
    return value


class SnapshotFacts(BaseModel):
    """The approved, marketing-safe facts. Same shape as StudyFacts, with stricter checks."""

    model_config = ConfigDict(extra="forbid")

    condition: ShortText
    eligibility_summary: LongText
    min_age: int | None = Field(default=None, ge=0, le=120)
    max_age: int | None = Field(default=None, ge=0, le=120)
    sites: list[ShortText] = Field(min_length=1, max_length=50)
    approved_claims: Wordings = Field(
        max_length=50,
        description="At least one. Only the CSV import may leave them out: the study is then an "
        "internal draft, and image generation, publishing and ads are refused until a later "
        "snapshot brings approved claims and required disclosures.",
    )
    required_disclosures: Wordings = Field(
        max_length=20,
        description="Empty and not in confirmed_none: unknown, and the study is an internal "
        "draft. Empty and in confirmed_none: the study has no required disclosures.",
    )
    compensation_statement: Statement | None = None
    contact_url: Annotated[HttpUrl, AfterValidator(_https)] | None = None
    protocol_number: ShortText | None = None
    # IRB flag (NRC-67): the sponsor and the study's own product or laboratory names a post must
    # not name without a "Needs IRB" flag, and the sponsor's wish to flag every post.
    sponsor: ShortText | None = None
    irb_terms: list[ShortText] = Field(default_factory=list, max_length=MAX_IRB_TERMS)
    irb_review_every_post: bool = False
    confirmed_none: Annotated[
        list[OptionalStudyFact], AfterValidator(lambda facts: sorted(set(facts)))
    ] = Field(
        default_factory=list,
        max_length=len(OptionalStudyFact),
        description=CONFIRMED_NONE_DESCRIPTION,
    )

    @field_validator("approved_claims")
    @classmethod
    def _claims_unless_draft(cls, value: list[Wording], info: ValidationInfo) -> list[Wording]:
        if not value and not (info.context or {}).get(DRAFTS_ALLOWED):
            raise ValueError("must have at least 1 item")
        return value

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        if self.min_age is not None and self.max_age is not None and self.min_age > self.max_age:
            raise ValueError("min_age must not be greater than max_age")
        for fact in self.confirmed_none:
            if getattr(self, fact.value) not in (None, []):
                raise ValueError(f"{fact.value} has a value, so it can not be confirmed none")
        return self


class SnapshotDocument(BaseModel):
    """One reviewed snapshot file."""

    model_config = ConfigDict(extra="forbid")

    external_ref: ExternalRef = Field(description="The study's id at the source.")
    source_ref: SourceRef = Field(description="The source version of these facts.")
    title: Title
    recruitment_status: RecruitmentStatus
    recruitment_starts_at: AwareDatetime | None = Field(
        default=None, description="Approved start of recruitment; leave out when unknown."
    )
    recruitment_ends_at: AwareDatetime | None = Field(
        default=None,
        description="Approved end of recruitment; leave out for an open-ended or unknown end.",
    )
    language: Language
    facts: SnapshotFacts
    approved_by: Approver
    approved_at: AwareDatetime
    is_synthetic: StrictBool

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
        # Synthetic fixtures are labelled where users see them, and real studies never are.
        if self.is_synthetic != self.title.startswith(SYNTHETIC_LABEL):
            raise ValueError(
                f"title must start with {SYNTHETIC_LABEL!r} exactly when is_synthetic is true"
            )
        return self


class SnapshotFileError(ValueError):
    pass


class SnapshotImportRefusedError(ValueError):
    pass


class SaveExpectation(StrEnum):
    """What the caller expects to find: any (the script), a new study, or an existing one."""

    ANY = "any"
    NEW_STUDY = "new_study"
    EXISTING_STUDY = "existing_study"


class StudyAlreadyExistsError(SnapshotImportRefusedError):
    pass


class ImportResult(StrEnum):
    CREATED = "created"
    NEW_VERSION = "new_version"
    UNCHANGED = "unchanged"


@dataclass(frozen=True, slots=True)
class ImportOutcome:
    result: ImportResult
    study_id: UUID
    snapshot_id: UUID
    version: int


def _no_duplicate_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    keys = [key for key, _ in pairs]
    if len(keys) != len(set(keys)):
        raise SnapshotFileError(f"duplicate keys: {sorted({k for k in keys if keys.count(k) > 1})}")
    return dict(pairs)


def _no_constant(value: str) -> object:
    raise SnapshotFileError(f"{value} is not valid JSON")


def load_document(raw: bytes) -> SnapshotDocument:
    """Parse a snapshot file strictly (PY-125): size-limited, UTF-8, no duplicate keys or NaN.

    Raises:
        SnapshotFileError: the file is too large or not strict JSON.
        ValidationError: the content breaks the snapshot schema.
    """
    if len(raw) > MAX_FILE_BYTES:
        raise SnapshotFileError(f"file is larger than {MAX_FILE_BYTES} bytes")
    try:
        parsed = json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=_no_duplicate_keys,
            parse_constant=_no_constant,
        )
    except (UnicodeDecodeError, json.JSONDecodeError) as err:
        raise SnapshotFileError(f"not valid UTF-8 JSON: {err}") from err
    return SnapshotDocument.model_validate(parsed)


def _utc(value: datetime | None) -> datetime | None:
    return None if value is None else value.astimezone(UTC)


def _compared_title(stored: StudySnapshot, title: str) -> str | None:
    # An inferred title was copied from the study by a migration, not imported from this source,
    # so it says nothing about whether the source changed: it is left out of the comparison.
    return title if stored.title_source is TitleSource.SOURCE else None


def _stored_content(snapshot: StudySnapshot) -> tuple[object, ...]:
    return (
        _compared_title(snapshot, snapshot.title),
        snapshot.recruitment_status,
        _utc(snapshot.recruitment_starts_at),
        _utc(snapshot.recruitment_ends_at),
        snapshot.language,
        # Read through StudyFacts so a snapshot stored before a fact existed compares equal to the
        # same file with that fact at its default (NRC-67: the IRB facts).
        StudyFacts.model_validate(snapshot.facts).model_dump(mode="json"),
        snapshot.approved_by,
        _utc(snapshot.approved_at),
    )


def _file_content(
    doc: SnapshotDocument, facts: dict[str, object], stored: StudySnapshot
) -> tuple[object, ...]:
    return (
        _compared_title(stored, doc.title),
        doc.recruitment_status,
        _utc(doc.recruitment_starts_at),
        _utc(doc.recruitment_ends_at),
        doc.language,
        facts,
        doc.approved_by,
        _utc(doc.approved_at),
    )


async def save_snapshot(
    db: AsyncSession,
    tenant_id: UUID,
    doc: SnapshotDocument,
    *,
    recorded_via: StudyRecordedVia,
    recorded_by: str | None = None,
    expect: SaveExpectation = SaveExpectation.ANY,
) -> ImportOutcome:
    """Create the study or add its next snapshot version. The session is bound to the tenant;
    the caller commits.

    Raises:
        StudyAlreadyExistsError: expect is NEW_STUDY and the source id already has a study.
        SnapshotImportRefusedError: the save would change, roll back or mix approved snapshots,
            or expect is EXISTING_STUDY and there is no study with this source id.
    """
    # Two saves of the same study can't both take the next version.
    await db.execute(
        select(
            func.pg_advisory_xact_lock(
                func.hashtextextended(f"study-import:{tenant_id}:{doc.external_ref}", 0)
            )
        )
    )
    study = await db.scalar(
        select(Study).where(Study.tenant_id == tenant_id, Study.external_ref == doc.external_ref)
    )
    if study is None:
        if expect is SaveExpectation.EXISTING_STUDY:
            raise SnapshotImportRefusedError(f"no study has the source id {doc.external_ref!r}")
        study = Study(
            id=uuid4(), tenant_id=tenant_id, title=doc.title, external_ref=doc.external_ref
        )
        db.add(study)
        await db.flush()
        facts = stored_facts(doc, earlier=[])
        return await _add_snapshot(
            db,
            study,
            doc,
            facts,
            version=1,
            result=ImportResult.CREATED,
            recorded=(recorded_via, recorded_by),
        )
    if expect is SaveExpectation.NEW_STUDY:
        raise StudyAlreadyExistsError(
            f"a study with the source id {doc.external_ref!r} already exists; save a new "
            "snapshot of it instead"
        )

    # A new snapshot makes approvals of this study stale (NRC-12): wait for approval decisions
    # and dispatches in progress, and hold new ones off until this save commits.
    await lock_study_for_change(db, study.id)
    snapshots = list(
        await db.scalars(
            select(StudySnapshot)
            .where(StudySnapshot.study_id == study.id)
            .order_by(StudySnapshot.version.desc())
        )
    )
    latest = snapshots[0] if snapshots else None
    if latest is not None and latest.is_synthetic != doc.is_synthetic:
        raise SnapshotImportRefusedError(
            f"study {doc.external_ref!r} has {'synthetic' if latest.is_synthetic else 'real'} "
            "snapshots; synthetic and real snapshots never share a study"
        )
    same_source = next((s for s in snapshots if s.source_ref == doc.source_ref), None)
    if same_source is not None:
        if same_source is not latest:
            raise SnapshotImportRefusedError(
                f"source version {doc.source_ref!r} is snapshot {same_source.version}, older than "
                f"the latest ({snapshots[0].version}); import a new source version instead"
            )
        # Rebuilt against the snapshots before it, as the first import did.
        facts = stored_facts(doc, earlier=snapshots[1:])
        if _stored_content(same_source) != _file_content(doc, facts, same_source):
            raise SnapshotImportRefusedError(
                f"source version {doc.source_ref!r} was imported with different content; a "
                "source version never changes, so give the new facts a new source version"
            )
        return ImportOutcome(ImportResult.UNCHANGED, study.id, same_source.id, same_source.version)

    # The study shows the newest title; older snapshots keep the one they were approved with.
    study.title = doc.title
    facts = stored_facts(doc, earlier=snapshots)
    version = (latest.version if latest is not None else 0) + 1
    return await _add_snapshot(
        db,
        study,
        doc,
        facts,
        version=version,
        result=ImportResult.NEW_VERSION,
        recorded=(recorded_via, recorded_by),
    )


def stored_facts(doc: SnapshotDocument, *, earlier: Iterable[StudySnapshot]) -> dict[str, object]:
    """The facts as stored: the plain texts plus an approval record for each wording.

    `earlier` are the study's snapshots before this one, newest first. For each key, the newest
    earlier record decides: the same text (and language) keeps that record as it is; a changed
    text gets the next version with this file's approval; a new key starts at version 1.
    """
    history = [StudyFacts.model_validate(snapshot.facts) for snapshot in earlier]
    facts = doc.facts.model_dump(mode="json", exclude={"approved_claims", "required_disclosures"})
    for texts_field, records_field, wordings in (
        ("approved_claims", "approved_claim_records", doc.facts.approved_claims),
        ("required_disclosures", "required_disclosure_records", doc.facts.required_disclosures),
    ):
        latest: dict[str, ApprovedWording] = {}
        for old in reversed(history):  # oldest first, so the newest record per key wins
            latest.update({record.key: record for record in getattr(old, records_field)})
        records = [_record(wording, doc, latest.get(wording.key)) for wording in wordings]
        facts[texts_field] = [record.text for record in records]
        facts[records_field] = [record.model_dump(mode="json") for record in records]
    # The stored shape is what the API reads back.
    return StudyFacts.model_validate(facts).model_dump(mode="json")


def _record(
    wording: Wording, doc: SnapshotDocument, previous: ApprovedWording | None
) -> ApprovedWording:
    if (
        previous is not None
        and previous.text_sha256 == wording_sha256(wording.text)
        and previous.language == doc.language
    ):
        return previous
    return ApprovedWording.approve(
        wording.key,
        wording.text,
        doc.language,
        approved_by=doc.approved_by,
        approved_at=doc.approved_at,
        version=previous.version + 1 if previous is not None else 1,
    )


async def _add_snapshot(
    db: AsyncSession,
    study: Study,
    doc: SnapshotDocument,
    facts: dict[str, object],
    *,
    version: int,
    result: ImportResult,
    recorded: tuple[StudyRecordedVia, str | None],
) -> ImportOutcome:
    snapshot = StudySnapshot(
        id=uuid4(),
        tenant_id=study.tenant_id,
        study_id=study.id,
        version=version,
        title=doc.title,
        title_source=TitleSource.SOURCE,
        recruitment_status=doc.recruitment_status,
        recruitment_starts_at=doc.recruitment_starts_at,
        recruitment_ends_at=doc.recruitment_ends_at,
        language=doc.language,
        facts=facts,
        source_ref=doc.source_ref,
        approved_by=doc.approved_by,
        approved_at=doc.approved_at,
        is_synthetic=doc.is_synthetic,
        recorded_via=recorded[0],
        recorded_by=recorded[1],
    )
    db.add(snapshot)
    await db.flush()
    # Same transaction as the snapshot: consumers hear of it when the save commits (NRC-2).
    add_study_changed(
        db,
        tenant_id=study.tenant_id,
        study_id=study.id,
        study_snapshot_id=snapshot.id,
        snapshot_version=version,
        change=StudyChange.CREATED if result is ImportResult.CREATED else StudyChange.NEW_VERSION,
    )
    return ImportOutcome(result, study.id, snapshot.id, version)
