"""Ports for video validation (NRC-9): the judge that watches the video, and the transcriber.

Small Protocols so another model or engine can replace either: the Pegasus and Transcribe adapters
(app.services.providers.pegasus, .transcribe) and the simulators (.video_simulator) all sit behind
them. On-screen text is read per sampled frame by the existing OCR port
(app.services.providers.ocr).

No boto3 here: the API process imports this module (settings checks, the contract) but never an
adapter, which the factories import only when a mode needs it. Runs only in workers.
"""

import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum
from typing import Final, Protocol

from app.core.config import Settings
from app.services.providers.base import (
    ProviderConfigError,
    ProviderError,
    ProviderRejectedError,
    ProviderUnavailableError,
)

# Recorded on each video job and run and part of the reuse key, so a transcript can be traced to
# the engine and the way its output is used. Change it when the call or the parsing changes.
TRANSCRIBE_ENGINE_VERSION: Final = "transcribe-batch-lang-id-v2"
SIMULATED_TRANSCRIBE_ENGINE_VERSION: Final = "simulator:transcribe-v1"
SIMULATED_VIDEO_JUDGE_MODEL_ID: Final = "simulator:video-judge-v1"
# TwelveLabs Pegasus 1.5 through the US inference profile: in the live tests of 3 Dec 2026 it took
# the S3 location of the video and returned JSON text. The only model evaluated so far; its price
# is in app.services.providers.pegasus.PEGASUS_PRICES, which must list every id here.
PEGASUS_1_5_MODEL_ID: Final = "us.twelvelabs.pegasus-1-5-v1:0"
SUPPORTED_BEDROCK_VIDEO_MODEL_IDS: Final = frozenset({PEGASUS_1_5_MODEL_ID})

# An S3 bucket name (3 to 63 characters) and an AWS account id.
_BUCKET: Final = re.compile(r"[a-z0-9][a-z0-9.\-]{1,61}[a-z0-9]")
_ACCOUNT_ID: Final = re.compile(r"[0-9]{12}")
MAX_S3_KEY_BYTES: Final = 1024
MAX_VERSION_ID_CHARS: Final = 1024
MAX_JOB_TOKEN_CHARS: Final = 512
# New job names tried after a FAILED one for the same token, each a billed job when it runs (the
# cost cap counts them).
TRANSCRIBE_MAX_RESTARTS: Final = 2


# Renews the job's lease before a paid call or during a long wait; the same shape the other judges
# take.
BeforeCall = Callable[[], Awaitable[None]]
# What a simulated run names as the bucket's owner: the simulators call no AWS service, so there
# is no account to ask (an account id has twelve digits; this one never exists).
SIMULATED_BUCKET_OWNER: Final = "000000000000"


class VideoVersionChangedError(ProviderError):
    # The stored video is no longer the version the job pinned (replaced, or deleted). Another try
    # reads the same thing, so it fails at once and nothing was paid for.
    code = "VIDEO_VERSION_CHANGED"


class VideoResponseLostError(ProviderUnavailableError):
    # The request was sent but no answer came back (read timeout, dropped connection, call past
    # its budget), so the service may have done and billed the work. Retryable: the job's retry
    # policy decides, and the adapter itself never repeats the call.
    code = "PROVIDER_RESPONSE_LOST"


class CostKind(StrEnum):
    # Pegasus reports no token counts, so its cost is worked out here and never the invoice.
    ESTIMATED = "ESTIMATED"
    SIMULATED = "SIMULATED"


@dataclass(frozen=True, slots=True)
class VideoLocation:
    """One stored video, pinned to the version that was inspected and hashed.

    Raises:
        ProviderRejectedError: a field is not a well-formed S3 location (checked at creation, so
            it is always before a paid call).
    """

    bucket: str
    key: str
    s3_version_id: str
    # The AWS account id that owns the bucket, sent to Bedrock with the location.
    bucket_owner: str

    def __post_init__(self) -> None:
        if not _BUCKET.fullmatch(self.bucket):
            raise ProviderRejectedError("The video location has no valid bucket name")
        if (
            not self.key
            or self.key != self.key.strip()
            or not self.key.isprintable()
            or self.key.startswith("/")
            or len(self.key.encode()) > MAX_S3_KEY_BYTES
        ):
            raise ProviderRejectedError("The video location has no valid object key")
        if (
            not self.s3_version_id
            or not self.s3_version_id.isprintable()
            or self.s3_version_id != self.s3_version_id.strip()
            or len(self.s3_version_id) > MAX_VERSION_ID_CHARS
        ):
            raise ProviderRejectedError("The video location has no valid version id")
        if not _ACCOUNT_ID.fullmatch(self.bucket_owner):
            raise ProviderRejectedError("The video location has no valid bucket owner")

    @property
    def s3_uri(self) -> str:
        return f"s3://{self.bucket}/{self.key}"


@dataclass(frozen=True, slots=True)
class JudgePrompt:
    system: str
    # The rules and evidence as JSON, then the timeline of recognised text and speech.
    user: str
    # The rules the answer must cover (the simulator answers for them; the model reads `user`).
    rule_ids: tuple[str, ...]
    max_output_tokens: int


@dataclass(frozen=True, slots=True)
class VideoJudgeReply:
    # The model's text exactly as returned, not parsed.
    raw: str
    stop_reason: str | None
    # The model that really answered.
    model_id: str
    # Calls made to the provider for this reply; the adapters never repeat a call themselves.
    attempts: int
    latency_ms: int
    cost_usd: Decimal
    cost_kind: CostKind
    # The length of the answer the cost assumed, in tokens (an estimate: Pegasus reports none).
    estimated_output_tokens: int
    is_simulated: bool


@dataclass(frozen=True, slots=True)
class TimedWord:
    text: str
    # Milliseconds from the start of the media, in the transcriber's own timebase (never re-timed).
    start_ms: int
    end_ms: int


@dataclass(frozen=True, slots=True)
class Transcript:
    text: str
    # Primary language subtags found ("en", "es"), lower case.
    languages: frozenset[str]
    words: tuple[TimedWord, ...]
    engine_version: str
    latency_ms: int
    # The engine's confidence (0 to 1) in each word, in the order of `words`; None where it gave
    # none. Empty when the engine reports none at all (the language floor then can't be met).
    word_confidences: tuple[float | None, ...] = ()
    # True once a second job with no language restriction named the languages: they are then
    # part of `languages`, so a language outside the supported ones shows there.
    language_checked: bool = False


class VideoJudge(Protocol):
    """One video model. Implementations hold no per-call state."""

    @property
    def model_id(self) -> str: ...

    @property
    def is_simulated(self) -> bool: ...

    def estimate_cost_usd(self, *, duration_ms: int, max_output_tokens: int) -> Decimal:
        """The most one call for a video of duration_ms can cost, before it is made (the video
        and an answer of max_output_tokens). The job's cost cap uses it."""
        ...

    async def judge(
        self, video: VideoLocation, prompt: JudgePrompt, *, duration_ms: int
    ) -> VideoJudgeReply:
        """The model's reply for one video of duration_ms. Raises a ProviderError subclass."""
        ...


class Transcriber(Protocol):
    """One speech-to-text engine. Implementations hold no per-call state."""

    @property
    def engine_version(self) -> str: ...

    @property
    def is_simulated(self) -> bool: ...

    async def transcribe(
        self, media: VideoLocation, job_token: str, *, on_wait: BeforeCall | None = None
    ) -> Transcript:
        """The words of one video. The same job_token always means the same transcription: a
        second call with it resumes or reuses the first and never starts (or bills) another, so
        the token must change when the file or the engine's settings change. on_wait is awaited at
        every poll while the engine works, so the caller renews its lease through a long wait.
        Raises a ProviderError subclass."""
        ...

    async def identify_languages(
        self, media: VideoLocation, job_token: str, *, on_wait: BeforeCall | None = None
    ) -> frozenset[str]:
        """The primary language subtags ("en", "fr") spoken in one video, found with no language
        restriction, so speech outside the languages transcribe() is offered is named instead of
        being forced into one of them. Empty when no speech was found. The same job_token means
        the same job, as in transcribe(), and the token must differ from transcribe()'s.
        Raises a ProviderError subclass."""
        ...


def video_judge_model_id(settings: Settings) -> str | None:
    # The model VIDEO_VALIDATION_MODE will use; None when it is off.
    if settings.video_validation_mode == "off":
        return None
    if settings.video_validation_mode == "simulator":
        return SIMULATED_VIDEO_JUDGE_MODEL_ID
    return settings.bedrock_video_model_id


def transcribe_engine_version_for(settings: Settings) -> str | None:
    # The engine a video job pins: a simulator run is never recorded (or reused) as a live one.
    if settings.video_validation_mode == "off":
        return None
    if settings.video_validation_mode == "simulator":
        return SIMULATED_TRANSCRIBE_ENGINE_VERSION
    return TRANSCRIBE_ENGINE_VERSION


def missing_live_video_settings(settings: Settings) -> list[str]:
    # What VIDEO_VALIDATION_MODE=live lacks; messages name settings, never values. Empty for the
    # other modes.
    if settings.video_validation_mode != "live":
        return []
    problems: list[str] = []
    model_id = settings.bedrock_video_model_id
    if not model_id:
        problems.append("missing BEDROCK_VIDEO_MODEL_ID")
    elif model_id not in SUPPORTED_BEDROCK_VIDEO_MODEL_IDS:
        listed = ", ".join(sorted(SUPPORTED_BEDROCK_VIDEO_MODEL_IDS))
        problems.append(f"BEDROCK_VIDEO_MODEL_ID is not a supported model (use one of: {listed})")
    if not settings.aws_s3_bucket:
        problems.append("VIDEO_VALIDATION_MODE=live needs AWS_S3_BUCKET")
    if settings.validation_model_mode != "live":
        problems.append("VIDEO_VALIDATION_MODE=live needs VALIDATION_MODEL_MODE=live")
    return problems


def video_judge_from_settings(settings: Settings) -> VideoJudge | None:
    """The video judge for VIDEO_VALIDATION_MODE; None when it is off.

    Raises:
        ProviderConfigError: live mode lacks a setting. It never falls back to the simulator.
    """
    if settings.video_validation_mode == "off":
        return None
    if settings.video_validation_mode == "simulator":
        # Imported here, like the adapters, so a mode that doesn't need it never loads it.
        from app.services.providers.video_simulator import SimulatedVideoJudge

        return SimulatedVideoJudge()
    _refuse_incomplete_live(settings)
    from app.services.providers.pegasus import PegasusVideoJudge

    return PegasusVideoJudge.from_settings(settings)


def transcriber_from_settings(settings: Settings) -> Transcriber | None:
    """The transcriber for VIDEO_VALIDATION_MODE; None when it is off.

    Raises:
        ProviderConfigError: live mode lacks a setting. It never falls back to the simulator.
    """
    if settings.video_validation_mode == "off":
        return None
    if settings.video_validation_mode == "simulator":
        from app.services.providers.video_simulator import SimulatedTranscriber

        return SimulatedTranscriber()
    _refuse_incomplete_live(settings)
    from app.services.providers.transcribe import AwsTranscriber

    return AwsTranscriber.from_settings(settings)


def _refuse_incomplete_live(settings: Settings) -> None:
    problems = missing_live_video_settings(settings)
    if problems:
        raise ProviderConfigError(
            f"The live video checks are not configured: {'; '.join(problems)}"
        )
