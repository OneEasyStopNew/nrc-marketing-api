# Validation contract: briefs and captions are checked by rules (NRC-7); images come in D4.

from datetime import datetime
from enum import StrEnum
from typing import Annotated, Final, Self
from uuid import UUID

from pydantic import ConfigDict, Field, model_validator

# Gate, Outcome, Severity and ValidationInputKind live with the models because validation runs
# and policy rules store them; they are re-exported here for the API schemas.
from app.models.enums import (
    AudioStatus,
    CheckOutcome,
    ExecutionState,
    FrameStrategy,
    RegionSource,
    SuggestionFailure,
    SuggestionScope,
    SuggestionState,
    ValueSource,
    VideoFindingSource,
)
from app.models.enums import Gate as Gate
from app.models.enums import Outcome as Outcome
from app.models.enums import Severity as Severity
from app.models.enums import ValidationInputKind as ValidationInputKind
from app.schemas.common import ApiModel, RequestModel


class RuleResultValue(StrEnum):
    PASS = "PASS"  # noqa: S105  validation outcome, not a credential
    FAIL = "FAIL"
    NOT_APPLICABLE = "NOT_APPLICABLE"
    UNABLE_TO_ASSESS = "UNABLE_TO_ASSESS"
    # A person must decide (e.g. two rule versions conflict). Unlike UNABLE_TO_ASSESS, a reviewer
    # may resolve it (NRC-12).
    NEEDS_REVIEW = "NEEDS_REVIEW"


class ValidationCreate(RequestModel):
    creative_id: UUID
    creative_version: int = Field(ge=1)
    input_kind: ValidationInputKind
    asset_id: UUID | None = Field(
        default=None,
        description="Required when input_kind is image or video; not allowed otherwise.",
    )

    @model_validator(mode="after")
    def _asset_matches_kind(self) -> Self:
        needs_asset = self.input_kind in {ValidationInputKind.IMAGE, ValidationInputKind.VIDEO}
        if needs_asset != (self.asset_id is not None):
            raise ValueError(
                "asset_id is required for image and video input and not allowed otherwise"
            )
        return self


class ValidationAccepted(ApiModel):
    job_id: UUID
    validation_run_id: UUID
    state: ExecutionState


class TextSpan(ApiModel):
    """Zero-based Unicode code-point offsets into the validated text; end is exclusive."""

    start: int = Field(ge=0)
    end: int = Field(ge=0)

    @model_validator(mode="after")
    def _ordered(self) -> Self:
        if self.end < self.start:
            raise ValueError("end must not be before start")
        return self


class ImageRegion(ApiModel):
    """Fractions (0..1) of the stored image's original width and height, top-left origin."""

    x: float = Field(ge=0, le=1)
    y: float = Field(ge=0, le=1)
    width: float = Field(gt=0, le=1)
    height: float = Field(gt=0, le=1)


class SourceReference(ApiModel):
    source_id: str
    clause: str
    excerpt: str | None = None


# The most frames sampled from one clip (VIDEO_KEYFRAME_MAX_COUNT's upper bound), which bounds
# every list in the coverage manifest.
MAX_VIDEO_FRAMES: Final = 600
# A finding names at most this many frames: enough to show a cut or an overlay, never the clip.
MAX_EVIDENCE_FRAMES: Final = 20
MAX_TRANSCRIPT_EXCERPT_CHARS: Final = 500

Milliseconds = Annotated[int, Field(ge=0)]
# A number of frames, not a time: typing it as Milliseconds told a reader the wrong unit.
FrameCount = Annotated[int, Field(ge=0)]


class VideoModel(ApiModel):
    # Video evidence and the coverage manifest: unknown fields are an error, not dropped.
    model_config = ConfigDict(from_attributes=True, extra="forbid")


class TimeSpan(VideoModel):
    """A stretch of the video, in milliseconds from the start of the original file."""

    start_ms: Milliseconds
    end_ms: Milliseconds

    @model_validator(mode="after")
    def _ordered(self) -> Self:
        if self.end_ms < self.start_ms:
            raise ValueError("end_ms must not be before start_ms")
        return self


class VideoEvidence(VideoModel):
    """Where in a video a finding is. All times are milliseconds from the start of the ORIGINAL
    video file (its own timebase; transcoding or trimming never shifts them), so a player seeks
    to them directly."""

    start_ms: Milliseconds = Field(description="When the finding starts, from the container start.")
    end_ms: Milliseconds = Field(description="When it ends; at least start_ms.")
    source: VideoFindingSource = Field(description="OVERLAY (on-screen text), AUDIO or VISUAL.")
    frame_ms: list[Milliseconds] = Field(
        max_length=MAX_EVIDENCE_FRAMES,
        description="Instants of the sampled frames nearest the finding, in the same timebase.",
    )
    transcript_text: str | None = Field(
        default=None,
        min_length=1,
        max_length=MAX_TRANSCRIPT_EXCERPT_CHARS,
        description="The words spoken during an audio finding.",
    )
    region: ImageRegion | None = Field(
        default=None,
        description="Where on the frame an on-screen text was read (OCR box, fractions of the "
        "frame); null when no box is known.",
    )

    @model_validator(mode="after")
    def _ordered(self) -> Self:
        if self.end_ms < self.start_ms:
            raise ValueError("end_ms must not be before start_ms")
        return self


class Finding(ApiModel):
    rule_id: str
    rule_version: int
    severity: Severity
    explanation: str
    source: SourceReference
    text_span: TextSpan | None = None
    image_region: ImageRegion | None = None
    region_source: RegionSource | None = Field(
        default=None, description="Set with image_region: ocr, or a vision model's estimate."
    )
    offending_excerpt: str | None = None
    suggested_correction: str | None = None
    needs_human_decision: bool
    # Omitted (not null) for image and text findings, so their documents don't change. On a video
    # run a finding without it has no known time: it is shown as unlocalised.
    video: VideoEvidence | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="Video findings only: where in the video it is.",
    )


class RuleResult(ApiModel):
    rule_id: str
    rule_version: int
    mandatory: bool
    result: RuleResultValue
    reason: str | None = None


class GateResult(ApiModel):
    gate: Gate
    outcome: Outcome


class CoverageGapCode(StrEnum):
    """What kind of gap it is, set where the gap is made. Stored with the run, so a value is never
    renamed. Runs stored before codes existed have none (null)."""

    # Some words in the image were read below the minimum OCR confidence. The rules ran on the
    # text read and the vision model saw the image; a person reading the image settles it, so a
    # reviewer may acknowledge it when approving (NRC-12).
    LOW_OCR_CONFIDENCE = "LOW_OCR_CONFIDENCE"
    # The image's text was read by the labelled simulator: not evidence.
    SIMULATED_OCR = "SIMULATED_OCR"
    # The image's text was not read at all, so no rule was checked (one gap per rule): validate
    # again, with a smaller image for OCR_TOO_LARGE.
    OCR_FAILED = "OCR_FAILED"
    IMAGE_READ_FAILED = "IMAGE_READ_FAILED"
    OCR_TOO_LARGE = "OCR_TOO_LARGE"
    DEADLINE_PASSED = "DEADLINE_PASSED"
    # The image's usage authorization is missing, expired or does not cover the channel.
    MEDIA_AUTHORIZATION = "MEDIA_AUTHORIZATION"
    # Semantic rules were judged by the labelled simulator: not evidence.
    SIMULATED_REVIEW = "SIMULATED_REVIEW"
    # The policy context selected no rules, so nothing was checked.
    NO_RULES_SELECTED = "NO_RULES_SELECTED"
    # Only phrase and study-fact checks ran; no review of meaning.
    PHRASE_AND_FACT_ONLY = "PHRASE_AND_FACT_ONLY"
    # No policy context was gathered for the run.
    CONTEXT_UNAVAILABLE = "CONTEXT_UNAVAILABLE"
    # A demo stub image stood in for a real one.
    DEMO_STUB = "DEMO_STUB"


class CoverageGap(ApiModel):
    rule_id: str | None = None
    reason: str
    code: CoverageGapCode | None = Field(
        default=None,
        description="What kind of gap it is. Null on most gaps of one rule (read its rule "
        "result) and on runs stored before gaps had codes.",
    )


class AudioCoverage(VideoModel):
    status: AudioStatus
    processed_ms: Milliseconds = Field(
        description="How much of the sound went through transcription; 0 without audio."
    )
    languages: list[Annotated[str, Field(min_length=1, max_length=16)]] = Field(
        max_length=10, description="Primary language subtags heard, lower case ('en', 'es')."
    )
    engine_version: str | None = Field(default=None, max_length=100)


class FrameCoverage(VideoModel):
    strategy: FrameStrategy
    interval_ms: int = Field(ge=1, description="Time between sampled frames.")
    sampled: FrameCount = Field(description="Frames taken.")
    skipped: FrameCount = Field(description="Instants inside the clip left out by the frame cap.")
    covered_ms: Milliseconds = Field(
        description="How much of the clip the sampled frames stand for: each one covers one "
        "interval from its instant."
    )
    ocr_read: FrameCount = Field(description="Frames whose on-screen text was read.")
    ocr_failed: FrameCount = Field(description="Frames whose on-screen text could not be read.")

    @model_validator(mode="after")
    def _reads_add_up(self) -> Self:
        if self.ocr_read + self.ocr_failed != self.sampled:
            raise ValueError("ocr_read plus ocr_failed must equal sampled")
        return self


class DisclosureAppearance(VideoModel):
    # One stretch where the required text was seen, with the bounds on how long it was shown.
    first_ms: Milliseconds
    last_ms: Milliseconds
    lower_ms: Milliseconds = Field(description="At least this long on screen.")
    upper_ms: Milliseconds = Field(description="At most this long on screen.")
    height_fraction: float = Field(ge=0, le=1, description="Smallest text height seen.")
    lowest_contrast: float | None = Field(default=None, ge=1, le=21)
    contrast_unmeasured: bool
    duration: CheckOutcome
    height: CheckOutcome
    contrast: CheckOutcome
    overall: CheckOutcome


class DisclosureCoverage(VideoModel):
    """The disclosure check's evidence: what was measured and against which values."""

    value_source: ValueSource = Field(
        description="DEMO values are placeholders for the pilot, not approved policy: a "
        "shortfall against them needs a person's review and is never a FAIL."
    )
    min_visible_ms: Milliseconds
    min_contrast_ratio: float | None = Field(default=None, ge=1, le=21)
    min_text_height_fraction: float | None = Field(default=None, gt=0, le=1)
    sample_interval_ms: int = Field(ge=1)
    complete_coverage: bool
    duration: CheckOutcome
    height: CheckOutcome
    contrast: CheckOutcome
    overall: CheckOutcome
    appearances: list[DisclosureAppearance] = Field(max_length=MAX_VIDEO_FRAMES)


class VideoCoverage(VideoModel):
    """What the validation of a video did and did not examine. Frames are sampled: this is never
    all-frame verification (see sampling_note)."""

    duration_ms: Milliseconds
    audio: AudioCoverage
    frames: FrameCoverage
    unreadable_spans: list[TimeSpan] = Field(
        max_length=MAX_VIDEO_FRAMES,
        description="Stretches whose on-screen text could not be read (OCR failed, or no frame).",
    )
    unexamined_spans: list[TimeSpan] = Field(
        max_length=MAX_VIDEO_FRAMES,
        description="Stretches of the picture no successfully read frame stands for: the tail "
        "after the last frame's interval (including frames skipped by the frame cap) and the "
        "frames whose text could not be read. Time between samples is not listed: sampling is "
        "the declared strategy. The sound has its own status in audio.",
    )
    disclosure: DisclosureCoverage | None = Field(
        default=None, description="Null when the study requires no disclosure wording."
    )
    sampling_note: str = Field(max_length=300)


class IrbReason(StrEnum):
    TERM_FOUND = "TERM_FOUND"
    STUDY_SETTING = "STUDY_SETTING"


class IrbTermSource(StrEnum):
    BUNDLE_RULE = "BUNDLE_RULE"
    STUDY_SPONSOR = "STUDY_SPONSOR"
    STUDY_TERM = "STUDY_TERM"


class IrbTerm(ApiModel):
    text: str = Field(description="The words as they appear in the text.")
    span: TextSpan
    source: IrbTermSource
    rule_id: str | None = Field(default=None, description="Set when source is BUNDLE_RULE.")
    rule_version: int | None = None


class IrbSuspicionKind(StrEnum):
    MEDICATION = "MEDICATION"
    LABORATORY = "LABORATORY"
    SPONSOR = "SPONSOR"


class IrbModelCheck(StrEnum):
    # The model's reading for names the lists do not hold. It only ever adds suggestions.
    NOT_RUN = "NOT_RUN"
    DONE = "DONE"
    # It was asked and gave no usable answer (unreachable, invalid or too late): the lists stand.
    UNAVAILABLE = "UNAVAILABLE"


class IrbSuspicion(ApiModel):
    """A name the model thinks may need IRB review. A suggestion for the reviewer, never a fact."""

    text: str = Field(description="The words as they appear in the text.")
    span: TextSpan
    kind: IrbSuspicionKind
    reason: str = Field(description="One sentence from the model: why it looks like this kind.")


class IrbFlag(ApiModel):
    """ "Needs IRB": a notice beside the outcome. It never changes the outcome or blocks.

    needed is certain: the lists, the study's sponsor or terms, or its every-post setting.
    suspected is what the model thinks, for a reviewer to check; it never sets needed.
    """

    needed: bool
    reasons: list[IrbReason]
    terms: list[IrbTerm]
    suspected: list[IrbSuspicion] = Field(
        default_factory=list,
        description="Names the model suggests, not on any list. Empty when the model check did "
        "not run or found none (see model_check).",
    )
    model_check: IrbModelCheck = Field(
        default=IrbModelCheck.NOT_RUN,
        description="Whether the model's reading ran. A flag stored before it existed reads "
        "NOT_RUN.",
    )
    model_id: str | None = Field(
        default=None, description="The model that was asked; null when it was not asked."
    )
    prompt_version: str | None = Field(
        default=None, description="The version of the instructions it was given; null as above."
    )


class ValidationRunSummary(ApiModel):
    validation_run_id: UUID
    input_kind: ValidationInputKind
    creative_version: int
    state: ExecutionState
    outcome: Outcome | None = Field(description="Null until the run finishes.")
    is_current: bool = Field(description="False once the creative or its inputs have changed.")
    evaluated_at: datetime | None
    asset_id: UUID | None = Field(
        default=None, description="Image runs: the image that was checked. Null for text runs."
    )


class ValidationRunList(ApiModel):
    items: list[ValidationRunSummary] = Field(
        description="Newest run of each check of every version, newest version first."
    )


class ValidationRunRead(ValidationRunSummary):
    job_id: UUID
    input_hash: str
    # Required here (unlike the summary): every full read states it, null for text runs.
    asset_id: UUID | None
    study_snapshot_version: int
    policy_bundle_version: int | None
    gates: list[GateResult]
    rule_results: list[RuleResult]
    findings: list[Finding]
    coverage_gaps: list[CoverageGap]
    # Omitted for image and text runs (their documents don't change).
    video_coverage: VideoCoverage | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="Video runs only: what was and was not examined.",
    )
    irb_flag: IrbFlag | None = Field(
        default=None,
        description='"Needs IRB" notice (NRC-67): a review flag beside the outcome, never a '
        "result or a blocker. Null until the run finishes, and for a run stored before the flag "
        "existed (never checked, not 'no').",
    )


class TextSetCreate(RequestModel):
    creative_id: UUID
    creative_version: int = Field(ge=1)


class TextSetFieldAccepted(ApiModel):
    input_kind: ValidationInputKind
    validation_run_id: UUID
    state: ExecutionState


class TextSetAccepted(ApiModel):
    text_set_id: UUID
    state: ExecutionState
    fields: list[TextSetFieldAccepted] = Field(
        description="One validation run per field that has text; poll the text set, or each run."
    )
    not_provided: list[ValidationInputKind] = Field(
        description="Text fields the version has no text in; not validated."
    )


class TextSuggestionItem(ApiModel):
    input_kind: ValidationInputKind
    replacement: str = Field(description="The whole new text of the field. Never applied for you.")
    scope: SuggestionScope
    rule_ids: list[str] = Field(description="The failed rules of this field it addresses.")
    rationale: str


class TextSuggestions(ApiModel):
    state: ExecutionState = Field(description="SUCCEEDED once the suggestion step has finished.")
    result: SuggestionState | None = Field(description="Null until the step has finished.")
    failure: SuggestionFailure | None = None
    is_simulated: bool = False
    model_id: str | None = None
    prompt_version: str | None = None
    items: list[TextSuggestionItem] = Field(
        description="Up to three options per failed field, the best first. Proposals only: edit "
        "the creative (new version) and validate again; a suggestion is not validated itself."
    )


class TextSetRead(ApiModel):
    text_set_id: UUID
    creative_id: UUID
    creative_version: int
    state: ExecutionState = Field(
        description="SUCCEEDED once every field is checked and the suggestion step has finished."
    )
    outcome: Outcome | None = Field(
        description="The strictest outcome of the fields; null until every field has finished. "
        "PASS only when every field with text passed."
    )
    is_current: bool = Field(description="False once the creative or the policy has changed.")
    gates: list[GateResult] = Field(description="The strictest outcome per gate across fields.")
    fields: list[ValidationRunRead]
    not_provided: list[ValidationInputKind]
    suggestions: TextSuggestions
    irb_needed: bool | None = Field(
        default=None,
        description="True when any field has an IRB flag (see each field's irb_flag for the "
        "words); false when every field was checked and none has; null when no field has been "
        "checked for it yet.",
    )
    irb_suspected: bool = Field(
        default=False,
        description='"Check IRB": true when the model suggests a name in any field that is on no '
        "list (see each field's irb_flag.suspected). A suggestion for the reviewer; it never "
        "sets irb_needed.",
    )
