"""Brief and caption validation (NRC-7).

Each run first gathers the policy context for its text (NRC-5: rules selected by their
conditions, their evidence and a search). The outcome comes from exactly the rules that context
selected: code checks first (phrases, exact wording, study facts), then the model check of the
semantic rules the code left open. A run with no context falls back to the legacy JSONB rules
and can't pass.

Every brief or caption run is a worker job (decided 23 Nov): POST queues it (202 QUEUED) and the
worker builds the context, runs the checks and, when VALIDATION_MODEL_MODE is on, the model
(app.services.validation_jobs), then inserts the run under the job's id. Until then GET answers
from the job. With the model off, semantic rules stay UNABLE_TO_ASSESS, so the run needs review.
A finished definite result (PASS, FAIL, or a NEEDS_REVIEW with nothing left open; see
_DEFINITE_NEEDS_REVIEW) with an equal reuse key (same content, configuration and dependency
versions) is copied instead of checked again.

Runs are insert-only: a run is written once, finished. Image validation (NRC-8) is admitted here:
POST pins the exact asset version and queues a job of its own kind with its own per-tenant limit
(IMAGE_VALIDATION_MODE off answers 501); the worker pipeline that runs it is
app.services.image_validation_jobs. Video validation (NRC-9) is admitted the same way
(VIDEO_VALIDATION_MODE off answers 501, its own kind and limits); the worker pipeline is
app.services.video_validation_jobs.
"""

import hashlib
import json
import logging
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from types import MappingProxyType
from typing import Final
from uuid import UUID, uuid4

from pydantic import Field
from sqlalchemy import ColumnElement, and_, func, literal_column, or_, select
from sqlalchemy import text as sql_text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.access import TenantContext
from app.core.config import Settings
from app.core.errors import (
    FeatureNotAvailableError,
    NoActivePolicyError,
    NotFoundError,
    PolicyContextUnavailableError,
    UnsupportedMediaError,
    ValidationBudgetError,
    ValidationJobError,
    ValidationLimitError,
)
from app.core.media_types import IMAGE_EXTENSIONS, VIDEO_EXTENSIONS
from app.models import (
    Asset,
    ClientCreativeVersion,
    Creative,
    CreativeVersion,
    Job,
    MediaUpload,
    OutboxEvent,
    PolicyRuleRecord,
    StudySnapshot,
    ValidationRun,
    ValidationSpend,
)
from app.models.enums import (
    Channel,
    CheckType,
    ExecutionState,
    Language,
    Outcome,
    PolicyContextReason,
    PolicyLanguage,
    PostFormat,
    ValidationInputKind,
    ViolationOutcome,
)
from app.schemas.assets import AssetOrigin
from app.schemas.common import ApiModel
from app.schemas.policies import PolicyBundleRead
from app.schemas.tenancy import StudyFacts
from app.schemas.uploads import AuthorizationStatus
from app.schemas.validations import (
    CoverageGap,
    CoverageGapCode,
    Finding,
    GateResult,
    IrbFlag,
    IrbModelCheck,
    RuleResult,
    RuleResultValue,
    SourceReference,
    ValidationAccepted,
    ValidationCreate,
    ValidationRunRead,
    ValidationRunSummary,
    VideoCoverage,
)
from app.services import (
    idempotency,
    irb_flag,
    irb_judging,
    irb_rules,
    judging,
    policies,
    policy_evidence,
    rules,
)
from app.services.creatives import visible_to
from app.services.policy_context import (
    ContextRequest,
    ContextScope,
    PolicyContextProvider,
    StoredManifest,
)
from app.services.policy_context.manifest import MAX_STATEMENT_CHARS, ContextManifest, Statement
from app.services.providers.ocr import engine_version_for, video_engine_version_for
from app.services.providers.text_judge import image_judge_model_id, judge_model_id
from app.services.providers.video import transcribe_engine_version_for, video_judge_model_id
from app.services.spend import usd_micros
from app.services.uploads import REASONS, authorization_status
from app.services.validation_spend import BUDGET_WINDOW
from app.services.video_judging import VIDEO_PROMPT_TEMPLATE_VERSION
from app.services.video_probe import stored_video_refusal

VALIDATE_ROUTE: Final = "POST /validations"
# Postgres "query_canceled": a statement hit statement_timeout.
QUERY_CANCELED_SQLSTATE: Final = "57014"
# Recorded when the policy context couldn't be gathered; the rule checks still ran. The reason
# in brackets says why (e.g. GRAPH_MISSING); the gap's code is CONTEXT_UNAVAILABLE.
CONTEXT_UNAVAILABLE_GAP: Final = (
    "Policy evidence was not gathered for this run ({reason}), so its mandatory rules can't be "
    "assessed."
)
# Saved on each mandatory rule (that didn't fail) of a run without policy context.
CONTEXT_UNAVAILABLE_RULE: Final = "No policy context was gathered for this rule."
# Job kinds for validation: internal, never accepted by POST /creative-jobs (JobKind is that
# route's contract). Plain strings, like jobs.kind.
JOB_KIND_BY_INPUT: Final = MappingProxyType(
    {
        ValidationInputKind.BRIEF: "brief_validation",
        ValidationInputKind.TEXT: "text_validation",
        ValidationInputKind.IMAGE_TEXT: "image_text_validation",
    }
)
INPUT_BY_JOB_KIND: Final = MappingProxyType({v: k for k, v in JOB_KIND_BY_INPUT.items()})
# The job kind of an image validation (NRC-8): its own kind, handler and per-tenant limit, never
# in VALIDATION_JOB_KINDS (the text limit and the text worker handler).
IMAGE_JOB_KIND: Final = "image_validation"
# The same for a video validation (NRC-9): its own kind and per-tenant limits.
VIDEO_JOB_KIND: Final = "video_validation"
MEDIA_JOB_KIND_BY_INPUT: Final = MappingProxyType(
    {ValidationInputKind.IMAGE: IMAGE_JOB_KIND, ValidationInputKind.VIDEO: VIDEO_JOB_KIND}
)
MEDIA_INPUT_BY_JOB_KIND: Final = MappingProxyType(
    {v: k for k, v in MEDIA_JOB_KIND_BY_INPUT.items()}
)
# Part of a video's reuse key. A change to the pipeline itself (a stage, how the stages' results
# are combined) that no setting or version in the key's "video" part shows bumps this, so a stored
# result is never reused across it. v1: the worker pipeline of NRC-9 (frames and OCR, transcript,
# one video model call, the code checks, the coverage rules). v2: a low-confidence OCR line counts
# only when it holds a real word; the sound is checked to decode before it is transcribed; a
# container a little longer than its picture is covered. v3: a verified judge gap about the
# language or the decoding of the speech makes the speech unchecked, as a transcript in another
# language does. v4: a quoted finding is placed where the quote is shown or spoken, and each
# required wording of the study is looked for by itself. v5: speech counts as in a supported
# language only above the language floor, or when a transcription with no language restriction
# names the languages; else the speech's language is unverified. v6: the run keeps the on-screen
# text and speech it read (result.ocr), which validation-only cross-media checks need.
VIDEO_PIPELINE_VERSION: Final = "video-pipeline-v6"
# The job of a text set that proposes rewrites once its fields are checked (app.services.
# text_suggestions); its id is the set's id. It runs on the same event and counts toward the
# same per-tenant limit.
TEXT_SUGGESTION_JOB_KIND: Final = "text_suggestion"
# The cross-media check of a validation-only version (NRC-40). Its run is a text run, so it has
# no input kind; in VALIDATION_JOB_KINDS it shares the text jobs' tenant limit, daily budget and
# worker handler.
CROSS_MEDIA_JOB_KIND: Final = "cross_media_validation"
VALIDATION_JOB_KINDS: Final = (*INPUT_BY_JOB_KIND, TEXT_SUGGESTION_JOB_KIND, CROSS_MEDIA_JOB_KIND)
# Its own outbox event type, so validation never queues behind (or runs with) paid generation.
VALIDATION_RUN_EVENT: Final = "validation.run"
# Only a definite result is reused. PASS and FAIL always are. NEEDS_REVIEW is when nothing in it
# was left open (F73): no rule UNABLE_TO_ASSESS and no coverage gap, e.g. only an optional rule
# failed. One from a failed or skipped model call, or with missing policy context, runs again.
_REUSABLE: Final = (Outcome.PASS, Outcome.FAIL)
_UNASSESSED_RULE: Final[ColumnElement[str]] = literal_column(
    f"""'$.rule_results[*] ? (@.result == "{RuleResultValue.UNABLE_TO_ASSESS.value}")'::jsonpath"""
)
_DEFINITE_NEEDS_REVIEW: Final = and_(
    ValidationRun.outcome == Outcome.NEEDS_REVIEW,
    func.jsonb_array_length(ValidationRun.result["coverage_gaps"]) == 0,
    ~func.jsonb_path_exists(ValidationRun.result, _UNASSESSED_RULE),
)

# A run whose "Check IRB" model call could not answer (NRC-67) is not copied: the next equal
# request asks again, so a one-off outage does not pin missing suggestions for the day.
_IRB_MODEL_ANSWERED: Final = (
    func.coalesce(ValidationRun.result["irb_flag"]["model_check"].astext, "")
    != IrbModelCheck.UNAVAILABLE.value
)

logger = logging.getLogger(__name__)


class StoredOcr(ApiModel):
    # What an image run's OCR, or a video run's OCR and transcript, read, and how far to trust it.
    # Kept so validation-only reports can check the caption and the media text together (NRC-40
    # cross-media). Never logged and never returned by the API.
    text: str
    # Words of an image, lines of a video, read below the minimum confidence.
    low_confidence_words: int = 0
    is_simulated: bool = False
    # False: part of a video was not read (a frame or stretch left out, speech not transcribed).
    # Stored only then, so an image run's entry is unchanged.
    complete: bool = Field(default=True, exclude_if=lambda value: value)


class StoredResult(ApiModel):
    # The JSONB result column, validated on the way in and out. ocr: image runs whose text was
    # read; None for text runs, for an image whose text could not be read, and for older runs.
    gates: list[GateResult]
    rule_results: list[RuleResult]
    findings: list[Finding]
    coverage_gaps: list[CoverageGap]
    ocr: StoredOcr | None = None
    # Video runs only; left out of the stored JSON for image and text runs.
    video_coverage: VideoCoverage | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    # None: the run was stored before the IRB flag existed, so it was never checked (not "no").
    irb_flag: IrbFlag | None = None


@dataclass(frozen=True, slots=True)
class BriefOutcome:
    # The latest finished brief run of a version, for the generation gate.
    validation_run_id: UUID
    outcome: Outcome
    policy_bundle_version: int


@dataclass(frozen=True, slots=True)
class ImageOutcome:
    # The latest finished run for one exact image, for the approval gate.
    validation_run_id: UUID
    outcome: Outcome
    policy_bundle_version: int


@dataclass(frozen=True, slots=True)
class Target:
    # The exact creative version under check and the study snapshot it was written against.
    prompt: str
    caption: str | None
    language: Language
    channel: Channel
    post_format: PostFormat
    facts: StudyFacts
    study_id: UUID
    snapshot_id: UUID
    snapshot_version: int
    # The words to render inside the image; None when the image has no text.
    image_text: str | None = None

    def text(self, kind: ValidationInputKind) -> str:
        # "" when the version has no text in that field.
        match kind:
            case ValidationInputKind.BRIEF:
                return self.prompt
            case ValidationInputKind.TEXT:
                return self.caption or ""
            case ValidationInputKind.IMAGE_TEXT:
                return self.image_text or ""
            case _:
                # An image has no text of its own (it is checked by NRC-8's own flow).
                return ""


@dataclass(frozen=True, slots=True)
class AssetPin:
    # The exact stored image or video a validation checks. Assets are immutable rows, so an edit or
    # an overlay is a new asset with a new hash and never reuses this pin's result.
    asset_id: UUID
    checksum_sha256: str
    s3_version_id: str | None
    # The upload's authorization state when the pin was made (None for a generated image), part
    # of the reuse key: a result is never reused once the authorization behind it has changed or
    # expired.
    authorization: str | None = None


@dataclass(frozen=True, slots=True)
class MediaAuthorizationState:
    # What the image's usage authorization allows at one moment, for the media gate.

    # A short stable text for the reuse key, e.g. "RECORDED/permitted".
    key: str
    # Why the media gate needs a person, or None when nothing blocks.
    hold: str | None


AUTHORIZATION_HOLD: Final = (
    "The image's usage authorization is {state}, so the media gate needs a person's review "
    "before this image can be used."
)
CHANNEL_HOLD: Final = (
    "The image's usage authorization does not cover this creative's channel, so the media gate "
    "needs a person's review before this image can be used."
)


def media_authorization_state(
    upload: MediaUpload | None, channel: Channel, now: datetime
) -> MediaAuthorizationState | None:
    """The authorization state of an uploaded image at `now`; None for a generated one (no
    upload, nothing to authorize).

    Missing or expired authorization blocks the media gate (NRC-8, acceptance criterion 6); so
    does an authorization on record whose permitted channels (when it lists any) leave this one
    out. A declaration that no identifiable person appears blocks nothing: it is a declaration,
    not a check.
    """
    if upload is None:
        return None
    status = authorization_status(
        upload.identifiable_person,
        upload.usage_authorization_ref,
        upload.authorization_expires_at,
        now,
    )
    # The stored values as they are: one that is no longer a Channel never matches, so it can only
    # narrow what is permitted (an empty list means none recorded).
    channel_ok = not upload.permitted_channels or channel.value in upload.permitted_channels
    hold: str | None = None
    if status in {AuthorizationStatus.MISSING, AuthorizationStatus.EXPIRED}:
        hold = AUTHORIZATION_HOLD.format(state=status.value)
    elif status is AuthorizationStatus.RECORDED and not channel_ok:
        hold = CHANNEL_HOLD
    return MediaAuthorizationState(
        key=f"{status.value}/{'permitted' if channel_ok else 'channel_not_permitted'}", hold=hold
    )


@dataclass(frozen=True, slots=True)
class Judged:
    # How the model check went, for the run's audit columns.
    model_id: str | None = None
    prompt_version: str | None = None
    attempts: int | None = None


async def create_validation(
    db: AsyncSession,
    ctx: TenantContext,
    body: ValidationCreate,
    idempotency_key: str,
    settings: Settings,
) -> tuple[ValidationAccepted, bool]:
    """Queue a brief, caption, image or video for the worker, or reuse an equal finished run.
    Returns it and whether this was a replay.

    Raises:
        FeatureNotAvailableError: image or video input while its mode setting is off.
        NotFoundError: no such creative or version visible to the caller, or an asset that is not
            visible, not of the asked kind, or not this creative's (an upload of its study, or
            its own generated image).
        UnsupportedMediaError: a video that breaks today's limits (recorded before they changed).
        ValidationLimitError: too many validations of the kind queued or running for the tenant,
            or the daily limit of images or videos reached.
        ValidationBudgetError: the tenant's daily validation budget would be passed.
        NoActivePolicyError: the tenant has no policy to validate against.
        IdempotencyKeyReusedError: the key was used before with a different body.
    """
    kind = body.input_kind
    is_media = kind in MEDIA_JOB_KIND_BY_INPUT
    require_enabled(kind, settings)
    fingerprint = idempotency.request_hash(ctx.principal.sub, body)
    existing_id = await idempotency.claim(
        db, ctx.tenant_id, VALIDATE_ROUTE, idempotency_key, fingerprint
    )
    if existing_id is not None:
        return ValidationAccepted(
            job_id=existing_id,
            validation_run_id=existing_id,
            state=await _state_of(db, ctx.tenant_id, existing_id),
        ), True

    target = await load_target(db, visible_to(ctx), body.creative_id, body.creative_version)
    asset = (
        await load_asset_pin(
            db,
            ctx,
            AssetRequest(
                kind, body.creative_id, body.asset_id, target.channel, datetime.now(tz=UTC)
            ),
            settings,
        )
        if is_media and body.asset_id is not None
        else None
    )
    policy = await active_policy(db, ctx)
    # An image or video run's content is the asset's pinned hash (in the key), not text.
    text = "" if is_media else target.text(kind)
    now = datetime.now(tz=UTC)
    key = reuse_key(kind, text, target, policy, settings, now.date(), asset)
    reused = await reusable(db, ctx.tenant_id, key)
    if reused is None:
        await admission_lock(db, ctx.tenant_id)
        in_flight = await joinable(db, ctx.tenant_id, body.creative_id, body.creative_version, key)
        if in_flight is not None:
            await idempotency.complete(
                db, ctx.tenant_id, VALIDATE_ROUTE, idempotency_key, in_flight.id
            )
            await db.commit()
            return _accepted(in_flight.id, in_flight.state), False
        if is_media:
            await check_media_limits(db, ctx.tenant_id, settings, kind, now)
            mode = (
                settings.video_validation_mode
                if kind is ValidationInputKind.VIDEO
                else settings.image_validation_mode
            )
            live = mode == "live"
        else:
            await check_active_limit(db, ctx.tenant_id, settings)
            live = settings.validation_model_mode == "live"
        await check_daily_budget(db, ctx.tenant_id, settings, live=live)
        run_id = await queue(
            db,
            ctx,
            job_kind=MEDIA_JOB_KIND_BY_INPUT[kind] if is_media else JOB_KIND_BY_INPUT[kind],
            asset=asset,
            creative_id=body.creative_id,
            creative_version=body.creative_version,
            target=target,
            policy=policy,
            settings=settings,
            now=now,
            reuse_key=key,
        )
        await idempotency.complete(db, ctx.tenant_id, VALIDATE_ROUTE, idempotency_key, run_id)
        await db.commit()
        return _accepted(run_id, ExecutionState.QUEUED), False
    run = copy_run(reused, ctx, body.creative_id, body.creative_version, asset)
    db.add(run)
    await idempotency.complete(db, ctx.tenant_id, VALIDATE_ROUTE, idempotency_key, run.id)
    await db.commit()
    return _accepted(run.id, ExecutionState.SUCCEEDED), False


async def get_validation(
    db: AsyncSession, ctx: TenantContext, validation_run_id: UUID
) -> ValidationRunRead:
    """Return a stored run, or the queued job that will produce it. is_current is false once the
    creative or the policy has changed.

    Raises:
        NotFoundError: no such run or validation job visible to the caller.
    """
    row = (
        await db.execute(
            select(ValidationRun, Creative.current_version)
            .join(
                Creative,
                and_(
                    Creative.tenant_id == ValidationRun.tenant_id,
                    Creative.id == ValidationRun.creative_id,
                ),
            )
            .where(*visible_to(ctx), ValidationRun.id == validation_run_id)
        )
    ).one_or_none()
    active = await policies.get_active_policy_summary(db, ctx.tenant_id)
    active_version = None if active is None else active.version
    if row is None:
        return await _pending_read(db, ctx, validation_run_id, active_version)
    run, current_version = row
    # Joined to its creative, so it has one.
    _, run_version = creative_of(run)
    result = StoredResult.model_validate(run.result)
    return ValidationRunRead(
        validation_run_id=run.id,
        input_kind=run.input_kind,
        creative_version=run_version,
        state=run.state,
        outcome=run.outcome,
        is_current=_is_current(
            run_version,
            run.policy_bundle_version,
            current_version,
            active_version=active_version,
        ),
        evaluated_at=run.evaluated_at,
        job_id=run.id,
        input_hash=run.input_hash,
        asset_id=run.asset_id,
        study_snapshot_version=run.study_snapshot_version,
        policy_bundle_version=run.policy_bundle_version,
        gates=result.gates,
        rule_results=result.rule_results,
        findings=result.findings,
        coverage_gaps=result.coverage_gaps,
        video_coverage=result.video_coverage,
        irb_flag=result.irb_flag,
    )


async def latest_brief_outcome(
    db: AsyncSession, tenant_id: UUID, creative_id: UUID, version: int
) -> BriefOutcome | None:
    return await latest_outcome(db, tenant_id, creative_id, version, ValidationInputKind.BRIEF)


async def latest_outcome(
    db: AsyncSession,
    tenant_id: UUID,
    creative_id: UUID,
    version: int,
    input_kind: ValidationInputKind,
) -> BriefOutcome | None:
    # The latest finished run of one input kind, for the generation gate. The caller has already
    # checked that the creative is visible.
    row = (
        await db.execute(
            select(ValidationRun.id, ValidationRun.outcome, ValidationRun.policy_bundle_version)
            .where(
                ValidationRun.tenant_id == tenant_id,
                ValidationRun.creative_id == creative_id,
                ValidationRun.creative_version == version,
                ValidationRun.input_kind == input_kind,
                ValidationRun.state == ExecutionState.SUCCEEDED,
            )
            .order_by(ValidationRun.created_at.desc(), ValidationRun.id.desc())
            .limit(1)
        )
    ).one_or_none()
    if row is None or row.outcome is None:
        return None
    return BriefOutcome(row.id, row.outcome, row.policy_bundle_version)


async def latest_image_outcome(
    db: AsyncSession,
    tenant_id: UUID,
    creative_id: UUID,
    version: int,
    pin: AssetPin,
    input_kind: ValidationInputKind = ValidationInputKind.IMAGE,
) -> ImageOutcome | None:
    """The latest finished image (or, with input_kind VIDEO, video) run for exactly this asset,
    stored version and bytes, for the approval and publish gates. None means no run clears it.

    Another asset with equal bytes, another stored version, or an image with no stored version
    never matches: a result stands only for the pin it recorded. The caller has already checked
    that the creative is visible.
    """
    if pin.s3_version_id is None:
        return None
    row = (
        await db.execute(
            select(ValidationRun.id, ValidationRun.outcome, ValidationRun.policy_bundle_version)
            .where(
                ValidationRun.tenant_id == tenant_id,
                ValidationRun.creative_id == creative_id,
                ValidationRun.creative_version == version,
                ValidationRun.input_kind == input_kind,
                ValidationRun.state == ExecutionState.SUCCEEDED,
                ValidationRun.asset_id == pin.asset_id,
                ValidationRun.asset_checksum_sha256 == pin.checksum_sha256,
                ValidationRun.asset_s3_version_id == pin.s3_version_id,
            )
            .order_by(ValidationRun.created_at.desc(), ValidationRun.id.desc())
            .limit(1)
        )
    ).one_or_none()
    if row is None or row.outcome is None:
        return None
    return ImageOutcome(row.id, row.outcome, row.policy_bundle_version)


async def latest_summary(
    db: AsyncSession, ctx: TenantContext, creative_id: UUID, version: int
) -> ValidationRunSummary | None:
    # Latest stored run of any kind for the creative's current version (export shows it).
    # The caller has already checked that the creative is visible.
    run = await db.scalar(
        select(ValidationRun)
        .where(
            ValidationRun.tenant_id == ctx.tenant_id,
            ValidationRun.creative_id == creative_id,
            ValidationRun.creative_version == version,
        )
        .order_by(ValidationRun.created_at.desc(), ValidationRun.id.desc())
        .limit(1)
    )
    if run is None:
        return None
    active = await policies.get_active_policy_summary(db, ctx.tenant_id)
    return ValidationRunSummary(
        validation_run_id=run.id,
        input_kind=run.input_kind,
        creative_version=version,
        state=run.state,
        outcome=run.outcome,
        is_current=_is_current(
            version,
            run.policy_bundle_version,
            version,
            active_version=None if active is None else active.version,
        ),
        evaluated_at=run.evaluated_at,
        asset_id=run.asset_id,
    )


async def load_target(
    db: AsyncSession, scope: Iterable[ColumnElement[bool]], creative_id: UUID, version: int
) -> Target:
    """The exact version and the study snapshot it was written against, in one query.

    scope filters Creative: visible_to(ctx) in a request, the job's tenant in the worker.

    Raises:
        NotFoundError: no such creative version within scope.
    """
    row = (
        await db.execute(
            select(
                CreativeVersion.prompt,
                CreativeVersion.caption,
                CreativeVersion.image_text,
                CreativeVersion.language,
                CreativeVersion.channel,
                CreativeVersion.post_format,
                StudySnapshot.facts,
                StudySnapshot.study_id,
                StudySnapshot.id.label("snapshot_id"),
                StudySnapshot.version,
            )
            .join(
                Creative,
                and_(
                    Creative.tenant_id == CreativeVersion.tenant_id,
                    Creative.id == CreativeVersion.creative_id,
                ),
            )
            .join(
                StudySnapshot,
                and_(
                    StudySnapshot.tenant_id == CreativeVersion.tenant_id,
                    StudySnapshot.id == CreativeVersion.study_snapshot_id,
                ),
            )
            .where(
                *scope,
                CreativeVersion.creative_id == creative_id,
                CreativeVersion.version == version,
            )
        )
    ).one_or_none()
    if row is None:
        raise NotFoundError("Creative version not found.")
    return Target(
        prompt=row.prompt,
        caption=row.caption,
        image_text=row.image_text,
        language=row.language,
        channel=row.channel,
        post_format=row.post_format,
        facts=StudyFacts.model_validate(row.facts),
        study_id=row.study_id,
        snapshot_id=row.snapshot_id,
        snapshot_version=row.version,
    )


async def load_client_target(
    db: AsyncSession, tenant_id: UUID, creative_id: UUID, version: int
) -> Target:
    """A validation-only creative version (NRC-40) and its study snapshot, as load_target.

    It has no prompt; the snapshot is the approved one recorded on the version.

    Raises:
        NotFoundError: no such version in the tenant, or it has no study snapshot.
    """
    row = (
        await db.execute(
            select(
                ClientCreativeVersion.caption,
                ClientCreativeVersion.language,
                ClientCreativeVersion.channel,
                ClientCreativeVersion.post_format,
                StudySnapshot.facts,
                StudySnapshot.study_id,
                StudySnapshot.id.label("snapshot_id"),
                StudySnapshot.version,
            )
            .join(
                StudySnapshot,
                and_(
                    StudySnapshot.tenant_id == ClientCreativeVersion.tenant_id,
                    StudySnapshot.id == ClientCreativeVersion.study_snapshot_id,
                ),
            )
            .where(
                ClientCreativeVersion.tenant_id == tenant_id,
                ClientCreativeVersion.creative_id == creative_id,
                ClientCreativeVersion.version == version,
            )
        )
    ).one_or_none()
    if row is None:
        raise NotFoundError("Creative version not found.")
    return Target(
        prompt="",
        caption=row.caption,
        language=row.language,
        channel=row.channel,
        post_format=row.post_format,
        facts=StudyFacts.model_validate(row.facts),
        study_id=row.study_id,
        snapshot_id=row.snapshot_id,
        snapshot_version=row.version,
    )


def creative_of(row: Job | ValidationRun) -> tuple[UUID, int]:
    """The generated creative version a job or run belongs to.

    Raises:
        ValidationJobError: it belongs to a validation-only creative (NRC-40) instead.
    """
    if row.creative_id is None or row.creative_version is None:
        raise ValidationJobError("The job belongs to a validation-only creative.")
    return row.creative_id, row.creative_version


def owner_columns(creative_id: UUID, version: int, *, client: bool) -> dict[str, object]:
    # The owner columns of a job or run: a generated creative version, or a validation-only one.
    if client:
        return {"client_creative_id": creative_id, "client_creative_version": version}
    return {"creative_id": creative_id, "creative_version": version}


@dataclass(frozen=True, slots=True)
class Owner:
    # The creative version a validation job checks: a generated one, or a validation-only one
    # (client, NRC-40) whose caption or upload is checked the same way.
    creative_id: UUID
    version: int
    client: bool


def owner_of(job: Job) -> Owner:
    if job.client_creative_id is not None and job.client_creative_version is not None:
        return Owner(job.client_creative_id, job.client_creative_version, client=True)
    creative_id, version = creative_of(job)
    return Owner(creative_id, version, client=False)


async def load_owner_target(db: AsyncSession, tenant_id: UUID, owner: Owner) -> Target:
    """The job's creative version and its study snapshot, generated or validation-only.

    Raises:
        NotFoundError: no such version in the tenant (or, validation-only, no snapshot on it).
    """
    if owner.client:
        return await load_client_target(db, tenant_id, owner.creative_id, owner.version)
    return await load_target(
        db, (Creative.tenant_id == tenant_id,), owner.creative_id, owner.version
    )


@dataclass(frozen=True, slots=True)
class AssetRequest:
    # Which asset a validation of this creative asks to check, and what kind it must be.
    kind: ValidationInputKind
    creative_id: UUID
    asset_id: UUID
    channel: Channel
    now: datetime


async def load_asset_pin(
    db: AsyncSession, ctx: TenantContext, request: AssetRequest, settings: Settings
) -> AssetPin:
    """The asset to validate, pinned by hash and S3 version.

    It must be an image (for image input) or a video (for video input) the caller can see that
    belongs to this creative: an upload of the creative's own study, an image generated for this
    creative, or an upload's Instagram copy made for it. Anything else looks like "not found"
    (another tenant's, another study's, another creative's generated image, an image asked for as
    a video or the reverse).

    A video's inspected fields are checked again against today's limits, which may be lower than
    when it was uploaded.

    Raises:
        NotFoundError: no such asset of this kind for this creative.
        UnsupportedMediaError: the video breaks a limit (details.reason is an UploadReasonCode).
    """
    is_video = request.kind is ValidationInputKind.VIDEO
    mime_types = tuple(VIDEO_EXTENSIONS if is_video else IMAGE_EXTENSIONS)
    row = (
        await db.execute(
            select(
                Asset.id,
                Asset.checksum_sha256,
                Asset.s3_version_id,
                Asset.container,
                Asset.video_codec,
                Asset.audio_codec,
                Asset.duration_ms,
                MediaUpload,
            )
            .join(
                Creative,
                and_(Creative.tenant_id == Asset.tenant_id, Creative.id == request.creative_id),
            )
            .outerjoin(
                MediaUpload,
                and_(MediaUpload.tenant_id == Asset.tenant_id, MediaUpload.id == Asset.upload_id),
            )
            .where(
                *visible_to(ctx),
                Asset.id == request.asset_id,
                Asset.mime_type.in_(mime_types),
                or_(
                    and_(Asset.origin == AssetOrigin.UPLOADED, Asset.study_id == Creative.study_id),
                    and_(Asset.origin == AssetOrigin.GENERATED, Asset.creative_id == Creative.id),
                    # An upload's Instagram copy, made for this creative (NRC-15).
                    and_(Asset.origin == AssetOrigin.CONVERTED, Asset.creative_id == Creative.id),
                ),
            )
        )
    ).one_or_none()
    if row is None:
        raise NotFoundError("Asset not found.")
    if is_video:
        refusal = stored_video_refusal(
            container=row.container,
            video_codec=row.video_codec,
            audio_codec=row.audio_codec,
            duration_ms=row.duration_ms,
            settings=settings,
        )
        if refusal is not None:
            raise UnsupportedMediaError(REASONS[refusal].message, details={"reason": refusal})
    state = media_authorization_state(row.MediaUpload, request.channel, request.now)
    return AssetPin(
        asset_id=row.id,
        checksum_sha256=row.checksum_sha256,
        s3_version_id=row.s3_version_id,
        authorization=None if state is None else state.key,
    )


def reuse_key(
    kind: ValidationInputKind,
    text: str,
    target: Target,
    policy: PolicyBundleRead,
    settings: Settings,
    day: date,
    asset: AssetPin | None = None,
) -> str:
    """sha256 of the content, its scope and every version the result depends on.

    The day is included because rules carry effective dates: a result is never reused across
    one. Two runs with equal keys would be checked against the same rules, with the same
    retrieval bounds, by the same code, model and prompt. The embedding mode and model are in it
    because the worker searches by vector when it has an embedder. The API has none, so with the
    worker's EMBEDDING_MODE on, its lookup key never matches a stored one: no reuse, never a
    wrong result.
    """
    parts: dict[str, object] = {
        "kind": kind.value,
        "text": hashlib.sha256(text.encode()).hexdigest(),
        "channel": target.channel,
        "post_format": target.post_format,
        "language": target.language,
        # FED-11 compares the post's language with these (the policy's enabled languages).
        "enabled_languages": sorted(item.value for item in settings.policy_supported_languages),
        "policy_bundle": f"{policy.policy_bundle_id}:{policy.version}",
        "study_snapshot": f"{target.snapshot_id}:{target.snapshot_version}",
        "evaluation": rules.EVALUATION_VERSION,
        "judge": judge_model_id(settings),
        "judge_fallback": settings.bedrock_validation_fallback_model_id,
        "prompt": judging.PROMPT_TEMPLATE_VERSION,
        # The "Check IRB" suggestions are part of the stored result (NRC-67).
        "irb_model": irb_judging.IRB_PROMPT_TEMPLATE_VERSION if settings.irb_model_check else None,
        "embedding": f"{settings.embedding_mode}:{settings.bedrock_embedding_model_id}",
        "retrieval": {
            "max_hops": settings.policy_retrieval_max_hops,
            "max_nodes": settings.policy_retrieval_max_nodes,
            "top_k": settings.policy_retrieval_top_k,
            "max_statements": settings.policy_retrieval_max_statements,
        },
        "day": day.isoformat(),
    }
    if asset is not None:
        # The exact stored image or video (its hash and S3 version): an edit or overlay is a new
        # asset with a new hash, so it never reuses this result. The asset id is not in the key:
        # the same bytes in another asset row give the same result. The image's reading (OCR) and
        # judging, or the video's pipeline, follow below.
        parts["asset"] = {
            "sha256": asset.checksum_sha256,
            "s3_version_id": asset.s3_version_id,
            "authorization": asset.authorization,
        }
    if kind is ValidationInputKind.VIDEO:
        # Everything that can change a video's stored result: the model, its prompt and answer
        # size, the engines, how often frames are read, the confidence below which a run can't
        # pass, and the disclosure values (with where they come from). A mode's own engine and
        # model names keep a SIMULATED run from ever being reused as a live one.
        parts["video"] = {
            "pipeline": VIDEO_PIPELINE_VERSION,
            "model": video_judge_model_id(settings),
            "max_output_tokens": settings.video_model_max_output_tokens,
            "prompt": VIDEO_PROMPT_TEMPLATE_VERSION,
            "transcript_engine": transcribe_engine_version_for(settings),
            # The languages the speech may be in, told to the judge and checked by the coverage: a
            # PASS stored while Spanish was off must not be reused once it is on, or the reverse.
            "speech_languages": sorted(
                language.value for language in settings.policy_supported_languages
            ),
            # What decides whether the speech's language is confirmed (video_language.py).
            "language_floor": [
                settings.video_language_min_words,
                settings.video_language_min_mean_confidence,
                settings.video_language_low_word_confidence,
                settings.video_language_max_low_word_share,
            ],
            "keyframe_interval_ms": settings.video_keyframe_interval_ms,
            "keyframe_max_count": settings.video_keyframe_max_count,
            # The frames are shrunk to this, so it changes what the OCR reads.
            "frame_long_edge_px": settings.upload_video_max_long_edge,
            "ocr_engine": video_engine_version_for(settings),
            "ocr_min_word_confidence": settings.ocr_min_word_confidence,
            "disclosure_min_visible_ms": settings.video_disclosure_min_visible_ms,
            "disclosure_min_contrast": settings.video_disclosure_min_contrast,
            "disclosure_min_height_fraction": settings.video_disclosure_min_height_fraction,
            "value_source": settings.video_rule_value_source,
        }
    elif asset is not None:
        # The engine, and the confidence below which a run can't pass: a PASS stored under a
        # looser threshold is never reused under a stricter one.
        parts["ocr"] = {
            "engine": engine_version_for(settings),
            "min_word_confidence": settings.ocr_min_word_confidence,
        }
        parts["image_judge"] = {
            "model": image_judge_model_id(settings),
            "fallback": settings.bedrock_image_fallback_model_id,
            "prompt": judging.IMAGE_PROMPT_TEMPLATE_VERSION,
        }
    return hashlib.sha256(json.dumps(parts, sort_keys=True).encode()).hexdigest()


async def gather_context(
    db: AsyncSession,
    tenant_id: UUID,
    actor: str,
    provider: PolicyContextProvider,
    deadline_seconds: float,
    kind: ValidationInputKind,
    text: str,
    target: Target,
    policy: PolicyBundleRead,
    evaluated_at: datetime,
) -> tuple[StoredManifest | None, list[CoverageGap]]:
    """The stored context, or no context and a coverage gap saying why.

    Failing to gather it never fails the run: the run is stored with the gap, and the caller
    makes sure it can't pass. Each of its statements has a time limit (deadline_seconds). Uses
    the run's pinned bundle and snapshot, and the whole brief or caption as one statement; an
    identical earlier request reuses its stored manifest.
    """
    language = policy_language(target.language)
    # A PolicyContextReason; str, because the provider's reason arrives in the error's details.
    reason: str
    if language is None:
        reason = PolicyContextReason.LANGUAGE_NOT_SUPPORTED
    elif len(text) > MAX_STATEMENT_CHARS:
        # Possible after NFC normalisation of a text at the length limit.
        reason = PolicyContextReason.STATEMENT_TOO_LONG
    else:
        request = ContextRequest(
            policy_bundle_id=policy.policy_bundle_id,
            study_snapshot_id=target.snapshot_id,
            scope=ContextScope(
                input_kind=kind,
                channel=target.channel,
                post_format=target.post_format,
                language=language,
                evaluated_at=evaluated_at,
            ),
            statements=(Statement(text=text),) if text else (),
        )
        try:
            # A savepoint, so a database error here leaves the run's own transaction usable. The
            # deadline is Postgres's statement_timeout, not asyncio.timeout: cancelling asyncpg
            # mid-query invalidates the connection, and the run could then not be stored.
            # Rolling back to the savepoint undoes the limit; on success it is reset explicitly.
            async with db.begin_nested():
                await db.execute(
                    sql_text("SELECT set_config('statement_timeout', :ms, true)"),
                    {"ms": str(max(1, round(deadline_seconds * 1000)))},
                )
                stored = await provider.build(db, request, actor=actor)
                await db.execute(sql_text("SET LOCAL statement_timeout TO DEFAULT"))
        except PolicyContextUnavailableError as error:
            # E.g. an older bundle without a graph.
            reason = str((error.details or {}).get("reason", error.code))
        except SQLAlchemyError as error:
            sqlstate = getattr(getattr(error, "orig", None), "sqlstate", None)
            if sqlstate == QUERY_CANCELED_SQLSTATE:
                reason = PolicyContextReason.RETRIEVAL_TIMEOUT
            else:
                reason = PolicyContextReason.RETRIEVAL_ERROR
                # With the traceback, so the failing query can be found. The engine sets
                # hide_parameters, so SQLAlchemy's part of the error carries the SQL but no bound
                # values; asyncpg's own message can still quote a value it failed to encode.
                logger.exception(
                    "policy context failed tenant=%s bundle=%s sqlstate=%s",
                    tenant_id,
                    policy.policy_bundle_id,
                    sqlstate,
                )
        else:
            return stored, []
    logger.warning(
        "policy context unavailable tenant=%s bundle=%s reason=%s",
        tenant_id,
        policy.policy_bundle_id,
        reason,
    )
    gap = CoverageGap(
        reason=CONTEXT_UNAVAILABLE_GAP.format(reason=reason),
        code=CoverageGapCode.CONTEXT_UNAVAILABLE,
    )
    return None, [gap]


async def graph_rules(
    db: AsyncSession, tenant_id: UUID, manifest: ContextManifest, policy: PolicyBundleRead
) -> list[rules.GraphRule]:
    # Exactly the rules the manifest selected (mandatory and optional), read from the graph with
    # the sources the policy evidence endpoint shows. A selected rule with no row is not checked.
    # An irb_flag rule (NRC-67) only raises the "Needs IRB" flag, read by irb_rules: it has no
    # rule result, so it is not checked here, not sent to the model and gives no coverage gap.
    chosen = [
        rule
        for rule in (*manifest.required_rules, *manifest.optional_rules)
        if rule.check_type is not CheckType.IRB_FLAG
    ]
    stored = await policy_evidence.get_bundle_rules(
        db, tenant_id, policy.policy_bundle_id, rule_ids={rule.rule_id for rule in chosen}
    )
    rows = {(row.rule_id, row.rule_version): row for row in stored.rules}
    # Not part of the evidence response (the contract the web client reads): read here.
    violations = await _violation_outcomes(db, tenant_id, policy.policy_bundle_id, rows)
    selected_rules = []
    for selected in chosen:
        row = rows.get((selected.rule_id, selected.rule_version))
        source = SourceReference(source_id=policy.source_ref, clause=selected.rule_id)
        content = None
        if row is not None:
            if row.sources:
                first = row.sources[0]
                source = SourceReference(
                    source_id=first.source_title, clause=first.clause_ref, excerpt=first.excerpt
                )
            content = rules.RuleContent(
                title=row.title,
                requirement=row.requirement,
                exact_wording=row.exact_wording,
                prohibited_phrases=tuple(row.prohibited_phrases),
            )
        selected_rules.append(
            rules.GraphRule(
                rule_id=selected.rule_id,
                rule_version=selected.rule_version,
                node_key=selected.node_key,
                mandatory=selected.mandatory,
                gate=selected.gate,
                severity=selected.severity,
                source=source,
                check_type=selected.check_type,
                content=content,
                violation_outcome=violations.get(
                    (selected.rule_id, selected.rule_version), ViolationOutcome.FAIL
                ),
            )
        )
    return selected_rules


async def _violation_outcomes(
    db: AsyncSession, tenant_id: UUID, bundle_id: UUID, rows: Mapping[tuple[str, int], object]
) -> dict[tuple[str, int], ViolationOutcome]:
    # What a violation of each rule becomes (the bundle's on_violation); one query for the rules
    # that were selected, none when no rule has a stored row.
    if not rows:
        return {}
    found = await db.execute(
        select(
            PolicyRuleRecord.rule_id,
            PolicyRuleRecord.rule_version,
            PolicyRuleRecord.violation_outcome,
        ).where(
            PolicyRuleRecord.tenant_id == tenant_id,
            PolicyRuleRecord.policy_bundle_id == bundle_id,
            PolicyRuleRecord.rule_id.in_({rule_id for rule_id, _ in rows}),
        )
    )
    return {(rule_id, version): outcome for rule_id, version, outcome in found}


def new_run(
    *,
    run_id: UUID,
    tenant_id: UUID,
    creative_id: UUID,
    creative_version: int,
    kind: ValidationInputKind,
    text: str,
    target: Target,
    policy: PolicyBundleRead,
    evaluation: rules.Evaluation,
    evaluated_at: datetime,
    context: StoredManifest | None,
    context_gaps: list[CoverageGap],
    created_by: str,
    judged: Judged,
    reuse_key: str | None,
    asset: AssetPin | None = None,
    ocr_engine_version: str | None = None,
    vision: Judged | None = None,
    client: bool = False,
    ocr: StoredOcr | None = None,
    video_coverage: VideoCoverage | None = None,
    irb_flag: IrbFlag | None = None,
) -> ValidationRun:
    # client: creative_id/creative_version name a validation-only creative version (NRC-40).
    return ValidationRun(
        id=run_id,
        tenant_id=tenant_id,
        **owner_columns(creative_id, creative_version, client=client),
        input_kind=kind,
        state=ExecutionState.SUCCEEDED,
        outcome=evaluation.outcome,
        # An image run's content is the pinned asset's hash.
        input_hash=input_hash(kind, text) if asset is None else asset.checksum_sha256,
        asset_id=None if asset is None else asset.asset_id,
        asset_checksum_sha256=None if asset is None else asset.checksum_sha256,
        asset_s3_version_id=None if asset is None else asset.s3_version_id,
        ocr_engine_version=ocr_engine_version,
        policy_bundle_id=policy.policy_bundle_id,
        policy_bundle_version=policy.version,
        study_snapshot_version=target.snapshot_version,
        context_manifest_id=context.id if context else None,
        context_manifest_sha256=context.sha256 if context else None,
        judge_model_id=judged.model_id,
        judge_prompt_version=judged.prompt_version,
        judge_attempts=judged.attempts,
        vision_model_id=None if vision is None else vision.model_id,
        vision_prompt_version=None if vision is None else vision.prompt_version,
        vision_attempts=None if vision is None else vision.attempts,
        evaluation_version=rules.EVALUATION_VERSION,
        reuse_key=reuse_key,
        result=StoredResult(
            gates=evaluation.gates,
            rule_results=evaluation.rule_results,
            findings=evaluation.findings,
            coverage_gaps=[*evaluation.coverage_gaps, *context_gaps],
            ocr=ocr,
            video_coverage=video_coverage,
            irb_flag=irb_flag,
        ).model_dump(mode="json", exclude=None if ocr is not None else {"ocr"}),
        created_by=created_by,
        evaluated_at=evaluated_at,
    )


def policy_language(language: Language | str) -> PolicyLanguage | None:
    # Policy text may support a language before the public enum does (F33), and the reverse must
    # not crash validation: a language without policy text gets no context and a gap.
    try:
        return PolicyLanguage(language)
    except ValueError:
        return None


async def irb_flag_of(
    db: AsyncSession,
    tenant_id: UUID,
    policy: PolicyBundleRead,
    kind: ValidationInputKind,
    text: str,
    target: Target,
    now: datetime,
) -> IrbFlag:
    """The "Needs IRB" flag of the checked text (NRC-67): study facts, and the bundle's irb_flag
    rules for this study, kind and language. It never touches the run's outcome.

    A language the policy has no text for gets no bundle rules; the study's own sponsor, terms
    and every-post setting still apply.
    """
    language = policy_language(target.language)
    bundle_rules: list[irb_flag.IrbRule] = []
    if language is not None:
        scope = ContextScope(
            # Text read from an image is judged by the rules for text shown in an image: the
            # IRB rules name image_text, not image (the picture itself has no words to match).
            input_kind=ValidationInputKind.IMAGE_TEXT
            if kind is ValidationInputKind.IMAGE
            else kind,
            channel=target.channel,
            post_format=target.post_format,
            language=language,
            evaluated_at=now,
        )
        bundle_rules = await irb_rules.applicable_irb_rules(
            db, tenant_id, policy, scope, target.study_id, target.facts
        )
    return irb_flag.detect(text, target.facts, bundle_rules)


def pinned_policy_version(job: Job) -> int | None:
    # jobs.policy_bundle_version is text (shared with generation jobs); validation jobs pin an int.
    value = job.policy_bundle_version
    return int(value) if value and value.isascii() and value.isdigit() else None


def input_hash(kind: ValidationInputKind, text: str) -> str:
    # What a brief or caption run pins; the approval gate (NRC-12) compares it with the text now.
    return hashlib.sha256(f"{kind.value}:{text}".encode()).hexdigest()


async def admission_lock(db: AsyncSession, tenant_id: UUID) -> None:
    # Serialises validation admission per tenant until the transaction ends. Taking it again in
    # the same transaction is a no-op wait (advisory locks are re-entrant per session).
    await db.execute(
        select(func.pg_advisory_xact_lock(func.hashtextextended(f"validation:{tenant_id}", 0)))
    )


async def joinable(
    db: AsyncSession,
    tenant_id: UUID,
    creative_id: UUID,
    creative_version: int,
    key: str,
    *,
    client: bool = False,
) -> Job | None:
    """A queued or running job of this creative version with the same reuse key, which an equal
    request joins instead of queueing a second paid job (F74). Call under admission_lock, so two
    requests can't both miss it.

    Only the same creative version: a run of another creative with equal text may not be
    visible to the caller, and its is_current follows that creative. A job past its deadline,
    or whose event's lease ran out with no worker holding the row (crashed or hung), is not
    joined. A worker renews its lease inside its open transaction, which this session never
    sees, so the lease column alone can't tell a slow healthy run from a dead one: a locked event
    row means a live worker.

    client: a validation-only creative (NRC-40), any of its versions. Its jobs are image and video
    checks keyed by the exact stored file and caption checks keyed by the caption text, so an edit
    that kept the media or the caption joins the check already running (the result is copied to
    the new version once stored).
    """
    owner = (
        (Job.client_creative_id == creative_id,)
        if client
        else (Job.creative_id == creative_id, Job.creative_version == creative_version)
    )
    candidates = await db.scalars(
        select(Job)
        .where(
            Job.tenant_id == tenant_id,
            Job.reuse_key == key,
            *owner,
            Job.state.in_((ExecutionState.QUEUED, ExecutionState.RUNNING)),
            Job.deadline_at > func.now(),
        )
        .order_by(Job.created_at.desc(), Job.id.desc())
    )
    jobs = candidates.all()
    if not jobs:
        return None
    # SKIP LOCKED, as in jobs._record_cancel: a row a worker holds is not returned, so only an
    # expired lease that nobody holds counts as stale. Event rows first, never the job rows.
    stale_job_ids = set(
        await db.scalars(
            select(OutboxEvent.job_id)
            .where(
                OutboxEvent.tenant_id == tenant_id,
                OutboxEvent.job_id.in_([job.id for job in jobs]),
                OutboxEvent.processed_at.is_(None),
                OutboxEvent.leased_until < func.now(),
            )
            .with_for_update(skip_locked=True)
        )
    )
    return next((job for job in jobs if job.id not in stale_job_ids), None)


async def check_active_limit(
    db: AsyncSession,
    tenant_id: UUID,
    settings: Settings,
    needed: int = 1,
    *,
    kinds: tuple[str, ...] = VALIDATION_JOB_KINDS,
    limit: int | None = None,
) -> None:
    # Each queued job may call the paid model, so a tenant's backlog is bounded. A reused result
    # queues nothing and is never refused. Admission is serialised per tenant (as for
    # generation), so two requests cannot both take the last slot. A text set needs one slot per
    # job it queues, all or none.
    await admission_lock(db, tenant_id)
    active = await db.scalar(
        select(func.count())
        .select_from(Job)
        .where(
            Job.tenant_id == tenant_id,
            Job.kind.in_(kinds),
            Job.state.in_((ExecutionState.QUEUED, ExecutionState.RUNNING)),
        )
    )
    cap = settings.validation_max_active_jobs_per_tenant if limit is None else limit
    if (active or 0) + needed > cap:
        raise ValidationLimitError()


@dataclass(frozen=True, slots=True)
class MediaLimits:
    # The per-tenant limits of one media kind (images and videos each have their own).
    job_kind: str
    max_active: int
    max_per_day: int
    daily_message: str


def media_limits(kind: ValidationInputKind, settings: Settings) -> MediaLimits:
    if kind is ValidationInputKind.VIDEO:
        return MediaLimits(
            VIDEO_JOB_KIND,
            settings.video_validation_max_active_jobs_per_tenant,
            settings.video_validation_max_jobs_per_tenant_per_day,
            "The daily limit of video validations is reached. Try again tomorrow.",
        )
    return MediaLimits(
        IMAGE_JOB_KIND,
        settings.image_validation_max_active_jobs_per_tenant,
        settings.image_validation_max_jobs_per_tenant_per_day,
        "The daily limit of image validations is reached. Try again tomorrow.",
    )


def require_enabled(kind: ValidationInputKind, settings: Settings) -> None:
    # Image and video validation answer 501 while their mode is off; text kinds are always on.
    modes = {
        ValidationInputKind.IMAGE: settings.image_validation_mode,
        ValidationInputKind.VIDEO: settings.video_validation_mode,
    }
    if modes.get(kind) == "off":
        raise FeatureNotAvailableError(
            f"{kind.value.capitalize()} validation is not implemented yet."
        )


async def check_media_limits(
    db: AsyncSession, tenant_id: UUID, settings: Settings, kind: ValidationInputKind, now: datetime
) -> None:
    # Call with the admission lock held (check_active_limit takes it again, a no-op).
    limits = media_limits(kind, settings)
    await check_active_limit(
        db, tenant_id, settings, kinds=(limits.job_kind,), limit=limits.max_active
    )
    await check_daily_quota(db, tenant_id, limits, now)


async def check_daily_quota(
    db: AsyncSession, tenant_id: UUID, limits: MediaLimits, now: datetime
) -> None:
    # Each image job pays for an OCR page and up to two model calls, each video for transcription
    # and model calls, so a tenant's spend over a day is bounded, not only how many run at once.
    # Counts the jobs of the kind queued in the last 24 hours whatever their state (a failed job
    # may already have paid); a reused result queues nothing and is never counted. Called with
    # the admission lock held, so two requests can't both take the last slot.
    queued = await db.scalar(
        select(func.count())
        .select_from(Job)
        .where(
            Job.tenant_id == tenant_id,
            Job.kind == limits.job_kind,
            Job.created_at > now - timedelta(days=1),
        )
    )
    if (queued or 0) >= limits.max_per_day:
        raise ValidationLimitError(limits.daily_message)


async def check_daily_budget(
    db: AsyncSession, tenant_id: UUID, settings: Settings, needed: int = 1, *, live: bool
) -> None:
    """Refuse new paid jobs when the tenant's validation spend in the last 24 hours (reserved
    calls at their worst case), plus the worst case of its queued or running jobs and of the new
    ones (each priced at VALIDATION_MAX_COST_USD_PER_CHECK), passes
    VALIDATION_DAILY_BUDGET_USD_PER_TENANT. An early refusal only: the worker reserves every
    paid call against the same budget before making it (app.services.validation_spend).

    Call under admission_lock, after check_active_limit. `live`: the jobs will call paid models;
    simulated and model-off runs record nothing and are never capped.

    Raises:
        ValidationBudgetError: retryable once enough of the window's spend is a day old.
    """
    if not live:
        return
    spent = await db.scalar(
        select(func.coalesce(func.sum(ValidationSpend.cost_usd_micros), 0)).where(
            ValidationSpend.tenant_id == tenant_id,
            ValidationSpend.created_at >= func.now() - BUDGET_WINDOW,
        )
    )
    active = await db.scalar(
        select(func.count())
        .select_from(Job)
        .where(
            Job.tenant_id == tenant_id,
            Job.kind.in_((*VALIDATION_JOB_KINDS, IMAGE_JOB_KIND)),
            Job.state.in_((ExecutionState.QUEUED, ExecutionState.RUNNING)),
        )
    )
    worst_case = ((active or 0) + needed) * usd_micros(settings.validation_max_cost_usd_per_check)
    budget = usd_micros(settings.validation_daily_budget_usd_per_tenant)
    if int(spent or 0) + worst_case > budget:
        logger.warning(
            "validation budget reached tenant=%s spent_usd_micros=%s worst_case_usd_micros=%s",
            tenant_id,
            spent,
            worst_case,
        )
        raise ValidationBudgetError()


async def queue(
    db: AsyncSession,
    ctx: TenantContext,
    *,
    job_kind: str,
    creative_id: UUID,
    creative_version: int,
    target: Target,
    policy: PolicyBundleRead,
    settings: Settings,
    now: datetime,
    reuse_key: str | None = None,
    asset: AssetPin | None = None,
) -> UUID:
    return await queue_job(
        db,
        ctx.tenant_id,
        ctx.principal.sub,
        job_kind=job_kind,
        creative_id=creative_id,
        creative_version=creative_version,
        target=target,
        policy=policy,
        settings=settings,
        now=now,
        reuse_key=reuse_key,
        asset=asset,
    )


async def queue_job(
    db: AsyncSession,
    tenant_id: UUID,
    created_by: str,
    *,
    job_kind: str,
    creative_id: UUID,
    creative_version: int,
    target: Target,
    policy: PolicyBundleRead,
    settings: Settings,
    now: datetime,
    reuse_key: str | None = None,
    asset: AssetPin | None = None,
    client: bool = False,
) -> UUID:
    # One job and its run event; the run will carry the job's id. The bundle version is pinned
    # now, so a policy activated meanwhile doesn't change what this run is checked against.
    # reuse_key lets an equal request join it while it is in flight (none for suggestion jobs).
    # client: the version is a validation-only one (NRC-40).
    run_id = uuid4()
    is_video = job_kind == VIDEO_JOB_KIND
    db.add(
        Job(
            id=run_id,
            tenant_id=tenant_id,
            kind=job_kind,
            **owner_columns(creative_id, creative_version, client=client),
            study_snapshot_id=target.snapshot_id,
            study_snapshot_version=target.snapshot_version,
            policy_bundle_version=str(policy.version),
            state=ExecutionState.QUEUED,
            attempt_count=0,
            max_attempts=settings.validation_job_max_attempts,
            deadline_at=now + timedelta(seconds=settings.validation_job_deadline_seconds),
            # A video job row names no model or OCR engine: the stored run records the ones that
            # decided it (the video model, and the OCR engine of the frames).
            model=None
            if is_video
            else judge_model_id(settings)
            if asset is None
            else image_judge_model_id(settings),
            reuse_key=reuse_key,
            asset_id=None if asset is None else asset.asset_id,
            asset_checksum_sha256=None if asset is None else asset.checksum_sha256,
            asset_s3_version_id=None if asset is None else asset.s3_version_id,
            ocr_engine_version=None if asset is None or is_video else engine_version_for(settings),
            created_by=created_by,
            # The instant the reuse key's day came from: the worker derives the stored run's key
            # from it, so the two can't straddle midnight.
            created_at=now,
        )
    )
    # Flush the parent first: there is no ORM relationship to order the inserts.
    await db.flush()
    db.add(
        OutboxEvent(
            tenant_id=tenant_id,
            job_id=run_id,
            event_type=VALIDATION_RUN_EVENT,
            payload={"job_id": str(run_id)},
            attempts=0,
        )
    )
    logger.info("validation queued job=%s tenant=%s", run_id, tenant_id)
    return run_id


async def reusable(db: AsyncSession, tenant_id: UUID, key: str) -> ValidationRun | None:
    return await db.scalar(
        select(ValidationRun)
        .where(
            ValidationRun.tenant_id == tenant_id,
            ValidationRun.reuse_key == key,
            ValidationRun.state == ExecutionState.SUCCEEDED,
            or_(ValidationRun.outcome.in_(_REUSABLE), _DEFINITE_NEEDS_REVIEW),
            _IRB_MODEL_ANSWERED,
        )
        .order_by(ValidationRun.created_at.desc(), ValidationRun.id.desc())
        .limit(1)
    )


def copy_run(
    source: ValidationRun,
    ctx: TenantContext,
    creative_id: UUID,
    creative_version: int,
    asset: AssetPin | None = None,
) -> ValidationRun:
    return reuse_run(source, ctx.tenant_id, ctx.principal.sub, creative_id, creative_version, asset)


def reuse_run(
    source: ValidationRun,
    tenant_id: UUID,
    created_by: str,
    creative_id: UUID,
    creative_version: int,
    asset: AssetPin | None = None,
    *,
    client: bool = False,
) -> ValidationRun:
    # The same result for this creative version: same content, configuration and dependency
    # versions (equal reuse key), so no model call and no second charge. Provenance is kept, and
    # source_run_id names the run it came from. An image result names the asset the caller asked
    # about (the same bytes can sit in another asset row), so the frontend matches it to the
    # image it shows.
    # client: the version is a validation-only one (NRC-40).
    logger.info("validation reused run=%s tenant=%s", source.id, tenant_id)
    return ValidationRun(
        id=uuid4(),
        tenant_id=tenant_id,
        **owner_columns(creative_id, creative_version, client=client),
        input_kind=source.input_kind,
        state=ExecutionState.SUCCEEDED,
        outcome=source.outcome,
        input_hash=source.input_hash,
        asset_id=source.asset_id if asset is None else asset.asset_id,
        asset_checksum_sha256=source.asset_checksum_sha256,
        asset_s3_version_id=source.asset_s3_version_id,
        ocr_engine_version=source.ocr_engine_version,
        policy_bundle_id=source.policy_bundle_id,
        policy_bundle_version=source.policy_bundle_version,
        study_snapshot_version=source.study_snapshot_version,
        context_manifest_id=source.context_manifest_id,
        context_manifest_sha256=source.context_manifest_sha256,
        judge_model_id=source.judge_model_id,
        judge_prompt_version=source.judge_prompt_version,
        judge_attempts=source.judge_attempts,
        vision_model_id=source.vision_model_id,
        vision_prompt_version=source.vision_prompt_version,
        vision_attempts=source.vision_attempts,
        source_run_id=source.id,
        evaluation_version=source.evaluation_version,
        reuse_key=source.reuse_key,
        result=source.result,
        created_by=created_by,
        evaluated_at=source.evaluated_at,
    )


async def _pending_read(
    db: AsyncSession, ctx: TenantContext, job_id: UUID, active_version: int | None
) -> ValidationRunRead:
    # A queued, running or failed validation job: no results until the worker stores the run.
    row = (
        await db.execute(
            select(Job, Creative.current_version)
            .join(
                Creative, and_(Creative.tenant_id == Job.tenant_id, Creative.id == Job.creative_id)
            )
            .where(
                *visible_to(ctx),
                Job.id == job_id,
                Job.kind.in_((*INPUT_BY_JOB_KIND, *MEDIA_INPUT_BY_JOB_KIND)),
            )
        )
    ).one_or_none()
    if row is None:
        raise NotFoundError("Validation run not found.")
    job, current_version = row
    kind = MEDIA_INPUT_BY_JOB_KIND.get(job.kind) or INPUT_BY_JOB_KIND[job.kind]
    # Joined to its creative, so it has one.
    creative_id, job_version = creative_of(job)
    target = await load_target(db, visible_to(ctx), creative_id, job_version)
    bundle_version = pinned_policy_version(job)
    return ValidationRunRead(
        validation_run_id=job.id,
        input_kind=kind,
        creative_version=job_version,
        state=job.state,
        outcome=None,
        is_current=_is_current(
            job_version, bundle_version, current_version, active_version=active_version
        ),
        evaluated_at=None,
        job_id=job.id,
        input_hash=job.asset_checksum_sha256 or input_hash(kind, target.text(kind)),
        asset_id=job.asset_id,
        study_snapshot_version=job.study_snapshot_version,
        policy_bundle_version=bundle_version,
        gates=[],
        rule_results=[],
        findings=[],
        coverage_gaps=[],
    )


async def _state_of(db: AsyncSession, tenant_id: UUID, run_id: UUID) -> ExecutionState:
    # A replay: the stored run's state, else its job's (still queued, running or failed).
    run_state = await db.scalar(
        select(ValidationRun.state).where(
            ValidationRun.tenant_id == tenant_id, ValidationRun.id == run_id
        )
    )
    if run_state is not None:
        return run_state
    job_state = await db.scalar(
        select(Job.state).where(Job.tenant_id == tenant_id, Job.id == run_id)
    )
    return job_state or ExecutionState.QUEUED


async def active_policy(db: AsyncSession, ctx: TenantContext) -> PolicyBundleRead:
    try:
        return await policies.get_active_policy(db, ctx)
    except NotFoundError:
        raise NoActivePolicyError() from None


def _is_current(
    run_version: int,
    run_bundle_version: int | None,
    current_version: int,
    *,
    active_version: int | None,
) -> bool:
    return run_version == current_version and run_bundle_version == active_version


def _accepted(run_id: UUID, state: ExecutionState) -> ValidationAccepted:
    return ValidationAccepted(job_id=run_id, validation_run_id=run_id, state=state)


def judged_rules(selected: Iterable[rules.GraphRule]) -> list[judging.JudgedRule]:
    # The model's view of each rule: its id, node, title and requirement (rows loaded only).
    return [
        judging.JudgedRule(
            rule_id=rule.rule_id,
            node_key=rule.node_key,
            title=rule.content.title,
            requirement=rule.content.requirement,
        )
        for rule in selected
        if rule.content is not None
    ]
