# Validation-only contract (NRC-40): client content in, one combined report out, no generation.

from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from typing import Final, Literal, Self
from uuid import UUID

from pydantic import Field, model_validator

from app.models.enums import Channel, ExecutionState, Language, Outcome, PostFormat, format_spec
from app.models.validation_only import (
    NOTE_MAX_CHARS,
    ComponentKind,
    ComponentStatus,
    CreativeOrigin,
    MediaKind,
    ProposalStatus,
    ProposalTarget,
    VersionChange,
    WorkflowMode,
)
from app.schemas.common import ApiModel, CaptionText, PromptText, RequestModel
from app.schemas.validations import CoverageGap, Finding, RuleResult, RuleResultValue

# How many media items each format takes. A Story image takes one image, like a feed image.
# A carousel format is not in PostFormat yet (NRC-32).
MAX_MEDIA_BY_FORMAT: Final = {
    PostFormat.FEED_IMAGE: 1,
    PostFormat.STORY_IMAGE: 1,
    PostFormat.SHORT_VIDEO: 1,
}
MAX_MEDIA_ITEMS: Final = 10


class ContentStatus(StrEnum):
    """Where the content stands. Separate from a report's execution state, and never approval."""

    NOT_VALIDATED = "NOT_VALIDATED"
    CHECKING = "CHECKING"
    BLOCKED = "BLOCKED"
    # Every mandatory check finished and passed. Approval (NRC-12) is still a separate step.
    READY_FOR_APPROVAL = "READY_FOR_APPROVAL"


class ApprovalStatus(StrEnum):
    # Validation itself never approves. The approval state (NRC-12) is in
    # GET /client-creatives/{id}/approvals (effective), not in this field.
    NOT_REQUESTED = "NOT_REQUESTED"


class ReportBlockerCode(StrEnum):
    """Why a report is not ready for approval. The UI branches on these values."""

    COMPONENT_PENDING = "COMPONENT_PENDING"
    COMPONENT_NOT_AVAILABLE = "COMPONENT_NOT_AVAILABLE"
    EXTRACTION_FAILED = "EXTRACTION_FAILED"
    RULES_MISSING = "RULES_MISSING"
    STUDY_CONTEXT_MISSING = "STUDY_CONTEXT_MISSING"
    # A media item has no storage (S3 object) version: the checked bytes can't be pinned.
    STORAGE_VERSION_MISSING = "STORAGE_VERSION_MISSING"
    OUTCOME_FAIL = "OUTCOME_FAIL"
    OUTCOME_NEEDS_REVIEW = "OUTCOME_NEEDS_REVIEW"


class RepairAction(StrEnum):
    MANUAL_REPLACEMENT = "MANUAL_REPLACEMENT"
    PAID_REGENERATION = "PAID_REGENERATION"


def _no_repeats(media_asset_ids: list[UUID]) -> None:
    if len(set(media_asset_ids)) != len(media_asset_ids):
        raise ValueError("media_asset_ids must not repeat an asset")


class ClientCreativeCreate(RequestModel):
    """Paste a caption, attach NRC-3 uploads (READY, same study), or both. No prompt."""

    study_id: UUID = Field(description="A study you are authorized for.")
    language: Language
    channel: Channel = Field(description="Where the content is meant to run.")
    post_format: PostFormat = Field(
        description="With a video, the stored format follows the video's shape: short_video "
        "when it is 9:16, otherwise feed_image (until feed video formats exist)."
    )
    caption: CaptionText | None = None
    media_asset_ids: list[UUID] = Field(
        default_factory=list,
        max_length=MAX_MEDIA_ITEMS,
        description="Uploaded assets (GET /media, origin uploaded) in display order.",
    )

    @model_validator(mode="after")
    def _has_content(self) -> Self:
        if format_spec(self.channel, self.post_format) is None:
            raise ValueError(
                f"post_format {self.post_format.value!r} is not offered on {self.channel.value!r}"
            )
        if self.caption is None and not self.media_asset_ids:
            raise ValueError("send a caption, media_asset_ids, or both")
        _no_repeats(self.media_asset_ids)
        limit = MAX_MEDIA_BY_FORMAT[self.post_format]
        if len(self.media_asset_ids) > limit:
            raise ValueError(
                f"post_format {self.post_format.value!r} takes at most {limit} media item"
            )
        return self


class ManualReplacement(RequestModel):
    """A new version made by hand: a new caption and/or replacement uploads.

    Omitted fields keep their value; send caption: null to remove the caption.
    """

    caption: CaptionText | None = None
    media_asset_ids: list[UUID] | None = Field(default=None, max_length=MAX_MEDIA_ITEMS)
    note: str | None = Field(default=None, min_length=1, max_length=NOTE_MAX_CHARS)

    @model_validator(mode="after")
    def _has_changes(self) -> Self:
        if not {"caption", "media_asset_ids"} & self.model_fields_set:
            raise ValueError("send caption, media_asset_ids, or both")
        if self.media_asset_ids is not None:
            _no_repeats(self.media_asset_ids)
        elif "media_asset_ids" in self.model_fields_set:
            raise ValueError("media_asset_ids cannot be null; send [] to remove all media")
        return self


class ReportCreate(RequestModel):
    version: int = Field(ge=1, description="The current version; an older one answers 412.")


class CorrectionDecision(RequestModel):
    note: str | None = Field(default=None, min_length=1, max_length=NOTE_MAX_CHARS)


class RegenerationRequestCreate(RequestModel):
    """Explicit opt-in to a paid generation. Validation-only never starts one by itself."""

    confirm: Literal[True] = Field(description="Must be true: you accept the paid operation.")
    accepted_estimate_max_usd: Decimal = Field(
        ge=0,
        max_digits=8,
        decimal_places=2,
        description="The estimate_max_usd you were shown; a changed estimate answers 409.",
    )
    prompt: PromptText = Field(description="What to generate instead of the media item.")
    media_position: int = Field(ge=0, lt=MAX_MEDIA_ITEMS)


_STORAGE_VERSION_DESCRIPTION: Final = (
    "The stored object version (S3 version id) that is pinned. Null when storage kept no "
    "version; such content is never ready for approval (STORAGE_VERSION_MISSING)."
)


class MediaPinRead(ApiModel):
    """Exactly which stored object: the upload, its object version and its bytes."""

    asset_id: UUID
    storage_version_id: str | None = Field(description=_STORAGE_VERSION_DESCRIPTION)
    checksum_sha256: str


class ClientMediaRead(ApiModel):
    position: int
    asset_id: UUID
    kind: MediaKind
    storage_version_id: str | None = Field(description=_STORAGE_VERSION_DESCRIPTION)
    checksum_sha256: str


class ClientCreativeVersionRead(ApiModel):
    """One immutable version. Earlier versions stay readable after a correction."""

    creative_id: UUID
    version: int
    origin: CreativeOrigin
    workflow_mode: WorkflowMode
    change: VersionChange
    parent_version: int | None
    correction_proposal_id: UUID | None
    caption: str | None
    media: list[ClientMediaRead]
    language: Language
    channel: Channel
    post_format: PostFormat
    study_snapshot_version: int | None = Field(
        description="Null when the study has no approved snapshot; study-fact checks then need "
        "review."
    )
    content_sha256: str = Field(
        description="Hash of the caption, each media pin (asset id, storage version, checksum) "
        "and the target."
    )
    created_by: str
    created_at: datetime


class RuleOverride(ApiModel):
    """A component's own rule result that a recorded product decision overrode, kept as evidence.

    The rule's entry in rule_results holds the result after the override; this holds what the
    component itself reported, with its findings, and the decision that allowed the override.
    """

    rule_id: str
    original_result: RuleResultValue
    original_reason: str | None = None
    findings: list[Finding] = Field(
        default_factory=list, description="The component's own findings for this rule."
    )
    decision: str = Field(description="The recorded decision, with a link to where it is kept.")


_OVERRIDES_DESCRIPTION: Final = (
    "Rule results a recorded product decision overrode (the NRC-40 disclosure decision: a "
    "disclosure rule approved for the caption or the image, found elsewhere in the content). "
    "Each keeps the original result, reason and findings; they no longer count in the outcome."
)


class MediaCheck(ApiModel):
    """One media item's own check inside a component: each image of the content, by position."""

    position: int
    asset_id: UUID
    storage_version_id: str | None = Field(description=_STORAGE_VERSION_DESCRIPTION)
    checksum_sha256: str
    status: ComponentStatus
    outcome: Outcome | None = Field(description="Set only when status is COMPLETED.")
    detail: str | None = None
    job_id: UUID | None = Field(
        default=None, description="The NRC-8 image validation job while it runs, or that failed."
    )
    validation_run_id: UUID | None = Field(
        default=None,
        description="The stored NRC-8 image validation run, pinned to this asset, storage version "
        "and checksum. Set when COMPLETED.",
    )
    ocr_engine_version: str | None = Field(
        default=None, description="The engine that read the image's text."
    )
    rule_results: list[RuleResult] = Field(default_factory=list)
    findings: list[Finding] = Field(
        default_factory=list,
        description="Text read from the image is evidence here: offending_excerpt, with "
        "image_region and region_source ocr; a vision finding gets ocr when it quotes words OCR "
        "read, else model_estimate (the model's box, approximate).",
    )
    coverage_gaps: list[CoverageGap] = Field(default_factory=list)
    overrides: list[RuleOverride] = Field(default_factory=list, description=_OVERRIDES_DESCRIPTION)


class ComponentReport(ApiModel):
    component: ComponentKind
    mandatory: bool
    status: ComponentStatus
    outcome: Outcome | None = Field(description="Set only when status is COMPLETED.")
    detail: str | None = Field(description="Why it is not completed, or what it covered.")
    waits_on: str | None = Field(description="Ticket or PR that wires this component, if any.")
    rule_results: list[RuleResult]
    findings: list[Finding]
    coverage_gaps: list[CoverageGap]
    media_checks: list[MediaCheck] = Field(
        default_factory=list,
        description="Per media item results (image: one per image, carousel order). The "
        "component's outcome is the strictest of them.",
    )
    job_id: UUID | None = Field(
        default=None,
        description="Caption: the NRC-7 caption validation job that runs the model check of its "
        "semantic rules, while it runs or once it stopped. Null when no model check was needed. "
        "Cross-media: the NRC-7 cross-media validation job, queued once every text is read; "
        "null while a text is still being read or when it can't be checked by a job.",
    )
    validation_run_id: UUID | None = Field(
        default=None,
        description="Caption: the stored NRC-7 caption validation run it reports. Cross-media: "
        "the stored cross-media validation run. Set when COMPLETED from a worker run.",
    )
    overrides: list[RuleOverride] = Field(default_factory=list, description=_OVERRIDES_DESCRIPTION)


class ReportBlocker(ApiModel):
    code: ReportBlockerCode
    component: ComponentKind | None = None
    message: str


class ValidationReportSummary(ApiModel):
    report_id: UUID
    creative_version: int
    state: ExecutionState = Field(description="Execution of the check, not the content result.")
    outcome: Outcome | None = Field(description="Null while a mandatory component is pending.")
    ready_for_approval: bool = Field(
        description="All mandatory components completed and passed. Not an approval."
    )
    is_current: bool = Field(description="False once a newer version exists.")
    created_at: datetime


class ValidationReportRead(ValidationReportSummary):
    """The combined report. A PASS here is not an approval and allows no publication."""

    creative_id: UUID
    content_sha256: str
    media: list[ClientMediaRead] = Field(
        description="The media pins this report checked; it never applies to other uploads or "
        "object versions, even with identical bytes."
    )
    policy_bundle_version: int | None
    study_snapshot_version: int | None
    components: list[ComponentReport]
    blockers: list[ReportBlocker]
    approval_status: ApprovalStatus = Field(
        description="Validation never approves; approval is a separate person's decision."
    )
    corrections_available: bool = Field(
        description="Whether correction proposals (NRC-11) can be requested."
    )
    created_by: str
    completed_at: datetime | None
    invalidated_at: datetime | None
    invalidation_reason: str | None


class ClientCreativeRead(ApiModel):
    id: UUID
    study_id: UUID
    origin: CreativeOrigin
    workflow_mode: WorkflowMode
    version: int = Field(description='Send as If-Match: "<version>" when changing it.')
    current: ClientCreativeVersionRead
    content_status: ContentStatus
    approval_status: ApprovalStatus = Field(
        description="Always NOT_REQUESTED: read GET /client-creatives/{id}/approvals (effective) "
        "for the approval state of the current version."
    )
    latest_report: ValidationReportSummary | None = Field(
        description="Newest report of the current version."
    )
    created_by: str
    created_at: datetime
    updated_at: datetime


class DiffOp(ApiModel):
    op: Literal["equal", "insert", "delete"]
    text: str


class CorrectionProposalRead(ApiModel):
    proposal_id: UUID
    creative_id: UUID
    base_version: int
    report_id: UUID
    target: ProposalTarget
    media_position: int | None
    media: MediaPinRead | None = Field(
        description="The media item it was made for; accepting needs exactly this pin."
    )
    rule_id: str | None
    reason: str
    original_text: str | None
    proposed_text: str | None
    diff: list[DiffOp] = Field(description="Word-level diff of original_text to proposed_text.")
    automated_edit_supported: bool = Field(
        description="False for picture repairs: accept answers 409 AUTOMATED_EDIT_UNSUPPORTED "
        "with the manual replacement and paid regeneration options."
    )
    source: str
    status: ProposalStatus
    decided_by: str | None
    decided_at: datetime | None
    decision_note: str | None
    result_version: int | None = Field(description="Version created when it was accepted.")
    created_at: datetime


class CorrectionProposalPage(ApiModel):
    items: list[CorrectionProposalRead]
    available: bool = Field(description="False until NRC-11 proposals are wired.")
    unavailable_reason: str | None
    next_cursor: datetime | None = Field(
        default=None, description="Pass as cursor for the next (older) page."
    )


class CorrectionAccepted(ApiModel):
    proposal: CorrectionProposalRead
    creative: ClientCreativeRead
    report: ValidationReportRead = Field(description="Revalidation of the new version's content.")


class RegenerationEstimate(ApiModel):
    """What a paid regeneration may cost. Shown before any opt-in; no provider was called."""

    provider: str
    estimate_max_usd: Decimal = Field(description="Upper bound per image (the configured cap).")
    requires_confirmation: Literal[True]
    available: bool = Field(description="False until the generation handoff is wired.")
    unavailable_reason: str | None


class RegenerationAccepted(ApiModel):
    creative_id: UUID
    creative_version: int
    handoff_ref: str = Field(description="Reference of the started generation, for polling.")
    accepted_estimate_max_usd: Decimal
