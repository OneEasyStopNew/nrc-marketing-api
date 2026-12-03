"""The AWS calls of the NRC-9 video evaluation, one small function each (no scoring, no prompts).

Every function returns what the call reported (tokens, text, times) or raises CallError carrying
the error code only: botocore's own text can echo the request. Responses are read through small
Pydantic models, so a null or a missing field is a CallError("BadResponse"), not a TypeError.

Request shapes for Pegasus, Voxtral and the Nova video block follow AWS's documentation as I
know it and are NOT verified until the step 1c smoke calls; the runner records the first error code
of every option, so a wrong shape shows up as a clear result, not a silent one.
"""

import json
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any, Final

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from scripts.eval_video_scoring import HeardWord

POLL_SECONDS: Final = 3.0
JOB_TIMEOUT_SECONDS: Final = 900.0
MS: Final = 1000
_DONE: Final = {"SUCCEEDED", "COMPLETED"}
_FAILED: Final = {"FAILED"}
# Textract and Converse accept no more than this many bytes of one image (NRC-8 found 3.75 MB).
LANGUAGE_OPTIONS: Final = ["en-US", "es-US"]
MIN_LABEL_CONFIDENCE: Final = 70.0


class CallError(Exception):
    """A failed call: the error code only."""


class JobStartedError(CallError):
    """An asynchronous job failed after the service accepted it, so it may have been billed."""


def make_client(service: str, profile: str | None, region: str, timeout: int) -> Any:
    # The evaluation owns retries (none): a throttled call is reported, not repeated and billed.
    config = Config(connect_timeout=10, read_timeout=timeout, retries={"total_max_attempts": 1})
    session: Any = boto3.Session(profile_name=profile)
    return session.client(service, region_name=region, config=config)


def _call(fn: Callable[..., Any], **kwargs: Any) -> Any:
    try:
        return fn(**kwargs)
    except ClientError as error:
        code = str(error.response.get("Error", {}).get("Code", "Unknown"))
        detail = ""
        if code == "ValidationException":
            # Describes the request shape, not its content: a bounded prefix says why a model or
            # a file was refused.
            detail = ": " + str(error.response.get("Error", {}).get("Message", ""))[:160]
        raise CallError(f"{code}{detail}") from None
    except BotoCoreError as error:
        raise CallError(type(error).__name__) from None


def _parse[M: BaseModel](model: type[M], data: Any) -> M:
    try:
        return model.model_validate(data)
    except ValidationError:
        raise CallError("BadResponse") from None


def _parse_json[M: BaseModel](model: type[M], raw: bytes | str) -> M:
    # Pydantic's own JSON parser: bodies are small, from AWS, and fields are typed, so nothing
    # here reads a number or key the model did not declare.
    try:
        return model.model_validate_json(raw)
    except ValidationError:
        raise CallError("BadResponse") from None


class _Loose(BaseModel):
    model_config = ConfigDict(extra="ignore")


# ---- Bedrock ---------------------------------------------------------------------------------


@dataclass
class Reply:
    raw: str
    stop_reason: str | None
    input_tokens: int
    output_tokens: int
    latency_ms: int


class _Usage(_Loose):
    inputTokens: int = Field(default=0, ge=0)
    outputTokens: int = Field(default=0, ge=0)


class _Block(_Loose):
    text: str | None = None


class _Message(_Loose):
    content: list[_Block] = []


class _Output(_Loose):
    message: _Message = _Message()


class _ConverseResponse(_Loose):
    output: _Output = _Output()
    stopReason: str | None = None
    usage: _Usage = _Usage()


def converse(
    client: Any,
    model_id: str,
    system: str | None,
    blocks: Sequence[dict[str, Any]],
    max_tokens: int,
) -> Reply:
    kwargs: dict[str, Any] = {
        "modelId": model_id,
        "messages": [{"role": "user", "content": list(blocks)}],
        "inferenceConfig": {"maxTokens": max_tokens, "temperature": 0},
    }
    if system is not None:
        kwargs["system"] = [{"text": system}]
    started = time.monotonic()
    response = _parse(_ConverseResponse, _call(client.converse, **kwargs))
    return Reply(
        raw="".join(b.text for b in response.output.message.content if b.text),
        stop_reason=response.stopReason,
        input_tokens=response.usage.inputTokens,
        output_tokens=response.usage.outputTokens,
        latency_ms=round((time.monotonic() - started) * MS),
    )


class _PegasusResponse(_Loose):
    message: str = ""
    finishReason: str | None = None


def invoke_pegasus(
    client: Any, model_id: str, prompt: str, s3_uri: str, bucket_owner: str, max_tokens: int
) -> Reply:
    """Pegasus 1.5 reads the video from S3: the body below is the one Prabhu confirmed working
    (2 Dec, Slack), plus the output cap and temperature."""
    body = {
        "inputPrompt": prompt,
        "maxOutputTokens": max_tokens,
        "mediaSource": {"s3Location": {"uri": s3_uri, "bucketOwner": bucket_owner}},
        "temperature": 0,
    }
    started = time.monotonic()
    response = _call(
        client.invoke_model,
        modelId=model_id,
        body=json.dumps(body),
        contentType="application/json",
        accept="application/json",
    )
    try:
        parsed = _parse_json(_PegasusResponse, response["body"].read())
    except KeyError, TypeError:
        raise CallError("BadResponse") from None
    return Reply(
        raw=parsed.message,
        stop_reason=parsed.finishReason,
        input_tokens=0,
        output_tokens=0,
        latency_ms=round((time.monotonic() - started) * MS),
    )


# ---- Textract --------------------------------------------------------------------------------


def textract_lines(client: Any, jpeg: bytes) -> list[str]:
    # Imported here: eval_image pulls in the app settings, which the pure modules don't need.
    from scripts.eval_image import parse_textract

    response = _call(client.detect_document_text, Document={"Bytes": jpeg})
    try:
        return [line.text for line in parse_textract(response).lines if line.text.strip()]
    except KeyError, TypeError, ValueError:
        raise CallError("BadResponse") from None


# ---- Rekognition Video -----------------------------------------------------------------------


class _Segment(_Loose):
    Type: str
    StartTimestampMillis: int = Field(ge=0)
    EndTimestampMillis: int = Field(ge=0)


class _SegmentPage(_Loose):
    JobStatus: str
    StatusMessage: str | None = None
    NextToken: str | None = None
    Segments: list[_Segment] = []


class _DetectedText(_Loose):
    DetectedText: str = ""
    Type: str = ""
    Confidence: float = 0.0


class _TextItem(_Loose):
    Timestamp: int = Field(ge=0)
    TextDetection: _DetectedText


class _TextPage(_Loose):
    JobStatus: str
    StatusMessage: str | None = None
    NextToken: str | None = None
    TextDetections: list[_TextItem] = []


class _LabelName(_Loose):
    Name: str = ""
    Confidence: float = 0.0


class _LabelItem(_Loose):
    Timestamp: int = Field(ge=0)
    Label: _LabelName


class _LabelPage(_Loose):
    JobStatus: str
    StatusMessage: str | None = None
    NextToken: str | None = None
    Labels: list[_LabelItem] = []


@dataclass
class RekognitionResult:
    shots: list[tuple[int, int]] = field(default_factory=list)
    technical_cues: list[tuple[int, int]] = field(default_factory=list)
    text: list[tuple[int, str]] = field(default_factory=list)
    labels: list[tuple[int, str]] = field(default_factory=list)
    latency_ms: int = 0


def _pages[P: BaseModel](
    fetch: Callable[..., Any], model: type[P], job_id: str, deadline: float, poll: float
) -> list[P]:
    """Every page of a finished job (waits while it runs), or CallError."""
    pages: list[P] = []
    token: str | None = None
    while True:
        kwargs: dict[str, Any] = {"JobId": job_id, "MaxResults": 1000}
        if token:
            kwargs["NextToken"] = token
        page = _parse(model, _call(fetch, **kwargs))
        status = str(getattr(page, "JobStatus", ""))
        if status == "IN_PROGRESS":
            if time.monotonic() > deadline:
                raise CallError("JobTimeout")
            time.sleep(poll)
            continue
        if status != "SUCCEEDED":
            message = str(getattr(page, "StatusMessage", "") or "")[:80]
            raise CallError(f"JobFailed: {message}")
        pages.append(page)
        token = getattr(page, "NextToken", None)
        if not token:
            return pages


def rekognition_video(
    client: Any,
    bucket: str,
    key: str,
    *,
    timeout_s: float = JOB_TIMEOUT_SECONDS,
    poll_s: float = POLL_SECONDS,
) -> RekognitionResult:
    """Shot and technical-cue segments, text detection and labels for one stored video. The three
    jobs start together and run in parallel on the service side."""
    video = {"S3Object": {"Bucket": bucket, "Name": key}}
    started = time.monotonic()
    deadline = started + timeout_s
    segment_job = _call(
        client.start_segment_detection, Video=video, SegmentTypes=["TECHNICAL_CUE", "SHOT"]
    )["JobId"]
    # From here a job is running (and billed) on the service side: any failure is a JobStartedError.
    try:
        text_job = _call(client.start_text_detection, Video=video)["JobId"]
        label_job = _call(
            client.start_label_detection, Video=video, MinConfidence=MIN_LABEL_CONFIDENCE
        )["JobId"]
        result = _collect_rekognition(client, segment_job, text_job, label_job, deadline, poll_s)
    except CallError as error:
        raise JobStartedError(str(error)) from None
    result.latency_ms = round((time.monotonic() - started) * MS)
    return result


def _collect_rekognition(
    client: Any, segment_job: str, text_job: str, label_job: str, deadline: float, poll_s: float
) -> RekognitionResult:
    result = RekognitionResult()
    for page in _pages(client.get_segment_detection, _SegmentPage, segment_job, deadline, poll_s):
        for seg in page.Segments:
            span = (seg.StartTimestampMillis, seg.EndTimestampMillis)
            (result.shots if seg.Type == "SHOT" else result.technical_cues).append(span)
    for tpage in _pages(client.get_text_detection, _TextPage, text_job, deadline, poll_s):
        result.text += [
            (item.Timestamp, item.TextDetection.DetectedText)
            for item in tpage.TextDetections
            if item.TextDetection.Type == "LINE" and item.TextDetection.DetectedText.strip()
        ]
    for lpage in _pages(client.get_label_detection, _LabelPage, label_job, deadline, poll_s):
        result.labels += [(item.Timestamp, item.Label.Name) for item in lpage.Labels]
    return result


# ---- Transcribe ------------------------------------------------------------------------------


class _Alternative(_Loose):
    content: str = ""


class _Item(_Loose):
    type: str = ""
    start_time: str | None = None
    end_time: str | None = None
    alternatives: list[_Alternative] = []


class _TranscriptText(_Loose):
    transcript: str = ""


class _LanguageCode(_Loose):
    language_code: str = ""


class _TranscribeResults(_Loose):
    transcripts: list[_TranscriptText] = []
    items: list[_Item] = []
    language_code: str | None = None
    language_codes: list[_LanguageCode] = []


class _TranscribeFile(_Loose):
    results: _TranscribeResults


class _Job(_Loose):
    TranscriptionJobStatus: str = ""
    FailureReason: str | None = None


class _JobResponse(_Loose):
    TranscriptionJob: _Job = _Job()


@dataclass
class TranscribeResult:
    text: str = ""
    languages: set[str] = field(default_factory=set)
    words: list[HeardWord] = field(default_factory=list)
    latency_ms: int = 0


def _wait_for_transcript(
    transcribe: Any,
    s3: Any,
    job_name: str,
    out_bucket: str,
    out_key: str,
    deadline: float,
    poll_s: float,
) -> _TranscribeResults:
    while True:
        job = _parse(
            _JobResponse,
            _call(transcribe.get_transcription_job, TranscriptionJobName=job_name),
        ).TranscriptionJob
        if job.TranscriptionJobStatus in _DONE:
            break
        if job.TranscriptionJobStatus in _FAILED:
            raise CallError(f"JobFailed: {(job.FailureReason or '')[:80]}")
        if time.monotonic() > deadline:
            raise CallError("JobTimeout")
        time.sleep(poll_s)
    body = _call(s3.get_object, Bucket=out_bucket, Key=out_key)["Body"].read()
    return _parse_json(_TranscribeFile, body).results


def transcribe_video(
    transcribe: Any,
    s3: Any,
    *,
    job_name: str,
    media_uri: str,
    out_bucket: str,
    out_key: str,
    timeout_s: float = JOB_TIMEOUT_SECONDS,
    poll_s: float = POLL_SECONDS,
) -> TranscribeResult:
    """Batch transcription with language identification (English and Spanish offered). The output
    JSON is written to out_key and read back."""
    started = time.monotonic()
    _call(
        transcribe.start_transcription_job,
        TranscriptionJobName=job_name,
        Media={"MediaFileUri": media_uri},
        OutputBucketName=out_bucket,
        OutputKey=out_key,
        IdentifyMultipleLanguages=True,
        LanguageOptions=LANGUAGE_OPTIONS,
    )
    try:
        data = _wait_for_transcript(
            transcribe, s3, job_name, out_bucket, out_key, started + timeout_s, poll_s
        )
    except CallError as error:
        raise JobStartedError(str(error)) from None
    codes = {c.language_code.split("-")[0] for c in data.language_codes if c.language_code}
    if data.language_code:
        codes.add(data.language_code.split("-")[0])
    result = TranscribeResult(
        text=data.transcripts[0].transcript if data.transcripts else "",
        languages=codes,
        latency_ms=round((time.monotonic() - started) * MS),
    )
    for item in data.items:
        if item.type != "pronunciation" or item.start_time is None or item.end_time is None:
            continue
        try:
            start, end = round(float(item.start_time) * MS), round(float(item.end_time) * MS)
        except ValueError:
            raise JobStartedError("BadResponse") from None
        text = item.alternatives[0].content if item.alternatives else ""
        result.words.append(HeardWord(text, start, end))
    return result


# ---- S3 --------------------------------------------------------------------------------------


def ensure_uploaded(s3: Any, bucket: str, key: str, path: Any) -> None:
    """Upload a clip unless the object already exists (clips are immutable per run). Without
    s3:ListBucket a missing key answers 403, not 404, so a 403 also goes on to the upload, which
    reports its own error if the role may not write."""
    try:
        s3.head_object(Bucket=bucket, Key=key)
        return
    except ClientError as error:
        code = str(error.response.get("Error", {}).get("Code"))
        if code not in {"404", "403", "NoSuchKey", "NotFound", "Forbidden"}:
            raise CallError(code) from None
    _call(s3.upload_file, Filename=str(path), Bucket=bucket, Key=key)
