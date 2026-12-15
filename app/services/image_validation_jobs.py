"""The worker's half of image validation (NRC-8): one image validation job, start to end.

POST /validations queued the job with everything pinned (creative version, study snapshot,
policy bundle version, the asset's id, hash and S3 version, the OCR engine); a validation-only
report (NRC-40) queues the same job for a client creative version's upload. Here the worker:

1. reads exactly the pinned stored version and checks its sha256 against the pin (a mismatch is
   a durable failure, never a result for another image), and its header against the pixel cap;
2. reads the text with OCR (Amazon Textract): the words and their boxes;
3. gathers the policy context for that text and runs the same checks as a caption (phrases,
   exact wording, study facts, the text judge on the rules the code left open), then maps every
   finding's text span back to the words' boxes (region_source ocr);
4. asks the vision judge about every semantic rule the code left open (the imagery rules, which only
   it judges, and the text rules, a second opinion on the picture), the stricter answer winning;
   a finding that quotes words OCR read is placed by those words (region_source ocr), any other
   carries the model's box as an estimate (region_source model_estimate);
5. stores the run under the job's id with the job's move to SUCCEEDED, in one transaction,
   with the text OCR read (result.ocr: validation-only cross-media checks read it with the
   caption).

No transaction is open while storage or a provider is called: the job commits after it moves to
RUNNING and with every lease renewal, and stores its result in one short transaction at the end.
The deadline is checked before each paid step. Whole-file work (hashing, decoding, shrinking an
image for the vision model) runs in one worker thread.

Nothing here lets an unknown mandatory check become PASS: a failed or skipped OCR, text judge or
vision call leaves those rules UNABLE_TO_ASSESS, a word read with low confidence, or a simulated
engine, keeps the run from passing, and a PASS needs both the code checks and the models. Text
visible in the image is data: a PASS is not trusted when it addresses the checker. Throttling and
timeouts are retried with backoff (validation_jobs.retry_or_give_up) until the job's attempts or
deadline run out; then the run is stored needing review, never PASS. No byte, text or box of the
image is logged.
"""

import asyncio
import hashlib
import logging
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from io import BytesIO
from typing import Final, Literal, Protocol

from PIL import Image
from sqlalchemy import and_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.errors import AppError, ValidationJobError
from app.models import Asset, Job, MediaUpload
from app.models.enums import (
    ExecutionState,
    JudgeFailure,
    ModelCheckFailure,
    RegionSource,
    ValidationInputKind,
)
from app.schemas.policies import PolicyBundleRead
from app.schemas.validations import (
    CoverageGap,
    CoverageGapCode,
    Finding,
    IrbFlag,
    RuleResultValue,
)
from app.services import (
    image_judging,
    irb_judging,
    judging,
    policies,
    rules,
    validation_jobs,
    validations,
)
from app.services.jobs import transition
from app.services.media import ImageInfo, MediaRejectedError, inspect_header
from app.services.policy_context import PolicyContextProvider, StoredManifest
from app.services.providers.base import ProviderError, ProviderUnavailableError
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
_ConverseFormat = Literal["png", "jpeg", "webp", "gif"]
_CONVERSE_FORMATS: Final[dict[str, _ConverseFormat]] = {
    "image/png": "png",
    "image/jpeg": "jpeg",
    "image/webp": "webp",
    "image/gif": "gif",
}
# What the providers accept, as documented by AWS: a synchronous Textract call reads an image of
# up to 10 MB, a Converse image block takes up to 3.75 MB and 8,000 pixels on a side. They are the
# providers' fixed limits, not settings. An image over the Converse limits goes to the vision
# model as a smaller copy (the boxes are fractions, so they still hold); one over Textract's is not
# read and the run needs review.
TEXTRACT_MAX_IMAGE_BYTES: Final = 10_000_000
CONVERSE_MAX_IMAGE_BYTES: Final = 3_750_000
CONVERSE_MAX_SIDE_PX: Final = 8000
# The longest side of the smaller copy, tried in turn, and the JPEG qualities for each.
_SHRUNK_SIDES_PX: Final = (2048, 1024)
_SHRUNK_QUALITIES: Final = (85, 70, 55)

# Shown to the creator, who regenerates every flagged image unless told what the gap means. It
# carries the count of words, never the words (the text read is not returned or logged).
LOW_CONFIDENCE_GAP: Final = (
    "{words} could not be read clearly. This is usually small, blurred or background text, such "
    "as on clothing, screens or signs, and the checks could not be completed for {them}. Look at "
    "the image. If the unclear text is only background decoration and says nothing about the "
    "study, who can join, results or payment, send it for review. If it could say something that "
    "matters, regenerate the image."
)
SIMULATED_OCR_GAP: Final = CoverageGap(
    reason="The text was read by the SIMULATED OCR engine; this is not evidence.",
    code=CoverageGapCode.SIMULATED_OCR,
)
OCR_FAILED_REASON: Final = (
    "The text in the image could not be read ({failure}); a person must review it."
)
IMAGE_READ_FAILED_REASON: Final = (
    "The stored image could not be read in time, so its text was not read; a person must review it."
)
OCR_TOO_LARGE_REASON: Final = (
    "The image is larger than the OCR service reads, so its text was not read; a person must "
    "review it."
)
DEADLINE_REASON: Final = (
    "The check ran past its deadline before the image's text was read; a person must review it."
)

logger = logging.getLogger(__name__)


class AssetReader(Protocol):
    # Reads one stored object version (app.services.storage.ObjectStorage).

    @property
    def bucket(self) -> str: ...

    async def read(self, key: str, *, version_id: str | None = None) -> bytes: ...


@dataclass(frozen=True, slots=True)
class _JobContext:
    # What every step of one job needs, so no path can leave one out (the media hold, the pin).
    job: Job
    owner: validations.Owner
    target: validations.Target
    policy: PolicyBundleRead
    pin: validations.AssetPin
    settings: Settings
    now: datetime
    # time.monotonic() when this step began: `now` is fixed for the step, so the deadline is
    # checked against it plus the time that has passed.
    started: float
    # Why the media gate needs a person (missing, expired or channel-limited authorization).
    hold: str | None = None

    def expired(self) -> bool:
        return self.current() >= self.job.deadline_at

    def current(self) -> datetime:
        return self.now + timedelta(seconds=time.monotonic() - self.started)


@dataclass(frozen=True, slots=True)
class _Tools:
    ocr: OcrProvider
    text_judge: TextJudge | None
    image_judge: TextJudge | None
    storage: AssetReader
    context_provider: PolicyContextProvider
    # Renews the lease and commits, so the call that follows has no transaction open.
    heartbeat: Callable[[AsyncSession], Awaitable[None]]
    retry_delay: Callable[[int], float]


@dataclass(frozen=True, slots=True)
class _Image:
    # The stored bytes (what OCR reads) and what the vision model is sent: the same bytes, or a
    # smaller copy when the original is over the model's limits.
    content: bytes
    vision: ImageInput


@dataclass(frozen=True, slots=True)
class _Vision:
    answers: Mapping[str, ImageRuleAnswer]
    failure: JudgeFailure | ModelCheckFailure | None
    simulated: bool
    judged: validations.Judged | None


@dataclass(frozen=True, slots=True)
class _Checked:
    # What the checks learned that goes into the stored run; the defaults are a run stored
    # before any check ran (nothing read, no context, no model).
    stored: StoredManifest | None = None
    context_gaps: list[CoverageGap] = field(default_factory=list)
    judged: validations.Judged = field(default_factory=validations.Judged)
    vision: validations.Judged | None = None
    # The engine that read the image; the pinned one when none did.
    engine: str | None = None
    # The IRB flag of the text read, with the model's suggestions; None on a path that read no
    # text (the flag is then the study's every-post setting alone).
    irb_flag: IrbFlag | None = None
    # The text read, kept for validation-only cross-media checks (NRC-40); None when not read.
    ocr: validations.StoredOcr | None = None


@dataclass(frozen=True, slots=True)
class _Reviewed:
    review: rules.ModelReview
    # The vision answers that report a finding of their own (they get a box).
    reporting: Mapping[str, ImageRuleAnswer]
    text: validations.Judged
    vision: validations.Judged | None


def _renewing(
    heartbeat: Callable[[AsyncSession], Awaitable[None]],
) -> Callable[[AsyncSession], Awaitable[None]]:
    async def renew(session: AsyncSession) -> None:
        # Committed with the renewal: other sessions see the lease renewed (a stale one would let
        # a second paid job queue), and no transaction stays open across the call that follows.
        await heartbeat(session)
        await session.commit()

    return renew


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
    started = time.monotonic()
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
    # Ends the transaction (and the job row's lock): the worker's advisory lock keeps others off.
    await db.commit()
    tools = _Tools(
        ocr,
        text_judge,
        image_judge,
        storage,
        context_provider,
        _renewing(heartbeat),
        retry_delay,
    )
    ctx, asset = await _prepare(db, job, version, pin, tools, settings, now, started)
    if ctx.expired():
        unread = _unread(ctx.policy, DEADLINE_REASON, CoverageGapCode.DEADLINE_PASSED)
        return await _store(db, ctx, unread)
    image = await _read_image(db, ctx, tools, asset)
    if image is None or isinstance(image, float):
        return image
    if isinstance(image, ModelCheckFailure):
        unread = _unread(ctx.policy, IMAGE_READ_FAILED_REASON, CoverageGapCode.IMAGE_READ_FAILED)
        return await _store(db, ctx, unread)
    if len(image.content) > TEXTRACT_MAX_IMAGE_BYTES:
        unread = _unread(ctx.policy, OCR_TOO_LARGE_REASON, CoverageGapCode.OCR_TOO_LARGE)
        return await _store(db, ctx, unread)
    read = await _read_text(db, ctx, tools, image.content)
    if read is None or isinstance(read, float):
        return read
    if isinstance(read, ModelCheckFailure):
        code = (
            CoverageGapCode.DEADLINE_PASSED
            if read is ModelCheckFailure.DEADLINE_PASSED
            else CoverageGapCode.OCR_FAILED
        )
        failed = _unread(ctx.policy, OCR_FAILED_REASON.format(failure=read.value), code)
        return await _store(db, ctx, failed)
    return await _check(db, ctx, tools, image, read)


def _pin_of(job: Job) -> validations.AssetPin:
    if job.asset_id is None or job.asset_checksum_sha256 is None:
        raise ValidationJobError("The job has no pinned image.")
    # Without a version the read takes whatever the key holds now, and the run would not name the
    # bytes it checked: no run is stored for it (an unversioned bucket is the usual cause).
    if job.asset_s3_version_id is None:
        raise ValidationJobError("The job's image has no stored version to pin.")
    return validations.AssetPin(job.asset_id, job.asset_checksum_sha256, job.asset_s3_version_id)


async def _prepare(
    db: AsyncSession,
    job: Job,
    version: int,
    pin: validations.AssetPin,
    tools: _Tools,
    settings: Settings,
    now: datetime,
    started: float,
) -> tuple[_JobContext, Asset]:
    # The pinned creative version, policy version and asset row, checked against the pin, and the
    # state of the asset's usage authorization. Database reads only; the transaction ends here.
    owner = validations.owner_of(job)
    try:
        target = await validations.load_owner_target(db, job.tenant_id, owner)
        policy = await policies.get_policy_version(db, job.tenant_id, version)
    except AppError:
        raise ValidationJobError(
            "The creative version or policy version to check is gone."
        ) from None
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
    if row is None:
        raise ValidationJobError("The image to check is gone.")
    asset = row[0]
    if asset.checksum_sha256 != pin.checksum_sha256 or asset.s3_version_id != pin.s3_version_id:
        raise ValidationJobError("The stored image no longer matches the one that was queued.")
    if asset.bucket != tools.storage.bucket:
        raise ValidationJobError("The image is in a bucket this worker does not read.")
    if asset.size_bytes > _size_limit(settings):
        raise ValidationJobError("The image is larger than the size limit.")
    authorization = validations.media_authorization_state(row[1], target.channel, now)
    await db.commit()
    # The authorization state at this moment is part of the reuse hash, like the image itself.
    return _JobContext(
        job=job,
        owner=owner,
        target=target,
        policy=policy,
        pin=replace(pin, authorization=None if authorization is None else authorization.key),
        settings=settings,
        now=now,
        started=started,
        hold=None if authorization is None else authorization.hold,
    ), asset


def _size_limit(settings: Settings) -> int:
    return max(settings.upload_image_max_bytes, settings.max_generated_image_bytes)


async def _read_image(
    db: AsyncSession, ctx: _JobContext, tools: _Tools, asset: Asset
) -> _Image | ModelCheckFailure | float | None:
    """The pinned image's bytes, verified against the pin, and the copy the vision model gets.

    A download that outlasts IMAGE_READ_TIMEOUT_SECONDS is retried like a throttled provider call:
    the delay before the next try, why to give up, or None when another path finished the job.
    """
    await tools.heartbeat(db)
    try:
        # The storage client's read timeout applies per socket read, so a slow 20 MB download needs
        # its own overall limit, below the lease.
        async with asyncio.timeout(ctx.settings.image_read_timeout_seconds):
            content = await tools.storage.read(asset.s3_key, version_id=asset.s3_version_id)
    except TimeoutError:
        error = ProviderUnavailableError("The stored image did not download in time")
        return await validation_jobs.retry_or_give_up(db, ctx.job, error, tools.retry_delay)
    except StorageError:
        # Storage is down or the object is gone; the job is not retried for a missing object.
        raise ValidationJobError("The stored image could not be read.") from None
    # One thread for everything that walks the whole file: it is up to 20 MB.
    return await asyncio.to_thread(
        _inspect, content, ctx.pin.checksum_sha256, _size_limit(ctx.settings), ctx.settings
    )


def _inspect(content: bytes, checksum: str, limit: int, settings: Settings) -> _Image:
    # Runs in a worker thread. Raises ValidationJobError for an image that can't be checked.
    if len(content) > limit or hashlib.sha256(content).hexdigest() != checksum:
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
    return _Image(content=content, vision=_for_vision(content, info, image_format))


def _for_vision(content: bytes, info: ImageInfo, image_format: _ConverseFormat) -> ImageInput:
    if (
        len(content) <= CONVERSE_MAX_IMAGE_BYTES
        and max(info.width_px, info.height_px) <= CONVERSE_MAX_SIDE_PX
    ):
        return ImageInput(content=content, format=image_format)
    # Over the model's limits: send a smaller JPEG of the same picture rather than a call the
    # provider would refuse (a refusal would also go to the fallback model, and fail the same).
    with Image.open(BytesIO(content)) as source:
        picture = source.convert("RGB")
    for side in _SHRUNK_SIDES_PX:
        smaller = picture.copy()
        smaller.thumbnail((side, side))
        for quality in _SHRUNK_QUALITIES:
            out = BytesIO()
            smaller.save(out, format="JPEG", quality=quality)
            if out.tell() <= CONVERSE_MAX_IMAGE_BYTES:
                return ImageInput(content=out.getvalue(), format="jpeg")
    raise ValidationJobError("The image can't be shrunk to the size the vision model reads.")


async def _read_text(
    db: AsyncSession, ctx: _JobContext, tools: _Tools, content: bytes
) -> OcrResult | ModelCheckFailure | float | None:
    # The text read, why it couldn't be, a delay before trying again, or None when another path
    # finished the job meanwhile.
    if ctx.expired():
        return ModelCheckFailure.DEADLINE_PASSED
    await tools.heartbeat(db)
    try:
        return await tools.ocr.read(content)
    except ProviderError as error:
        return await validation_jobs.retry_or_give_up(db, ctx.job, error, tools.retry_delay)


async def _check(
    db: AsyncSession, ctx: _JobContext, tools: _Tools, image: _Image, read: OcrResult
) -> float | None:
    # The code checks and the models over the text read, then the boxes, then the stored run.
    job = ctx.job
    text = read.text()
    stored, context_gaps = await validations.gather_context(
        db,
        job.tenant_id,
        job.created_by,
        tools.context_provider,
        ctx.settings.policy_context_timeout_seconds,
        IMAGE,
        text,
        ctx.target,
        ctx.policy,
        ctx.now,
    )
    text_judged = validations.Judged()
    vision_judged: validations.Judged | None = None
    reporting: Mapping[str, ImageRuleAnswer] = {}
    if stored is None:
        # No policy context at all: every mandatory rule is UNABLE_TO_ASSESS (FAIL stays FAIL).
        evaluation = rules.apply_missing_policy_context(
            rules.evaluate_text(IMAGE, text, ctx.policy, ctx.target.facts),
            rules.applicable_rules(ctx.policy, IMAGE),
            validations.CONTEXT_UNAVAILABLE_RULE,
        )
    else:
        selected = await validations.graph_rules(db, job.tenant_id, stored.manifest, ctx.policy)
        open_rules = rules.rules_for_model(text, selected, ctx.target.facts)
        reviewed = await _review(db, ctx, tools, image.vision, text, open_rules, stored)
        if reviewed is None or isinstance(reviewed, float):
            return reviewed
        text_judged, vision_judged, reporting = reviewed.text, reviewed.vision, reviewed.reporting
        evaluation = rules.apply_policy_context(
            rules.evaluate_graph_rules(
                text,
                selected,
                ctx.target.facts,
                reviewed.review,
                post=rules.PostContext.of(
                    ctx.target.language, ctx.settings.policy_supported_languages
                ),
            ),
            {rule.rule_id: rule for rule in selected},
            stored.manifest,
        )
    evaluation = _with_regions(evaluation, read, reporting)
    evaluation = _with_ocr_gaps(evaluation, read, ctx.settings.ocr_min_word_confidence)
    # Before the store: the model call renews the lease, which commits.
    irb_flag = await irb_judging.with_suggestions(
        await validations.irb_flag_of(
            db, job.tenant_id, ctx.policy, IMAGE, text, ctx.target, ctx.now
        ),
        tools.text_judge,
        ctx.settings,
        IMAGE,
        text,
        in_time=not ctx.expired(),
        before_call=lambda: tools.heartbeat(db),
    )
    checked = _Checked(
        stored=stored,
        context_gaps=context_gaps,
        judged=text_judged,
        vision=vision_judged,
        engine=read.engine_version,
        irb_flag=irb_flag,
        ocr=validations.StoredOcr(
            text=text,
            low_confidence_words=read.low_confidence_words(ctx.settings.ocr_min_word_confidence),
            is_simulated=read.is_simulated,
        ),
    )
    return await _store(db, ctx, evaluation, checked)


async def _review(
    db: AsyncSession,
    ctx: _JobContext,
    tools: _Tools,
    image: ImageInput,
    text: str,
    open_rules: list[rules.GraphRule],
    stored: StoredManifest,
) -> _Reviewed | float | None:
    # The text judge reads the OCR text; the vision judge looks at the image and sees every open
    # rule (shown the imagery rule alone it missed a drawn cure in a live repeat). A rule without a
    # verified answer stays unassessed.
    text_open = [rule for rule in open_rules if rule.gate not in image_judging.VISION_ONLY_GATES]
    text_answers: dict[str, JudgeRuleAnswer] = {}
    failures: list[JudgeFailure | ModelCheckFailure] = []
    simulated = False
    text_judged = validations.Judged()
    if text_open and text.strip() and tools.text_judge is not None:
        outcome = await validation_jobs.review_text(
            db,
            ctx.job,
            tools.text_judge,
            IMAGE,
            text,
            text_open,
            stored,
            ctx.settings,
            ctx.current(),
            tools.heartbeat,
            tools.retry_delay,
            facts=ctx.target.facts,
        )
        if outcome is None or isinstance(outcome, float):
            return outcome
        text_review, text_judged = outcome
        text_answers.update(text_review.answers)
        simulated = text_review.is_simulated
        if text_review.failure is not None:
            failures.append(text_review.failure)
    vision = await _vision_review(db, ctx, tools, image, text, open_rules, stored)
    if vision is None or isinstance(vision, float):
        return vision
    if vision.failure is not None:
        failures.append(vision.failure)
    review = rules.ModelReview(
        answers=image_judging.merge_answers(
            text_answers, vision.answers, {rule.rule_id for rule in text_open}
        ),
        failure=failures[0] if failures else None,
        is_simulated=simulated or vision.simulated,
    )
    # A box is attached only to a finding the vision judge is the one to report: where the text
    # judge also failed the rule, its finding (and OCR box) stands.
    reporting = {
        rule_id: answer
        for rule_id, answer in vision.answers.items()
        if answer.result is RuleResultValue.FAIL
        and (
            rule_id not in text_answers or text_answers[rule_id].result is not RuleResultValue.FAIL
        )
    }
    return _Reviewed(review, reporting, text_judged, vision.judged)


async def _vision_review(
    db: AsyncSession,
    ctx: _JobContext,
    tools: _Tools,
    image: ImageInput,
    text: str,
    open_rules: list[rules.GraphRule],
    stored: StoredManifest,
) -> _Vision | float | None:
    # The vision judge's verified answers, why it gave none, a delay before trying again, or None
    # when another path finished the job meanwhile.
    if not open_rules or tools.image_judge is None:
        return _Vision({}, None, False, None)
    if ctx.expired():
        return _Vision({}, ModelCheckFailure.DEADLINE_PASSED, False, None)
    context = judging.judge_context(
        validations.judged_rules(open_rules),
        stored.manifest.evidence,
        stored.manifest.exceptions,
        # The clauses search matched to the OCR text belong to the text judge: shown to the
        # vision judge, a model answers their rules too.
        include_matches=False,
    )
    try:
        judgement = await image_judging.run_image_judge(
            tools.image_judge,
            image,
            context,
            text,
            facts=ctx.target.facts,
            max_output_tokens=ctx.settings.validation_model_max_output_tokens,
            max_attempts=ctx.settings.validation_model_max_attempts,
            before_call=lambda: tools.heartbeat(db),
        )
    except ProviderError as error:
        given_up = await validation_jobs.retry_or_give_up(db, ctx.job, error, tools.retry_delay)
        if given_up is None or isinstance(given_up, float):
            return given_up
        return _Vision({}, given_up, False, None)
    judged = validations.Judged(
        model_id=judgement.model_id,
        prompt_version=judgement.prompt_version,
        attempts=judgement.attempts,
    )
    if judgement.answers is None:
        return _Vision(
            {}, judgement.failure or JudgeFailure.MALFORMED, judgement.is_simulated, judged
        )
    return _Vision(judgement.answers, None, judgement.is_simulated, judged)


def _with_regions(
    evaluation: rules.Evaluation,
    read: OcrResult,
    vision_answers: Mapping[str, ImageRuleAnswer],
) -> rules.Evaluation:
    # Each finding's place in the image: a text finding gets the box of the words it covers (from
    # OCR), a vision finding gets the model's box, labelled as an estimate. The text span is
    # dropped: it points into text the caller never sees.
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
            answer = vision_answers[finding.rule_id]
            # Words the finding quotes have exact OCR boxes; the model's own box is only a guess,
            # kept for what has no words (a picture).
            region = image_judging.quoted_region(answer, read)
            if region is not None:
                update = {"image_region": region, "region_source": RegionSource.OCR}
            else:
                region = image_judging.region_of(answer)
                if region is not None:
                    update = {
                        "image_region": region,
                        "region_source": RegionSource.MODEL_ESTIMATE,
                    }
        findings.append(finding.model_copy(update=update) if update else finding)
    return replace(evaluation, findings=findings)


def low_confidence_reason(count: int) -> str:
    # "1 word ... that word", "N words ... those words": the singular and plural of the count.
    words = f"{count} word" if count == 1 else f"{count} words"
    return LOW_CONFIDENCE_GAP.format(words=words, them="that word" if count == 1 else "those words")


def _with_ocr_gaps(
    evaluation: rules.Evaluation, read: OcrResult, minimum_confidence: float
) -> rules.Evaluation:
    # A word read with low confidence, or by the simulator, means the text rules may have run on
    # the wrong words: the run can't pass (FAIL and NEEDS_REVIEW stand).
    gaps: list[CoverageGap] = []
    low = read.low_confidence_words(minimum_confidence)
    if low:
        gaps.append(
            CoverageGap(
                reason=low_confidence_reason(low),
                code=CoverageGapCode.LOW_OCR_CONFIDENCE,
            )
        )
    if read.is_simulated:
        gaps.append(SIMULATED_OCR_GAP)
    if not gaps:
        return evaluation
    held = rules.without_pass(evaluation)
    return replace(held, coverage_gaps=[*held.coverage_gaps, *gaps])


def _unread(policy: PolicyBundleRead, reason: str, code: CoverageGapCode) -> rules.Evaluation:
    # The text was not read: no rule is checked, so none can pass. Every rule's gap carries the
    # code, so the approval gate can say how to get past it (validate again, a smaller image).
    applicable = rules.applicable_rules(policy, IMAGE)
    unassessed = dict.fromkeys(applicable, reason)
    evaluation = rules.summarise(applicable, {}, extra_gaps=[], unassessed=unassessed)
    coded = [gap.model_copy(update={"code": code}) for gap in evaluation.coverage_gaps]
    return rules.without_pass(replace(evaluation, coverage_gaps=coded))


async def _store(
    db: AsyncSession,
    ctx: _JobContext,
    evaluation: rules.Evaluation,
    checked: _Checked = _Checked(),  # noqa: B008  frozen, so one shared default is safe
) -> float | None:
    # The media gate needs a person when the image's authorization is missing, expired or does not
    # cover the channel; the run can't pass. Every path stores through here, so none skips it.
    evaluation = rules.with_media_hold(evaluation, ctx.hold)
    job = ctx.job
    # Moved first, in the same transaction as the insert. The row is locked since this
    # transaction began, so this fails only if the job was moved meanwhile; then no run is stored.
    if not await transition(
        db, job.id, allowed_from={ExecutionState.RUNNING}, to=ExecutionState.SUCCEEDED
    ):
        logger.warning("image validation job no longer running, run not stored job=%s", job.id)
        return None
    db.add(
        validations.new_run(
            run_id=job.id,
            tenant_id=job.tenant_id,
            creative_id=ctx.owner.creative_id,
            creative_version=ctx.owner.version,
            client=ctx.owner.client,
            kind=IMAGE,
            text="",
            target=ctx.target,
            policy=ctx.policy,
            evaluation=evaluation,
            evaluated_at=ctx.now,
            context=checked.stored,
            context_gaps=checked.context_gaps,
            created_by=job.created_by,
            judged=checked.judged,
            vision=checked.vision,
            reuse_key=validations.reuse_key(
                IMAGE,
                "",
                ctx.target,
                ctx.policy,
                ctx.settings,
                job.created_at.astimezone(UTC).date(),
                ctx.pin,
            ),
            asset=ctx.pin,
            # The engine that read the image; the pinned one when none did.
            ocr_engine_version=checked.engine or job.ocr_engine_version,
            # Every store path carries the flag: with no text read, the study's every-post
            # setting still applies.
            irb_flag=checked.irb_flag
            if checked.irb_flag is not None
            else await validations.irb_flag_of(
                db, job.tenant_id, ctx.policy, IMAGE, "", ctx.target, ctx.now
            ),
            ocr=checked.ocr,
        )
    )
    logger.info(
        "image validation stored job=%s tenant=%s outcome=%s",
        job.id,
        job.tenant_id,
        evaluation.outcome.value,
    )
    return None
