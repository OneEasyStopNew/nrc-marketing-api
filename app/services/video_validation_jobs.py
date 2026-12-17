"""The worker's half of video validation (NRC-9): one video validation job, start to end.

POST /validations queued the job with everything pinned (creative version, study snapshot, policy
bundle version, the asset's id, hash and S3 version); a validation-only report (NRC-40) queues the
same job for a client creative version's uploaded video. Here the worker:

1. checks the pinned asset row (the hash, the S3 version, the bucket, that it is a video that still
   passes today's limits), before any provider is called;
2. OCR stage: downloads the pinned version to a temp file, samples frames at a fixed interval and
   reads each frame's text with OCR, measuring the contrast inside each line's box;
3. TRANSCRIPT stage (a clip with sound only): Amazon Transcribe, with the words' times;
4. builds the timeline of on-screen text and speech (app.services.video_timeline), the text the
   code rules run over and the evidence the judge's quotes are checked against;
5. JUDGE stage: ONE call to the video model (Pegasus) with the video's S3 location, the rules and
   evidence of the policy context and the timeline; no separate text or vision call;
6. runs the code checks over the timeline, merges the judge's verified answers, checks the
   required disclosure's time on screen, contrast and size (app.services.video_checks) and applies
   the coverage rules (app.services.video_coverage): whatever could hide a violation and was not
   examined keeps a rule from passing;
7. stores the run under the job's id with the job's move to SUCCEEDED, in one transaction, with
   the on-screen text and speech it read (result.ocr: validation-only cross-media checks read it
   with the caption).

Each paid or slow stage is a checkpoint (app.services.video_stages) keyed by the tenant, the
video's hash, the stage and its tool version, so a retry, or a second job on the same file, never
pays twice. The judge's checkpoint is also keyed by a hash of what the judge was asked (rules,
evidence, timeline, model, prompt): another policy or study never reads its answer.

No transaction is open while storage, ffmpeg or a provider is called; the lease is renewed before
each call and while a long one runs. The deadline is checked before each paid step. Nothing here
lets an unknown mandatory check become PASS. No frame, word or box of the video is logged.
"""

import asyncio
import hashlib
import json
import logging
import re
import shutil
import tempfile
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Final, Protocol

from sqlalchemy import and_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.errors import (
    AppError,
    ValidationJobError,
    VideoProviderConfigError,
    VideoStageError,
    VideoToolUnavailableError,
)
from app.core.media_types import VIDEO_EXTENSIONS
from app.models import Asset, Job, MediaUpload
from app.models.enums import (
    AudioStatus,
    ExecutionState,
    ModelCheckFailure,
    ValidationInputKind,
    ValueSource,
    VideoGapKind,
    VideoStage,
)
from app.schemas.policies import PolicyBundleRead
from app.schemas.validations import CoverageGap, VideoCoverage
from app.services import (
    judging,
    policies,
    rules,
    validation_jobs,
    validations,
    video_cost,
    video_judging,
    video_language,
)
from app.services.jobs import transition
from app.services.media import MediaRejectedError
from app.services.policy_context import PolicyContextProvider, StoredManifest
from app.services.providers.base import (
    ProviderConfigError,
    ProviderError,
    ProviderRejectedError,
    ProviderUnavailableError,
)
from app.services.providers.ocr import OcrProvider, OcrResult
from app.services.providers.text_judge import JudgeFinding, JudgeRuleAnswer
from app.services.providers.video import (
    Transcriber,
    Transcript,
    VideoJudge,
    VideoLocation,
    VideoResponseLostError,
    VideoVersionChangedError,
)
from app.services.storage import (
    DownloadedObject,
    ObjectTooLargeError,
    StorageError,
    StorageTimeoutError,
)
from app.services.video_checkpoints import (
    MAX_LINES_PER_FRAME,
    OCR_STAGE_FORMAT,
    TRANSCRIPT_STAGE_FORMAT,
    OcrStage,
    frames_summary,
    judge_summary,
    ocr_summary,
    read_frames,
    read_judgement,
    read_ocr,
    read_transcript,
    rehydrated_ocr,
    transcript_summary,
)
from app.services.video_checks import (
    Box,
    DisclosureCheck,
    TextSighting,
    VideoCheckValues,
    check_disclosures,
)
from app.services.video_contrast import measure_contrast
from app.services.video_coverage import (
    AudioInput,
    CoverageInput,
    apply_disclosure_check,
    apply_video_coverage,
    build_coverage,
    evidence_for,
    video_findings,
)
from app.services.video_frames import SampledFrame, Sampling, sample_frames
from app.services.video_judging import VideoFindingResult, VideoJudgement
from app.services.video_probe import (
    VideoDecodeTimeoutError,
    VideoProbeUnavailableError,
    check_audio_decodes,
    stored_video_refusal,
)
from app.services.video_stages import StageKey, StageResult, StageStore, StageSummary, run_stage
from app.services.video_timeline import FrameText, TextLine, Timeline, build_timeline

VIDEO: Final = ValidationInputKind.VIDEO
_ACTIVE: Final = frozenset({ExecutionState.QUEUED, ExecutionState.RUNNING})
# The sound was heard in full, or there is none: nothing of it is left unread.
_HEARD: Final = frozenset({AudioStatus.PROCESSED, AudioStatus.NO_AUDIO})


def _speech_languages(settings: Settings) -> frozenset[str]:
    # Primary language subtags the run can judge: the deployment's POLICY_SUPPORTED_LANGUAGES
    # (English by default; Spanish once an approved Spanish bundle is active, 23 Nov and 8 Dec
    # 2026). Speech in any other language is reported and blocks PASS.
    return frozenset(language.value for language in settings.policy_supported_languages)


# Standing in for the quote of a finding that is a picture: JudgeFinding needs an excerpt, and a
# verified quote always has a word character, which "-" has not, so it is never a real quote.
_NO_EXCERPT: Final = "-"
# A long wait (a download, ffmpeg) renews the lease this many times per lease.
_RENEWALS_PER_LEASE: Final = 3
_MIN_RENEWAL_SECONDS: Final = 1.0
# Characters of the judge's input hash kept in its tool version (the column holds 64).
_JUDGE_HASH_CHARS: Final = 40
# Only a line with a real word makes a low OCR confidence count: Textract also "reads" stray marks
# and characters from pictures, and a violation is words. A line has one when its Latin letters,
# spaces ignored, make a run of at least this many (so a word split by the engine, "cu re", still
# counts; non-Latin characters never do, English being the first language). Decided by Firoz,
# 4 Dec 2026, after the live runs. A garbled word with a digit inside ("c8re") has no such run and
# is not counted.
_MIN_WORD_LETTERS: Final = 3
_LATIN_RUN: Final = re.compile(rf"[A-Za-zÀ-ÖØ-öø-ÿ]{{{_MIN_WORD_LETTERS},}}")


def _has_word(text: str) -> bool:
    return _LATIN_RUN.search("".join(text.split())) is not None


# Frames of the OCR stage stored together, and the hash characters kept in a batch's tool version.
# A retry re-reads at most one batch of frames (each frame is a paid Textract page).
_OCR_BATCH_FRAMES: Final = 10
_BATCH_HASH_CHARS: Final = 32
# Added to the transcript's job token: the language check is its own Transcribe job.
LANGUAGE_CHECK_PURPOSE: Final = "language-check"
# Hash characters of the language floor kept in the transcript stage's tool version (64 at most).
_FLOOR_HASH_CHARS: Final = 12

DEADLINE_REASON: Final = (
    "The check ran past its deadline before the video was read; a person must review it."
)
UNREAD_REASON: Final = (
    "The video's text or speech could not be read ({failure}); a person must review it."
)
SIMULATED_GAP: Final = CoverageGap(
    reason="The video was read or judged by a SIMULATED engine or model; this is not evidence."
)
LOW_CONFIDENCE_GAP: Final = (
    "{count} line(s) of on-screen text were read below the minimum OCR confidence, so the text "
    "may be wrong; a person must review the video."
)

logger = logging.getLogger(__name__)


class VideoReader(Protocol):
    # Streams one stored object version to a file (app.services.storage.ObjectStorage).

    @property
    def bucket(self) -> str: ...

    async def download_to(
        self,
        path: Path,
        key: str,
        *,
        version_id: str | None,
        max_bytes: int,
        timeout_seconds: float,
    ) -> DownloadedObject: ...


class _DeadlinePassed(Exception):
    # Raised inside a stage that found the job's deadline passed before a paid step; the job
    # stores a run that needs review. Never leaves this module.
    pass


class _InvalidAnswer(Exception):
    # The judge answered, but its answer did not verify: not a checkpoint (a new job asks again),
    # the run is stored with every rule it should have decided UNABLE_TO_ASSESS.
    def __init__(self, judgement: VideoJudgement) -> None:
        super().__init__("The video model's answer did not verify")
        self.judgement = judgement


@dataclass(frozen=True, slots=True)
class _Video:
    # The checked asset row: what the stages read.
    key: str
    duration_ms: int
    has_audio: bool
    size_bytes: int
    location: VideoLocation


@dataclass(frozen=True, slots=True)
class _JobContext:
    # What every step of one job needs, so no path can leave one out (the media hold, the pin).
    job: Job
    # The creative version checked: a generated one, or a validation-only one (NRC-40).
    owner: validations.Owner
    target: validations.Target
    policy: PolicyBundleRead
    pin: validations.AssetPin
    video: _Video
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

    def stage_key(self, stage: VideoStage, tool_version: str) -> StageKey:
        return StageKey(
            self.job.tenant_id, self.pin.checksum_sha256, stage, tool_version, self.pin.asset_id
        )


@dataclass(frozen=True, slots=True)
class _Tools:
    ocr: OcrProvider
    transcriber: Transcriber
    judge: VideoJudge
    storage: VideoReader
    context_provider: PolicyContextProvider
    # Renews the lease and commits, so the call that follows has no transaction open.
    heartbeat: Callable[[AsyncSession], Awaitable[None]]
    retry_delay: Callable[[int], float]


@dataclass(frozen=True, slots=True)
class _Evidence:
    # What the stages found, as the checks need it.
    ocr: OcrStage
    frames: tuple[FrameText, ...]
    sampling: Sampling
    transcript: Transcript | None
    sightings: tuple[TextSighting, ...]
    timeline: Timeline
    # An OCR engine or transcriber that is a simulator read it.
    simulated: bool


@dataclass(frozen=True, slots=True)
class _Reviewed:
    review: rules.ModelReview
    # The judge's verified answers; None when it was not asked or gave none.
    judgement: VideoJudgement | None
    judged: validations.Judged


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
    ocr: OcrProvider,
    transcriber: Transcriber,
    video_judge: VideoJudge,
    storage: VideoReader,
    context_provider: PolicyContextProvider,
    settings: Settings,
    bucket_owner: str,
    now: datetime,
    heartbeat: Callable[[AsyncSession], Awaitable[None]],
    retry_delay: Callable[[int], float],
) -> float | None:
    """Run one video validation job. Returns None when done, or the seconds until it should run
    again.

    bucket_owner is the AWS account that owns the media bucket (found once at worker start); the
    video model and Transcribe read the video from S3 by its location.

    Raises:
        ValidationJobError: the job can't be checked at all: its creative version, policy
            version or asset is gone or changed, the asset is not a video that passes today's
            limits, or a provider refused the worker's access. The job fails with a safe code and
            no provider is called (before the first stage).
    """
    started = time.monotonic()
    if job.state not in _ACTIVE:
        return None
    version = validations.pinned_policy_version(job)
    pin = _pin_of(job)
    if version is None:
        raise ValidationJobError("The job has no readable policy version.")
    if not await transition(
        db, job.id, allowed_from=_ACTIVE, to=ExecutionState.RUNNING, stage=None
    ):
        return None
    # Ends the transaction (and the job row's lock): the worker's advisory lock keeps others off.
    await db.commit()
    tools = _Tools(
        ocr,
        transcriber,
        video_judge,
        storage,
        context_provider,
        _renewing(heartbeat),
        retry_delay,
    )
    ctx = await _prepare(db, job, version, pin, tools, bucket_owner, settings, now, started)
    _refuse_above_cost_cap(ctx, tools)
    try:
        if ctx.expired():
            raise _DeadlinePassed
        evidence = await _read_video(db, ctx, tools)
        return await _check(db, ctx, tools, evidence)
    except _DeadlinePassed:
        return await _store(db, ctx, _unread(ctx.policy, DEADLINE_REASON))
    except ProviderError as error:
        # A stage's retryable error (or one that never reaches a stage's own handling).
        _refuse_fatal(error)
        outcome = await validation_jobs.retry_or_give_up(db, job, error, tools.retry_delay)
        if outcome is None or isinstance(outcome, float):
            return outcome
        reason = UNREAD_REASON.format(failure=outcome.value)
        return await _store(db, ctx, _unread(ctx.policy, reason))


def _refuse_above_cost_cap(ctx: _JobContext, tools: _Tools) -> None:
    # Before the first paid stage: the estimate needs only the clip's recorded length. A simulated
    # model bills nothing, so there is nothing to cap.
    if tools.judge.is_simulated:
        return
    settings = ctx.settings
    video_cost.refuse_above_cap(
        model_cost_usd=tools.judge.estimate_cost_usd(
            duration_ms=ctx.video.duration_ms,
            max_output_tokens=settings.video_model_max_output_tokens,
        ),
        duration_ms=ctx.video.duration_ms,
        has_audio=ctx.video.has_audio,
        settings=settings,
    )


def _pin_of(job: Job) -> validations.AssetPin:
    if job.asset_id is None or job.asset_checksum_sha256 is None:
        raise ValidationJobError("The job has no pinned video.")
    # Without a version the read takes whatever the key holds now, and the run would not name the
    # bytes it checked: no run is stored for it (an unversioned bucket is the usual cause).
    if job.asset_s3_version_id is None:
        raise ValidationJobError("The job's video has no stored version to pin.")
    return validations.AssetPin(job.asset_id, job.asset_checksum_sha256, job.asset_s3_version_id)


def _refuse_fatal(error: ProviderError) -> None:
    # A provider that refused the worker's access, or a file that is no longer the pinned
    # version, fails the job at once: another try gives the same answer.
    if isinstance(error, VideoVersionChangedError):
        raise ValidationJobError("The stored video is not the version that was queued.") from None
    if isinstance(error, ProviderConfigError):
        raise VideoProviderConfigError(error.message) from None


async def _prepare(
    db: AsyncSession,
    job: Job,
    version: int,
    pin: validations.AssetPin,
    tools: _Tools,
    bucket_owner: str,
    settings: Settings,
    now: datetime,
    started: float,
) -> _JobContext:
    # The pinned creative version, policy version and asset row, checked against the pin and
    # today's limits, and the state of the asset's usage authorization. Database reads only; the
    # transaction ends here.
    try:
        owner = validations.owner_of(job)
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
        raise ValidationJobError("The video to check is gone.")
    asset = row[0]
    if asset.checksum_sha256 != pin.checksum_sha256 or asset.s3_version_id != pin.s3_version_id:
        raise ValidationJobError("The stored video no longer matches the one that was queued.")
    video = _video_of(asset, pin, tools, bucket_owner, settings)
    authorization = validations.media_authorization_state(row[1], target.channel, now)
    await db.commit()
    # The authorization state at this moment is part of the reuse hash, like the video itself.
    return _JobContext(
        job=job,
        owner=owner,
        target=target,
        policy=policy,
        pin=replace(pin, authorization=None if authorization is None else authorization.key),
        video=video,
        settings=settings,
        now=now,
        started=started,
        hold=None if authorization is None else authorization.hold,
    )


def _video_of(
    asset: Asset,
    pin: validations.AssetPin,
    tools: _Tools,
    bucket_owner: str,
    settings: Settings,
) -> _Video:
    if asset.mime_type not in VIDEO_EXTENSIONS:
        raise ValidationJobError("The asset to check is not a video.")
    if asset.bucket != tools.storage.bucket:
        raise ValidationJobError("The video is in a bucket this worker does not read.")
    # The limits may have been lowered since the upload was inspected.
    refusal = stored_video_refusal(
        container=asset.container,
        video_codec=asset.video_codec,
        audio_codec=asset.audio_codec,
        duration_ms=asset.duration_ms,
        settings=settings,
    )
    if refusal is not None or asset.duration_ms is None or asset.has_audio is None:
        raise ValidationJobError("The video no longer passes the limits for videos.")
    if asset.size_bytes > settings.upload_video_max_bytes:
        raise ValidationJobError("The video is larger than the size limit.")
    try:
        location = VideoLocation(
            bucket=asset.bucket,
            key=asset.s3_key,
            s3_version_id=pin.s3_version_id or "",
            bucket_owner=bucket_owner,
        )
    except ProviderRejectedError:
        raise ValidationJobError("The video has no usable storage location.") from None
    return _Video(asset.s3_key, asset.duration_ms, asset.has_audio, asset.size_bytes, location)


# ---- stage: frames and OCR


async def _read_video(db: AsyncSession, ctx: _JobContext, tools: _Tools) -> _Evidence:
    # The OCR and transcript stages, then what the checks need of them.
    ocr = await _ocr_stage(db, ctx, tools)
    audio_decodable = ocr.checkpoint.audio_decodable
    transcript, transcript_simulated = await _transcript_stage(db, ctx, tools, audio_decodable)
    frames = tuple(ocr.frames)
    sightings = _sightings(frames)
    return _Evidence(
        ocr=ocr,
        frames=frames,
        sampling=ocr.sampling,
        transcript=transcript,
        sightings=sightings,
        timeline=build_timeline(
            frames, transcript, _notes(ctx, frames, ocr.sampling, transcript, audio_decodable)
        ),
        simulated=ocr.checkpoint.is_simulated or transcript_simulated,
    )


async def _ocr_stage(db: AsyncSession, ctx: _JobContext, tools: _Tools) -> OcrStage:
    settings = ctx.settings
    tool_version = (
        f"{tools.ocr.engine_version}:i{settings.video_keyframe_interval_ms}"
        f":n{settings.video_keyframe_max_count}:e{settings.upload_video_max_long_edge}"
        f":{OCR_STAGE_FORMAT}"
    )

    async def compute() -> StageSummary:
        return await _ocr_clip(db, ctx, tools, tool_version), None

    stage = await run_stage(
        StageStore(db),
        ctx.stage_key(VideoStage.OCR, tool_version),
        compute,
        heartbeat=tools.heartbeat,
    )
    return read_ocr(rehydrated_ocr(stage.summary, await _stored_batches(db, ctx, tools, stage)))


async def _stored_batches(
    db: AsyncSession, ctx: _JobContext, tools: _Tools, stage: StageResult
) -> list[dict[str, object]]:
    # The frames' lines are in the OCR_BATCH checkpoints the stage's summary names, not in it.
    store = StageStore(db)
    batches: list[dict[str, object]] = []
    for version in read_ocr(stage.summary).checkpoint.batches:
        stored = await store.get(ctx.stage_key(VideoStage.OCR_BATCH, version))
        if stored is None:
            raise VideoStageError("An OCR batch the OCR checkpoint refers to is missing.")
        batches.append(stored.summary)
    await tools.heartbeat(db)  # ends the read transaction the lookups opened
    return batches


def _batch_version(stage_version: str, start: int) -> str:
    return f"ocr-batch:{_digest(stage_version, _OCR_BATCH_FRAMES)[:_BATCH_HASH_CHARS]}:{start}"


async def _ocr_batch(
    db: AsyncSession,
    ctx: _JobContext,
    tools: _Tools,
    stage_version: str,
    start: int,
    batch: tuple[SampledFrame, ...],
) -> list[FrameText]:
    # A few frames read together and stored at once: a retry (a throttled frame, a dead worker)
    # reads again only the batch it was in, never the frames of the batches before it.
    version = _batch_version(stage_version, start)

    async def compute() -> StageSummary:
        frames: list[FrameText] = []
        for frame in batch:
            if ctx.expired():
                raise _DeadlinePassed
            await tools.heartbeat(db)
            frames.append(await _ocr_frame(ctx, tools, frame))
        return frames_summary(frames), None

    stage = await run_stage(
        StageStore(db),
        ctx.stage_key(VideoStage.OCR_BATCH, version),
        compute,
        heartbeat=tools.heartbeat,
    )
    return read_frames(stage.summary)


async def _ocr_clip(
    db: AsyncSession, ctx: _JobContext, tools: _Tools, tool_version: str
) -> dict[str, object]:
    if ctx.expired():
        raise _DeadlinePassed
    async with _workdir() as directory:
        path = directory / "video"
        await _download(db, ctx, tools, path)
        try:
            sampling = await _while_renewing(
                db,
                tools,
                ctx.settings,
                sample_frames(path, duration_ms=ctx.video.duration_ms, settings=ctx.settings),
            )
        except VideoToolUnavailableError as error:
            # ffmpeg could not start or ran past its timeout: transient, so the job retries.
            raise ProviderUnavailableError(error.message) from None
        # While the file is at hand: can the sound be taken out? (None for a clip without sound.)
        audio_decodable = (
            await _audio_decodes(db, ctx, tools, path) if ctx.video.has_audio else None
        )
    frames: list[FrameText] = []
    batches: list[str] = []
    for start in range(0, len(sampling.frames), _OCR_BATCH_FRAMES):
        batch = sampling.frames[start : start + _OCR_BATCH_FRAMES]
        frames.extend(await _ocr_batch(db, ctx, tools, tool_version, start, batch))
        batches.append(_batch_version(tool_version, start))
    return ocr_summary(
        engine_version=tools.ocr.engine_version,
        is_simulated=tools.ocr.is_simulated,
        duration_ms=ctx.video.duration_ms,
        interval_ms=ctx.settings.video_keyframe_interval_ms,
        sampling=sampling,
        frames=frames,
        audio_decodable=audio_decodable,
        batches=batches,
    )


async def _audio_decodes(db: AsyncSession, ctx: _JobContext, tools: _Tools, path: Path) -> bool:
    # Decodes the first audio track to nowhere. Damaged sound is never sent to Transcribe (it would
    # be paid for and fail); the coverage then says AUDIO_UNDECODABLE and no rule passes. The
    # upload check decoded the file once, so this is the same bytes checked again, cheaply.
    try:
        await _while_renewing(db, tools, ctx.settings, check_audio_decodes(path, ctx.settings))
    except MediaRejectedError:
        return False
    except VideoDecodeTimeoutError:
        raise ProviderUnavailableError("The audio check ran past its timeout.") from None
    except VideoProbeUnavailableError:
        # The decoder could not start (a missing tool, no memory): transient, so the job retries.
        raise ProviderUnavailableError("The audio decoder is not available.") from None
    return True


async def _download(db: AsyncSession, ctx: _JobContext, tools: _Tools, path: Path) -> None:
    # Streamed to disk and hashed on the way, never held whole in memory; the hash must be the
    # pinned one, so a different file is never read as this video.
    video = ctx.video
    try:
        fetched = await _while_renewing(
            db,
            tools,
            ctx.settings,
            tools.storage.download_to(
                path,
                video.key,
                version_id=ctx.pin.s3_version_id,
                max_bytes=video.size_bytes,
                timeout_seconds=ctx.settings.media_download_timeout_seconds,
            ),
        )
    except ObjectTooLargeError:
        raise ValidationJobError("The stored video is larger than recorded.") from None
    except StorageTimeoutError:
        raise ProviderUnavailableError("The stored video could not be read in time.") from None
    except StorageError:
        # Storage is down or the object is gone; not retried for a missing object.
        raise ValidationJobError("The stored video could not be read.") from None
    if fetched.size_bytes != video.size_bytes or fetched.sha256_hex != ctx.pin.checksum_sha256:
        raise ValidationJobError("The stored video does not match its recorded hash.")


async def _ocr_frame(ctx: _JobContext, tools: _Tools, frame: SampledFrame) -> FrameText:
    # A frame the engine can't read for good is recorded as failed (the coverage manifest reports
    # it and no rule passes over it); a refusal of access fails the job; a transient error goes to
    # the job's retry, which reads the frames again (a throttled request is not billed).
    try:
        result = await tools.ocr.read(frame.jpeg)
    except ProviderError as error:
        _refuse_fatal(error)
        if error.retryable:
            raise
        logger.warning("frame OCR failed job=%s ms=%d code=%s", ctx.job.id, frame.ms, error.code)
        return FrameText(ms=frame.ms, failed=True)
    if len(result.lines) > MAX_LINES_PER_FRAME:
        logger.warning("frame has too many lines to keep job=%s ms=%d", ctx.job.id, frame.ms)
        return FrameText(ms=frame.ms, failed=True)
    # Decoding the picture to measure each line's contrast is CPU work: one thread, once per frame.
    lines = await asyncio.to_thread(_measured_lines, frame.jpeg, result)
    return FrameText(ms=frame.ms, lines=lines)


def _measured_lines(jpeg: bytes, result: OcrResult) -> tuple[TextLine, ...]:
    # Runs in a worker thread.
    lines: list[TextLine] = []
    for words in result.lines:
        box = _line_box([word.box for word in words])
        confidences = [word.confidence for word in words if word.confidence is not None]
        contrast = None if box is None else measure_contrast(jpeg, box)
        lines.append(
            TextLine(
                text=" ".join(word.text for word in words),
                box=box,
                min_confidence=min(confidences) if confidences else None,
                contrast=None if contrast is None else round(contrast, 2),
            )
        )
    return tuple(lines)


def _line_box(boxes: list[Box]) -> Box | None:
    # The box around a line's words, kept inside the frame (Textract's boxes can lie a little
    # outside it) and rounded as the checkpoint stores it; None when nothing usable is left.
    if not boxes:
        return None
    x0 = round(max(0.0, min(box[0] for box in boxes)), 4)
    y0 = round(max(0.0, min(box[1] for box in boxes)), 4)
    x1 = round(min(1.0, max(box[2] for box in boxes)), 4)
    y1 = round(min(1.0, max(box[3] for box in boxes)), 4)
    return (x0, y0, x1, y1) if x1 > x0 and y1 > y0 else None


# ---- stage: transcript


async def _transcript_stage(
    db: AsyncSession, ctx: _JobContext, tools: _Tools, audio_decodable: bool | None
) -> tuple[Transcript | None, bool]:
    # The transcript and whether a simulator made it. None for a clip without sound (nothing to
    # transcribe), for sound that does not decode (not sent: it would be paid for and fail) and for
    # one whose transcription failed for good (the coverage says which).
    if not ctx.video.has_audio or audio_decodable is False:
        return None, False
    engine = tools.transcriber.engine_version
    # The same token always means the same Transcribe job, so a retry never starts a second one.
    # The stored object is in it: the transcriber refuses a job that read another key, and
    # Transcribe keeps a name for 90 days, so the same bytes uploaded twice must not share a job
    # name. The finished transcript is still shared by checksum (the stage below), so a second
    # upload of a transcribed file pays nothing.
    location = ctx.video.location
    token = _digest(
        str(ctx.job.tenant_id),
        ctx.pin.checksum_sha256,
        engine,
        location.bucket,
        location.key,
        location.s3_version_id,
    )
    floor = video_language.LanguageFloor.from_settings(ctx.settings)

    async def compute() -> StageSummary:
        if ctx.expired():
            raise _DeadlinePassed
        transcript = await tools.transcriber.transcribe(
            ctx.video.location, token, on_wait=lambda: tools.heartbeat(db)
        )
        if not tools.transcriber.is_simulated and not video_language.language_is_clear(
            transcript, floor
        ):
            # Transcribe was offered only some languages and can force other speech into one of
            # them, so unsure words get a second job that names the languages (api#57, Vishnu).
            # Its own token: a retry resumes it, and it never reuses the transcript's job. An
            # error here fails the stage, never reads as a clear language.
            if ctx.expired():
                raise _DeadlinePassed
            # No fallback for a failed job, with or without words: only a completed job whose
            # result names no language (and a transcript with no words) says there was no speech.
            # A failure is missing evidence, so the speech stays unchecked (api#57, 11 Dec).
            heard = await tools.transcriber.identify_languages(
                ctx.video.location,
                _digest(token, LANGUAGE_CHECK_PURPOSE),
                on_wait=lambda: tools.heartbeat(db),
            )
            transcript = replace(
                transcript, languages=transcript.languages | heard, language_checked=True
            )
        return transcript_summary(transcript, is_simulated=tools.transcriber.is_simulated), None

    try:
        stage = await run_stage(
            StageStore(db),
            ctx.stage_key(
                VideoStage.TRANSCRIPT,
                f"{engine}:{TRANSCRIPT_STAGE_FORMAT}:{_digest(floor.tag())[:_FLOOR_HASH_CHARS]}",
            ),
            compute,
            heartbeat=tools.heartbeat,
        )
    except ProviderError as error:
        _refuse_fatal(error)
        if error.retryable:
            raise
        logger.warning("transcription failed job=%s code=%s", ctx.job.id, error.code)
        return None, False
    return read_transcript(stage.summary)


# ---- the timeline and what it says about coverage


def _sightings(frames: tuple[FrameText, ...]) -> tuple[TextSighting, ...]:
    return tuple(
        TextSighting(ms=frame.ms, text=line.text, box=line.box, contrast_ratio=line.contrast)
        for frame in frames
        for line in frame.lines
        if line.box is not None
    )


def _notes(
    ctx: _JobContext,
    frames: tuple[FrameText, ...],
    sampling: Sampling,
    transcript: Transcript | None,
    audio_decodable: bool | None,
) -> list[str]:
    # What could not be read, as the judge should know it (the same facts the coverage manifest
    # reports, in words).
    notes: list[str] = []
    unread = sum(1 for frame in frames if frame.failed)
    if unread:
        notes.append(f"NOTE: on-screen text could not be read in {unread} sampled frame(s).")
    if sampling.covered_ms < ctx.video.duration_ms:
        notes.append(f"NOTE: only the first {sampling.covered_ms} ms of the video were sampled.")
    if not ctx.video.has_audio:
        notes.append("NOTE: the video has no audio track.")
    elif audio_decodable is False:
        notes.append("NOTE: the audio could not be decoded, so the speech was not checked.")
    elif transcript is None:
        notes.append("NOTE: the speech could not be transcribed.")
    else:
        other = sorted(transcript.languages - _speech_languages(ctx.settings))
        if other:
            notes.append(f"NOTE: speech in another language was found ({', '.join(other)}).")
        elif transcript.languages and (transcript.words or transcript.text.strip()):
            # Some judges called supported Spanish speech unsupported (9 Dec 2026 evaluation), so
            # say what the transcription service labelled it. Only when words were heard: the
            # service labels tones and noise too. The judge's own language gap stays, as the net
            # for speech the service returns as junk in a language it was offered.
            notes.append(video_judging.speech_language_note(transcript.languages))
    return notes


# ---- the checks, the judge and the stored run


async def _check(
    db: AsyncSession, ctx: _JobContext, tools: _Tools, evidence: _Evidence
) -> float | None:
    # The code checks over the timeline, the judge's answers for what they left open, then the
    # coverage rules and the stored run.
    job = ctx.job
    text = evidence.timeline.text
    stored, context_gaps = await validations.gather_context(
        db,
        job.tenant_id,
        job.created_by,
        tools.context_provider,
        ctx.settings.policy_context_timeout_seconds,
        VIDEO,
        text,
        ctx.target,
        ctx.policy,
        ctx.now,
    )
    judged = validations.Judged()
    judgement: VideoJudgement | None = None
    if stored is None:
        # No policy context at all: every mandatory rule is UNABLE_TO_ASSESS (FAIL stays FAIL).
        infos: Mapping[str, rules.RuleInfo] = rules.applicable_rules(ctx.policy, VIDEO)
        evaluation = rules.apply_missing_policy_context(
            rules.evaluate_text(VIDEO, text, ctx.policy, ctx.target.facts),
            infos,
            validations.CONTEXT_UNAVAILABLE_RULE,
        )
    else:
        selected = await validations.graph_rules(db, job.tenant_id, stored.manifest, ctx.policy)
        infos = {rule.rule_id: rule for rule in selected}
        open_rules = rules.rules_for_model(text, selected, ctx.target.facts)
        reviewed = await _review(db, ctx, tools, evidence, open_rules, stored)
        if reviewed is None or isinstance(reviewed, float):
            return reviewed
        judged, judgement = reviewed.judged, reviewed.judgement
        evaluation = rules.apply_policy_context(
            rules.evaluate_graph_rules(
                text,
                selected,
                ctx.target.facts,
                reviewed.review,
                # The disclosure check runs whenever the study requires wording; it settles
                # the bundle's disclosure rule (not a wording match in the video's text) and a
                # shortfall makes it stricter (_assemble).
                checked_elsewhere=frozenset({rules.BUNDLE_DISCLOSURE_RULE_ID})
                if _required_wordings(ctx)
                else frozenset(),
                post=rules.PostContext.of(
                    ctx.target.language, ctx.settings.policy_supported_languages
                ),
            ),
            infos,
            stored.manifest,
        )
    evaluation, coverage = _assemble(ctx, evidence, evaluation, infos, judgement)
    return await _store(
        db,
        ctx,
        evaluation,
        stored=stored,
        context_gaps=context_gaps,
        judged=judged,
        coverage=coverage,
        engine=evidence.ocr.checkpoint.engine_version,
        text=text,
        read=_text_read(ctx, evidence, coverage),
    )


async def _review(
    db: AsyncSession,
    ctx: _JobContext,
    tools: _Tools,
    evidence: _Evidence,
    open_rules: list[rules.GraphRule],
    stored: StoredManifest,
) -> _Reviewed | float | None:
    # The judge's verified answers, a review that records why there are none, a delay before
    # trying again, or None when another path finished the job meanwhile. One call, with every
    # rule the code left open; a rule without a verified answer stays unassessed.
    if not open_rules:
        # Nothing to ask, so no model decided any part of this run.
        return _Reviewed(
            rules.ModelReview({}, None, is_simulated=False), None, validations.Judged()
        )
    judged = validations.Judged(
        model_id=tools.judge.model_id, prompt_version=video_judging.VIDEO_PROMPT_TEMPLATE_VERSION
    )
    context = judging.judge_context(
        validations.judged_rules(open_rules),
        stored.manifest.evidence,
        stored.manifest.exceptions,
    )
    try:
        judgement = await _judge_stage(db, ctx, tools, evidence, context)
    except _DeadlinePassed:
        return _failed(judged, ModelCheckFailure.DEADLINE_PASSED)
    except _InvalidAnswer as invalid:
        judgement = invalid.judgement
    except VideoResponseLostError as error:
        # The request was sent and may be billed: a blind repeat would pay again (NRC-29), so the
        # run is stored for review with the rest checked, never retried.
        logger.warning("video model answer lost job=%s code=%s", ctx.job.id, error.code)
        return _failed(judged, ModelCheckFailure.MODEL_UNAVAILABLE)
    except ProviderError as error:
        _refuse_fatal(error)
        outcome = await validation_jobs.retry_or_give_up(db, ctx.job, error, tools.retry_delay)
        if outcome is None or isinstance(outcome, float):
            return outcome
        return _failed(judged, outcome)
    judged = validations.Judged(
        model_id=judgement.model_id,
        prompt_version=judgement.prompt_version,
        attempts=judgement.attempts,
    )
    answer = judgement.answer
    review = rules.ModelReview(
        answers={}
        if answer is None
        else {rule_id: _rule_answer(verdict) for rule_id, verdict in answer.verdicts.items()},
        failure=judgement.failure,
        is_simulated=judgement.is_simulated,
    )
    return _Reviewed(review, judgement if answer is not None else None, judged)


def _failed(judged: validations.Judged, failure: ModelCheckFailure) -> _Reviewed:
    return _Reviewed(rules.ModelReview({}, failure, is_simulated=False), None, judged)


async def _judge_stage(
    db: AsyncSession,
    ctx: _JobContext,
    tools: _Tools,
    evidence: _Evidence,
    context: judging.JudgeContext,
) -> VideoJudgement:
    settings = ctx.settings
    timeline = evidence.timeline.text
    prompt = video_judging.build_prompt(
        context,
        timeline,
        settings.video_model_max_output_tokens,
        _speech_languages(settings),
        facts=ctx.target.facts,
    )
    # What the judge is asked decides the checkpoint, not the video alone: the same bytes under
    # another policy, study or model must never read this answer.
    asked = _digest(
        tools.judge.model_id,
        video_judging.VIDEO_PROMPT_TEMPLATE_VERSION,
        prompt.system,
        prompt.user,
        prompt.max_output_tokens,
    )

    async def compute() -> StageSummary:
        if ctx.expired():
            raise _DeadlinePassed
        judgement = await video_judging.run_video_judge(
            tools.judge,
            ctx.video.location,
            context,
            prompt=prompt,
            timeline=timeline,
            duration_ms=ctx.video.duration_ms,
            max_attempts=settings.validation_model_max_attempts,
            before_call=lambda: tools.heartbeat(db),
        )
        if judgement.answer is None:
            raise _InvalidAnswer(judgement)
        return judge_summary(judgement), None

    stage = await run_stage(
        StageStore(db),
        ctx.stage_key(VideoStage.JUDGE, f"judge:{asked[:_JUDGE_HASH_CHARS]}"),
        compute,
        heartbeat=tools.heartbeat,
    )
    return read_judgement(stage.summary)


def _rule_answer(verdict: video_judging.VideoRuleVerdict) -> JudgeRuleAnswer:
    # The shape rules.evaluate_graph_rules reads: one hit per verified finding, in the verdict's
    # order (video_coverage.video_findings relies on that). The offsets point into the timeline
    # and are dropped with the rest of the text span once the finding has its place in the video.
    return JudgeRuleAnswer(
        rule_id=verdict.rule_id,
        result=verdict.result,
        explanation=verdict.explanation,
        evidence_node_keys=list(verdict.evidence_node_keys),
        findings=[
            JudgeFinding(start=0, end=1, excerpt=item.excerpt or _NO_EXCERPT)
            for item in verdict.findings
        ],
    )


def _assemble(
    ctx: _JobContext,
    evidence: _Evidence,
    evaluation: rules.Evaluation,
    infos: Mapping[str, rules.RuleInfo],
    judgement: VideoJudgement | None,
) -> tuple[rules.Evaluation, VideoCoverage]:
    # The rules' evaluation with the findings' places in the video, the disclosure check, the
    # coverage rules and the reading gaps applied, and the coverage manifest.
    frame_ms = [frame.ms for frame in evidence.sampling.frames]
    if judgement is not None:
        evaluation = video_findings(
            evaluation,
            judgement,
            frame_ms=frame_ms,
            transcript=evidence.transcript,
            sightings=evidence.sightings,
            timeline=evidence.timeline,
        )
    evaluation = _placed(evaluation, evidence, frame_ms)
    check = _disclosure_check(ctx, evidence)
    if check is not None:
        evaluation = apply_disclosure_check(
            evaluation, check, infos, rules.VIDEO_DISCLOSURE_RULE_IDS
        )
    checkpoint = evidence.ocr.checkpoint
    coverage = build_coverage(
        CoverageInput(
            duration_ms=checkpoint.duration_ms,
            interval_ms=checkpoint.interval_ms,
            sampling=evidence.sampling,
            ocr_failed_ms=frozenset(frame.ms for frame in evidence.frames if frame.failed),
            audio=AudioInput(
                has_audio=ctx.video.has_audio,
                # None: no sound, or a checkpoint from before the check existed (not reused).
                decodable=checkpoint.audio_decodable is not False,
                transcript=evidence.transcript,
                judge_gaps=_judge_gaps(judgement),
                language_clear=evidence.transcript is None
                or video_language.language_is_clear(
                    evidence.transcript, video_language.LanguageFloor.from_settings(ctx.settings)
                ),
            ),
            supported_languages=_speech_languages(ctx.settings),
            disclosure=check,
        )
    )
    evaluation = apply_video_coverage(evaluation, coverage, infos)
    simulated = evidence.simulated or (judgement is not None and judgement.is_simulated)
    minimum = ctx.settings.ocr_min_word_confidence
    return _with_reading_gaps(evaluation, evidence, minimum, simulated=simulated), coverage


def _judge_gaps(judgement: VideoJudgement | None) -> frozenset[VideoGapKind]:
    # The verified "could not assess" kinds of the judge's answer; none without an answer.
    if judgement is None or judgement.answer is None:
        return frozenset()
    return frozenset(gap.kind for gap in judgement.answer.gaps)


def _placed(
    evaluation: rules.Evaluation, evidence: _Evidence, frame_ms: list[int]
) -> rules.Evaluation:
    # Every finding's text span is dropped: it points into the timeline, which the caller never
    # sees. A finding the code checks made (a phrase in the timeline) gets the interval of the
    # timeline item its words are in; the judge's findings were placed by video_findings.
    findings = []
    for finding in evaluation.findings:
        update: dict[str, object] = {}
        span = finding.text_span
        if span is not None:
            update["text_span"] = None
            entries = evidence.timeline.entries_at(span.start, span.end)
            if finding.video is None and entries:
                item = VideoFindingResult(
                    finding.offending_excerpt,
                    (min(e.start_ms for e in entries), max(e.end_ms for e in entries)),
                    entries[0].source,
                )
                update["video"] = evidence_for(
                    item, frame_ms, evidence.transcript, evidence.sightings
                )
        if finding.offending_excerpt == _NO_EXCERPT:
            update["offending_excerpt"] = None
        findings.append(finding.model_copy(update=update) if update else finding)
    return replace(evaluation, findings=findings)


def _required_wordings(ctx: _JobContext) -> list[str]:
    return [text for text in ctx.target.facts.required_disclosures if text.strip()]


def _disclosure_check(ctx: _JobContext, evidence: _Evidence) -> DisclosureCheck | None:
    # Each of the study's required wordings, shown long enough, big enough and clear enough (they
    # can be on different screens, so they are looked for one by one). None when the study
    # requires no wording.
    required = _required_wordings(ctx)
    if not required:
        return None
    settings = ctx.settings
    checkpoint = evidence.ocr.checkpoint
    complete = (
        bool(evidence.frames)
        and checkpoint.covered_ms >= checkpoint.duration_ms
        and not any(frame.failed for frame in evidence.frames)
    )
    return check_disclosures(
        evidence.sightings,
        required_texts=required,
        sample_interval_ms=checkpoint.interval_ms,
        duration_ms=checkpoint.duration_ms,
        values=VideoCheckValues(
            min_visible_ms=settings.video_disclosure_min_visible_ms,
            value_source=ValueSource(settings.video_rule_value_source.upper()),
            min_contrast_ratio=settings.video_disclosure_min_contrast,
            min_text_height_fraction=settings.video_disclosure_min_height_fraction,
        ),
        complete_coverage=complete,
    )


def _with_reading_gaps(
    evaluation: rules.Evaluation, evidence: _Evidence, minimum_confidence: float, *, simulated: bool
) -> rules.Evaluation:
    # A line read with low confidence, or anything read or judged by a simulator, means the rules
    # may have run on the wrong words or on no evidence: the run can't pass (FAIL and
    # NEEDS_REVIEW stand).
    gaps: list[CoverageGap] = []
    low = _low_confidence_lines(evidence, minimum_confidence)
    if low:
        gaps.append(CoverageGap(reason=LOW_CONFIDENCE_GAP.format(count=low)))
    if simulated:
        gaps.append(SIMULATED_GAP)
    if not gaps:
        return evaluation
    held = rules.without_pass(evaluation)
    return replace(held, coverage_gaps=[*held.coverage_gaps, *gaps])


def _low_confidence_lines(evidence: _Evidence, minimum_confidence: float) -> int:
    return sum(
        1
        for frame in evidence.frames
        for line in frame.lines
        if line.min_confidence is not None
        and line.min_confidence < minimum_confidence
        and _has_word(line.text)
    )


def _text_read(
    ctx: _JobContext, evidence: _Evidence, coverage: VideoCoverage
) -> validations.StoredOcr:
    # The on-screen text and speech without their time labels (a label's numbers are not words
    # of the video), and how far to trust them: kept for validation-only cross-media checks.
    timeline = evidence.timeline
    return validations.StoredOcr(
        text="\n".join(timeline.text[entry.first : entry.last] for entry in timeline.entries),
        low_confidence_words=_low_confidence_lines(evidence, ctx.settings.ocr_min_word_confidence),
        is_simulated=evidence.simulated,
        complete=not coverage.unreadable_spans
        and not coverage.unexamined_spans
        and coverage.audio.status in _HEARD,
    )


def _unread(policy: PolicyBundleRead, reason: str) -> rules.Evaluation:
    # The video was not read: no rule is checked, so none can pass. The reason is also a coverage
    # gap of the run: the policy's own rules may name no video rule at all, and the run still must
    # say why it needs a person.
    applicable = rules.applicable_rules(policy, VIDEO)
    unassessed = dict.fromkeys(applicable, reason)
    evaluation = rules.summarise(
        applicable, {}, extra_gaps=[CoverageGap(reason=reason)], unassessed=unassessed
    )
    return rules.without_pass(evaluation)


async def _store(
    db: AsyncSession,
    ctx: _JobContext,
    evaluation: rules.Evaluation,
    *,
    stored: StoredManifest | None = None,
    context_gaps: list[CoverageGap] | None = None,
    judged: validations.Judged | None = None,
    coverage: VideoCoverage | None = None,
    engine: str | None = None,
    text: str = "",
    read: validations.StoredOcr | None = None,
) -> float | None:
    # The media gate needs a person when the video's authorization is missing, expired or does not
    # cover the channel; the run can't pass. Every path stores through here, so none skips it.
    evaluation = rules.with_media_hold(evaluation, ctx.hold)
    job = ctx.job
    # The "Needs IRB" notice (NRC-67), from the words spoken and shown (the timeline) and the
    # study's facts. Every store path carries it: with no text read, the study's every-post
    # setting still applies. Read before the move below, which begins the insert's transaction.
    # No model suggestions for video: the check is advisory and a video job has no text judge.
    irb_flag = await validations.irb_flag_of(
        db, job.tenant_id, ctx.policy, VIDEO, text, ctx.target, ctx.now
    )
    # Moved first, in the same transaction as the insert. The row is locked since this
    # transaction began, so this fails only if the job was moved meanwhile; then no run is stored.
    if not await transition(
        db, job.id, allowed_from={ExecutionState.RUNNING}, to=ExecutionState.SUCCEEDED
    ):
        logger.warning("video validation job no longer running, run not stored job=%s", job.id)
        return None
    db.add(
        validations.new_run(
            run_id=job.id,
            tenant_id=job.tenant_id,
            creative_id=ctx.owner.creative_id,
            creative_version=ctx.owner.version,
            client=ctx.owner.client,
            kind=VIDEO,
            text="",
            target=ctx.target,
            policy=ctx.policy,
            evaluation=evaluation,
            evaluated_at=ctx.now,
            context=stored,
            context_gaps=context_gaps or [],
            created_by=job.created_by,
            judged=judged or validations.Judged(),
            reuse_key=validations.reuse_key(
                VIDEO,
                "",
                ctx.target,
                ctx.policy,
                ctx.settings,
                job.created_at.astimezone(UTC).date(),
                ctx.pin,
            ),
            asset=ctx.pin,
            # The engine that read the frames; none when no frame was read.
            ocr_engine_version=engine,
            video_coverage=coverage,
            irb_flag=irb_flag,
            # None when the video was not read (the run then needs review).
            ocr=read,
        )
    )
    logger.info(
        "video validation stored job=%s tenant=%s outcome=%s",
        job.id,
        job.tenant_id,
        evaluation.outcome.value,
    )
    return None


# ---- helpers


def _digest(*parts: object) -> str:
    # A short text hashed; not a file, so no thread is needed.
    return hashlib.sha256(json.dumps(parts).encode()).hexdigest()


@asynccontextmanager
async def _workdir() -> AsyncIterator[Path]:
    # A private directory (mode 0700) for the one file being read, removed however the job ends.
    directory = Path(await asyncio.to_thread(tempfile.mkdtemp, prefix="video-"))
    try:
        yield directory
    finally:
        await asyncio.to_thread(shutil.rmtree, directory, ignore_errors=True)


async def _while_renewing[T](
    db: AsyncSession, tools: _Tools, settings: Settings, work: Coroutine[Any, Any, T]
) -> T:
    # Await `work`, renewing the lease while it runs: a download or ffmpeg can outlast the
    # lease, and a lease that ran out ends the step. No transaction is open meanwhile.
    every = max(_MIN_RENEWAL_SECONDS, settings.worker_lease_seconds / _RENEWALS_PER_LEASE)
    task = asyncio.ensure_future(work)
    try:
        while not task.done():
            await asyncio.wait({task}, timeout=every)
            if not task.done():
                await tools.heartbeat(db)
    except BaseException:
        await _stop(task)
        raise
    return task.result()


async def _stop(task: asyncio.Future[Any]) -> None:
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        current = asyncio.current_task()
        if current is not None and current.cancelling():
            raise
    except Exception:
        # The job is ending, so the step's own error changes nothing, but it can be the real
        # cause (a storage failure as the lease was lost): keep it for whoever reads the logs.
        logger.debug("a step failed while it was being stopped", exc_info=True)
