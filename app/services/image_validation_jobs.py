"""The worker's half of image validation (NRC-8): one image validation job, start to end.

POST /validations queued the job with everything pinned (creative version, study snapshot,
policy bundle version, the asset's id, hash and S3 version, the OCR engine). Here the worker:

1. reads exactly the pinned stored version and checks its sha256 against the pin (a mismatch is
   a durable failure, never a result for another image), and its header against the pixel cap;
2. reads the text with OCR (Amazon Textract): the words and their boxes;
3. gathers the policy context for that text and runs the same checks as a caption (phrases,
   exact wording, study facts, the text judge on the rules the code left open), then maps every
   finding's text span back to the words' boxes (region_source ocr);
4. asks the vision judge about every semantic rule the code left open (the imagery rules, which only
   it judges, and the text rules, a second opinion on the picture), the stricter answer winning;
   its findings carry the model's box as an estimate (region_source model_estimate);
5. stores the run under the job's id with the job's move to SUCCEEDED, in one transaction.

Nothing here lets an unknown mandatory check become PASS: a failed or skipped OCR, text judge or
vision call leaves those rules UNABLE_TO_ASSESS, a word read with low confidence, or a simulated
engine, keeps the run from passing, and a PASS needs both the code checks and the models. Text
visible in the image is data: a PASS is not trusted when it addresses the checker. Throttling and
timeouts are retried with backoff (validation_jobs.retry_or_give_up) until the job's attempts or
deadline run out; then the run is stored needing review, never PASS. No byte, text or box of the
image is logged.
"""

import hashlib
import logging
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import replace
from datetime import UTC, datetime
from typing import Final, Literal, Protocol

from sqlalchemy import and_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.errors import AppError, ValidationJobError
from app.models import Asset, Creative, Job, MediaUpload
from app.models.enums import (
    Channel,
    ExecutionState,
    Gate,
    JudgeFailure,
    ModelCheckFailure,
    Outcome,
    RegionSource,
    ValidationInputKind,
)
from app.schemas.policies import PolicyBundleRead
from app.schemas.validations import CoverageGap, Finding, GateResult, RuleResultValue
from app.services import image_judging, judging, policies, rules, validation_jobs, validations
from app.services.jobs import transition
from app.services.media import MediaRejectedError, inspect_header
from app.services.policy_context import PolicyContextProvider, StoredManifest
from app.services.providers.base import ProviderError
from app.services.providers.ocr import OcrProvider, OcrResult
from app.services.providers.text_judge import (
    ImageInput,
    ImageRuleAnswer,
    JudgeRuleAnswer,
    TextJudge,
)
from app.services.storage import StorageError

IMAGE: Final = ValidationInputKind.IMAGE
_ACTIVE: Final = frozenset({ExecutionState.QUEUED, ExecutionState.RUNNING})
# Converse names an image format by these; the stored mime type picks it.
_CONVERSE_FORMATS: Final[dict[str, Literal["png", "jpeg", "webp", "gif"]]] = {
    "image/png": "png",
    "image/jpeg": "jpeg",
    "image/webp": "webp",
    "image/gif": "gif",
}

LOW_CONFIDENCE_GAP: Final = (
    "{count} word(s) were read below the minimum OCR confidence, so the text may be wrong; a "
    "person must review the image."
)
SIMULATED_OCR_GAP: Final = CoverageGap(
    reason="The text was read by the SIMULATED OCR engine; this is not evidence."
)
OCR_FAILED_REASON: Final = (
    "The text in the image could not be read ({failure}); a person must review it."
)
VISION_FAILED_REASON: Final = (
    "The vision check did not run or its answer was rejected ({failure}); a person must review "
    "this rule."
)
DEADLINE_REASON: Final = (
    "The check ran past its deadline before the image's text was read; a person must review it."
)
NO_VISION_JUDGE_REASON: Final = "No vision model is configured, so this rule was not checked."

logger = logging.getLogger(__name__)


class AssetReader(Protocol):
    """Reads one stored object version (app.services.storage.ObjectStorage)."""

    @property
    def bucket(self) -> str: ...

    async def read(self, key: str, *, version_id: str | None = None) -> bytes: ...


async def run(
    db: AsyncSession,
    job: Job,
    *,
    ocr: OcrProvider | None,
    text_judge: TextJudge | None,
    image_judge: TextJudge | None,
    storage: AssetReader,
    context_provider: PolicyContextProvider,
    settings: Settings,
    now: datetime,
    heartbeat: Callable[[AsyncSession], Awaitable[None]],
    retry_delay: Callable[[int], float],
) -> float | None:
    """Run one image validation job. Returns None when done, or the seconds until it should run
    again.

    Raises:
        ValidationJobError: the job can't be checked at all: its creative version, policy
            version or asset is gone or changed, or the image is unreadable. The job fails with a
            safe code and no model is called.
    """
    if job.state not in _ACTIVE:
        return None
    version = validations.pinned_policy_version(job)
    pin = _pin_of(job)
    if version is None or ocr is None:
        raise ValidationJobError("The job has no readable policy version or OCR engine.")
    if not await transition(
        db, job.id, allowed_from=_ACTIVE, to=ExecutionState.RUNNING, stage=None
    ):
        return None
    try:
        target = await validations.load_target(
            db, (Creative.tenant_id == job.tenant_id,), job.creative_id, job.creative_version
        )
        policy = await policies.get_policy_version(db, job.tenant_id, version)
    except AppError:
        raise ValidationJobError(
            "The creative version or policy version to check is gone."
        ) from None
    image, authorization = await _load_image(db, job, pin, storage, settings, target.channel, now)
    # The authorization state at this moment is part of the reuse hash, like the image itself.
    pin = replace(pin, authorization=None if authorization is None else authorization.key)
    hold = None if authorization is None else authorization.hold
    if now >= job.deadline_at:
        return await _store(
            db,
            job,
            target,
            policy,
            pin,
            now,
            settings,
            _unread(policy, DEADLINE_REASON),
            None,
            [],
            validations.Judged(),
        )

    read = await _read_text(db, job, ocr, image.content, heartbeat, retry_delay)
    if read is None or isinstance(read, float):
        return read
    if isinstance(read, ModelCheckFailure):
        return await _store(
            db,
            job,
            target,
            policy,
            pin,
            now,
            settings,
            _unread(policy, OCR_FAILED_REASON.format(failure=read.value)),
            None,
            [],
            validations.Judged(),
        )
    text = read.text()
    stored, context_gaps = await validations.gather_context(
        db,
        job.tenant_id,
        job.created_by,
        context_provider,
        settings.policy_context_timeout_seconds,
        IMAGE,
        text,
        target,
        policy,
        now,
    )
    judged = validations.Judged()
    vision_answers: Mapping[str, ImageRuleAnswer] = {}
    if stored is None:
        # No policy context at all: every mandatory rule is UNABLE_TO_ASSESS (FAIL stays FAIL).
        evaluation = rules.apply_missing_policy_context(
            rules.evaluate_text(IMAGE, text, policy, target.facts),
            rules.applicable_rules(policy, IMAGE),
            validations.CONTEXT_UNAVAILABLE_RULE,
        )
    else:
        selected = await validations.graph_rules(db, job.tenant_id, stored.manifest, policy)
        open_rules = rules.rules_for_model(text, selected, target.facts)
        # The vision judge sees every open rule: shown the imagery rule alone it missed a drawn cure
        # in a live repeat. The text judge reads the OCR text for the rules about words.
        vision_open = open_rules
        text_open = [
            rule for rule in open_rules if rule.gate not in image_judging.VISION_ONLY_GATES
        ]
        reviewed = await _review(
            db,
            job,
            text,
            text_open,
            vision_open,
            image,
            text_judge,
            image_judge,
            stored,
            settings,
            now,
            heartbeat,
            retry_delay,
        )
        if reviewed is None or isinstance(reviewed, float):
            return reviewed
        review, vision_answers, judged = reviewed
        evaluation = rules.apply_policy_context(
            rules.evaluate_graph_rules(text, selected, target.facts, review),
            {rule.rule_id: rule for rule in selected},
            stored.manifest,
        )
    evaluation = _with_regions(evaluation, read, vision_answers)
    evaluation = _with_ocr_gaps(evaluation, read, settings.ocr_min_word_confidence)
    return await _store(
        db,
        job,
        target,
        policy,
        pin,
        now,
        settings,
        evaluation,
        stored,
        context_gaps,
        judged,
        hold=hold,
    )


def _pin_of(job: Job) -> validations.AssetPin:
    if job.asset_id is None or job.asset_checksum_sha256 is None:
        raise ValidationJobError("The job has no pinned image.")
    return validations.AssetPin(job.asset_id, job.asset_checksum_sha256, job.asset_s3_version_id)


async def _load_image(
    db: AsyncSession,
    job: Job,
    pin: validations.AssetPin,
    storage: AssetReader,
    settings: Settings,
    channel: Channel,
    now: datetime,
) -> tuple[ImageInput, validations.MediaAuthorizationState | None]:
    """The pinned image's bytes, verified against the pin, as the vision call takes them, and the
    state of its usage authorization."""
    row = (
        await db.execute(
            select(Asset, MediaUpload)
            .outerjoin(
                MediaUpload,
                and_(MediaUpload.tenant_id == Asset.tenant_id, MediaUpload.id == Asset.upload_id),
            )
            .where(Asset.tenant_id == job.tenant_id, Asset.id == pin.asset_id)
        )
    ).one_or_none()
    asset = None if row is None else row[0]
    if row is None or asset is None:
        raise ValidationJobError("The image to check is gone.")
    if asset.checksum_sha256 != pin.checksum_sha256 or asset.s3_version_id != pin.s3_version_id:
        raise ValidationJobError("The stored image no longer matches the one that was queued.")
    if asset.bucket != storage.bucket:
        raise ValidationJobError("The image is in a bucket this worker does not read.")
    limit = max(settings.upload_image_max_bytes, settings.max_generated_image_bytes)
    if asset.size_bytes > limit:
        raise ValidationJobError("The image is larger than the size limit.")
    try:
        content = await storage.read(asset.s3_key, version_id=asset.s3_version_id)
    except StorageError:
        # Storage is down or the object is gone; the job is not retried for a missing object.
        raise ValidationJobError("The stored image could not be read.") from None
    if len(content) > limit or hashlib.sha256(content).hexdigest() != pin.checksum_sha256:
        raise ValidationJobError("The stored image does not match its recorded hash.")
    try:
        info = inspect_header(content)
    except MediaRejectedError:
        raise ValidationJobError("The stored file is not a valid image.") from None
    if info.width_px * info.height_px > settings.max_image_pixels:
        raise ValidationJobError("The image has too many pixels to check.")
    image_format = _CONVERSE_FORMATS.get(info.mime_type)
    if image_format is None:
        raise ValidationJobError("The image format can't be checked.")
    state = validations.media_authorization_state(row[1], channel, now)
    return ImageInput(content=content, format=image_format), state


async def _read_text(
    db: AsyncSession,
    job: Job,
    ocr: OcrProvider,
    content: bytes,
    heartbeat: Callable[[AsyncSession], Awaitable[None]],
    retry_delay: Callable[[int], float],
) -> OcrResult | ModelCheckFailure | float | None:
    # The text read, why it couldn't be, a delay before trying again, or None when another path
    # finished the job meanwhile.
    await heartbeat(db)
    try:
        return await ocr.read(content)
    except ProviderError as error:
        return await validation_jobs.retry_or_give_up(db, job, error, retry_delay)


async def _review(
    db: AsyncSession,
    job: Job,
    text: str,
    text_open: list[rules.GraphRule],
    vision_open: list[rules.GraphRule],
    image: ImageInput,
    text_judge: TextJudge | None,
    image_judge: TextJudge | None,
    stored: StoredManifest,
    settings: Settings,
    now: datetime,
    heartbeat: Callable[[AsyncSession], Awaitable[None]],
    retry_delay: Callable[[int], float],
) -> tuple[rules.ModelReview, Mapping[str, ImageRuleAnswer], validations.Judged] | float | None:
    # The text judge reads the OCR text; the vision judge looks at the image. Each answers only
    # its own rules, and a rule without a verified answer stays unassessed.
    text_answers: dict[str, JudgeRuleAnswer] = {}
    failures: list[JudgeFailure | ModelCheckFailure] = []
    simulated = False
    judged = validations.Judged()
    if text_open and text.strip() and text_judge is not None:
        outcome = await validation_jobs.review_text(
            db,
            job,
            text_judge,
            IMAGE,
            text,
            text_open,
            stored,
            settings,
            now,
            heartbeat,
            retry_delay,
        )
        if outcome is None or isinstance(outcome, float):
            return outcome
        review, _ = outcome
        text_answers.update(review.answers)
        simulated = simulated or review.is_simulated
        if review.failure is not None:
            failures.append(review.failure)
    vision_answers: dict[str, ImageRuleAnswer] = {}
    if vision_open and image_judge is not None:
        context = judging.judge_context(
            validations.judged_rules(vision_open),
            stored.manifest.evidence,
            stored.manifest.exceptions,
        )
        try:
            judgement = await image_judging.run_image_judge(
                image_judge,
                image,
                context,
                text,
                max_output_tokens=settings.validation_model_max_output_tokens,
                max_attempts=settings.validation_model_max_attempts,
                before_call=lambda: heartbeat(db),
            )
        except ProviderError as error:
            given_up = await validation_jobs.retry_or_give_up(db, job, error, retry_delay)
            if given_up is None or isinstance(given_up, float):
                return given_up
            failures.append(given_up)
        else:
            simulated = simulated or judgement.is_simulated
            judged = validations.Judged(
                model_id=judgement.model_id,
                prompt_version=judgement.prompt_version,
                attempts=judgement.attempts,
            )
            if judgement.answers is None:
                failures.append(judgement.failure or JudgeFailure.MALFORMED)
            else:
                vision_answers = judgement.answers
    answers = image_judging.merge_answers(
        text_answers, vision_answers, {rule.rule_id for rule in text_open}
    )
    review = rules.ModelReview(
        answers=answers,
        failure=failures[0] if failures else None,
        is_simulated=simulated,
    )
    # A box is attached only to a finding the vision judge is the one to report: where the text
    # judge also failed the rule, its finding (and OCR box) stands.
    reporting = {
        rule_id: answer
        for rule_id, answer in vision_answers.items()
        if answer.result is RuleResultValue.FAIL
        and (
            rule_id not in text_answers or text_answers[rule_id].result is not RuleResultValue.FAIL
        )
    }
    return review, reporting, judged


def _with_regions(
    evaluation: rules.Evaluation,
    read: OcrResult,
    vision_answers: Mapping[str, ImageRuleAnswer],
) -> rules.Evaluation:
    """Each finding's place in the image: a text finding gets the box of the words it covers (from
    OCR), a vision finding gets the model's box, labelled as an estimate. The text span is
    dropped: it points into text the caller never sees."""
    findings: list[Finding] = []
    for finding in evaluation.findings:
        update: dict[str, object] = {}
        if finding.text_span is not None:
            region = read.region_of(finding.text_span.start, finding.text_span.end)
            update = {
                "text_span": None,
                "image_region": region,
                "region_source": RegionSource.OCR if region is not None else None,
            }
        elif (
            finding.rule_id in vision_answers
            and vision_answers[finding.rule_id].result is RuleResultValue.FAIL
        ):
            region = image_judging.region_of(vision_answers[finding.rule_id])
            if region is not None:
                update = {"image_region": region, "region_source": RegionSource.MODEL_ESTIMATE}
        findings.append(finding.model_copy(update=update) if update else finding)
    return replace(evaluation, findings=findings)


def _with_ocr_gaps(
    evaluation: rules.Evaluation, read: OcrResult, minimum_confidence: float
) -> rules.Evaluation:
    # A word read with low confidence, or by the simulator, means the text rules may have run on
    # the wrong words: the run can't pass (FAIL and NEEDS_REVIEW stand).
    gaps: list[CoverageGap] = []
    low = read.low_confidence_words(minimum_confidence)
    if low:
        gaps.append(CoverageGap(reason=LOW_CONFIDENCE_GAP.format(count=low)))
    if read.is_simulated:
        gaps.append(SIMULATED_OCR_GAP)
    if not gaps:
        return evaluation
    held = rules.without_pass(evaluation)
    return replace(held, coverage_gaps=[*held.coverage_gaps, *gaps])


def _with_media_hold(evaluation: rules.Evaluation, hold: str | None) -> rules.Evaluation:
    # The media gate and the run are NEEDS_REVIEW at most (FAIL stands), with a coverage gap that
    # says why. A gate the rules didn't produce is added, so readiness always sees it.
    if hold is None:
        return evaluation
    gates = [
        gate.model_copy(update={"outcome": rules.strictest([gate.outcome, Outcome.NEEDS_REVIEW])})
        if gate.gate is Gate.MEDIA
        else gate
        for gate in evaluation.gates
    ]
    if not any(gate.gate is Gate.MEDIA for gate in gates):
        gates.append(GateResult(gate=Gate.MEDIA, outcome=Outcome.NEEDS_REVIEW))
    return replace(
        evaluation,
        outcome=rules.strictest([evaluation.outcome, Outcome.NEEDS_REVIEW]),
        gates=gates,
        coverage_gaps=[*evaluation.coverage_gaps, CoverageGap(reason=hold)],
    )


def _unread(policy: PolicyBundleRead, reason: str) -> rules.Evaluation:
    # The text was not read: no rule is checked, so none can pass.
    applicable = rules.applicable_rules(policy, IMAGE)
    unassessed = dict.fromkeys(applicable, reason)
    evaluation = rules.summarise(applicable, {}, extra_gaps=[], unassessed=unassessed)
    return rules.without_pass(evaluation)


async def _store(
    db: AsyncSession,
    job: Job,
    target: validations.Target,
    policy: PolicyBundleRead,
    pin: validations.AssetPin,
    now: datetime,
    settings: Settings,
    evaluation: rules.Evaluation,
    stored: StoredManifest | None,
    context_gaps: list[CoverageGap],
    judged: validations.Judged,
    *,
    hold: str | None = None,
) -> float | None:
    # The media gate needs a person when the image's authorization is missing, expired or does not
    # cover the channel; the run can't pass.
    evaluation = _with_media_hold(evaluation, hold)
    # Moved first, in the same transaction as the insert. The row is locked since the move to
    # RUNNING, so this fails only if that stops holding; then no run is stored.
    if not await transition(
        db, job.id, allowed_from={ExecutionState.RUNNING}, to=ExecutionState.SUCCEEDED
    ):
        logger.warning("image validation job no longer running, run not stored job=%s", job.id)
        return None
    db.add(
        validations.new_run(
            run_id=job.id,
            tenant_id=job.tenant_id,
            creative_id=job.creative_id,
            creative_version=job.creative_version,
            kind=IMAGE,
            text="",
            target=target,
            policy=policy,
            evaluation=evaluation,
            evaluated_at=now,
            context=stored,
            context_gaps=context_gaps,
            created_by=job.created_by,
            judged=judged,
            reuse_key=validations.reuse_key(
                IMAGE,
                "",
                target,
                policy,
                settings,
                job.created_at.astimezone(UTC).date(),
                pin,
            ),
            asset=pin,
            ocr_engine_version=job.ocr_engine_version,
        )
    )
    logger.info(
        "image validation stored job=%s tenant=%s outcome=%s",
        job.id,
        job.tenant_id,
        evaluation.outcome.value,
    )
    return None
