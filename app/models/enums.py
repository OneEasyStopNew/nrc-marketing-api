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
    """Where recruitment stands at a moment: the snapshot's status read against its dates."""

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


class Language(StrEnum):
    # Spanish is planned; unsupported languages are rejected until they are evaluated.
    EN = "en"


class PolicyLanguage(StrEnum):
    # Policy text may be Spanish before the public Language enum accepts it (F33).
    EN = "en"
    ES = "es"


class Channel(StrEnum):
    # Networks a creative is made for and a media authorization can cover. FORMAT_SPECS says
    # which post formats each channel offers.
    FACEBOOK = "facebook"
    INSTAGRAM = "instagram"


class PostFormat(StrEnum):
    # Channel-neutral shapes of a post; the size and stored type come from FORMAT_SPECS for the
    # creative's (channel, post_format) pair.
    FEED_IMAGE = "feed_image"
    # Published as a Story on either network (content_type "story", NRC-32).
    STORY_IMAGE = "story_image"
    # A Reel on either network (content_type "short_video"): an uploaded video (NRC-3), checked
    # by video validation (NRC-9). Never generated.
    SHORT_VIDEO = "short_video"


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
    """Why an index build was refused: details.reason of POLICY_INDEX_ERROR (owner-run build)."""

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


class PolicyContextReason(StrEnum):
    """Why no policy context was built. Sent as details.reason of POLICY_CONTEXT_UNAVAILABLE (409)
    and in brackets in a validation run's coverage gap; the frontend branches on these values."""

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
    """Why the model's answer was rejected (app.services.judging). Shown in brackets in the
    reason of each rule the model should have decided; the frontend branches on these values."""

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
    """What the video judge reports it could not assess (app.services.video_judging). The values
    are the words its prompt asks for; the frontend branches on them."""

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
    TRANSCRIPT_FAILED = "TRANSCRIPT_FAILED"
    # The audio track exists but does not decode (corrupt or truncated stream).
    AUDIO_UNDECODABLE = "AUDIO_UNDECODABLE"


class FrameStrategy(StrEnum):
    """How frames were chosen (coverage manifest)."""

    # One frame every `interval_ms` from 0. Sampling, never all-frame verification.
    FIXED_INTERVAL = "FIXED_INTERVAL"


class VideoCoverageReason(StrEnum):
    """Why a video's coverage can't support a PASS; sent in a coverage gap's reason, in
    parentheses ("... incomplete (CODE: detail)."). The frontend branches on these values."""

    TRANSCRIPT_FAILED = "TRANSCRIPT_FAILED"
    LANGUAGE_NOT_SUPPORTED = "LANGUAGE_NOT_SUPPORTED"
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
    """Why a validation job finished without the model's answer. Shown like JudgeFailure."""

    # The job's deadline passed before the model was called.
    DEADLINE_PASSED = "DEADLINE_PASSED"
    # Throttled or unavailable on every attempt the job allows.
    MODEL_UNAVAILABLE = "MODEL_UNAVAILABLE"
    # Refused in a way retrying can't fix (configuration, rejected request); the log has the code.
    MODEL_REJECTED = "MODEL_REJECTED"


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


class CheckType(StrEnum):
    """What makes the final decision for a rule: code alone, or the model after a phrase check."""

    DETERMINISTIC = "deterministic"
    SEMANTIC = "semantic"
    # Policy bundle v0.3: a person attests it (e.g. IRB approval of the exact version); no model.
    MANUAL_ATTESTATION = "manual_attestation"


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
    """Why an upload was rejected, or what it waits on. Sent to clients as reason.code."""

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
    # A validation run newer than the approved one exists for the version.
    VALIDATION_CHANGED = "VALIDATION_CHANGED"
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


class VideoStage(StrEnum):
    # One media stage of a video validation (NRC-9); the stage column of video_stage_results.
    TRANSCRIPT = "TRANSCRIPT"
    OCR = "OCR"
    # A few frames of the OCR stage, stored as they are read so a retry skips them.
    OCR_BATCH = "OCR_BATCH"
    JUDGE = "JUDGE"


def format_spec(channel: Channel, post_format: PostFormat) -> FormatSpec | None:
    """The spec of a post format on a channel; None when the channel does not offer it."""
    return FORMAT_SPECS.get((channel, post_format))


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
