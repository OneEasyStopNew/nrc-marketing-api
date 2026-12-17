# Approval contract (NRC-12): the manifest a reviewer approves, decisions and their freshness.

import re
from datetime import date, datetime
from enum import StrEnum
from typing import Annotated, Final, Literal, Self
from uuid import UUID

from pydantic import AfterValidator, BeforeValidator, Field, model_validator

from app.models.enums import (
    ApprovalDecision,
    Channel,
    CreativeKind,
    ExecutionState,
    IdentifiablePerson,
    InvalidationSource,
    Language,
    Outcome,
    PostFormat,
    StaleReason,
    ValidationInputKind,
)
from app.models.policy_graph import RULE_ID_PATTERN
from app.schemas.common import ApiModel, RequestModel, ReviewText, optional_text
from app.schemas.validations import CoverageGapCode, IrbFlag, RuleResultValue

MANIFEST_SCHEMA: Final = "approval-manifest-v1"
# A validation-only creative's manifest (NRC-40): its evidence is the version's validation report.
CLIENT_MANIFEST_SCHEMA: Final = "approval-manifest-client-v1"
# NRC-68: only a manifest covering more than one account uses v2, so every single-account
# manifest (and every hash already recorded) stays exactly as it was.
MULTI_ACCOUNT_MANIFEST_SCHEMA: Final = "approval-manifest-v2"
MAX_APPROVAL_ACCOUNTS: Final = 10
PERMISSION_POLICY: Final = "approval-permissions-v1"
# An adjudication must say why the reviewer accepts the item, not just "ok".
MIN_ADJUDICATION_REASON_CHARS: Final = 20
# A rejection or change request tells the creator what to fix.
MIN_DECISION_REASON_CHARS: Final = 10
MAX_ADJUDICATIONS: Final = 100
SHA256_PATTERN: Final = r"^[0-9a-f]{64}$"
# A coverage gap's id within its run: its code and its place in the run's coverage_gaps.
GAP_ID_PATTERN: Final = r"^[A-Z][A-Z0-9_]{0,63}:[0-9]{1,4}$"
# IRB approval details of an ad: free text, no format check on the reference.
MAX_IRB_REFERENCE_CHARS: Final = 200
MAX_IRB_BOARD_NAME_CHARS: Final = 200
MAX_IRB_NOTE_CHARS: Final = 2000
_ISO_DATE: Final = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", re.ASCII)


# ---- The manifest: everything an approval is bound to. Hashed as canonical JSON.


class ManifestCreative(ApiModel):
    creative_id: UUID
    version: int
    authors: list[str] = Field(
        description="Everyone who wrote a version up to this one or generated its image."
    )


class ManifestContent(ApiModel):
    prompt: str | None = Field(
        description="The generation prompt; null for a validation-only "
        "creative (nothing is generated)."
    )
    caption: str | None
    language: Language
    script: str | None = Field(
        description="The version's video script (video formats, NRC-9); null for images and for "
        "a video without one."
    )


class ManifestAccount(ApiModel):
    """One channel account a multi-account approval covers (approval-manifest-v2 only)."""

    channel_account_id: UUID
    channel: Channel = Field(
        description="The account's network. An Instagram image draft may also cover Facebook "
        "Pages; a Facebook draft never covers Instagram accounts. Text and feed image drafts "
        "may also cover Threads, LinkedIn and X accounts where the network takes the image, "
        "and an image list Threads and LinkedIn accounts where their multi-image rule takes it."
    )


def _absent(value: object) -> bool:
    return value is None


class ManifestPlacement(ApiModel):
    """Where the post appears and who sees it. An approval covers this placement only."""

    channel: Channel = Field(description="The network the draft was made and checked for.")
    post_format: PostFormat
    channel_account_id: UUID | None = Field(
        description="The account the post goes to, as chosen by the reviewer. Required to "
        "approve; null in a manifest asked for without one, and null in approval-manifest-v2 "
        "(see channel_accounts)."
    )
    channel_accounts: list[ManifestAccount] | None = Field(
        default=None,
        exclude_if=_absent,
        min_length=1,
        max_length=MAX_APPROVAL_ACCOUNTS,
        description="approval-manifest-v2 only: every account the approval covers, in the "
        "order the reviewer chose them; two or more, or one on another network than the "
        "draft's. Absent (not null) from a manifest for one account on the draft's network, so "
        "its canonical JSON and hash stay as in v1.",
    )

    @property
    def account_ids(self) -> list[UUID]:
        # Every covered account in order, from whichever field this manifest version uses.
        if self.channel_accounts is not None:
            return [account.channel_account_id for account in self.channel_accounts]
        return [] if self.channel_account_id is None else [self.channel_account_id]

    audience: str | None = Field(description="The version's audience (NRC-2 brief).")
    site: str | None = Field(description="The version's study site (NRC-2 brief).")
    destination_url: str | None = Field(
        description="The version's link (NRC-2 brief). A dispatch must post exactly this link; "
        "Facebook publishing (NRC-14) posts no link yet, so a version with one cannot be "
        "published (APPROVAL_PLACEMENT_MISMATCH)."
    )


class ManifestAsset(ApiModel):
    asset_id: UUID
    checksum_sha256: str
    s3_version_id: str | None
    mime_type: str
    size_bytes: int
    width_px: int
    height_px: int
    # Left out (not null) for images, so an image manifest and its hash stay as they were.
    duration_ms: int | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="Videos only (NRC-9): the inspected duration in milliseconds.",
    )


class ManifestStudy(ApiModel):
    study_id: UUID
    snapshot_id: UUID | None = Field(
        description="The approved snapshot the version was written against. Null only for a "
        "validation-only version made while the study had none (it can't be approved)."
    )
    snapshot_version: int | None


class ManifestPolicy(ApiModel):
    policy_bundle_id: UUID
    version: int


class ManifestValidationRun(ApiModel):
    input_kind: ValidationInputKind
    validation_run_id: UUID
    outcome: Outcome | None
    input_hash: str
    policy_bundle_version: int
    asset_id: UUID | None = Field(
        default=None,
        exclude_if=_absent,
        description="NRC-32, image runs of a manifest with assets only: the image this run "
        "checked. Absent (not null) otherwise, so single-image manifests hash as before.",
    )


class ManifestValidationReport(ApiModel):
    """The validation report a validation-only version is approved on (NRC-40): the newest valid
    report of the version that checked exactly what the version holds (content hash and pins)."""

    report_id: UUID
    content_sha256: str
    state: ExecutionState
    outcome: Outcome | None
    ready_for_approval: bool
    policy_bundle_id: UUID | None
    policy_bundle_version: int | None
    study_snapshot_version: int | None
    validation_run_ids: list[UUID] = Field(
        description="The stored NRC-7 caption, NRC-8 image and NRC-9 video runs the report used, "
        "sorted. The cross-media run is not listed: it has no IRB flag of its own."
    )


class ManifestMediaAuthorization(ApiModel):
    upload_id: UUID
    identifiable_person: IdentifiablePerson
    usage_authorization_ref: str | None
    permitted_channels: list[str]
    authorization_expires_at: datetime | None


class ApprovalManifest(ApiModel):
    """What a reviewer approves. Its SHA-256 over canonical JSON is the approval's binding."""

    manifest_schema: Literal[
        "approval-manifest-v1", "approval-manifest-v2", "approval-manifest-client-v1"
    ] = Field(
        default=MANIFEST_SCHEMA,
        description="approval-manifest-v1 for one account (or none yet); approval-manifest-v2 "
        "only when it covers two or more accounts (placement.channel_accounts); "
        "approval-manifest-client-v1 for a validation-only creative (NRC-40, one account).",
    )
    creative: ManifestCreative
    content: ManifestContent
    placement: ManifestPlacement
    asset: ManifestAsset | None = Field(
        description="The version's image, or for a video format its uploaded video "
        "(video_asset_id); null when none yet. With assets, the first of them."
    )
    assets: list[ManifestAsset] | None = Field(
        default=None,
        exclude_if=_absent,
        min_length=2,
        description="NRC-32: the images of a carousel or multi-photo post in the order they are "
        "shown (PUT /creatives/{id}/media-items). A dispatch must publish exactly these, in this "
        "order. Absent (not null) for a single-image post, so its canonical JSON and hash stay "
        "as before.",
    )
    study: ManifestStudy
    policy: ManifestPolicy | None = Field(description="The active policy; null when none.")
    validation_runs: list[ManifestValidationRun] = Field(
        description="Latest stored run per required input kind (brief, caption text, and the "
        "image, or the video for a video format: the video run is the reference to the NRC-9 "
        "validation that cleared asset). With assets, one image run per image, in the images' "
        "order, each naming its asset_id."
    )
    media_authorizations: list[ManifestMediaAuthorization] = Field(
        description="Usage authorizations of uploaded media in the version: the upload behind "
        "an attached image (POST /creatives/{id}/media), behind each image of assets, or each "
        "upload of a validation-only version. Empty for a generated image."
    )
    # Left out of the JSON (and so of the hash) when null, so every v1 manifest keeps its hash.
    validation_report: ManifestValidationReport | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="approval-manifest-client-v1 only: the report the version is approved on "
        "(null while it has none). Absent from approval-manifest-v1.",
    )


# ---- What blocks an approval, and what a reviewer must adjudicate.


class BlockerCode(StrEnum):
    NOT_CURRENT_VERSION = "NOT_CURRENT_VERSION"
    STUDY_CLOSED = "STUDY_CLOSED"
    STUDY_CHANGED = "STUDY_CHANGED"
    NO_ACTIVE_POLICY = "NO_ACTIVE_POLICY"
    VALIDATION_MISSING = "VALIDATION_MISSING"
    # Checked against another policy version or a different text.
    VALIDATION_STALE = "VALIDATION_STALE"
    VALIDATION_FAILED = "VALIDATION_FAILED"
    # A mandatory rule could not be assessed. Not adjudicable: the evidence is missing.
    RULE_UNABLE_TO_ASSESS = "RULE_UNABLE_TO_ASSESS"
    # The run needs review but names nothing a reviewer may resolve.
    VALIDATION_UNRESOLVED = "VALIDATION_UNRESOLVED"
    # The run has a coverage gap no rule result covers (no policy context, no rules selected, a
    # simulated model check). Not adjudicable: the evidence is missing. The one exception is a gap
    # that asks a person to look at the image (LOW_OCR_CONFIDENCE): it is listed in
    # gap_acknowledgements_required instead.
    VALIDATION_INCOMPLETE = "VALIDATION_INCOMPLETE"
    IMAGE_MISSING = "IMAGE_MISSING"
    # A text post (post_format "text") with no caption: the caption is the whole post.
    CAPTION_MISSING = "CAPTION_MISSING"
    # No stored image validation for this exact image under the active policy.
    IMAGE_NOT_VALIDATED = "IMAGE_NOT_VALIDATED"
    # A video format (NRC-9) whose version names no uploaded video.
    VIDEO_MISSING = "VIDEO_MISSING"
    # No stored video validation for this exact video under the active policy.
    VIDEO_NOT_VALIDATED = "VIDEO_NOT_VALIDATED"
    MEDIA_AUTHORIZATION_MISSING = "MEDIA_AUTHORIZATION_MISSING"
    MEDIA_AUTHORIZATION_EXPIRED = "MEDIA_AUTHORIZATION_EXPIRED"
    MEDIA_CHANNEL_NOT_PERMITTED = "MEDIA_CHANNEL_NOT_PERMITTED"
    # No channel account chosen: an approval must say where the post goes.
    PLACEMENT_MISSING = "PLACEMENT_MISSING"
    # NRC-68: the draft's format can't go to this account (a Facebook draft to an Instagram
    # account). channel_account_id names the account; drop it or make a draft for its network.
    ACCOUNT_FORMAT_NOT_SUPPORTED = "ACCOUNT_FORMAT_NOT_SUPPORTED"
    # NRC-68: the active policy has a rule for a network the draft was not checked against
    # (rule_id, channel_account_id). Drop the account or validate a draft for that network.
    CHANNEL_RULES_NOT_CHECKED = "CHANNEL_RULES_NOT_CHECKED"
    # NRC-34/36/71: the caption is over the limit of this account's network, counted as it
    # counts (X weighted 280, Threads 500). channel_account_id names the account.
    CAPTION_TOO_LONG = "CAPTION_TOO_LONG"
    # NRC-32: the network takes no multi-image post of this many images (or of this image type:
    # asset_id, position). NRC-34/36: also per covered Threads or LinkedIn account
    # (channel_account_id), from that network's own rule.
    MEDIA_ITEMS_NOT_SUPPORTED = "MEDIA_ITEMS_NOT_SUPPORTED"
    # NRC-32: an image of the list was removed from the library (asset_id, position), the code
    # a single archived image gets as an error (409 ASSET_ARCHIVED).
    ASSET_ARCHIVED = "ASSET_ARCHIVED"


class ApprovalBlocker(ApiModel):
    code: BlockerCode
    message: str
    input_kind: ValidationInputKind | None = None
    validation_run_id: UUID | None = None
    rule_id: str | None = None
    channel_account_id: UUID | None = Field(
        default=None,
        description="The account this blocker is about (ACCOUNT_FORMAT_NOT_SUPPORTED, "
        "CHANNEL_RULES_NOT_CHECKED, CAPTION_TOO_LONG, MEDIA_ITEMS_NOT_SUPPORTED); null when it "
        "concerns the draft itself.",
    )
    asset_id: UUID | None = Field(
        default=None,
        exclude_if=_absent,
        description="NRC-32: the image of a multi-image manifest this blocker is about (for "
        "example IMAGE_NOT_VALIDATED); absent otherwise.",
    )
    position: int | None = Field(
        default=None,
        exclude_if=_absent,
        description="That image's place in assets, from 0; absent with asset_id.",
    )


class RequiredAdjudication(ApiModel):
    """A rule result a reviewer must explicitly accept, with a reason, to approve."""

    validation_run_id: UUID
    input_kind: ValidationInputKind
    rule_id: str
    rule_version: int
    mandatory: bool
    result: RuleResultValue


class RequiredGapAcknowledgement(ApiModel):
    """A coverage gap a reviewer must explicitly acknowledge, with a note, to approve: the gap asks
    a person to look at the image (code LOW_OCR_CONFIDENCE)."""

    validation_run_id: UUID
    input_kind: ValidationInputKind
    gap_id: str = Field(description="Send it back with validation_run_id to acknowledge the gap.")
    code: CoverageGapCode
    reason: str = Field(description="The gap's text, as the validation run stored it.")


class ReviewIrbFlag(ApiModel):
    input_kind: ValidationInputKind
    validation_run_id: UUID
    irb_flag: IrbFlag | None = Field(
        description="The run's flag; null for a run stored before the flag existed."
    )


class ApprovalManifestRead(ApiModel):
    creative_kind: CreativeKind = Field(
        default=CreativeKind.CREATIVE, description="Which creative creative_id names."
    )
    creative_id: UUID
    creative_version: int
    manifest: ApprovalManifest
    manifest_sha256: str = Field(description="Send this back in POST /approvals.")
    approvable: bool = Field(
        description="No blockers. Every adjudications_required and "
        "gap_acknowledgements_required item must still be answered."
    )
    blockers: list[ApprovalBlocker]
    adjudications_required: list[RequiredAdjudication]
    gap_acknowledgements_required: list[RequiredGapAcknowledgement] = Field(
        description="Coverage gaps the approver must acknowledge after looking at the image."
    )
    # Outside the manifest on purpose: the hash binds an approval to the manifest, and a notice
    # that never blocks must not make an existing approval stale (NRC-67).
    irb_needed: bool | None = Field(
        default=None,
        description='"Needs IRB" (NRC-67): true when any required run carries the flag. A notice '
        "beside approvable: it never blocks, adds no adjudication and is not part of the "
        "manifest hash. Null when no required run has been checked for it.",
    )
    irb_suspected: bool = Field(
        default=False,
        description='"Check IRB": true when the model suggests a name on no list in any required '
        "run (see irb_flags[].irb_flag.suspected). A suggestion for the reviewer: it never blocks "
        "and never sets irb_needed.",
    )
    irb_flags: list[ReviewIrbFlag] = Field(
        default_factory=list,
        description="The flag of each required run, with the words found, for the review screen.",
    )
    latest_sequence: int = Field(
        description="Sequence of the latest decision on the creative (0: none). Send it as "
        "expected_sequence."
    )


# ---- Decisions.


class AdjudicationCreate(RequestModel):
    validation_run_id: UUID
    rule_id: str = Field(pattern=RULE_ID_PATTERN)
    reason: ReviewText = Field(
        description=f"Why the reviewer accepts it; at least {MIN_ADJUDICATION_REASON_CHARS} "
        "characters."
    )
    evidence: ReviewText | None = Field(
        default=None, description="Reference to what the reviewer checked (document, page)."
    )

    @model_validator(mode="after")
    def _reason_says_something(self) -> Self:
        if len(self.reason.strip()) < MIN_ADJUDICATION_REASON_CHARS:
            raise ValueError(
                f"reason must have at least {MIN_ADJUDICATION_REASON_CHARS} characters"
            )
        return self


class GapAcknowledgementCreate(RequestModel):
    validation_run_id: UUID
    gap_id: str = Field(pattern=GAP_ID_PATTERN)
    note: ReviewText = Field(
        description=f"What the reviewer checked in the image; at least "
        f"{MIN_ADJUDICATION_REASON_CHARS} characters."
    )

    @model_validator(mode="after")
    def _note_says_something(self) -> Self:
        if len(self.note.strip()) < MIN_ADJUDICATION_REASON_CHARS:
            raise ValueError(f"note must have at least {MIN_ADJUDICATION_REASON_CHARS} characters")
        return self


def _calendar_date(value: object) -> object:
    # Only YYYY-MM-DD: the lax date type would also take timestamps and date-times.
    if isinstance(value, str) and _ISO_DATE.fullmatch(value):
        return value
    if isinstance(value, date) and not isinstance(value, datetime):
        return value
    raise ValueError("must be a calendar date as YYYY-MM-DD")


# Trimmed; blank becomes null. The raw length bound is checked again after trimming.
IrbReferenceText = Annotated[
    str | None,
    Field(max_length=MAX_IRB_REFERENCE_CHARS),
    AfterValidator(optional_text(MAX_IRB_REFERENCE_CHARS, multiline=False)),
]
IrbBoardNameText = Annotated[
    str | None,
    Field(max_length=MAX_IRB_BOARD_NAME_CHARS),
    AfterValidator(optional_text(MAX_IRB_BOARD_NAME_CHARS, multiline=False)),
]
IrbNoteText = Annotated[
    str | None,
    Field(max_length=MAX_IRB_NOTE_CHARS),
    AfterValidator(optional_text(MAX_IRB_NOTE_CHARS, multiline=True)),
]
IrbDate = Annotated[date, BeforeValidator(_calendar_date)]


class IrbApprovalCreate(RequestModel):
    """The IRB approval of an ad, as the reviewer records it. Every field is optional.

    Text is trimmed and a blank value is stored as null. The details are stored on the approval
    only: they are not part of the manifest or its hash and never block the approval.
    """

    reference: IrbReferenceText = Field(
        default=None,
        description="The IRB's approval or protocol reference, one line, any format.",
    )
    board_name: IrbBoardNameText = Field(
        default=None, description="The board that approved the ad, one line."
    )
    approval_date: IrbDate | None = Field(
        default=None,
        description="When the IRB approved the ad, YYYY-MM-DD. On or before the review date: "
        "the UTC date the decision is recorded (422 VALIDATION_FAILED otherwise).",
    )
    note: IrbNoteText = Field(default=None, description="Anything else worth recording.")


class ApprovalCreate(RequestModel):
    creative_kind: CreativeKind = Field(
        default=CreativeKind.CREATIVE,
        description="client_creative: creative_id is a validation-only creative "
        "(/client-creatives, NRC-40), approved on its validation report.",
    )
    creative_id: UUID
    creative_version: int = Field(ge=1)
    manifest_sha256: str = Field(pattern=SHA256_PATTERN)
    channel_account_id: UUID | None = Field(
        default=None,
        description="The channel account the reviewer approves the post for: the same one the "
        "manifest was loaded with. Required for APPROVE, unless channel_account_ids is sent.",
    )
    # Left out of the dump when not sent, so idempotency fingerprints of single-account
    # requests recorded before NRC-68 still match.
    channel_account_ids: list[UUID] | None = Field(
        default=None,
        exclude_if=_absent,
        min_length=1,
        max_length=MAX_APPROVAL_ACCOUNTS,
        description="NRC-68, instead of channel_account_id: every account the approval covers, "
        "the same list, in the same order, the manifest was loaded with. One id is the same as "
        "channel_account_id. Never both. A client_creative approval takes one account only.",
    )
    decision: ApprovalDecision
    reason: ReviewText | None = Field(
        default=None,
        description=f"Required for REJECT and REQUEST_CHANGES (at least "
        f"{MIN_DECISION_REASON_CHARS} characters).",
    )
    adjudications: list[AdjudicationCreate] = Field(
        default_factory=list,
        max_length=MAX_ADJUDICATIONS,
        description="APPROVE only: one per adjudications_required item.",
    )
    gap_acknowledgements: list[GapAcknowledgementCreate] = Field(
        default_factory=list,
        max_length=MAX_ADJUDICATIONS,
        description="APPROVE only: one per gap_acknowledgements_required item.",
    )
    expected_sequence: int = Field(
        ge=0, description="latest_sequence from the manifest the reviewer looked at."
    )
    post_for_ad: bool = Field(
        default=False,
        strict=True,
        description="The reviewer's answer to 'Post for ad?'. APPROVE only. Stored with "
        "the decision; not part of the manifest or its hash, and never blocks the approval.",
    )
    irb: IrbApprovalCreate | None = Field(
        default=None,
        description="Optional IRB approval of the ad. Only with post_for_ad true.",
    )

    @model_validator(mode="after")
    def _one_account_field(self) -> Self:
        if self.channel_account_id is not None and self.channel_account_ids is not None:
            raise ValueError("send channel_account_id or channel_account_ids, not both")
        ids = self.channel_account_ids
        if ids is not None and len(set(ids)) != len(ids):
            raise ValueError("channel_account_ids must not repeat an account")
        # A client manifest (approval-manifest-client-v1) has no multi-account version.
        if self.creative_kind is CreativeKind.CLIENT_CREATIVE and len(self.account_ids) > 1:
            raise ValueError("a client_creative approval covers one channel account")
        return self

    @property
    def account_ids(self) -> tuple[UUID, ...]:
        # Whichever account field was sent, as one ordered tuple (empty when neither).
        if self.channel_account_ids is not None:
            return tuple(self.channel_account_ids)
        return () if self.channel_account_id is None else (self.channel_account_id,)

    @model_validator(mode="after")
    def _fields_match_decision(self) -> Self:
        if self.irb is not None and not self.post_for_ad:
            raise ValueError("irb is only allowed with post_for_ad true")
        if self.post_for_ad and self.decision is not ApprovalDecision.APPROVE:
            raise ValueError("post_for_ad is only allowed with APPROVE")
        if self.decision is ApprovalDecision.APPROVE:
            pairs = [(item.validation_run_id, item.rule_id) for item in self.adjudications]
            if len(pairs) != len(set(pairs)):
                raise ValueError("each rule of a run may be adjudicated once")
            gaps = [(item.validation_run_id, item.gap_id) for item in self.gap_acknowledgements]
            if len(gaps) != len(set(gaps)):
                raise ValueError("each gap of a run may be acknowledged once")
            return self
        if self.adjudications or self.gap_acknowledgements:
            raise ValueError("adjudications and gap_acknowledgements are only allowed with APPROVE")
        if self.reason is None or len(self.reason.strip()) < MIN_DECISION_REASON_CHARS:
            raise ValueError(
                f"reason of at least {MIN_DECISION_REASON_CHARS} characters is required for "
                f"{self.decision.value}"
            )
        return self


class Adjudication(ApiModel):
    validation_run_id: UUID
    input_kind: ValidationInputKind
    rule_id: str
    rule_version: int
    result: RuleResultValue
    reason: str
    evidence: str | None


class GapAcknowledgement(ApiModel):
    """A coverage gap the approver acknowledged: who, when, and what they checked."""

    validation_run_id: UUID
    input_kind: ValidationInputKind
    gap_id: str
    code: CoverageGapCode
    reason: str = Field(description="The gap's text, as the validation run stored it.")
    note: str
    acknowledged_by: str = Field(description="The approver's subject.")
    acknowledged_at: datetime


class PermissionPolicy(ApiModel):
    """The permission rules applied to a decision, stored with it."""

    policy: Literal["approval-permissions-v1"] = PERMISSION_POLICY
    capability: str
    approver_roles: list[str]
    separation_required: bool = Field(description="Authors of the content may not approve it.")
    validity_days: int
    # Defaults keep decisions stored before NRC-65 readable.
    one_person_mode: bool = Field(
        default=False,
        description="The approver acted alone in one-person mode (NRC-65), so separation was "
        "not required of them.",
    )
    self_approved: bool = Field(
        default=False,
        description="APPROVE by one of the content's authors: only possible in one-person mode, "
        "or where separation is switched off (local and demo).",
    )


class ApprovalInvalidationRead(ApiModel):
    reason: StaleReason
    source: InvalidationSource
    details: dict[str, object]
    detected_at: datetime


class IrbApproval(ApiModel):
    """IRB approval details recorded with an approval marked for ad; null fields were not given."""

    reference: str | None
    board_name: str | None
    approval_date: date | None
    note: str | None


class ApprovalRead(ApiModel):
    approval_id: UUID
    creative_kind: CreativeKind = Field(
        default=CreativeKind.CREATIVE, description="Which creative creative_id names."
    )
    creative_id: UUID
    creative_version: int
    sequence: int
    decision: ApprovalDecision
    manifest_sha256: str
    manifest: ApprovalManifest
    channel_account_ids: list[UUID] = Field(
        description="Every account this decision covers, in the manifest's order: one for a "
        "single-account approval, empty when the manifest named none."
    )
    approver_sub: str
    approver_name: str | None = Field(description="Display name in this tenant, when set.")
    approver_roles: list[str]
    reason: str | None
    adjudications: list[Adjudication]
    gap_acknowledgements: list[GapAcknowledgement]
    permission_policy: PermissionPolicy
    expires_at: datetime | None = Field(description="APPROVE only.")
    created_at: datetime
    fresh: bool | None = Field(
        description="APPROVE only: true while it still covers the creative as it is now."
    )
    stale_reasons: list[StaleReason] = Field(
        description="Recorded invalidations plus what is stale right now."
    )
    invalidations: list[ApprovalInvalidationRead] = Field(
        description="Recorded evidence of why it went stale, oldest first."
    )
    post_for_ad: bool = Field(
        description="The reviewer marked the approval as an ad (always false for REJECT and "
        "REQUEST_CHANGES). Not part of the manifest or its hash."
    )
    irb: IrbApproval | None = Field(
        description="IRB approval details recorded by the reviewer; null when none were given."
    )


# ---- Effective state of a creative.


class ApprovalState(StrEnum):
    NOT_REVIEWED = "NOT_REVIEWED"
    APPROVED = "APPROVED"
    STALE = "STALE"
    REJECTED = "REJECTED"
    CHANGES_REQUESTED = "CHANGES_REQUESTED"


class NextAction(StrEnum):
    # Approved and fresh: scheduling may go ahead (it re-checks at dispatch).
    DISPATCH = "DISPATCH"
    # Nothing blocks the current version: a reviewer may decide.
    REVIEW = "REVIEW"
    # The current version has blockers (validate, generate the image, ...).
    RESOLVE_BLOCKERS = "RESOLVE_BLOCKERS"
    # The current version was rejected or sent back: the creator edits it.
    REVISE = "REVISE"


class EffectiveApproval(ApiModel):
    state: ApprovalState
    approval_id: UUID | None = Field(description="The latest decision; null when none.")
    decision_version: int | None = Field(description="Creative version of the latest decision.")
    current_version: int
    fresh: bool = Field(description="True only for a fresh approval of the current version.")
    stale_reasons: list[StaleReason]
    next_action: NextAction
    blockers: list[ApprovalBlocker] = Field(description="What blocks the current version.")


class ApprovalHistory(ApiModel):
    items: list[ApprovalRead] = Field(description="Newest first.")
    next_cursor: int | None = Field(description="Pass as cursor for the next (older) page.")
    effective: EffectiveApproval
