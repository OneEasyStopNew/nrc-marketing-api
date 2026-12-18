# Fixed vocabularies shared by the database models and the API schemas.

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from types import MappingProxyType
from typing import Final

from sqlalchemy import Enum

from app.core.media_types import VIDEO_EXTENSIONS


class RecruitmentStatus(StrEnum):
    # The source's explicit decision. Closed wins over any dates.
    RECRUITING = "recruiting"
    CLOSED = "closed"


class RecruitmentPhase(StrEnum):
    # Where recruitment stands at a moment: the snapshot's status read against its dates.

    FUTURE = "future"  # recruiting, but the approved start is still ahead
    ACTIVE = "active"  # recruiting and inside the approved dates (an unknown bound does not limit)
    PAST = "past"  # recruiting, but the approved end has passed
    CLOSED = "closed"  # the source closed recruitment explicitly


class TitleSource(StrEnum):
    """Where a study snapshot's title comes from."""

    SOURCE = "source"  # approved with the snapshot: imported from its source
    # Filled in by migration 5711036cd794 for snapshots stored before titles were kept per
    # snapshot: copied from the study's title at that time, not from the snapshot's source.
    INFERRED = "inferred"


class StudyRecordedVia(StrEnum):
    # How a study snapshot was saved (NRC-72). Older snapshots have none recorded.

    SCRIPT = "script"  # scripts.import_study_snapshot, run by a developer
    API = "api"  # created or edited in the app
    IMPORT = "import"  # a CSV exported from eClinPro, uploaded in the app


class StudyWording(StrEnum):
    # The approved wording a study needs before it may advertise (NRC-72, option B). A study
    # missing either is an internal draft: no image generation, publishing or ads.

    APPROVED_CLAIMS = "approved_claims"
    REQUIRED_DISCLOSURES = "required_disclosures"


class OptionalStudyFact(StrEnum):
    # The optional snapshot facts the rules read. Each is known (has a value), confirmed none
    # (empty and listed in facts.confirmed_none) or unknown (empty and not listed).

    CONTACT_URL = "contact_url"
    COMPENSATION_STATEMENT = "compensation_statement"
    REQUIRED_DISCLOSURES = "required_disclosures"
    MIN_AGE = "min_age"
    MAX_AGE = "max_age"


class Language(StrEnum):
    # Spanish is planned; unsupported languages are rejected until they are evaluated.
    EN = "en"


class PolicyLanguage(StrEnum):
    # Policy text may be Spanish before the public Language enum accepts it (F33).
    EN = "en"
    ES = "es"


class Channel(StrEnum):
    # Networks a creative is made for, an approval covers and a media authorization can cover.
    # FORMAT_SPECS and TEXT_FORMAT_SPECS say which post formats each channel offers a creative;
    # Threads, LinkedIn and X offer none of their own: an approval may cover their accounts for a
    # Facebook or Instagram draft (app.services.approval_placement.CROSS_NETWORK_FORMATS).
    FACEBOOK = "facebook"
    INSTAGRAM = "instagram"
    THREADS = "threads"
    LINKEDIN = "linkedin"
    X = "x"


class PostFormat(StrEnum):
    # Channel-neutral shapes of a post; the size and stored type come from FORMAT_SPECS for the
    # creative's (channel, post_format) pair.
    FEED_IMAGE = "feed_image"
    # Published as a Story on either network (content_type "story", NRC-32).
    STORY_IMAGE = "story_image"
    # A Reel on either network (content_type "short_video"): an uploaded video (NRC-3), checked
    # by video validation (NRC-9). Never generated.
    SHORT_VIDEO = "short_video"
    # The caption alone, no image (content_type "text", NRC-14). Facebook only: Instagram has no
    # text posts. Its spec is in TEXT_FORMAT_SPECS, not FORMAT_SPECS.
    TEXT = "text"


# Formats whose media is a video, not an image (FormatSpec.media_kind says the same per channel).
VIDEO_POST_FORMATS: Final = frozenset({PostFormat.SHORT_VIDEO})


class ImageAdjustment(StrEnum):
    """What making an uploaded image ready for Instagram changed, beyond the re-encode itself
    (always a new baseline JPEG with no metadata). The reviewer approves the result."""

    # A multi-picture (MPO) or multi-frame file: only the first picture is kept.
    FIRST_FRAME_ONLY = "first_frame_only"
    # The EXIF orientation was applied to the pixels before the EXIF data was dropped.
    ROTATED_UPRIGHT = "rotated_upright"
    # Colours converted from the embedded ICC profile (for example Display P3) to sRGB.
    CONVERTED_TO_SRGB = "converted_to_srgb"
    # CMYK, greyscale or palette pixels converted to RGB.
    CONVERTED_TO_RGB = "converted_to_rgb"
    # Transparent pixels laid on white (JPEG has no transparency).
    ALPHA_FLATTENED = "alpha_flattened"
    DOWNSCALED = "downscaled"
    UPSCALED = "upscaled"
    # White bars added to bring the width:height into Instagram's range; nothing is cropped.
    PADDED = "padded"
    # Saved below quality 90 to stay under Instagram's file size limit.
    QUALITY_REDUCED = "quality_reduced"


class CallToAction(StrEnum):
    # The link button of a post. Fixed values, so they map straight to Meta's CTA types later.
    LEARN_MORE = "learn_more"
    SIGN_UP = "sign_up"
    APPLY_NOW = "apply_now"
    CONTACT_US = "contact_us"


class BriefField(StrEnum):
    # Brief fields beyond the prompt, caption and image text; named in brief_issues and formats.
    HEADLINE = "headline"
    CALL_TO_ACTION = "call_to_action"
    DESTINATION_URL = "destination_url"
    SITE = "site"
    AUDIENCE = "audience"
    VISUAL_INSTRUCTIONS = "visual_instructions"


class ExecutionState(StrEnum):
    """Execution state of a job. It says nothing about whether content passed validation."""

    QUEUED = "QUEUED"
    RUNNING = "RUNNING"
    WAITING_PROVIDER = "WAITING_PROVIDER"
    NEEDS_REVIEW = "NEEDS_REVIEW"
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"
    CANCEL_REQUESTED = "CANCEL_REQUESTED"
    CANCELLED = "CANCELLED"
    UNKNOWN = "UNKNOWN"


class EstimateBasis(StrEnum):
    # What a job's saved provider cost estimate is (jobs.provider_estimate_basis, NRC-43).
    # QUOTE: the provider's own price for this request.
    QUOTE = "QUOTE"
    # No quote exists (token-priced model): the configured worst case, never a price.
    RESERVE_CEILING = "RESERVE_CEILING"


class ActualCostSource(StrEnum):
    # Where a job's confirmed cost (jobs.provider_cost_actual_usd_micros) came from (NRC-42).
    # NULL with a cost set: the provider's status response stated it (Higgsfield never does).
    # USAGE_FLAT: a usage-report hour whose count matched ours, at one flat price per image.
    USAGE_FLAT = "USAGE_FLAT"
    # USAGE_SINGLE: a usage-report hour that held exactly one image of the model: its whole cost.
    USAGE_SINGLE = "USAGE_SINGLE"


class ReconciliationStatus(StrEnum):
    # One hourly usage reconciliation run (usage_reconciliation_runs).
    RUNNING = "RUNNING"
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"


class BalanceRecordBasis(StrEnum):
    # COMPUTED: recorded top-ups and snapshot less the module's own billed generations, worked
    # out by a reconciliation run. Never a figure the provider showed (that is a SNAPSHOT entry).
    COMPUTED = "COMPUTED"


class BillingAlertKind(StrEnum):
    # The balance (after reservations) is at or below USAGE_LOW_BALANCE_USD.
    LOW_BALANCE = "LOW_BALANCE"
    # The latest console figure is older than USAGE_SNAPSHOT_MAX_AGE_HOURS.
    STALE_SNAPSHOT = "STALE_SNAPSHOT"
    # The provider refused a generation for lack of funds since the latest figure or top-up.
    RECHARGE_NEEDED = "RECHARGE_NEEDED"
    # Billed generations older than USAGE_UNCONFIRMED_ALERT_HOURS still have no confirmed cost.
    UNCONFIRMED_USAGE = "UNCONFIRMED_USAGE"


class AllocationPeriod(StrEnum):
    # A tenant allocation applies to generations created in the same calendar month (UTC).
    MONTH = "MONTH"


class ForecastStatus(StrEnum):
    # POST /usage/forecasts (NRC-43): whether the plan could be checked against the balance.
    AVAILABLE = "AVAILABLE"
    UNAVAILABLE = "UNAVAILABLE"


class ForecastUnavailableReason(StrEnum):
    # No console figure is recorded, so there is no balance to forecast against.
    NO_BALANCE = "NO_BALANCE"
    # The latest console figure is older than USAGE_SNAPSHOT_MAX_AGE_HOURS.
    STALE_BALANCE = "STALE_BALANCE"
    # Video has no spend policy or price yet.
    VIDEO_NOT_PRICED = "VIDEO_NOT_PRICED"
    # The model is not one of the enabled image models.
    MODEL_NOT_ENABLED = "MODEL_NOT_ENABLED"


class ForecastPriceSource(StrEnum):
    # USAGE: from this organisation's generations the provider's usage report confirmed.
    USAGE = "USAGE"
    # PINNED: the model's checked estimate (GET /usage/prices).
    PINNED = "PINNED"


class ForecastFit(StrEnum):
    # The plan's highest cost fits what can be spent.
    FITS = "FITS"
    # Fits at the expected price, not at the highest (token-priced models).
    MAY_FIT = "MAY_FIT"
    # Even the expected cost is more than what can be spent.
    DOES_NOT_FIT = "DOES_NOT_FIT"


class ValidationInputKind(StrEnum):
    BRIEF = "brief"
    TEXT = "text"
    IMAGE = "image"
    # The words to render inside the image (CreativeVersion.image_text), checked as text. Added
    # last so the order other code sorts by (approval gate) stays as it was.
    IMAGE_TEXT = "image_text"
    VIDEO = "video"


class RegionSource(StrEnum):
    """Where a finding's image_region came from. The frontend branches on it."""

    # Read by OCR (Amazon Textract): exact for the words it boxes.
    OCR = "ocr"
    # Estimated by a vision model: shown as approximate, never as a pixel-exact box.
    MODEL_ESTIMATE = "model_estimate"


class Outcome(StrEnum):
    """Overall result. PASS is not approval and does not make content ready to publish."""

    PASS = "PASS"  # noqa: S105  validation outcome, not a credential
    FAIL = "FAIL"
    NEEDS_REVIEW = "NEEDS_REVIEW"


class Gate(StrEnum):
    COMPLETENESS = "completeness"
    STUDY_FACTS = "study_facts"
    POLICY = "policy"
    MEDIA = "media"
    # Policy bundle v0.3: rules checked by a human reviewer, and channel publish readiness.
    REVIEWER_GATE = "reviewer_gate"
    CHANNEL_READINESS = "channel_readiness"


class Severity(StrEnum):
    CRITICAL = "critical"
    MAJOR = "major"
    MINOR = "minor"


class ViolationOutcome(StrEnum):
    # What a rule's violation becomes (bundle outcome_policy.on_violation). Applied by NRC-7.

    FAIL = "FAIL"
    NEEDS_REVIEW = "NEEDS_REVIEW"
    UNABLE_TO_ASSESS = "UNABLE_TO_ASSESS"
    ADVISORY = "ADVISORY"


class BundleLifecycleState(StrEnum):
    """Where a policy bundle is in its NRC-4 lifecycle. Only ACTIVE bundles validate content."""

    DRAFT = "DRAFT"
    REVIEW = "REVIEW"
    APPROVED = "APPROVED"
    BUILDING = "BUILDING"
    READY = "READY"
    ACTIVE = "ACTIVE"
    REJECTED = "REJECTED"
    RETIRED = "RETIRED"


class PolicyNodeType(StrEnum):
    RULE = "RULE"
    CLAUSE = "CLAUSE"
    DISCLOSURE = "DISCLOSURE"
    EXCEPTION = "EXCEPTION"
    INTERPRETATION = "INTERPRETATION"
    EXAMPLE = "EXAMPLE"


class ReviewState(StrEnum):
    """Review decision on one node, edge or wording. APPROVED rows are the ones retrieval reads."""

    PROPOSED = "PROPOSED"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"


class ProposalOrigin(StrEnum):
    """Who produced a graph row. LLM_SIMULATED is a labelled stand-in, never a real model."""

    HUMAN = "HUMAN"
    IMPORT = "IMPORT"
    LLM_SIMULATED = "LLM_SIMULATED"
    LLM = "LLM"


class PolicyAuditAction(StrEnum):
    CREATE = "CREATE"
    EDIT = "EDIT"
    SUBMIT = "SUBMIT"
    REVIEW = "REVIEW"
    APPROVE = "APPROVE"
    REJECT = "REJECT"
    RETURN_TO_DRAFT = "RETURN_TO_DRAFT"
    BUILD_STARTED = "BUILD_STARTED"
    BUILD_READY = "BUILD_READY"
    BUILD_FAILED = "BUILD_FAILED"
    ACTIVATE = "ACTIVATE"
    ROLLBACK = "ROLLBACK"
    RETIRE = "RETIRE"


class SourceExtractionState(StrEnum):
    """Where a policy source is in text extraction; one that arrives with clauses is EXTRACTED."""

    PENDING = "PENDING"
    EXTRACTING = "EXTRACTING"
    EXTRACTED = "EXTRACTED"
    FAILED = "FAILED"


class WordingKind(StrEnum):
    # Required wording quoted from a source: a regulatory or platform quotation, or wording that
    # is the same for every study. Checked word for word against its source clause.
    EXACT_WORDING = "EXACT_WORDING"
    PROHIBITED_PHRASE = "PROHIBITED_PHRASE"
    # Policy bundle v0.3 (decided 26 Nov, option A): the rule needs the study's own approved
    # wording. The bundle holds only a pointer (StudyWordingSource), never the text or its
    # approval; the study snapshot (NRC-2) supplies both and validation (NRC-7) checks them.
    STUDY_APPROVED_WORDING = "STUDY_APPROVED_WORDING"


class StudyWordingSource(StrEnum):
    """Where a STUDY_APPROVED_WORDING points: the text of such a wording.

    A field of the study snapshot's facts (StudyFacts) holding approved texts, each with its
    approval record (NRC-2). The v0.3 bundle names them study_snapshot.required_disclosures and
    study_snapshot.approved_phrases; the bundle import maps those names to these.
    """

    REQUIRED_DISCLOSURES = "facts.required_disclosure_records"
    APPROVED_CLAIMS = "facts.approved_claim_records"


class PolicyEdgeType(StrEnum):
    SUPPORTED_BY = "supported_by"
    REQUIRES_DISCLOSURE = "requires_disclosure"
    EXCEPT_WHEN = "except_when"
    SUPERSEDES = "supersedes"
    APPLIES_TO = "applies_to"


# Policy context retrieval (NRC-5): stored in manifests and shown by the evidence API.


class RetrievalMode(StrEnum):
    # No statements: rule selection and the graph walk only.
    GRAPH_ONLY = "graph_only"
    # Statements searched with full-text only: no embedder (e.g. inside an API request, where
    # provider calls aren't allowed).
    LEXICAL_ONLY = "lexical_only"
    # Full-text and vector search, fused.
    FULL = "full"


class Applicability(StrEnum):
    TRUE = "true"
    FALSE = "false"
    # A condition restricts a dimension the request doesn't know (e.g. no audience yet).
    UNRESOLVED = "unresolved"


class MissingContextCode(StrEnum):
    """Why a manifest is incomplete. A caller must never treat any of these as a PASS."""

    APPLICABILITY_UNRESOLVED = "APPLICABILITY_UNRESOLVED"
    TRAVERSAL_TRUNCATED = "TRAVERSAL_TRUNCATED"
    CONFLICT = "CONFLICT"
    SOURCE_MISSING = "SOURCE_MISSING"
    # Statements were searched with full-text only (no embedder).
    SEMANTIC_SEARCH_SKIPPED = "SEMANTIC_SEARCH_SKIPPED"
    # More statements than POLICY_RETRIEVAL_MAX_STATEMENTS; only the first ones were searched.
    STATEMENTS_TRUNCATED = "STATEMENTS_TRUNCATED"


class PolicyIndexReason(StrEnum):
    # Why an index build was refused: details.reason of POLICY_INDEX_ERROR (owner-run build).

    NO_APPROVED_NODES = "NO_APPROVED_NODES"
    INDEX_CONTENT_CHANGED = "INDEX_CONTENT_CHANGED"


class PolicyBuildFailure(StrEnum):
    # Why the policy worker's last index build of a bundle failed (policy_bundles.last_error_code).
    # The two index reasons keep PolicyIndexReason's values. Provider errors are grouped into
    # unavailable (retried until the attempt cap) and failed; the worker logs the exact code.
    BUILD_ABANDONED = "POLICY_BUILD_ABANDONED"
    NO_APPROVED_NODES = PolicyIndexReason.NO_APPROVED_NODES.value
    INDEX_CONTENT_CHANGED = PolicyIndexReason.INDEX_CONTENT_CHANGED.value
    INDEX_REFUSED = "POLICY_INDEX_REFUSED"
    EMBEDDING_UNAVAILABLE = "EMBEDDING_UNAVAILABLE"
    EMBEDDING_FAILED = "EMBEDDING_FAILED"


class ExtractionCode(StrEnum):
    # policy_sources.extraction_error_code. The first four are permanent failures of the file
    # itself, the rest are the worker's.
    UNREADABLE = "SOURCE_UNREADABLE"
    EMPTY = "SOURCE_EMPTY"
    TOO_MANY_PAGES = "SOURCE_TOO_MANY_PAGES"
    TOO_MANY_CLAUSES = "SOURCE_TOO_MANY_CLAUSES"
    TOO_MUCH_TEXT = "SOURCE_TOO_MUCH_TEXT"
    STORAGE_UNAVAILABLE = "SOURCE_STORAGE_UNAVAILABLE"
    TIMEOUT = "SOURCE_EXTRACTION_TIMEOUT"
    FAILED = "SOURCE_EXTRACTION_FAILED"


class JobOperationRefusal(StrEnum):
    # Why an operator replay or settle was refused. Sent as details.reason of
    # JOB_OPERATION_NOT_ALLOWED (409); the frontend branches on these values.

    JOB_FINISHED = "JOB_FINISHED"
    NOT_UNKNOWN = "NOT_UNKNOWN"
    NOT_AWAITING_OPERATOR = "NOT_AWAITING_OPERATOR"
    RUN_EVENT_PENDING = "RUN_EVENT_PENDING"
    NOTHING_HELD = "NOTHING_HELD"
    STATE_CHANGED = "STATE_CHANGED"
    # The request body catches this first (422); the service keeps the check for other callers.
    INVALID_ACTUAL_COST = "INVALID_ACTUAL_COST"


class PolicyContextReason(StrEnum):
    # Why no policy context was built. Sent as details.reason of POLICY_CONTEXT_UNAVAILABLE (409)
    # and in brackets in a validation run's coverage gap; the frontend branches on these values.

    # Raised by the context provider and the rules endpoint.
    BUNDLE_NOT_FOUND = "BUNDLE_NOT_FOUND"
    BUNDLE_NOT_USABLE = "BUNDLE_NOT_USABLE"
    SNAPSHOT_NOT_FOUND = "SNAPSHOT_NOT_FOUND"
    GRAPH_MISSING = "GRAPH_MISSING"
    INDEX_NOT_READY = "INDEX_NOT_READY"
    INDEX_STALE = "INDEX_STALE"
    MANIFEST_STORE_FAILED = "MANIFEST_STORE_FAILED"
    # Decided by the validation before or around the build.
    LANGUAGE_NOT_SUPPORTED = "LANGUAGE_NOT_SUPPORTED"
    STATEMENT_TOO_LONG = "STATEMENT_TOO_LONG"
    RETRIEVAL_TIMEOUT = "RETRIEVAL_TIMEOUT"
    RETRIEVAL_ERROR = "RETRIEVAL_ERROR"


class JudgeFailure(StrEnum):
    # Why the model's answer was rejected (app.services.judging). Shown in brackets in the
    # reason of each rule the model should have decided; the frontend branches on these values.

    TRUNCATED = "TRUNCATED"
    MALFORMED = "MALFORMED"
    WRONG_RULES = "WRONG_RULES"
    UNKNOWN_EVIDENCE = "UNKNOWN_EVIDENCE"
    BAD_EXCEPTION = "BAD_EXCEPTION"
    BAD_SPAN = "BAD_SPAN"
    CONTRADICTION = "CONTRADICTION"
    # More rules than one answer may cover (text_judge.MAX_RULES_PER_CALL); the model is not
    # called, since its answer could never verify.
    TOO_MANY_RULES = "TOO_MANY_RULES"


class VideoGapKind(StrEnum):
    # What the video judge reports it could not assess (app.services.video_judging). The values
    # are the words its prompt asks for; the frontend branches on them.

    NO_AUDIO = "no_audio"
    LANGUAGE_NOT_SUPPORTED = "language_not_supported"
    AUDIO_UNDECODABLE = "audio_undecodable"


class VideoFindingSource(StrEnum):
    """Where a video finding is: on-screen text, speech, or a picture (the prompt's wording)."""

    OVERLAY = "OVERLAY"
    AUDIO = "AUDIO"
    VISUAL = "VISUAL"


class AudioStatus(StrEnum):
    """What became of a video's sound (coverage manifest). The frontend branches on it."""

    PROCESSED = "PROCESSED"
    # No audio track: nothing unknown hides behind it, so it is reported but does not block PASS.
    NO_AUDIO = "NO_AUDIO"
    LANGUAGE_NOT_SUPPORTED = "LANGUAGE_NOT_SUPPORTED"
    # The speech's language could not be confirmed as a supported one (low confidence and no
    # independent language answer): it blocks PASS like an unsupported language.
    LANGUAGE_UNVERIFIED = "LANGUAGE_UNVERIFIED"
    TRANSCRIPT_FAILED = "TRANSCRIPT_FAILED"
    # The audio track exists but does not decode (corrupt or truncated stream).
    AUDIO_UNDECODABLE = "AUDIO_UNDECODABLE"


class FrameStrategy(StrEnum):
    """How frames were chosen (coverage manifest)."""

    # One frame every `interval_ms` from 0. Sampling, never all-frame verification.
    FIXED_INTERVAL = "FIXED_INTERVAL"


class VideoCoverageReason(StrEnum):
    # Why a video's coverage can't support a PASS; sent in a coverage gap's reason, in
    # parentheses ("... incomplete (CODE: detail)."). The frontend branches on these values.

    TRANSCRIPT_FAILED = "TRANSCRIPT_FAILED"
    LANGUAGE_NOT_SUPPORTED = "LANGUAGE_NOT_SUPPORTED"
    LANGUAGE_UNVERIFIED = "LANGUAGE_UNVERIFIED"
    AUDIO_UNDECODABLE = "AUDIO_UNDECODABLE"
    NO_FRAMES = "NO_FRAMES"
    OCR_FAILED = "OCR_FAILED"
    UNEXAMINED_SPANS = "UNEXAMINED_SPANS"


class ValueSource(StrEnum):
    """Where a video rule's value (visible time, contrast, text height) comes from."""

    # Placeholders for a demo: a shortfall is never an automatic FAIL.
    DEMO = "DEMO"
    APPROVED = "APPROVED"


class CheckOutcome(StrEnum):
    """One deterministic video check's result, before it maps to a rule result."""

    MET = "MET"
    BELOW_VALUE = "BELOW_VALUE"
    UNDETERMINED = "UNDETERMINED"
    MISSING = "MISSING"
    NOT_CHECKED = "NOT_CHECKED"


class ModelCheckFailure(StrEnum):
    # Why a validation job finished without the model's answer. Shown like JudgeFailure.

    # The job's deadline passed before the model was called.
    DEADLINE_PASSED = "DEADLINE_PASSED"
    # Throttled or unavailable on every attempt the job allows.
    MODEL_UNAVAILABLE = "MODEL_UNAVAILABLE"
    # Refused in a way retrying can't fix (configuration, rejected request); the log has the code.
    MODEL_REJECTED = "MODEL_REJECTED"
    # The call's worst-case cost was above VALIDATION_MAX_COST_USD_PER_CHECK (or the model has
    # no known price), or it would take the job's calls together past that cap; never made.
    VALIDATION_COST_LIMIT = "VALIDATION_COST_LIMIT"
    # The call's worst case would take the tenant's validation spend in the last 24 hours past
    # VALIDATION_DAILY_BUDGET_USD_PER_TENANT, so it was never made.
    VALIDATION_DAILY_BUDGET_REACHED = "VALIDATION_DAILY_BUDGET_REACHED"


class SuggestionState(StrEnum):
    """How the rewrite suggestions of a text set ended (one-click text validation, NRC-7)."""

    # Every field passed or had nothing a rewrite can fix (no FAIL rule result).
    NOT_NEEDED = "NOT_NEEDED"
    # Verified suggestions are stored (possibly none, if every one still failed the code checks).
    READY = "READY"
    # The model is off, unavailable, or its answer never verified; the validation stands.
    UNAVAILABLE = "UNAVAILABLE"


class SuggestionScope(StrEnum):
    """Whether a suggested replacement rewrites the whole field or only its flagged parts."""

    WHOLE_FIELD = "WHOLE_FIELD"
    FLAGGED_PART = "FLAGGED_PART"


class SuggestionFailure(StrEnum):
    """Why suggestions are UNAVAILABLE. The frontend branches on these values."""

    MODEL_OFF = "MODEL_OFF"
    # The answer was cut off, not the JSON asked for, or broke a verification rule.
    INVALID_ANSWER = "INVALID_ANSWER"
    MODEL_UNAVAILABLE = "MODEL_UNAVAILABLE"
    MODEL_REJECTED = "MODEL_REJECTED"
    DEADLINE_PASSED = "DEADLINE_PASSED"
    # The suggestion call's worst-case cost was above the per-check cap; it was never made.
    VALIDATION_COST_LIMIT = "VALIDATION_COST_LIMIT"
    # The suggestion call would take the tenant past its daily validation budget; never made.
    VALIDATION_DAILY_BUDGET_REACHED = "VALIDATION_DAILY_BUDGET_REACHED"


class ValidationSpendPurpose(StrEnum):
    # Which paid call of a validation job a validation_spend row records.

    JUDGE = "judge"
    SUGGEST = "suggest"
    IMAGE = "image"
    OCR = "ocr"


class ValidationSpendState(StrEnum):
    # Where one paid validation call's reservation stands (validation_spend.state).

    # Reserved before the call at its worst case, which is what it counts as until settled. A
    # worker that dies mid-call leaves it here, so it keeps counting at the worst case.
    RESERVED = "reserved"
    # The call was made: the cost is what it was billed (or the worst case when unknown).
    SETTLED = "settled"
    # The call was refused before any billable work (throttled, rejected): it counts as zero.
    RELEASED = "released"


class CheckType(StrEnum):
    """What makes the final decision for a rule: code alone, or the model after a phrase check."""

    DETERMINISTIC = "deterministic"
    SEMANTIC = "semantic"
    # Policy bundle v0.3: a person attests it (e.g. IRB approval of the exact version); no model.
    MANUAL_ATTESTATION = "manual_attestation"
    # Rule IRB-01 (NRC-4, read by NRC-67): a phrase hit raises the "Needs IRB" flag on the run. It
    # is advisory and never a rule result, so it never produces FAIL or NEEDS_REVIEW.
    IRB_FLAG = "irb_flag"


class CheckName(StrEnum):
    """The computed check a rule runs, beyond its phrases, wording and model check (NRC-7).

    A rule names its check, so a new or renamed rule is checked without a code change. Only checks
    the code has are members: a new name ships with its code. A rule with no check name is checked
    by its phrases, its exact wording and, for semantic rules, the model. Rules stored before this
    field (bundle 1.2.0 and earlier, the demo seed) resolve by rule id in
    app.services.rules.LEGACY_CHECK_NAMES.
    """

    # The study's required disclosures, each verbatim (the bundle's FACT-02).
    REQUIRED_WORDING = "REQUIRED_WORDING"
    # "Research study" and "voluntary" both present (the demo seed's REC-07).
    RESEARCH_AND_VOLUNTARY = "RESEARCH_AND_VOLUNTARY"
    # Age ranges and payment against the study snapshot (the demo seed's REC-08).
    AGES_AND_PAYMENT = "AGES_AND_PAYMENT"
    # Ages, payment and the sites a text names (the bundle's FACT-01).
    STUDY_FACTS = "STUDY_FACTS"
    # Every URL and email in the text is the study's contact_url (CTRL-01).
    CONTACT_MATCH = "CONTACT_MATCH"
    # The study snapshot records what the other rules rely on (CTX-01).
    SNAPSHOT_COMPLETE = "SNAPSHOT_COMPLETE"
    # The post's language is enabled and approved for the study (FED-11).
    POST_LANGUAGE = "POST_LANGUAGE"
    # Checked on suggested corrections in the suggestion job, not in a validation run (FACT-03).
    SUGGESTION_ONLY = "SUGGESTION_ONLY"


# Check types that never run a computed check: a person attests the rule, or it only raises the
# IRB flag. A check name on such a rule would judge posts the rule never meant code to judge.
NO_CHECK_NAME_TYPES: Final = frozenset({CheckType.MANUAL_ATTESTATION, CheckType.IRB_FLAG})
CHECK_NAME_NOT_ALLOWED: Final = (
    "A {check_type} rule runs no computed check, so it takes no check name."
)


def check_name_fits(check_type: CheckType, check_name: CheckName | None) -> bool:
    return check_name is None or check_type not in NO_CHECK_NAME_TYPES


class IndexBuildState(StrEnum):
    BUILDING = "BUILDING"
    READY = "READY"
    FAILED = "FAILED"


class JobStage(StrEnum):
    """Where a job is inside its execution state. Shown in the UI, so values are part of the API."""

    SUBMITTING = "submitting"
    RETRY_WAIT = "retry_wait"
    RECONCILE = "reconcile"
    WAITING_PROVIDER = "waiting_provider"
    # Provider finished but the worker has no storage configured: the job is parked at this result.
    OUTPUT_READY = "output_ready"
    # The provider reported the generation completed (so billed) and the worker is fetching it.
    FETCHING_OUTPUT = "fetching_output"
    STORED = "stored"


class UploadState(StrEnum):
    """Where a client upload is. Only READY uploads become assets that later steps may use."""

    # Upload URL issued; the client has not completed the upload yet.
    PENDING_UPLOAD = "PENDING_UPLOAD"
    # Upload completed and checked against what was declared; waiting for inspection.
    QUARANTINED = "QUARANTINED"
    SCANNING = "SCANNING"
    READY = "READY"
    REJECTED = "REJECTED"
    # The URL was never used; set by the cleanup job.
    EXPIRED = "EXPIRED"


class UploadPurpose(StrEnum):
    CREATIVE_MEDIA = "creative_media"
    # A policy-source document (PDF or text) uploaded for NRC-4 ingestion; it has no study.
    POLICY_SOURCE = "policy_source"


class UploadReasonCode(StrEnum):
    # Why an upload was rejected, or what it waits on. Sent to clients as reason.code.

    MEDIA_EMPTY = "MEDIA_EMPTY"
    MEDIA_UNSUPPORTED_TYPE = "MEDIA_UNSUPPORTED_TYPE"
    MEDIA_TOO_LARGE = "MEDIA_TOO_LARGE"
    MEDIA_CORRUPT = "MEDIA_CORRUPT"
    TYPE_MISMATCH = "TYPE_MISMATCH"
    SIZE_MISMATCH = "SIZE_MISMATCH"
    CHECKSUM_MISMATCH = "CHECKSUM_MISMATCH"
    MALWARE_DETECTED = "MALWARE_DETECTED"
    INSPECTION_FAILED = "INSPECTION_FAILED"
    SCAN_UNAVAILABLE = "SCAN_UNAVAILABLE"
    STORAGE_UNAVAILABLE = "STORAGE_UNAVAILABLE"
    # Set by the cleanup job on an upload whose file never arrived.
    UPLOAD_EXPIRED = "UPLOAD_EXPIRED"
    # Video checks (app.services.video_probe).
    VIDEO_TOO_LONG = "VIDEO_TOO_LONG"
    VIDEO_UNSUPPORTED_CODEC = "VIDEO_UNSUPPORTED_CODEC"
    VIDEO_UNSUPPORTED_CONTAINER = "VIDEO_UNSUPPORTED_CONTAINER"
    VIDEO_TOO_MANY_FRAMES = "VIDEO_TOO_MANY_FRAMES"
    VIDEO_CORRUPT = "VIDEO_CORRUPT"
    # The probe tool failed or timed out; retried like a scanner outage.
    VIDEO_INSPECTOR_UNAVAILABLE = "VIDEO_INSPECTOR_UNAVAILABLE"


class MediaKind(StrEnum):
    # What a stored file is; derived from its MIME type, never stored on its own.
    IMAGE = "image"
    VIDEO = "video"


class VideoAudioSupport(StrEnum):
    # What a video model offers for sound, as its price quote shows (GET /video-models).
    # NONE: the quote has no audio option (whether the model makes sound anyway is not verified).
    NONE = "none"
    # A priced on/off switch; a caller may still ask for no audio.
    OPTIONAL = "optional"


class ImageKind(StrEnum):
    # The two kinds of image draft: one without words in the image, one that carries image text.
    # Each has its own style template; `recommended_for` in GET /generation-models names the
    # model the picker leads with for each.
    NO_TEXT = "NO_TEXT"
    TEXT = "TEXT"


def media_kind(mime_type: str) -> MediaKind:
    # Unknown types count as images: every stored type before video was one.
    return MediaKind.VIDEO if mime_type in VIDEO_EXTENSIONS else MediaKind.IMAGE


class CleanupReason(StrEnum):
    # Why the upload cleanup job deleted an object version (storage_cleanup_audit.reason).
    UPLOAD_EXPIRED = "UPLOAD_EXPIRED"
    MALWARE_REJECTED = "MALWARE_REJECTED"
    REJECTED_RETENTION = "REJECTED_RETENTION"
    # No upload or asset uses the key.
    STRAY_OBJECT = "STRAY_OBJECT"
    # The key is used, but not this version (a later or earlier copy of a pinned object).
    STRAY_VERSION = "STRAY_VERSION"


class ScanResultStatus(StrEnum):
    # GuardDuty Malware Protection for S3 scan results (event scanResultStatus, and the value of
    # the GuardDutyMalwareScanStatus object tag). Only NO_THREATS_FOUND is clean.
    NO_THREATS_FOUND = "NO_THREATS_FOUND"
    THREATS_FOUND = "THREATS_FOUND"
    UNSUPPORTED = "UNSUPPORTED"
    ACCESS_DENIED = "ACCESS_DENIED"
    FAILED = "FAILED"


class CleanupOutcome(StrEnum):
    # How a deletion intent (storage_cleanup_intents) was settled; NULL while still open.
    DELETED = "DELETED"
    # Storage still held the version: the delete never ran or failed. A later run retries it.
    NOT_DELETED = "NOT_DELETED"


class ArchiveAction(StrEnum):
    # One row of asset_archive_events. Archiving hides a file from the library and blocks new
    # uses; it never deletes the bytes or the asset row.
    ARCHIVED = "archived"
    RESTORED = "restored"


class IdentifiablePerson(StrEnum):
    # The uploader's declaration. It is not proof of consent; the authorization reference is.
    YES = "yes"
    NO = "no"
    UNKNOWN = "unknown"


# Human approval (NRC-12): stored on approvals and approval_invalidations, shown by the API.


class CreativeKind(StrEnum):
    """Which creative an approval or publication is for, and so which table creative_id names."""

    # A generated creative (/creatives).
    CREATIVE = "creative"
    # A validation-only creative: the client's own post, checked and not generated (NRC-40,
    # /client-creatives).
    CLIENT_CREATIVE = "client_creative"


class ApprovalDecision(StrEnum):
    APPROVE = "APPROVE"
    REJECT = "REJECT"
    REQUEST_CHANGES = "REQUEST_CHANGES"


class StaleReason(StrEnum):
    """Why an approval no longer covers what would be published. Once one of these is recorded
    for an approval, the approval stays stale."""

    # A newer creative version exists (an edit of the text, channel, format or language).
    CONTENT_CHANGED = "CONTENT_CHANGED"
    # The version's image is a different stored object than the one approved.
    ASSET_CHANGED = "ASSET_CHANGED"
    # A validation run newer than the approved one exists for the version (for a validation-only
    # creative: another validation report, or the same one with another result).
    VALIDATION_CHANGED = "VALIDATION_CHANGED"
    # The format needs a validated image and the approval has none: a Story approved before
    # NRC-32 added the Story image check. Revalidate and approve again.
    IMAGE_NOT_VALIDATED = "IMAGE_NOT_VALIDATED"
    # Another policy version is active, or none is (activation or retraction).
    POLICY_CHANGED = "POLICY_CHANGED"
    # The study has a newer snapshot than the one the version was written against.
    STUDY_CHANGED = "STUDY_CHANGED"
    STUDY_CLOSED = "STUDY_CLOSED"
    MEDIA_AUTHORIZATION_EXPIRED = "MEDIA_AUTHORIZATION_EXPIRED"
    # The approval's validity period ended.
    EXPIRED = "EXPIRED"
    # A later decision on the creative replaced it.
    SUPERSEDED = "SUPERSEDED"


class InvalidationSource(StrEnum):
    # What recorded an invalidation: the edit itself, the next decision on the creative, the
    # periodic reconcile, or the dispatch guard.
    EDIT = "edit"
    DECISION = "decision"
    RECONCILE = "reconcile"
    DISPATCH = "dispatch"


# Brief fields that only make sense on a post with a link.
LINK_BRIEF_FIELDS: Final = frozenset(
    {BriefField.HEADLINE, BriefField.CALL_TO_ACTION, BriefField.DESTINATION_URL}
)
# Instagram's content publishing API takes JPEG images only.
JPEG: Final = "image/jpeg"
PNG: Final = "image/png"
# The one video type uploads take (VIDEO_EXTENSIONS) and both networks' Reels accept.
MP4: Final = "video/mp4"


@dataclass(frozen=True, slots=True)
class FormatSpec:
    channel: Channel
    aspect_ratio: str
    width_px: int
    height_px: int
    # A post with a link fills all of these, or none. Checked for readiness, never on save,
    # because drafts autosave while the user is still filling them in.
    link_fields: frozenset[BriefField]
    # The type a generated image is stored as (re-encoded at generation).
    mime_type: str
    # Brief fields the channel has no place for: refused on save (an Instagram post has no link).
    refused_fields: frozenset[BriefField] = frozenset()
    # IMAGE: generated or attached, stored as mime_type. VIDEO: an uploaded video of mime_type,
    # framed at aspect_ratio; its duration and shape limits are the channel's short_video rule.
    media_kind: MediaKind = MediaKind.IMAGE


# Keyed by (channel, post_format): the same post format can have another size and stored type on
# another channel. A pair missing here is not offered.
FORMAT_SPECS: Final[Mapping[tuple[Channel, PostFormat], FormatSpec]] = MappingProxyType(
    {
        # The feed shows the headline as the link headline under the image.
        (Channel.FACEBOOK, PostFormat.FEED_IMAGE): FormatSpec(
            Channel.FACEBOOK,
            "1:1",
            1080,
            1080,
            frozenset({BriefField.DESTINATION_URL, BriefField.CALL_TO_ACTION, BriefField.HEADLINE}),
            PNG,
        ),
        # A Story link has a button but no headline.
        (Channel.FACEBOOK, PostFormat.STORY_IMAGE): FormatSpec(
            Channel.FACEBOOK,
            "9:16",
            1080,
            1920,
            frozenset({BriefField.DESTINATION_URL, BriefField.CALL_TO_ACTION}),
            PNG,
        ),
        # Instagram feed image (IG User Media reference): JPEG, 8 MB, 4:5 to 1.91:1, 320 to
        # 1440 px wide. 1:1 because every pinned image model accepts it (4:5 only Ideogram).
        # No link: links in captions are not clickable and the API has no link field.
        (Channel.INSTAGRAM, PostFormat.FEED_IMAGE): FormatSpec(
            Channel.INSTAGRAM,
            "1:1",
            1080,
            1080,
            frozenset(),
            JPEG,
            LINK_BRIEF_FIELDS,
        ),
        # Instagram Story image: JPEG, 8 MB, 9:16 recommended. Published as a Story
        # (content_type "story", NRC-32).
        (Channel.INSTAGRAM, PostFormat.STORY_IMAGE): FormatSpec(
            Channel.INSTAGRAM,
            "9:16",
            1080,
            1920,
            frozenset(),
            JPEG,
            LINK_BRIEF_FIELDS,
        ),
        # Facebook Page Reel (capability record, short_video): MP4, 9:16 only, 3-90 s. The record
        # names no link for a Reel, so the link fields are refused.
        (Channel.FACEBOOK, PostFormat.SHORT_VIDEO): FormatSpec(
            Channel.FACEBOOK,
            "9:16",
            1080,
            1920,
            frozenset(),
            MP4,
            LINK_BRIEF_FIELDS,
            MediaKind.VIDEO,
        ),
        # Instagram Reel (capability record, short_video): MP4 or MOV, 300 MB, 3-900 s, 9:16
        # recommended. Uploads take MP4 only. No link, as for every Instagram post.
        (Channel.INSTAGRAM, PostFormat.SHORT_VIDEO): FormatSpec(
            Channel.INSTAGRAM,
            "9:16",
            1080,
            1920,
            frozenset(),
            MP4,
            LINK_BRIEF_FIELDS,
            MediaKind.VIDEO,
        ),
    }
)


@dataclass(frozen=True, slots=True)
class TextFormatSpec:
    # A post without an image: only the brief rules of FormatSpec apply.
    channel: Channel
    link_fields: frozenset[BriefField]
    refused_fields: frozenset[BriefField] = frozenset()


# Post formats with no image (NRC-14). Kept apart from FORMAT_SPECS so every image path (generation,
# media attach, image size and type) finds no spec for them and refuses them.
TEXT_FORMAT_SPECS: Final[Mapping[tuple[Channel, PostFormat], TextFormatSpec]] = MappingProxyType(
    {
        # A Page feed post with the caption as its message. The link fields match the feed image
        # ones; like an image post, it is published without the link for now.
        (Channel.FACEBOOK, PostFormat.TEXT): TextFormatSpec(
            Channel.FACEBOOK,
            frozenset({BriefField.DESTINATION_URL, BriefField.CALL_TO_ACTION, BriefField.HEADLINE}),
        ),
    }
)
# Formats published as the caption alone (content_type "text"): no image, and a caption is
# required to approve or publish one.
TEXT_POST_FORMATS: Final = frozenset(post_format for _, post_format in TEXT_FORMAT_SPECS)


class VideoStage(StrEnum):
    # One media stage of a video validation (NRC-9); the stage column of video_stage_results.
    TRANSCRIPT = "TRANSCRIPT"
    OCR = "OCR"
    # A few frames of the OCR stage, stored as they are read so a retry skips them.
    OCR_BATCH = "OCR_BATCH"
    JUDGE = "JUDGE"


def format_spec(channel: Channel, post_format: PostFormat) -> FormatSpec | None:
    # The image spec of a post format on a channel; None when the channel does not offer it,
    # or the format has no image (see TEXT_FORMAT_SPECS).
    return FORMAT_SPECS.get((channel, post_format))


def brief_spec(channel: Channel, post_format: PostFormat) -> FormatSpec | TextFormatSpec | None:
    # The link and refused brief fields of a post format on a channel, image or text; None
    # when the channel does not offer it.
    spec = FORMAT_SPECS.get((channel, post_format))
    return spec if spec is not None else TEXT_FORMAT_SPECS.get((channel, post_format))


# ---- Post insights (NRC-45); the analytics schemas re-export these.


class CanonicalMetric(StrEnum):
    VIEWS = "views"
    IMPRESSIONS = "impressions"
    REACH = "reach"
    REACTIONS = "reactions"
    COMMENTS = "comments"
    SHARES = "shares"
    SAVES = "saves"
    CLICKS = "clicks"
    WATCH_TIME = "watch_time"


class InsightPostStatus(StrEnum):
    # Collected on schedule while the post is inside the backfill window.
    ACTIVE = "ACTIVE"
    # Meta says the post no longer exists: collection stops, stored figures stay.
    DELETED = "DELETED"
    # A Story's insights end with the Story (24 hours): collection stops, stored figures stay.
    STORY_EXPIRED = "STORY_EXPIRED"
    # A format whose insights the collector doesn't read (Facebook Page Stories).
    UNSUPPORTED = "UNSUPPORTED"


class CollectionError(StrEnum):
    """Why the last collection of a post gave no figures. Earlier figures stay."""

    # The account was not granted the insights permissions (see the account's granted_scopes).
    PERMISSION_MISSING = "PERMISSION_MISSING"
    # Meta refused the stored token (expired or revoked), or the account is not connected.
    TOKEN_INVALID = "TOKEN_INVALID"  # noqa: S105 - an error code, not a secret
    # The stored token can't be decrypted (wrong TOKEN_ENCRYPTION_KEY, or damaged).
    TOKEN_UNREADABLE = "TOKEN_UNREADABLE"  # noqa: S105 - an error code, not a secret
    ACCOUNT_NOT_CONNECTED = "ACCOUNT_NOT_CONNECTED"
    # Meta's rate limits; the post is tried again after a backoff.
    THROTTLED = "THROTTLED"
    # Any other Meta failure, or no answer.
    META_ERROR = "META_ERROR"


class MetricUnavailableReason(StrEnum):
    """Why one metric of one post has no value. A value is never stored as 0 for these."""

    # Meta doesn't report this metric for this post's format or network.
    UNSUPPORTED_METRIC = "UNSUPPORTED_METRIC"
    # Meta answered without the metric (Instagram figures can take up to 48 hours).
    DATA_DELAYED = "DATA_DELAYED"
    # No collection has read the post yet (new post, or waiting for the next run's budget).
    NOT_COLLECTED_YET = "NOT_COLLECTED_YET"
    # The reasons below come from the post's last collection (CollectionError) or its status.
    PERMISSION_MISSING = "PERMISSION_MISSING"
    TOKEN_INVALID = "TOKEN_INVALID"  # noqa: S105 - a reason code, not a secret
    TOKEN_UNREADABLE = "TOKEN_UNREADABLE"  # noqa: S105 - a reason code, not a secret
    ACCOUNT_NOT_CONNECTED = "ACCOUNT_NOT_CONNECTED"
    THROTTLED = "THROTTLED"
    META_ERROR = "META_ERROR"
    POST_DELETED = "POST_DELETED"
    STORY_EXPIRED = "STORY_EXPIRED"
    UNSUPPORTED_FORMAT = "UNSUPPORTED_FORMAT"


def enum_column[E: StrEnum](enum_cls: type[E]) -> Enum:
    # Store a StrEnum as its string value (VARCHAR), validated on write.
    return Enum(
        enum_cls,
        native_enum=False,
        length=32,
        values_callable=lambda members: [member.value for member in members],
        validate_strings=True,
    )


class CheckCode(StrEnum):
    EMPTY_BUNDLE = "EMPTY_BUNDLE"
    UNREVIEWED_ITEM = "UNREVIEWED_ITEM"
    MISSING_PROVENANCE = "MISSING_PROVENANCE"
    EDGE_TO_UNAPPROVED_NODE = "EDGE_TO_UNAPPROVED_NODE"
    SUPERSEDES_CYCLE = "SUPERSEDES_CYCLE"
    SUPERSEDES_CONFLICT = "SUPERSEDES_CONFLICT"
    CONTRADICTORY_WORDING = "CONTRADICTORY_WORDING"
    UNRESOLVED_EXCEPTION = "UNRESOLVED_EXCEPTION"
    UNSUPPORTED_LANGUAGE = "UNSUPPORTED_LANGUAGE"
    DUPLICATE_OBLIGATION = "DUPLICATE_OBLIGATION"
    EXACT_WORDING_NOT_IN_SOURCE = "EXACT_WORDING_NOT_IN_SOURCE"
    # Activation only: a READY index build no longer matches the approved nodes.
    INDEX_STALE = "INDEX_STALE"


class Command(StrEnum):
    SUBMIT = "submit"
    RETURN_TO_DRAFT = "return_to_draft"
    APPROVE = "approve"
    REJECT = "reject"
    BUILD = "build"
    ACTIVATE = "activate"
    ROLLBACK = "rollback"
    RETIRE = "retire"


# AC6: these commands always name a reason, kept in the audit trail.
REASON_REQUIRED_COMMANDS: Final = frozenset(
    {Command.REJECT, Command.ACTIVATE, Command.ROLLBACK, Command.RETIRE}
)


class ReviewItemKind(StrEnum):
    NODE = "node"
    EDGE = "edge"
    WORDING = "wording"


class GenerationLimitReason(StrEnum):
    # details.reason of GENERATION_LIMIT_REACHED (429), for images and video alike.
    ACTIVE_JOB_LIMIT = "ACTIVE_JOB_LIMIT"
    CREDIT_CEILING = "CREDIT_CEILING"
    # The tenant's monthly allocation can't cover the model's highest price (NRC-43).
    ALLOCATION_EXHAUSTED = "ALLOCATION_EXHAUSTED"


class GenerationRequestReason(StrEnum):
    # details.reason of GENERATION_REQUEST_INVALID: the frontend branches on these.
    MODEL_NOT_ENABLED = "MODEL_NOT_ENABLED"
    IMAGE_TEXT_REQUIRED = "IMAGE_TEXT_REQUIRED"
    # The draft has image text and the chosen model, or the switch for style templates, can't
    # put it in the image.
    IMAGE_TEXT_NOT_SUPPORTED = "IMAGE_TEXT_NOT_SUPPORTED"
    # The text can't go in the model's prompt as it is (for example a line with a quote mark).
    IMAGE_TEXT_INVALID = "IMAGE_TEXT_INVALID"
    BRIEF_TOO_LONG = "BRIEF_TOO_LONG"
    # Video jobs (NRC-10). A video needs its length and aspect ratio; an image job takes neither.
    VIDEO_OPTION_MISSING = "VIDEO_OPTION_MISSING"
    VIDEO_OPTION_NOT_FOR_IMAGE = "VIDEO_OPTION_NOT_FOR_IMAGE"
    # The length is not one the model accepts (details.allowed_seconds).
    DURATION_NOT_ALLOWED = "DURATION_NOT_ALLOWED"
    # Sound was asked of a model with no audio switch.
    AUDIO_NOT_SUPPORTED = "AUDIO_NOT_SUPPORTED"
    ASPECT_RATIO_NOT_SUPPORTED = "ASPECT_RATIO_NOT_SUPPORTED"
    # The clip would cost more than the per-clip cap (details.max_seconds: the longest that fits).
    COST_ABOVE_LIMIT = "COST_ABOVE_LIMIT"


class PolicyAlertKind(StrEnum):
    # What a policy alert (NRC-70) is about; the frontend branches on these.
    # Meta disapproved an ad of the ad account (effective_status DISAPPROVED).
    META_AD_DISAPPROVED = "META_AD_DISAPPROVED"


class AdRefusalReason(StrEnum):
    # details.reason of AD_NOT_ALLOWED for the audience and ad-copy checks (NRC-53); details.rule
    # then says which rule (AudienceRule, AdCopyRule) and details.evidence why. The other reasons
    # (POST_NOT_PUBLISHED, APPROVAL_NOT_FRESH, ...) are still plain strings in ad_runs.
    AUDIENCE_NOT_ALLOWED = "AUDIENCE_NOT_ALLOWED"
    AD_COPY_NOT_ALLOWED = "AD_COPY_NOT_ALLOWED"


class AudienceRule(StrEnum):
    # details.rule when details.reason is AUDIENCE_NOT_ALLOWED: the frontend branches on these.
    SITE_PRESET_UNKNOWN = "SITE_PRESET_UNKNOWN"
    SITE_NOT_IN_STUDY = "SITE_NOT_IN_STUDY"
    RADIUS = "RADIUS"
    AGE_RANGE = "AGE_RANGE"
    STUDY_AGE_RANGE_MISSING = "STUDY_AGE_RANGE_MISSING"
    # The study's age range, cut to the ages NRC may target, holds no age at all.
    AGE_RANGE_EMPTY = "AGE_RANGE_EMPTY"
    AGE_OUTSIDE_STUDY = "AGE_OUTSIDE_STUDY"
    AUDIENCE_INTERESTS_NOT_ALLOWED = "AUDIENCE_INTERESTS_NOT_ALLOWED"
    AUDIENCE_INTEREST_DENIED = "AUDIENCE_INTEREST_DENIED"


class AdCopyRule(StrEnum):
    # details.rule when details.reason is AD_COPY_NOT_ALLOWED. The policy rule behind each is in
    # details.evidence.policy_rule (CH-01 personal attributes, REC-06 payment emphasis).
    AD_COPY_PERSONAL_ATTRIBUTE = "AD_COPY_PERSONAL_ATTRIBUTE"
    AD_COPY_PAYMENT_EMPHASIS = "AD_COPY_PAYMENT_EMPHASIS"
