# Schemas for the current user and the tenant context.

from datetime import datetime
from uuid import UUID

from pydantic import Field

from app.auth.access import Capability, Role
from app.models.enums import (
    BriefField,
    CallToAction,
    Channel,
    Language,
    PostFormat,
    RecruitmentStatus,
    TitleSource,
)
from app.schemas.common import ApiModel
from app.schemas.policies import PolicySummary


class TenantMembershipRead(ApiModel):
    tenant_id: UUID
    tenant_name: str
    roles: list[Role]
    capabilities: list[Capability]


class MeRead(ApiModel):
    sub: str
    username: str
    memberships: list[TenantMembershipRead]


class StudyFacts(ApiModel):
    """Approved, marketing-safe facts. Validation and generation may only rely on these."""

    condition: str
    eligibility_summary: str
    min_age: int | None = Field(default=None, ge=0, le=120)
    max_age: int | None = Field(default=None, ge=0, le=120)
    sites: list[str]
    approved_claims: list[str]
    required_disclosures: list[str]
    compensation_statement: str | None = None
    contact_url: str | None = None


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
    aspect_ratio: str
    width_px: int
    height_px: int
    link_fields: list[BriefField] = Field(
        description="A post with a link fills all of these, or none. Not enforced on save; "
        "missing ones show in the creative's brief_issues."
    )


class ContextRead(ApiModel):
    tenant_id: UUID
    tenant_name: str
    roles: list[Role]
    capabilities: list[Capability]
    studies: list[StudySnapshotRead]
    languages: list[Language]
    post_formats: list[PostFormatOption]
    call_to_actions: list[CallToAction]
    active_policy: PolicySummary | None = Field(description="Null until a policy is loaded.")
