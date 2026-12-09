# Validation contract: briefs and captions are checked by rules (NRC-7); images come in D4.

from datetime import datetime
from enum import StrEnum
from typing import Self
from uuid import UUID

from pydantic import Field, model_validator

# Gate, Outcome, Severity and ValidationInputKind live with the models because validation runs
# and policy rules store them; they are re-exported here for the API schemas.
from app.models.enums import (
    ExecutionState,
    RegionSource,
    SuggestionFailure,
    SuggestionScope,
    SuggestionState,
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
    asset_id: UUID | None = Field(default=None, description="Required when input_kind is image.")

    @model_validator(mode="after")
    def _asset_matches_kind(self) -> Self:
        if (self.input_kind is ValidationInputKind.IMAGE) != (self.asset_id is not None):
            raise ValueError("asset_id is required for image input and not allowed otherwise")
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
