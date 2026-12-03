# Domain errors of the validation-only flow. Each subclasses a mapped AppError, so the API layer
# picks the HTTP status from the class hierarchy (app.api.errors).

from app.core.errors import (
    AppError,
    ConflictError,
    FeatureNotAvailableError,
    UploadNotAcceptedError,
)


class ReplayMissingError(AppError):
    # 500: a completed Idempotency-Key always has its stored response; a missing one is a fault.
    code = "REPLAY_MISSING"
    default_message = "The original response of this request could not be found."


class CorrectionsNotAvailableError(FeatureNotAvailableError):
    code = "CORRECTIONS_NOT_AVAILABLE"
    default_message = "Correction proposals (NRC-11) are not available yet."


class RegenerationNotAvailableError(FeatureNotAvailableError):
    # Nothing was started and nothing was charged.
    code = "REGENERATION_NOT_AVAILABLE"
    default_message = "Paid regeneration is not available yet. Replace the media by hand."


class ReportRequiredError(ConflictError):
    code = "REPORT_REQUIRED"
    default_message = "Validate the current version before asking for corrections."


class ReportInputsChangedError(ConflictError):
    # The version's stored content (hash or a media pin) is not what the report checked.
    code = "REPORT_INPUTS_CHANGED"
    default_message = "The content no longer matches what this report checked. Validate again."


class CorrectionNotOpenError(ConflictError):
    # details.status: the proposal's status (ACCEPTED, REJECTED or SUPERSEDED).
    code = "CORRECTION_NOT_OPEN"
    default_message = "This correction was already decided or no longer applies."


class CorrectionNotApplicableError(ConflictError):
    code = "CORRECTION_NOT_APPLICABLE"
    default_message = "The text this correction was made for has changed."


class AutomatedEditUnsupportedError(ConflictError):
    # details.options: the safe alternatives (manual replacement, paid regeneration opt-in).
    code = "AUTOMATED_EDIT_UNSUPPORTED"
    default_message = (
        "This change can't be made automatically. Replace the media by hand, or opt in to a "
        "paid regeneration."
    )


class EstimateChangedError(ConflictError):
    # details.estimate_max_usd: the current estimate to show and confirm again.
    code = "ESTIMATE_CHANGED"
    default_message = "The cost estimate changed. Review it and confirm again."


class ContentNotAcceptedError(UploadNotAcceptedError):
    # 422: the new version would hold nothing, or more media than its post format takes.
    code = "CONTENT_NOT_ACCEPTED"
    default_message = "This content can't be validated in this form."
