# Domain errors. Services raise these; the API layer maps each class to an HTTP status.

from collections.abc import Mapping
from typing import ClassVar


class AppError(Exception):
    # Base class for expected, client-visible failures.

    code: ClassVar[str] = "INTERNAL_ERROR"
    default_message: ClassVar[str] = "Unexpected error."
    retryable: ClassVar[bool] = False

    def __init__(
        self, message: str | None = None, *, details: Mapping[str, object] | None = None
    ) -> None:
        self.message = message or self.default_message
        self.details = dict(details) if details else None
        super().__init__(self.message)


class FieldValidationError(AppError):
    # A field check that needs the database. Same body as request validation, so clients map
    # details.fields[].loc to their form fields the same way.
    code = "VALIDATION_FAILED"
    default_message = "The request has invalid fields."

    def __init__(self, field: str | tuple[str, ...], msg: str, error_type: str) -> None:
        # A tuple names a nested field: ("irb", "approval_date") is body.irb.approval_date.
        path = [field] if isinstance(field, str) else list(field)
        super().__init__(
            details={"fields": [{"loc": ["body", *path], "msg": msg, "type": error_type}]}
        )


class TenantNotBoundError(AppError):
    # A programming error: tenant-scoped code ran on a session without bind_tenant. A 500 with the
    # generic message; never served to a client as anything more specific.
    pass


class ValidationJobError(AppError):
    # Worker-only: a validation job can't be checked at all (its creative version or policy
    # version is unreadable or gone). Fails the job with this code; never served by the API.
    code = "VALIDATION_JOB_INVALID"


class VideoStageError(ValidationJobError):
    # Worker-only: a video stage checkpoint is unusable (a malformed key, a summary that is not
    # JSON or is over the size cap, an output key that is a URL). A fault in the stage's code, so
    # never retried: the job fails at once with this code.
    code = "VIDEO_STAGE_INVALID"


class VideoFrameError(ValidationJobError):
    # Worker-only: no usable frames can be taken from a stored video (the tool refused a clip that
    # passed the upload checks, it made none, or a frame is over the providers' size limit).
    # Retrying gives the same result, so the job fails at once with this code.
    code = "VIDEO_FRAME_INVALID"


class VideoProviderConfigError(ValidationJobError):
    # Worker-only: OCR, transcription or the video model refused the worker's access or setup (a
    # missing permission, a model that is not enabled). Retrying gives the same answer and no
    # run would be evidence, so the job fails at once for an operator to fix.
    code = "VIDEO_PROVIDER_CONFIG"


class VideoCostAboveLimitError(ValidationJobError):
    # Worker-only: the estimated cost per video minute is above VIDEO_MAX_COST_USD_PER_MINUTE. The
    # estimate is made before any paid call, so nothing was billed; the same video gives the same
    # estimate, so the job fails at once and is never retried.
    code = "VIDEO_COST_ABOVE_LIMIT"
    default_message = "Checking this video would cost more than the limit per video minute."


class AuthenticationError(AppError):
    code = "UNAUTHENTICATED"
    default_message = "Authentication is required."


class PermissionDeniedError(AppError):
    code = "FORBIDDEN"
    default_message = "You do not have permission for this action."


class SelfApprovalError(PermissionDeniedError):
    # Creator/approver separation (APPROVAL_REQUIRE_SEPARATION): an author approving their own
    # content.
    code = "SELF_APPROVAL_NOT_ALLOWED"
    default_message = "You wrote or generated part of this content, so you cannot approve it."


class NotFoundError(AppError):
    code = "NOT_FOUND"
    default_message = "Resource not found."


class ContextNotAvailableError(NotFoundError):
    # The run exists but stored no policy context (older runs, or retrieval was unavailable and
    # the run recorded a coverage gap). A separate code so the UI can tell it from NOT_FOUND.
    code = "CONTEXT_NOT_AVAILABLE"
    default_message = "No policy context was stored for this validation run."


class RecruitmentFileRejectedError(AppError):
    # The recruitment results file can't be imported at all (NRC-54): not CSV, a patient-data,
    # unknown, missing or repeated column, no rows or too many. details: reason and the columns.
    # The run is still audited; nothing is saved.
    code = "RECRUITMENT_FILE_REJECTED"
    default_message = "The file cannot be imported."


class ConflictError(AppError):
    code = "CONFLICT"
    default_message = "The request conflicts with the current state."


class IdempotencyKeyReusedError(ConflictError):
    code = "IDEMPOTENCY_KEY_REUSED"
    default_message = "This Idempotency-Key was already used with a different request."


class StudySnapshotRefusedError(ConflictError):
    # Saving would change, roll back or mix approved snapshots (the NRC-2 rules), or leave an
    # optional fact unknown; the message says which. details.reason: SOURCE_VERSION_REFUSED,
    # STUDY_EXISTS or UNKNOWN_FACTS (with details.unknown_facts).
    code = "STUDY_SNAPSHOT_REFUSED"
    default_message = "This study snapshot cannot be saved."


class StudyFileRejectedError(AppError):
    # The CSV can't be read as a study file (NRC-72). details: unknown_columns,
    # patient_data_columns, missing_columns, duplicate_columns, or reason. Nothing is saved.
    code = "STUDY_FILE_REJECTED"
    default_message = "The file cannot be imported."


class StudyClosedError(ConflictError):
    code = "STUDY_CLOSED"
    default_message = "The study is closed, so new creatives cannot be started."


class StudySnapshotMissingError(ConflictError):
    code = "STUDY_SNAPSHOT_MISSING"
    default_message = "The study has no approved snapshot yet."


class GenerationNotEligibleError(ConflictError):
    # details.reason says which check failed (e.g. STUDY_CLOSED, or STUDY_NOT_READY with
    # details.missing for an internal draft study).
    code = "GENERATION_NOT_ELIGIBLE"
    default_message = "This creative version cannot be sent for image generation."


class ValidationNotPassedError(ConflictError):
    # details: validation_run_id and status of the latest run for that exact creative version.
    code = "VALIDATION_NOT_PASSED"
    default_message = "This creative version has not passed validation."


class NoActivePolicyError(ConflictError):
    code = "NO_ACTIVE_POLICY"
    default_message = "This tenant has no active policy to validate against."


class PolicyContextUnavailableError(ConflictError):
    # details.reason is a PolicyContextReason (app/models/enums.py). Callers record it as a
    # coverage gap; it must never turn into a PASS.
    code = "POLICY_CONTEXT_UNAVAILABLE"
    default_message = "The policy context for this check could not be built."


class PolicyIndexError(ConflictError):
    # details.reason is a PolicyIndexReason (app/models/enums.py). Raised by the owner-run index
    # build only; the API never builds an index.
    code = "POLICY_INDEX_ERROR"
    default_message = "The policy index could not be built."


class ApprovalManifestMismatchError(ConflictError):
    # The reviewer's manifest hash is not what the server builds now: the content, image,
    # validations, policy or study changed since it was displayed. details: manifest_sha256 and
    # current_version, to reload.
    code = "APPROVAL_MANIFEST_MISMATCH"
    default_message = "The creative changed since you loaded it. Reload and review it again."


class ApprovalNotAllowedError(ConflictError):
    # details: blockers, missing_adjudications, invalid_adjudications,
    # missing_gap_acknowledgements and invalid_gap_acknowledgements (lists).
    code = "APPROVAL_NOT_ALLOWED"
    default_message = "This creative version cannot be approved yet."


class DecisionConflictError(ConflictError):
    # Another decision was recorded since the reviewer loaded the history.
    # details: current_sequence.
    code = "DECISION_CONFLICT"
    default_message = "Someone else decided on this creative first. Reload the history."


class AdDetailsConflictError(ConflictError):
    # The same decision on the same manifest is already recorded with other post-for-ad or IRB
    # details. Decisions are never changed, so the new details are refused, not dropped.
    # details: approval_id and recorded ({post_for_ad, irb}).
    code = "AD_DETAILS_CONFLICT"
    default_message = (
        "This decision is already recorded with different post-for-ad or IRB details. Reload the "
        "history to see them."
    )


class ApprovalNotFreshError(ConflictError):
    # Raised by the dispatch guard. details: approval_id, decision and stale_reasons.
    code = "APPROVAL_NOT_FRESH"
    default_message = "This approval no longer covers the creative as it is now."


class ApprovalPlacementMissingError(ConflictError):
    # Raised by the dispatch guard: the approval or the dispatch does not name a placement field
    # every post needs (the channel account). details: approval_id, missing_from (approval or
    # dispatch) and fields.
    code = "APPROVAL_PLACEMENT_MISSING"
    default_message = "The approval or the dispatch does not say where the post goes."


class ApprovalPlacementMismatchError(ConflictError):
    # Raised by the dispatch guard: the dispatch goes somewhere the approval does not cover
    # (another channel, account, audience, site or link). details: approval_id and fields.
    code = "APPROVAL_PLACEMENT_MISMATCH"
    default_message = "This approval covers a different account or destination."


class ExportNotReadyError(ConflictError):
    code = "EXPORT_NOT_READY"
    default_message = "Generate an image for the current version before exporting."


class AccountNotOfferedError(ConflictError):
    # details: channel and provider_account_id of the first selection the Meta login did not list
    # (ad_account_id for an ads login, NRC-51).
    code = "ACCOUNT_NOT_OFFERED"
    default_message = "That account was not offered by this Meta login."


class ConnectSessionClosedError(ConflictError):
    # details: status of the session (COMPLETED, FAILED or WAITING_FOR_META) or "expired".
    code = "CONNECT_SESSION_CLOSED"
    default_message = "This Meta login can no longer bind accounts; start a new one."


class AdAccountNotReadableError(ConflictError):
    # NRC-54: the set's ad account can't be synced (details.state, or ads_read not granted).
    code = "AD_ACCOUNT_NOT_READABLE"
    default_message = "This ad account can't be read now; connect it again or run its check."


class AdSpendSyncRunningError(ConflictError):
    # NRC-54: another sync of this social set (scheduled or manual) is running.
    code = "AD_SPEND_SYNC_RUNNING"
    default_message = "A sync of this ad account is already running; try again in a minute."
    retryable = True


class AdSpendSyncNotDueError(ConflictError):
    # NRC-54, worker only: the set was listed as due, but another run synced it or put it in
    # backoff since; this run leaves it alone.
    code = "AD_SPEND_SYNC_NOT_DUE"
    default_message = "This ad account is not due for a sync any more."


class AdSpendSyncLeaseLostError(AdSpendSyncRunningError):
    # NRC-54, worker only: a sync outlived its lease and another sync took the set over; the late
    # one writes nothing, so it never puts older figures over newer ones.
    code = "AD_SPEND_SYNC_LEASE_LOST"
    default_message = "Another sync took this ad account over; this one wrote nothing."


class SocialLimitReachedError(ConflictError):
    # A configured social limit (NRC-31) refuses this addition. Nothing existing is removed.
    # details: limit, configured, used, requested, remedy (and social_set_id for per-set limits).
    code = "SOCIAL_LIMIT_REACHED"
    default_message = "This would go over the tenant's configured limit."


class NameTakenError(ConflictError):
    # details.name: the name another social set or access group already uses (case-insensitive).
    code = "NAME_TAKEN"
    default_message = "That name is already used in this tenant."


class AccountProviderMismatchError(ConflictError):
    # A provider-specific action on another provider's account (e.g. a Meta check on a LinkedIn
    # account). details: channel of the account and the endpoint to use instead.
    code = "ACCOUNT_PROVIDER_MISMATCH"
    default_message = "This action belongs to another provider's accounts."


class AccountChannelMismatchError(ConflictError):
    # The account belongs to another provider's flow. details: channel of the account.
    code = "ACCOUNT_CHANNEL_MISMATCH"
    default_message = "This account is managed through another provider's endpoints."


class WrongChannelError(ConflictError):
    # A provider-specific action on another provider's account (e.g. a Meta check on a TikTok
    # account). details: channel (the account's) and use (the path that handles it).
    code = "WRONG_CHANNEL"
    default_message = "This action is for another kind of account."


class AccountNotPublishableError(ConflictError):
    # Checked again right before dispatch (NRC-35, NRC-36). details: reason (the account state,
    # e.g. REVOKED, or permission_missing, token_expired, token_unreadable, no_token) and why.
    code = "ACCOUNT_NOT_PUBLISHABLE"
    default_message = "This account cannot publish now. Check or reconnect it."


class AccountInUseElsewhereError(ConflictError):
    # The provider account is connected (not DISCONNECTED) in another tenant. Says nothing about
    # which tenant. details: channel and account (the provider account id).
    code = "ACCOUNT_IN_USE_ELSEWHERE"
    default_message = (
        "This account is already connected to another workspace. Disconnect it there first."
    )


class JobNotCancellableError(ConflictError):
    # details.state: the job's final state (SUCCEEDED or FAILED).
    code = "JOB_NOT_CANCELLABLE"
    default_message = "This job has already finished."


class JobOperationNotAllowedError(ConflictError):
    # An operator replay or settle the job's state does not allow.
    # details: state (the job's) and reason (why not).
    code = "JOB_OPERATION_NOT_ALLOWED"
    default_message = "This operation is not allowed for the job in its current state."


class UploadNotReceivedError(ConflictError):
    # Complete was called before the file reached storage; upload it, then complete again.
    code = "UPLOAD_NOT_RECEIVED"
    default_message = "The file has not been received yet. Upload it, then complete again."
    retryable = True


class UploadNotPendingError(ConflictError):
    # details.status: the upload's current state.
    code = "UPLOAD_NOT_PENDING"
    default_message = "This upload is no longer waiting for its file."


class PublicationNotAllowedError(ConflictError):
    # details.reason is a BlockReason (app.services.publication_checks), e.g. CREATIVE_EDITED.
    code = "PUBLICATION_NOT_ALLOWED"
    default_message = "This creative version cannot be published to that account now."


class PublicationExistsError(ConflictError):
    # details.publication_id: the live publication of the same version to the same account.
    code = "PUBLICATION_EXISTS"
    default_message = "This version already has a publication for that account."


class PublicationBatchNotAllowedError(ConflictError):
    # NRC-68: one or more accounts of a batch failed their checks, so nothing was created.
    # details.accounts lists every failing account (PublicationBatchRefusal).
    code = "PUBLICATION_BATCH_NOT_ALLOWED"
    default_message = "Some accounts cannot take this post. Nothing was created."


class PublicationStateError(ConflictError):
    # details.state, and details.residual_risk when the post may already be live.
    code = "PUBLICATION_STATE_CONFLICT"
    default_message = "This publication cannot do that in its current state."


class ReconcileNeedsReviewError(ConflictError):
    # No provider id is recorded, so nothing can be looked up safely; a person must check the
    # Page and resolve it (confirmed_published with the post id, or confirmed_not_published).
    code = "RECONCILE_NEEDS_REVIEW"
    default_message = "No provider id was recorded; check the Page and resolve it by hand."


class ScheduleTimeInvalidError(AppError):
    # details.reason: UNKNOWN_TIMEZONE, NONEXISTENT_LOCAL_TIME, AMBIGUOUS_LOCAL_TIME, TOO_SOON or
    # TOO_FAR.
    code = "SCHEDULE_TIME_INVALID"
    default_message = "The scheduled time cannot be used."


class AssetArchivedError(ConflictError):
    # The file was removed from the library; restore it before using it for anything new.
    code = "ASSET_ARCHIVED"
    default_message = "This file was removed from the library. Restore it to use it again."


class MediaAttachNotSupportedError(ConflictError):
    # Attaching an upload is built for Instagram feed images only (NRC-15). details: channel,
    # post_format.
    code = "MEDIA_ATTACH_NOT_SUPPORTED"
    default_message = "Uploaded images can be attached to Instagram feed posts only."


class MediaItemsNotSupportedError(ConflictError):
    # The version can't be a carousel or multi-photo post with these images (NRC-32).
    # details.reason: POST_FORMAT (channel, post_format), MEDIA_ITEM_COUNT (count, min_items,
    # max_items) or MEDIA_TYPE_MISMATCH (position, mime_type).
    code = "MEDIA_ITEMS_NOT_SUPPORTED"
    default_message = "These images can't be one post on this version's network."


class MediaNotConvertibleError(AppError):
    # The upload cannot be made into an image Instagram takes. details.reason: MEDIA_TOO_SMALL,
    # MEDIA_TOO_LARGE, MEDIA_CORRUPT, MEDIA_UNSUPPORTED_TYPE or MEDIA_CHANGED (the stored file no
    # longer matches its recorded hash).
    code = "MEDIA_NOT_CONVERTIBLE"
    default_message = "This image cannot be prepared for this post."


class AssetInUseError(ConflictError):
    # details.creatives: the drafts showing this file as their current image or listing it in
    # their current image list (NRC-32).
    code = "ASSET_IN_USE"
    default_message = "This file is in use. Remove it from the drafts that use it first."


class PolicySourceUploadNotReadyError(ConflictError):
    # details.status: the upload's current state. Only a READY policy upload can become a source.
    code = "POLICY_SOURCE_UPLOAD_NOT_READY"
    default_message = "This upload has not passed its checks yet, so it cannot become a source."


class PolicyBundleStateError(ConflictError):
    # details.state: the bundle's lifecycle state; details.allowed: the states the command needs.
    code = "POLICY_BUNDLE_STATE"
    default_message = "The policy bundle is not in a state that allows this."


class PolicyBundleHasIssuesError(ConflictError):
    # details.issues: [{code, subject, message}] from the bundle checks. Fix them, then retry.
    code = "POLICY_BUNDLE_HAS_ISSUES"
    default_message = "The policy bundle has open issues and cannot be approved."


class PolicyItemInvalidError(ConflictError):
    # A graph change the bundle cannot take, e.g. approving an edge without provenance.
    code = "POLICY_ITEM_INVALID"
    default_message = "This change cannot be applied to the policy bundle."


class UploadNotAcceptedError(AppError):
    # The declared file breaks a configured limit. details.field names the field; the limits
    # are in GET /assets/upload-limits.
    code = "UPLOAD_NOT_ACCEPTED"
    default_message = "This file cannot be uploaded."


class UnsupportedMediaError(AppError):
    # A stored file that no longer passes today's limits (e.g. the clip limit was lowered after it
    # was uploaded). details.reason is an UploadReasonCode (app/models/enums.py).
    code = "UNSUPPORTED_MEDIA"
    default_message = "This file can no longer be used for this check."


class UnknownTimeZoneError(AppError):
    # An analytics time_zone that is not an IANA zone name the database knows. details.field
    # names the query parameter.
    code = "UNKNOWN_TIME_ZONE"
    default_message = "time_zone must be an IANA time zone name, e.g. Asia/Kolkata or UTC."


class PolicyLimitError(ConflictError):
    # POLICY_MAX_OPEN_BUNDLES_PER_TENANT or POLICY_MAX_ITEMS_PER_BUNDLE reached; details.limit.
    # Not retryable: a place frees only when a bundle in review is approved or rejected, or an
    # item is rejected (rejected items don't count).
    code = "POLICY_LIMIT_REACHED"
    default_message = "This policy limit has been reached."


class UploadLimitError(AppError):
    # The tenant has UPLOAD_MAX_PENDING_PER_TENANT uploads in progress.
    code = "UPLOAD_LIMIT_REACHED"
    default_message = (
        "Too many uploads are in progress. Try again when one has finished processing."
    )
    retryable = True


class GenerationLimitError(AppError):
    # details.reason is a GenerationLimitReason: ACTIVE_JOB_LIMIT, CREDIT_CEILING or
    # ALLOCATION_EXHAUSTED.
    code = "GENERATION_LIMIT_REACHED"
    default_message = "The tenant's generation limit is reached. Try again later."
    retryable = True


class ValidationLimitError(AppError):
    # Too many validations queued or running for the tenant (VALIDATION_MAX_ACTIVE_JOBS_PER_TENANT).
    code = "VALIDATION_LIMIT_REACHED"
    default_message = "Too many validations are running. Try again when one finishes."
    retryable = True


class AnalyticsExportLimitError(AppError):
    # The tenant has ANALYTICS_EXPORT_MAX_ACTIVE_PER_TENANT exports queued or running.
    code = "ANALYTICS_EXPORT_LIMIT_REACHED"
    default_message = "Too many exports are being prepared. Try again when one is ready."
    retryable = True


class AnalyticsExportNotReadyError(ConflictError):
    # details.state: queued or running (try again later), or failed (request a new export).
    code = "ANALYTICS_EXPORT_NOT_READY"
    default_message = "This export has no file to download."


class AnalyticsExportExpiredError(AppError):
    # Past its retention: the file is deleted or about to be. Request a new export.
    code = "ANALYTICS_EXPORT_EXPIRED"
    default_message = "This export has expired. Request a new one."


class ValidationBudgetError(AppError):
    # NRC-26: the tenant's validation spend in the last 24 hours plus the new jobs' worst case
    # would pass VALIDATION_DAILY_BUDGET_USD_PER_TENANT. Spend leaves the window 24 hours after
    # it was recorded, so a retry within a day succeeds.
    code = "VALIDATION_DAILY_BUDGET_REACHED"
    default_message = "The daily validation budget is used up. Try again tomorrow."
    retryable = True


class AdSpendSyncTooSoonError(AppError):
    # NRC-54: a sync asked for within AD_SPEND_MANUAL_MIN_INTERVAL_SECONDS of the last attempt or
    # request, or while Meta's rate limit is cooling down. details.retry_after_at: when it may.
    code = "AD_SPEND_SYNC_TOO_SOON"
    default_message = "This ad account was synced or asked for moments ago; try again later."
    retryable = True


class GenerationRequestError(AppError):
    # details.reason is a GenerationRequestReason.
    code = "GENERATION_REQUEST_INVALID"
    default_message = "This generation request cannot be accepted."


class VersionRequiredError(AppError):
    code = "PRECONDITION_REQUIRED"
    default_message = 'Send If-Match with the version you edited, e.g. If-Match: "3".'


class VersionConflictError(AppError):
    code = "VERSION_CONFLICT"
    default_message = "The creative changed since you loaded it. Reload and reapply your edit."


class DependencyUnavailableError(AppError):
    code = "DEPENDENCY_UNAVAILABLE"
    default_message = "A required service is temporarily unavailable."
    retryable = True


class VideoToolUnavailableError(DependencyUnavailableError):
    # The video tool (ffmpeg) could not start or ran past its timeout and was killed. The clip is
    # inside every upload limit, so a slow or busy pod is the likelier cause: retryable, within
    # the job's attempts and deadline.
    code = "VIDEO_TOOL_UNAVAILABLE"
    default_message = "The video tool is not available right now."


class PolicySourceStorageUnavailableError(DependencyUnavailableError):
    # POLICY_SOURCE_BUCKET is not set: policy uploads never fall back to the media bucket. An
    # operator fixes it; waiting does not help.
    code = "POLICY_STORAGE_UNAVAILABLE"
    default_message = "Policy file storage is not available."
    retryable = False


class InvalidSignedRequestError(AppError):
    # A Meta or Threads callback whose signed_request is missing, malformed, expired, not
    # HMAC-SHA256 or signed with another secret. One message for every case: the answer must
    # not help anyone forge one.
    code = "INVALID_SIGNED_REQUEST"
    default_message = "The signed request is not valid."


class FeatureNotAvailableError(AppError):
    code = "NOT_IMPLEMENTED"
    default_message = "This endpoint is part of the agreed contract but is not implemented yet."


class RecruitmentImportDisabledError(FeatureNotAvailableError):
    # NRC-54: the manual recruitment import is switched off (RECRUITMENT_IMPORT_ENABLED, off by
    # default). NRC Connect's recruitment module is the system of record.
    code = "RECRUITMENT_IMPORT_DISABLED"
    default_message = "The recruitment results import is switched off here."


class UnmappedRecruitmentStageError(AppError):
    # NRC-54: the recruitment module sent a stage that is not in STAGE_GROUPS. Nothing is
    # written; the stage list must be mapped first. details.stages names them.
    code = "RECRUITMENT_STAGE_UNMAPPED"
    default_message = "A recruitment stage has no stage group."


class AdNotAllowedError(ConflictError):
    # NRC-52: a check refused creating or activating an ad. details.reason says which one (e.g.
    # POST_NOT_PUBLISHED, APPROVAL_NOT_FRESH, STUDY_NOT_RECRUITING, STUDY_NOT_READY,
    # SPEND_CAP_MISSING, AD_ACCOUNT_NOT_READY, AUDIENCE_NOT_ALLOWED, AD_COPY_NOT_ALLOWED); the
    # audience and copy reasons are AdRefusalReason and add details.rule and details.evidence.
    code = "AD_NOT_ALLOWED"
    default_message = "This ad cannot be run."


class AdRunExistsError(ConflictError):
    # One ad run per publication; details.ad_run_id is the existing one.
    code = "AD_RUN_EXISTS"
    default_message = "This post already has an ad run."


class AdRunStateError(ConflictError):
    # details.state, and details.pending_operation when a Meta change is still in flight.
    code = "AD_RUN_STATE_CONFLICT"
    default_message = "The ad run is not in a state that allows this."


class AdsStoppedError(ConflictError):
    code = "ADS_STOPPED"
    default_message = "Ads are stopped for this tenant (emergency stop)."


class SpendCapExceededError(ConflictError):
    # details: month, cap, committed, requested, currency (basic units).
    code = "SPEND_CAP_EXCEEDED"
    default_message = "This budget could take the study over its monthly ad spend cap."


class SecondPersonRequiredError(PermissionDeniedError):
    # Two-person rule for ads: whoever created the run or asked for the budget change cannot
    # also activate or approve it.
    code = "SECOND_PERSON_REQUIRED"
    default_message = "A second person must approve this: you created or requested it."


class AdInputError(AppError):
    # A budget, date or audience value outside what is allowed. details.field and details.limit.
    code = "AD_INPUT_INVALID"
    default_message = "The ad settings are outside the allowed limits."


class MetaAdsRefusedError(AppError):
    # Meta refused a change to a live ad (pause, activate, budget). details.meta_code,
    # details.meta_subcode. Nothing changed in Marketing; retrying may help when retryable.
    code = "META_REFUSED"
    default_message = "Meta refused the change; nothing changed."
