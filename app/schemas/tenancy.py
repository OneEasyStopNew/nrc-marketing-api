# Schemas for the current user and the tenant context.

import hashlib
import unicodedata
from collections.abc import Mapping
from datetime import datetime
from typing import Annotated, Final, Self
from uuid import UUID

from pydantic import AwareDatetime, Field, model_validator

from app.auth.access import Capability, Role
from app.models.enums import (
    BriefField,
    CallToAction,
    Channel,
    Language,
    MediaKind,
    OptionalStudyFact,
    PostFormat,
    RecruitmentStatus,
    TitleSource,
)
from app.schemas.common import ApiModel
from app.schemas.policies import PolicySummary

ONE_PERSON_MODE_DESCRIPTION: Final = (
    "The tenant lets one login holding every capability approve and activate its own work "
    "(NRC-65). Off unless an operator turned it on."
)
ACTS_ALONE_DESCRIPTION: Final = (
    "One-person mode is on and this login holds every capability: it may approve its own post, "
    "activate or resume its own ads, approve its own budget change and approve and activate "
    "its own rule bundle. False means a second person is needed as before."
)


class TenantMembershipRead(ApiModel):
    tenant_id: UUID
    tenant_name: str
    roles: list[Role]
    capabilities: list[Capability]
    one_person_mode: bool = Field(description=ONE_PERSON_MODE_DESCRIPTION)
    acts_alone: bool = Field(description=ACTS_ALONE_DESCRIPTION)


class MeRead(ApiModel):
    sub: str
    username: str
    memberships: list[TenantMembershipRead]


# A wording's id within its study, the same across snapshots.
WORDING_KEY_PATTERN: Final = r"^[a-z0-9][a-z0-9-]{0,49}$"
TEXT_SHA256_PATTERN: Final = r"^[0-9a-f]{64}$"
# Bounds on the IRB name lists a snapshot carries (NRC-67), so one snapshot can't make every
# validation scan an unbounded list.
MAX_IRB_TERMS: Final = 50
MAX_IRB_TERM_CHARS: Final = 200


def wording_sha256(text: str) -> str:
    # SHA-256 of the text's NFC form in UTF-8, lowercase hex: what a policy check pins.
    return hashlib.sha256(unicodedata.normalize("NFC", text).encode()).hexdigest()


class ApprovedWording(ApiModel):
    """One approved claim or required disclosure, with the approval it carries."""

    key: str = Field(
        pattern=WORDING_KEY_PATTERN, description="Stays the same for this wording across snapshots."
    )
    text: str
    language: Language
    version: int = Field(ge=1, description="Goes up each time the text under this key changes.")
    text_sha256: str = Field(pattern=TEXT_SHA256_PATTERN, description="See wording_sha256.")
    approved_by: str = Field(min_length=1)
    approved_at: AwareDatetime

    @model_validator(mode="after")
    def _hash_matches_text(self) -> Self:
        if self.text_sha256 != wording_sha256(self.text):
            raise ValueError(f"text_sha256 does not match the text of {self.key!r}")
        return self

    @classmethod
    def approve(
        cls,
        key: str,
        text: str,
        language: Language,
        *,
        approved_by: str,
        approved_at: datetime,
        version: int = 1,
    ) -> Self:
        return cls(
            key=key,
            text=text,
            language=language,
            version=version,
            text_sha256=wording_sha256(text),
            approved_by=approved_by,
            approved_at=approved_at,
        )


CONFIRMED_NONE_DESCRIPTION: Final = (
    "The optional facts the source confirmed the study does not have: contact_url, "
    "compensation_statement, required_disclosures, min_age, max_age. Each of those is known "
    "(it has a value), confirmed none (empty and listed here) or unknown (empty and not listed; "
    "never filled in). A listed fact must be empty. Snapshots stored before this field existed "
    "list none, so their empty optional facts read as unknown."
)


def unknown_facts(facts: Mapping[str, object]) -> list[OptionalStudyFact]:
    # The optional facts that are empty without being confirmed none. 0 is a known age.
    confirmed = facts.get("confirmed_none")
    listed = confirmed if isinstance(confirmed, list) else []
    return [
        fact
        for fact in OptionalStudyFact
        if fact not in listed and facts.get(fact.value) in (None, [])
    ]


class StudyFacts(ApiModel):
    """Approved, marketing-safe facts. Validation and generation may only rely on these.

    approved_claims and required_disclosures are the plain texts; the *_records lists hold the
    same texts, in the same order, each with its approval (key, version, hash, who and when).
    """

    condition: str
    eligibility_summary: str
    min_age: int | None = Field(default=None, ge=0, le=120)
    max_age: int | None = Field(default=None, ge=0, le=120)
    sites: list[str]
    approved_claims: list[str]
    required_disclosures: list[str]
    approved_claim_records: list[ApprovedWording]
    required_disclosure_records: list[ApprovedWording]
    compensation_statement: str | None = None
    contact_url: str | None = None
    protocol_number: str | None = Field(
        default=None, description="The sponsor's protocol number, as the source gives it."
    )
    # IRB flag (NRC-67). A post that names the sponsor or one of irb_terms (the study's own
    # investigational product or laboratory) gets a "Needs IRB" flag; irb_review_every_post
    # flags every post of the study. The flag never blocks. Absent in older snapshots.
    sponsor: str | None = Field(
        default=None,
        max_length=MAX_IRB_TERM_CHARS,
        description="The study's sponsor, as the source gives it.",
    )
    irb_terms: list[Annotated[str, Field(max_length=MAX_IRB_TERM_CHARS)]] = Field(
        default_factory=list,
        max_length=MAX_IRB_TERMS,
        description="Names of the study's own product or laboratory that need IRB review.",
    )
    irb_review_every_post: bool = Field(
        default=False, description="The sponsor wants IRB review of every post of this study."
    )
    confirmed_none: list[OptionalStudyFact] = Field(
        default_factory=list, description=CONFIRMED_NONE_DESCRIPTION
    )

    def unknown_facts(self) -> list[OptionalStudyFact]:
        return unknown_facts(self.model_dump())

    @model_validator(mode="after")
    def _records_match_texts(self) -> Self:
        for name, texts, records in (
            ("approved_claim_records", self.approved_claims, self.approved_claim_records),
            (
                "required_disclosure_records",
                self.required_disclosures,
                self.required_disclosure_records,
            ),
        ):
            if [record.text for record in records] != texts:
                raise ValueError(f"{name} must hold the same texts, in the same order")
            keys = [record.key for record in records]
            if len(set(keys)) != len(keys):
                raise ValueError(f"{name} has a key more than once")
        return self


class StudySnapshotRead(ApiModel):
    study_id: UUID
    study_title: str = Field(
        description="The title approved with this snapshot. A later rename does not change it."
    )
    study_title_source: TitleSource = Field(
        description="source: the title came with this snapshot from its source. inferred: the "
        "snapshot was stored before titles were kept per snapshot, so study_title is the study's "
        "title when that change was made, not necessarily the one approved with this version. "
        "Show inferred titles as such."
    )
    study_external_ref: str | None
    snapshot_id: UUID
    version: int
    recruitment_status: RecruitmentStatus = Field(
        description="The source's explicit decision. closed wins over the recruitment dates."
    )
    recruitment_starts_at: datetime | None = Field(
        description="Approved start of recruitment, from the source. Null when the source gave "
        "none: unknown, never filled in. The window is half-open, so recruiting starts at this "
        "instant."
    )
    recruitment_ends_at: datetime | None = Field(
        description="Approved end of recruitment, from the source; always after "
        "recruitment_starts_at. Null when the source gave none (open-ended or unknown). "
        "Recruitment has ended at this instant."
    )
    language: Language
    facts: StudyFacts
    source_ref: str
    approved_by: str
    approved_at: datetime
    is_synthetic: bool = Field(description="True for development fixtures, never real studies.")


class PostFormatOption(ApiModel):
    channel: Channel
    post_format: PostFormat
    has_image: bool = Field(
        description="False for a text post (the caption is the whole post, so the image fields "
        "below are null) and for a video format (media_kind says video; no image is generated)."
    )
    aspect_ratio: str | None
    width_px: int | None
    height_px: int | None
    link_fields: list[BriefField] = Field(
        description="A post with a link fills all of these, or none. Not enforced on save; "
        "missing ones show in the creative's brief_issues."
    )
    refused_fields: list[BriefField] = Field(
        description="Brief fields this channel has no place for; saving one is refused "
        "(422, type not_on_channel). Instagram posts carry no link."
    )
    mime_type: str | None = Field(
        description="Image formats: the type generated images are stored as (image/png, or "
        "image/jpeg on Instagram, which takes JPEG only). Video formats: the type the uploaded "
        "video must be (video/mp4). Null for a text post."
    )
    media_kind: MediaKind | None = Field(
        description="image: the version's image is generated or attached. video: the version "
        "takes an uploaded video and is never generated. Null for a text post."
    )
    min_duration_seconds: int | None = Field(
        description="Video formats: the shortest video the channel takes. Null otherwise."
    )
    max_duration_seconds: int | None = Field(
        description="Video formats: the longest video the channel takes; uploads have their own "
        "limit too (GET /assets/upload-limits). Null otherwise."
    )


class ContextRead(ApiModel):
    tenant_id: UUID
    tenant_name: str
    roles: list[Role]
    capabilities: list[Capability]
    one_person_mode: bool = Field(description=ONE_PERSON_MODE_DESCRIPTION)
    acts_alone: bool = Field(description=ACTS_ALONE_DESCRIPTION)
    studies: list[StudySnapshotRead]
    languages: list[Language]
    post_formats: list[PostFormatOption]
    call_to_actions: list[CallToAction]
    active_policy: PolicySummary | None = Field(description="Null until a policy is loaded.")
