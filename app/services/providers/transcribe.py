"""The Amazon Transcribe adapter for the video transcript (NRC-9): batch transcription with
language identification (English and Spanish offered), giving every word its time.

A Transcribe job is billed once started, and a job name is unique, so the name is a hash of the
caller's job_token: a retried attempt first asks for the job by that name and resumes or reuses it
(a ConflictException on start means the same). A transcription that outlives its deadline fails
retryably and the retry finds the same job, so no attempt starts a second billed job.

Runs only in workers; access comes from the default credential chain.
"""

import asyncio
import hashlib
import time
from typing import TYPE_CHECKING, Annotated, Any, Final, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

if TYPE_CHECKING:
    from mypy_boto3_s3 import S3Client
    from mypy_boto3_transcribe import TranscribeServiceClient

from app.core.config import Settings
from app.services.providers.base import (
    ProviderConfigError,
    ProviderOutputError,
    ProviderRejectedError,
    ProviderUnavailableError,
)
from app.services.providers.video import (
    MAX_JOB_TOKEN_CHARS,
    TRANSCRIBE_ENGINE_VERSION,
    TRANSCRIBE_MAX_RESTARTS,
    BeforeCall,
    TimedWord,
    Transcript,
    VideoLocation,
)
from app.services.providers.video_aws import (
    build_client,
    call_aws,
    confirm_pinned_version,
    load_strict_json,
    validated,
)

# Offered to language identification; the judge's prompt supports English only and reports speech
# in another language as not assessed.
LANGUAGE_OPTIONS: Final = ["en-US", "es-US"]
JOB_NAME_PREFIX: Final = "nrc-video-"
POLL_INTERVAL_SECONDS: Final = 3.0
# The result JSON of a clip within the upload limits is a few hundred KiB; anything near this is
# not a normal transcript.
MAX_TRANSCRIPT_BYTES: Final = 4_194_304
MAX_TRANSCRIPT_ITEMS: Final = 20_000
MAX_TRANSCRIPT_CHARS: Final = 200_000
MAX_WORD_CHARS: Final = 200
# No clip is longer than this (the upload limit is at most 600 seconds).
MAX_WORD_SECONDS: Final = 3600.0
_MS_PER_SECOND: Final = 1000
_MAX_CONNECT_TIMEOUT_SECONDS: Final = 10
_ABSENT_CODES: Final = frozenset({"NotFoundException", "BadRequestException"})
_CONFLICT_CODES: Final = frozenset({"ConflictException"})
# Anchored: pydantic's pattern is a search, not a full match.
_LANGUAGE_PATTERN: Final = r"^[A-Za-z]{2,3}(-[A-Za-z0-9]{2,8})*$"
_RUNNING: Final = frozenset({"QUEUED", "IN_PROGRESS"})
_FAILED: Final = "FAILED"
# New job names tried after a FAILED one for the same token (each is a billed job when it runs).
_MAX_RESTARTS: Final = TRANSCRIBE_MAX_RESTARTS


def job_name_for(job_token: str) -> str:
    """The Transcribe job name for a token: a hash, so only [0-9a-z-] and far under 200 characters.

    Raises:
        ProviderRejectedError: the token is blank, has control characters or is too long.
    """
    if (
        not job_token.strip()
        or job_token != job_token.strip()
        or not job_token.isprintable()
        or len(job_token) > MAX_JOB_TOKEN_CHARS
    ):
        raise ProviderRejectedError("The transcription needs a job token of 1 to 512 characters")
    return JOB_NAME_PREFIX + hashlib.sha256(job_token.encode()).hexdigest()


# ---- the responses, read through small models (finite numbers, bounds, no nulls) ------------


class _Loose(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True)


class _Media(_Loose):
    MediaFileUri: str = Field(default="", max_length=2048)


class _Job(_Loose):
    TranscriptionJobStatus: str = Field(max_length=64)
    Media: _Media = _Media()


class _JobResponse(_Loose):
    TranscriptionJob: _Job


class _Alternative(_Loose):
    content: str = Field(min_length=1, max_length=MAX_WORD_CHARS)
    # Written as a string ("0.9987"); absent on some items. Anything outside 0 to 1 is not a
    # confidence, so the result is refused.
    confidence: Annotated[float, Field(ge=0, le=1, allow_inf_nan=False)] | None = None


class _Pronunciation(_Loose):
    type: Literal["pronunciation"]
    # Transcribe writes seconds as strings ("0.04"); pydantic reads them as finite numbers.
    start_time: Annotated[float, Field(ge=0, le=MAX_WORD_SECONDS, allow_inf_nan=False)]
    end_time: Annotated[float, Field(ge=0, le=MAX_WORD_SECONDS, allow_inf_nan=False)]
    alternatives: list[_Alternative] = Field(min_length=1, max_length=20)

    @model_validator(mode="after")
    def _ends_after_it_starts(self) -> Self:
        if self.end_time < self.start_time:
            raise ValueError("a word ends before it starts")
        return self


class _Punctuation(_Loose):
    type: Literal["punctuation"]
    alternatives: list[_Alternative] = Field(min_length=1, max_length=20)


class _Transcript(_Loose):
    transcript: str = Field(max_length=MAX_TRANSCRIPT_CHARS)


class _Language(_Loose):
    language_code: str = Field(pattern=_LANGUAGE_PATTERN, max_length=16)


class _Results(_Loose):
    transcripts: list[_Transcript] = Field(default_factory=list, max_length=1)
    items: list[Annotated[_Pronunciation | _Punctuation, Field(discriminator="type")]] = Field(
        default_factory=list, max_length=MAX_TRANSCRIPT_ITEMS
    )
    # One code with a single language, a list with several (language identification).
    language_code: str = Field(default="", pattern=_LANGUAGE_PATTERN, max_length=16)
    language_codes: list[_Language] = Field(default_factory=list, max_length=20)


class _ResultFile(_Loose):
    results: _Results


class _ObjectResponse(BaseModel):
    model_config = ConfigDict(extra="ignore", arbitrary_types_allowed=True)
    Body: Any
    ContentLength: int = Field(default=0, ge=0)


def _parse_results(data: bytes) -> _Results:
    if len(data) > MAX_TRANSCRIPT_BYTES:
        raise ProviderOutputError("The transcription result is too large")
    return validated(
        _ResultFile, load_strict_json(data, "transcription result"), "transcription result"
    ).results


def _language_subtags(parsed: _Results) -> frozenset[str]:
    codes = {item.language_code.split("-")[0].lower() for item in parsed.language_codes}
    if parsed.language_code:
        codes.add(parsed.language_code.split("-")[0].lower())
    return frozenset(codes)


def parse_transcript_details(
    data: bytes,
) -> tuple[str, frozenset[str], tuple[TimedWord, ...], tuple[float | None, ...]]:
    """The text, languages, timed words and each word's confidence of a Transcribe result file.

    Words keep Transcribe's own timebase: seconds times 1000, rounded, never re-timed.

    Raises:
        ProviderOutputError: over the byte cap, not JSON, or not the documented shape. Another
            try reads the same file, so the job fails at once.
    """
    parsed = _parse_results(data)
    spoken = [item for item in parsed.items if isinstance(item, _Pronunciation)]
    words = tuple(
        TimedWord(
            text=item.alternatives[0].content,
            start_ms=round(item.start_time * _MS_PER_SECOND),
            end_ms=round(item.end_time * _MS_PER_SECOND),
        )
        for item in spoken
    )
    confidences = tuple(item.alternatives[0].confidence for item in spoken)
    text = parsed.transcripts[0].transcript if parsed.transcripts else ""
    return text, _language_subtags(parsed), words, confidences


def parse_transcript_file(data: bytes) -> tuple[str, frozenset[str], tuple[TimedWord, ...]]:
    """The text, languages and timed words of a Transcribe result file (see
    parse_transcript_details, which also gives the confidences)."""
    text, languages, words, _ = parse_transcript_details(data)
    return text, languages, words


def parse_identified_languages(data: bytes) -> frozenset[str]:
    """The primary language subtags a language-identification result names (empty when it heard
    no speech), from the same file layout as a transcript.

    Raises:
        ProviderOutputError: as parse_transcript_details.
    """
    return _language_subtags(_parse_results(data))


class AwsTranscriber:
    is_simulated = False
    engine_version = TRANSCRIBE_ENGINE_VERSION

    def __init__(
        self,
        *,
        transcribe_client: TranscribeServiceClient,
        s3_client: S3Client,
        output_bucket: str,
        output_prefix: str,
        timeout_seconds: float,
        poll_interval_seconds: float = POLL_INTERVAL_SECONDS,
    ) -> None:
        self._transcribe = transcribe_client
        self._s3 = s3_client
        self._output_bucket = output_bucket
        self._output_prefix = output_prefix
        self._timeout_seconds = timeout_seconds
        self._poll_interval_seconds = poll_interval_seconds

    @classmethod
    def from_settings(cls, settings: Settings) -> AwsTranscriber:
        if not settings.aws_s3_bucket:
            raise ProviderConfigError("The transcriber is not configured; missing AWS_S3_BUCKET")
        control_timeout = settings.http_timeout_seconds
        return cls(
            transcribe_client=build_client(
                "transcribe",
                settings,
                connect_timeout=min(control_timeout, _MAX_CONNECT_TIMEOUT_SECONDS),
                read_timeout=control_timeout,
            ),
            s3_client=build_client(
                "s3",
                settings,
                connect_timeout=settings.s3_connect_timeout_seconds,
                read_timeout=settings.s3_read_timeout_seconds,
            ),
            output_bucket=settings.aws_s3_bucket,
            output_prefix=settings.video_transcript_s3_prefix,
            timeout_seconds=settings.video_transcribe_timeout_seconds,
        )

    def __repr__(self) -> str:
        return "AwsTranscriber()"

    async def transcribe(
        self, media: VideoLocation, job_token: str, *, on_wait: BeforeCall | None = None
    ) -> Transcript:
        started = time.monotonic()
        data = await self._result_of_job(media, job_token, on_wait, identify_all=False)
        text, languages, words, confidences = parse_transcript_details(data)
        return Transcript(
            text=text,
            languages=languages,
            words=words,
            engine_version=self.engine_version,
            latency_ms=round((time.monotonic() - started) * _MS_PER_SECOND),
            word_confidences=confidences,
        )

    async def identify_languages(
        self, media: VideoLocation, job_token: str, *, on_wait: BeforeCall | None = None
    ) -> frozenset[str]:
        # No LanguageOptions: Transcribe names the languages it hears instead of the closest
        # allowed one. The job also transcribes (billed by the second); only its languages are used.
        data = await self._result_of_job(media, job_token, on_wait, identify_all=True)
        return parse_identified_languages(data)

    async def _result_of_job(
        self,
        media: VideoLocation,
        job_token: str,
        on_wait: BeforeCall | None,
        *,
        identify_all: bool,
    ) -> bytes:
        name = job_name_for(job_token)
        try:
            # One bound over the checks, the polling and the read. A thread can't be stopped, so
            # a call past it finishes unseen; the retry finds the job by its name.
            async with asyncio.timeout(self._timeout_seconds):
                # shortcut: Transcribe reads the key without a version id, so an overwrite after
                # this check is not seen; assets are immutable and it needs write access to the
                # bucket. Upgrade: copy the pinned version to a fixed key first.
                await asyncio.to_thread(confirm_pinned_version, self._s3, media)
                name = await self._ensure_started(media, name, identify_all=identify_all)
                await self._wait_until_done(name, on_wait)
                return await asyncio.to_thread(self._read_result, self._output_key(name))
        except TimeoutError:
            raise ProviderUnavailableError(
                "The transcription is still running; a retry resumes the same job"
            ) from None

    def _output_key(self, name: str) -> str:
        return f"{self._output_prefix}{name}.json"

    async def _ensure_started(self, media: VideoLocation, name: str, *, identify_all: bool) -> str:
        """The name of the job to wait for: the token's job, started unless one exists.

        A job that ended FAILED stays failed under its name (and a name can't be started twice), so
        a later check would fail for good even when the failure was transient. The next one starts
        under the next name, at most _MAX_RESTARTS times; never a second job while one is running
        or finished.
        """
        for generation in range(_MAX_RESTARTS + 1):
            candidate = name if generation == 0 else f"{name}-r{generation}"
            status = await asyncio.to_thread(self._job_status, candidate, media)
            if status is None:
                await asyncio.to_thread(self._start, media, candidate, identify_all)
                return candidate
            if status != _FAILED:
                return candidate
        raise ProviderRejectedError("The transcription service failed on every try for this video")

    def _job_status(self, name: str, media: VideoLocation) -> str | None:
        """The job's status, or None when no job has this name. Raises when the name belongs to a
        job for another file."""
        response = call_aws(
            self._transcribe.get_transcription_job,
            "The transcription service",
            absorb=_ABSENT_CODES,
            TranscriptionJobName=name,
        )
        if response is None:
            # BadRequestException is how Transcribe answers a name it doesn't know; a real bad
            # request fails again, with its own code, on the start that follows.
            return None
        job = validated(_JobResponse, response, "transcription job").TranscriptionJob
        uri = job.Media.MediaFileUri
        if uri and uri != media.s3_uri:
            raise ProviderRejectedError("The transcription job token belongs to another file")
        return job.TranscriptionJobStatus

    def _start(self, media: VideoLocation, name: str, identify_all: bool) -> None:
        # Restricted to LANGUAGE_OPTIONS for the transcript; unrestricted to name the languages.
        options: dict[str, Any] = {} if identify_all else {"LanguageOptions": LANGUAGE_OPTIONS}
        call_aws(
            self._transcribe.start_transcription_job,
            "The transcription service",
            # A ConflictException means another attempt started this job between the lookup and
            # here: the job exists, so it is resumed, not started again.
            absorb=_CONFLICT_CODES,
            TranscriptionJobName=name,
            Media={"MediaFileUri": media.s3_uri},
            OutputBucketName=self._output_bucket,
            OutputKey=self._output_key(name),
            IdentifyMultipleLanguages=True,
            **options,
        )

    async def _wait_until_done(self, name: str, on_wait: BeforeCall | None) -> None:
        while True:
            if on_wait is not None:
                # The job renews its lease here: this wait is far longer than a lease.
                await on_wait()
            status = await asyncio.to_thread(self._current_status, name)
            if status == "COMPLETED":
                return
            if status not in _RUNNING:
                # FAILED (or a status this code doesn't know): the same name fails the same way.
                raise ProviderRejectedError("The transcription service could not process the video")
            await asyncio.sleep(self._poll_interval_seconds)

    def _current_status(self, name: str) -> str:
        response = call_aws(
            self._transcribe.get_transcription_job,
            "The transcription service",
            TranscriptionJobName=name,
        )
        return validated(
            _JobResponse, response, "transcription job"
        ).TranscriptionJob.TranscriptionJobStatus

    def _read_result(self, key: str) -> bytes:
        response = call_aws(
            self._s3.get_object, "The transcript storage", Bucket=self._output_bucket, Key=key
        )
        parsed = validated(_ObjectResponse, response, "transcript storage reply")
        body = parsed.Body
        if not callable(getattr(body, "read", None)):
            raise ProviderOutputError("The transcript storage reply has no body")
        if parsed.ContentLength > MAX_TRANSCRIPT_BYTES:
            raise ProviderOutputError("The transcription result is too large")
        try:
            data = call_aws(lambda: body.read(MAX_TRANSCRIPT_BYTES + 1), "The transcript storage")
        finally:
            close = getattr(body, "close", None)
            if callable(close):
                close()
        if not isinstance(data, bytes):
            raise ProviderOutputError("The transcription result is not bytes")
        return data
