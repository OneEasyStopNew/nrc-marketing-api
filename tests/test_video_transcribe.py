# The Amazon Transcribe adapter (NRC-9): the deterministic job name, resuming instead of starting a
# second billed job, the result parser and the error mapping. Fakes of the AWS clients written from
# the evaluation's live calls (2 and 3 Dec 2026); no network and no real AWS response.

import io
import json
import re
from typing import Any, cast

import pytest
from botocore.exceptions import ClientError, ReadTimeoutError

from app.services.providers.base import (
    ProviderConfigError,
    ProviderOutputError,
    ProviderRateLimitedError,
    ProviderRejectedError,
    ProviderUnavailableError,
)
from app.services.providers.transcribe import (
    JOB_NAME_PREFIX,
    LANGUAGE_OPTIONS,
    MAX_TRANSCRIPT_BYTES,
    AwsTranscriber,
    job_name_for,
    parse_transcript_details,
    parse_transcript_file,
)
from app.services.providers.video import (
    TRANSCRIBE_ENGINE_VERSION,
    TimedWord,
    VideoLocation,
    VideoVersionChangedError,
)

VERSION = "3sL4kqtJlcpXroDTDmJ.rmSpXd3dIN.ZA"
MEDIA = VideoLocation(
    bucket="nrc-test-media",
    key="uploads/2026/12/0b1d2f6e-1111-4222-8333-444455556666.mp4",
    s3_version_id=VERSION,
    bucket_owner="123456789012",
)
PREFIX = "video-transcripts/"
TOKEN = "tenant-1:sha-abc:transcribe-batch-lang-id-v1"  # noqa: S105  a job token, not a secret


def _client_error(code: str, status: int = 400) -> ClientError:
    response: Any = {
        "Error": {"Code": code, "Message": "secret request text"},
        "ResponseMetadata": {"HTTPStatusCode": status},
    }
    return ClientError(response, "Op")


def _word(text: str, start: str, end: str) -> dict[str, Any]:
    return {
        "type": "pronunciation",
        "start_time": start,
        "end_time": end,
        "alternatives": [{"confidence": "0.99", "content": text}],
    }


def _result(items: Any = None, **results: Any) -> dict[str, Any]:
    items = (
        items
        if items is not None
        else [
            _word("Hello", "0.04", "0.5"),
            {"type": "punctuation", "alternatives": [{"confidence": "0.0", "content": ","}]},
            _word("world", "0.52", "1.2345"),
        ]
    )
    body = {
        "transcripts": [{"transcript": "Hello, world"}],
        "items": items,
        "language_codes": [
            {"language_code": "en-US", "duration_in_seconds": 1.2},
            {"language_code": "es-US", "duration_in_seconds": 0.3},
        ],
    }
    body.update(results)
    # The real file has many more fields than the adapter reads.
    return {"jobName": "x", "accountId": "123456789012", "status": "COMPLETED", "results": body}


class FakeS3:
    def __init__(self, result: bytes | None = None, version: str = VERSION) -> None:
        self.version = version
        self.result = json.dumps(_result()).encode() if result is None else result
        self.heads = 0
        self.gets: list[dict[str, Any]] = []
        self.content_length: int | None = None

    def head_object(self, **kwargs: Any) -> dict[str, Any]:
        self.heads += 1
        return {"VersionId": self.version}

    def get_object(self, **kwargs: Any) -> dict[str, Any]:
        self.gets.append(kwargs)
        length = len(self.result) if self.content_length is None else self.content_length
        return {"Body": io.BytesIO(self.result), "ContentLength": length}


class FakeTranscribe:
    """Transcribe's job table: a name is unique, so a second start with it conflicts."""

    def __init__(self, *, polls_until_done: int = 1) -> None:
        self.jobs: dict[str, dict[str, Any]] = {}
        self.start_calls: list[dict[str, Any]] = []
        self.get_calls = 0
        self.polls_until_done = polls_until_done
        self.start_error: Exception | None = None
        self.get_error: Exception | None = None
        self.final_status = "COMPLETED"
        # A job that already ended keeps its status whatever final_status is set to later.
        self.final_by_name: dict[str, str] = {}
        self.raw_reply: dict[str, Any] | None = None
        self.appears_after_miss: dict[str, Any] | None = None
        self._polls: dict[str, int] = {}

    def get_transcription_job(self, *, TranscriptionJobName: str) -> dict[str, Any]:
        self.get_calls += 1
        if self.get_error is not None:
            raise self.get_error
        if self.raw_reply is not None:
            return self.raw_reply
        job = self.jobs.get(TranscriptionJobName)
        if job is None:
            if self.appears_after_miss is not None:
                # Another attempt starts the job right after this lookup missed it.
                self.jobs[TranscriptionJobName] = self.appears_after_miss
            raise _client_error("BadRequestException")
        seen = self._polls.get(TranscriptionJobName, 0)
        self._polls[TranscriptionJobName] = seen + 1
        done = self.final_by_name.get(TranscriptionJobName, self.final_status)
        status = done if seen >= self.polls_until_done else "IN_PROGRESS"
        return {"TranscriptionJob": {**job, "TranscriptionJobStatus": status}}

    def start_transcription_job(self, **kwargs: Any) -> dict[str, Any]:
        self.start_calls.append(kwargs)
        if self.start_error is not None:
            raise self.start_error
        name = kwargs["TranscriptionJobName"]
        if name in self.jobs:
            raise _client_error("ConflictException")
        self.jobs[name] = {"Media": kwargs["Media"]}
        return {"TranscriptionJob": {"TranscriptionJobStatus": "IN_PROGRESS"}}


def _transcriber(
    transcribe: FakeTranscribe, s3: FakeS3 | None = None, *, timeout: float = 5.0
) -> AwsTranscriber:
    return AwsTranscriber(
        transcribe_client=cast(Any, transcribe),
        s3_client=cast(Any, s3 or FakeS3()),
        output_bucket="nrc-test-media",
        output_prefix=PREFIX,
        timeout_seconds=timeout,
        poll_interval_seconds=0.0,
    )


# ---- the job name


def test_the_job_name_is_a_hash_of_the_token() -> None:
    name = job_name_for(TOKEN)

    assert name == job_name_for(TOKEN)
    assert name != job_name_for(TOKEN + "x")
    assert name.startswith(JOB_NAME_PREFIX)
    assert re.fullmatch(r"[0-9A-Za-z._-]+", name)
    assert len(name) <= 200
    # The token's own text (tenant, checksum) is not in the name.
    assert "tenant" not in name


def test_a_token_of_exactly_the_limit_is_named_and_one_over_is_refused() -> None:
    assert job_name_for("t" * 512)

    with pytest.raises(ProviderRejectedError, match="job token"):
        job_name_for("t" * 513)


@pytest.mark.parametrize("token", ["", "   ", " padded ", "new\nline", "nul\x00"])
def test_a_blank_or_unprintable_token_is_refused(token: str) -> None:
    with pytest.raises(ProviderRejectedError, match="job token"):
        job_name_for(token)


# ---- the happy path


async def test_a_transcription_returns_words_in_the_original_timebase() -> None:
    transcribe, s3 = FakeTranscribe(), FakeS3()

    result = await _transcriber(transcribe, s3).transcribe(MEDIA, TOKEN)

    name = job_name_for(TOKEN)
    [start] = transcribe.start_calls
    assert start == {
        "TranscriptionJobName": name,
        "Media": {"MediaFileUri": MEDIA.s3_uri},
        "OutputBucketName": "nrc-test-media",
        "OutputKey": f"{PREFIX}{name}.json",
        "IdentifyMultipleLanguages": True,
        "LanguageOptions": LANGUAGE_OPTIONS,
    }
    assert s3.gets == [{"Bucket": "nrc-test-media", "Key": f"{PREFIX}{name}.json"}]
    assert result.text == "Hello, world"
    assert result.languages == frozenset({"en", "es"})
    # Seconds times 1000, rounded; punctuation has no time and is not a word.
    assert result.words == (
        TimedWord("Hello", 40, 500),
        TimedWord("world", 520, 1234),
    )
    assert result.engine_version == TRANSCRIBE_ENGINE_VERSION
    assert result.latency_ms >= 0


async def test_a_silent_clip_has_no_words_and_no_text() -> None:
    body = {"results": {"transcripts": [{"transcript": ""}], "items": []}}
    s3 = FakeS3(json.dumps(body).encode())

    result = await _transcriber(FakeTranscribe(), s3).transcribe(MEDIA, TOKEN)

    assert (result.text, result.words, result.languages) == ("", (), frozenset())


async def test_a_single_language_result_names_its_language() -> None:
    body = {"results": {"transcripts": [], "items": [], "language_code": "es-US"}}
    s3 = FakeS3(json.dumps(body).encode())

    result = await _transcriber(FakeTranscribe(), s3).transcribe(MEDIA, TOKEN)

    assert result.languages == frozenset({"es"})


# ---- resuming: one billed job per token


async def test_a_second_attempt_with_the_same_token_starts_no_second_job() -> None:
    transcribe = FakeTranscribe(polls_until_done=10_000)
    transcriber = _transcriber(transcribe, timeout=0.2)

    with pytest.raises(ProviderUnavailableError, match="still running") as first:
        await transcriber.transcribe(MEDIA, TOKEN)
    assert first.value.retryable is True
    assert len(transcribe.start_calls) == 1

    # The job finishes meanwhile; the retry finds it by name.
    transcribe.polls_until_done = 0
    result = await _transcriber(transcribe).transcribe(MEDIA, TOKEN)

    assert len(transcribe.start_calls) == 1
    assert result.text == "Hello, world"


async def test_a_conflict_on_start_resumes_the_job_instead_of_failing_or_restarting() -> None:
    transcribe = FakeTranscribe()
    # Another attempt starts the job between this attempt's lookup and its start.
    transcribe.appears_after_miss = {"Media": {"MediaFileUri": MEDIA.s3_uri}}

    result = await _transcriber(transcribe).transcribe(MEDIA, TOKEN)
    assert result.text == "Hello, world"
    assert len(transcribe.start_calls) == 1  # the one that conflicted

    again = await _transcriber(transcribe).transcribe(MEDIA, TOKEN)
    assert again.text == "Hello, world"
    assert len(transcribe.start_calls) == 1


async def test_a_finished_job_is_reused_and_its_result_read_again() -> None:
    transcribe = FakeTranscribe(polls_until_done=0)
    s3 = FakeS3()
    transcriber = _transcriber(transcribe, s3)

    await transcriber.transcribe(MEDIA, TOKEN)
    await transcriber.transcribe(MEDIA, TOKEN)

    assert len(transcribe.start_calls) == 1
    assert len(s3.gets) == 2


async def test_the_caller_is_told_at_every_poll_so_it_can_renew_its_lease() -> None:
    # Three polls before the job is done: the wait is far longer than a worker lease, so the job
    # renews it each time (on_wait) instead of losing the step.
    transcribe = FakeTranscribe(polls_until_done=3)
    waits = 0

    async def on_wait() -> None:
        nonlocal waits
        waits += 1

    result = await _transcriber(transcribe).transcribe(MEDIA, TOKEN, on_wait=on_wait)

    assert result.text == "Hello, world"
    # One call before each status request: the three that found it running, and the one that
    # found it done.
    assert waits == 4
    assert waits == transcribe.get_calls - 1  # the first get is the job lookup before starting


async def test_a_lease_that_cannot_be_renewed_ends_the_wait_with_that_error() -> None:
    transcribe = FakeTranscribe(polls_until_done=10_000)

    async def on_wait() -> None:
        raise RuntimeError("lease lost")

    with pytest.raises(RuntimeError, match="lease lost"):
        await _transcriber(transcribe).transcribe(MEDIA, TOKEN, on_wait=on_wait)

    assert len(transcribe.start_calls) == 1


async def test_another_token_starts_another_job() -> None:
    transcribe = FakeTranscribe(polls_until_done=0)
    transcriber = _transcriber(transcribe)

    await transcriber.transcribe(MEDIA, TOKEN)
    await transcriber.transcribe(MEDIA, TOKEN + "-2")

    assert len(transcribe.start_calls) == 2


async def test_a_token_that_names_a_job_for_another_file_is_refused() -> None:
    transcribe = FakeTranscribe(polls_until_done=0)
    transcribe.jobs[job_name_for(TOKEN)] = {"Media": {"MediaFileUri": "s3://other/file.mp4"}}

    with pytest.raises(ProviderRejectedError, match="another file"):
        await _transcriber(transcribe).transcribe(MEDIA, TOKEN)

    assert transcribe.start_calls == []


async def test_a_failed_job_is_not_started_again_under_its_name() -> None:
    transcribe = FakeTranscribe(polls_until_done=0)
    transcribe.final_status = "FAILED"

    with pytest.raises(ProviderRejectedError, match="could not process") as caught:
        await _transcriber(transcribe).transcribe(MEDIA, TOKEN)

    assert caught.value.retryable is False
    assert len(transcribe.start_calls) == 1


async def test_a_later_check_starts_a_new_job_after_a_failed_one() -> None:
    transcribe = FakeTranscribe(polls_until_done=0)
    transcribe.final_status = "FAILED"
    with pytest.raises(ProviderRejectedError, match="could not process"):
        await _transcriber(transcribe).transcribe(MEDIA, TOKEN)
    # The first job stays failed; the service now works.
    transcribe.final_by_name[job_name_for(TOKEN)] = "FAILED"
    transcribe.final_status = "COMPLETED"

    result = await _transcriber(transcribe).transcribe(MEDIA, TOKEN)

    assert result.text == "Hello, world"
    assert [call["TranscriptionJobName"] for call in transcribe.start_calls] == [
        job_name_for(TOKEN),
        f"{job_name_for(TOKEN)}-r1",
    ]
    # A third check finds the finished replacement and starts nothing.
    await _transcriber(transcribe).transcribe(MEDIA, TOKEN)
    assert len(transcribe.start_calls) == 2


async def test_a_file_that_fails_on_every_try_stops_after_the_last_new_name() -> None:
    transcribe = FakeTranscribe(polls_until_done=0)
    transcribe.final_status = "FAILED"

    for _ in range(3):  # the token's own job, then two replacements
        with pytest.raises(ProviderRejectedError, match="could not process"):
            await _transcriber(transcribe).transcribe(MEDIA, TOKEN)
    assert len(transcribe.start_calls) == 3

    with pytest.raises(ProviderRejectedError, match="every try") as caught:
        await _transcriber(transcribe).transcribe(MEDIA, TOKEN)

    assert caught.value.retryable is False
    assert len(transcribe.start_calls) == 3


# ---- the version check


async def test_a_replaced_video_starts_no_job() -> None:
    transcribe = FakeTranscribe()

    with pytest.raises(VideoVersionChangedError, match="not the version"):
        await _transcriber(transcribe, FakeS3(version="another")).transcribe(MEDIA, TOKEN)

    assert transcribe.start_calls == []
    assert transcribe.get_calls == 0


# ---- the result file


def _parse(body: dict[str, Any] | bytes) -> Any:
    data = body if isinstance(body, bytes) else json.dumps(body).encode()
    return parse_transcript_file(data)


@pytest.mark.parametrize(
    "body",
    [
        # null where a value is needed
        _result(
            [
                {
                    "type": "pronunciation",
                    "start_time": None,
                    "end_time": "1",
                    "alternatives": [{"content": "a"}],
                }
            ]
        ),
        _result([_word("a", "0", "1") | {"alternatives": [{"content": None}]}]),
        _result(transcripts=None),
        # missing field
        _result([{"type": "pronunciation", "end_time": "1", "alternatives": [{"content": "a"}]}]),
        _result([{"type": "pronunciation", "start_time": "0", "end_time": "1"}]),
        {"jobName": "x"},
        # NaN and infinity as strings and as constants
        _result([_word("a", "NaN", "1")]),
        _result([_word("a", "0", "Infinity")]),
        # a number outside the bounds
        _result([_word("a", "-1", "1")]),
        _result([_word("a", "0", "3600.5")]),
        # a word that ends before it starts
        _result([_word("a", "2", "1")]),
        # a type that is neither a word nor punctuation, and a blank word
        _result([{"type": "music", "alternatives": [{"content": "a"}]}]),
        _result([_word("", "0", "1")]),
        # a language code that is not one
        _result(language_codes=[{"language_code": "not a code"}]),
        # wrong container types
        _result(items={"a": 1}),
        [],
    ],
)
def test_a_result_that_is_not_the_documented_shape_is_a_provider_output_error(
    body: Any,
) -> None:
    with pytest.raises(ProviderOutputError, match="transcription result") as caught:
        _parse(body)

    assert caught.value.retryable is False


@pytest.mark.parametrize(
    "raw",
    [
        b"not json",
        b"\xff\xfe\x00",
        b'{"results": {"items": [], "items": []}}',
        b'{"results": {"items": [{"type": "pronunciation", "start_time": NaN}]}}',
        b'{"results": {"items": [], "x": Infinity}}',
    ],
)
def test_bytes_that_are_not_strict_json_are_a_provider_output_error(raw: bytes) -> None:
    with pytest.raises(ProviderOutputError, match="not valid JSON"):
        _parse(raw)


def test_extra_fields_are_ignored_because_the_real_file_has_many() -> None:
    body = _result()
    body["results"]["audio_segments"] = [{"id": 0}]
    body["results"]["items"][0]["extra"] = {"x": 1}

    text, _, words = _parse(body)

    assert text == "Hello, world"
    assert len(words) == 2


def test_a_result_at_the_byte_cap_is_read_and_one_over_is_refused() -> None:
    empty = b'{"results": {"transcripts": [], "pad": ""}}'
    pad = MAX_TRANSCRIPT_BYTES - len(empty)
    at_cap = b'{"results": {"transcripts": [], "pad": "' + b"a" * pad + b'"}}'
    assert len(at_cap) == MAX_TRANSCRIPT_BYTES

    assert _parse(at_cap)[0] == ""
    with pytest.raises(ProviderOutputError, match="too large"):
        _parse(at_cap + b" ")


async def test_a_result_object_bigger_than_the_cap_is_not_read_whole() -> None:
    s3 = FakeS3()
    s3.content_length = MAX_TRANSCRIPT_BYTES + 1

    with pytest.raises(ProviderOutputError, match="too large"):
        await _transcriber(FakeTranscribe(polls_until_done=0), s3).transcribe(MEDIA, TOKEN)


async def test_a_body_that_grows_past_the_cap_after_the_head_is_refused() -> None:
    s3 = FakeS3(b" " * (MAX_TRANSCRIPT_BYTES + 5))
    s3.content_length = 10  # the reported size can't be trusted

    with pytest.raises(ProviderOutputError, match="too large"):
        await _transcriber(FakeTranscribe(polls_until_done=0), s3).transcribe(MEDIA, TOKEN)


async def test_a_missing_result_file_is_not_retryable() -> None:
    class Gone(FakeS3):
        def get_object(self, **kwargs: Any) -> dict[str, Any]:
            raise _client_error("NoSuchKey", 404)

    with pytest.raises(ProviderRejectedError, match="NoSuchKey") as caught:
        await _transcriber(FakeTranscribe(polls_until_done=0), Gone()).transcribe(MEDIA, TOKEN)

    assert caught.value.retryable is False


# ---- errors


@pytest.mark.parametrize(
    ("error", "expected", "retryable"),
    [
        (_client_error("LimitExceededException", 400), ProviderRateLimitedError, True),
        (_client_error("ThrottlingException", 429), ProviderRateLimitedError, True),
        (_client_error("InternalFailureException", 500), ProviderUnavailableError, True),
        (_client_error("ServiceUnavailableException", 503), ProviderUnavailableError, True),
        (_client_error("ValidationException", 400), ProviderRejectedError, False),
        (_client_error("BadRequestException", 400), ProviderRejectedError, False),
        (_client_error("AccessDeniedException", 403), ProviderConfigError, False),
        (ReadTimeoutError(endpoint_url="https://x"), ProviderUnavailableError, True),
    ],
)
async def test_each_start_error_maps_to_retry_or_give_up(
    error: Exception, expected: type[Exception], retryable: bool
) -> None:
    transcribe = FakeTranscribe()
    transcribe.start_error = error

    with pytest.raises(expected, match=r"failed \(|did not answer") as caught:
        await _transcriber(transcribe).transcribe(MEDIA, TOKEN)

    assert caught.value.retryable is retryable  # type: ignore[attr-defined]  # ProviderError
    assert "secret request text" not in str(caught.value)


async def test_a_status_lookup_that_fails_is_retryable_when_the_service_is_down() -> None:
    transcribe = FakeTranscribe()
    transcribe.get_error = _client_error("InternalFailureException", 500)

    with pytest.raises(ProviderUnavailableError, match="InternalFailureException"):
        await _transcriber(transcribe).transcribe(MEDIA, TOKEN)

    assert transcribe.start_calls == []


async def test_a_reply_without_a_job_is_a_provider_output_error() -> None:
    transcribe = FakeTranscribe()
    transcribe.raw_reply = {"TranscriptionJob": None}

    with pytest.raises(ProviderOutputError, match="transcription job"):
        await _transcriber(transcribe).transcribe(MEDIA, TOKEN)


def test_a_transcriber_without_a_bucket_is_a_config_error() -> None:
    from app.core.config import Settings

    settings = Settings(
        _env_file=None,
        database_url="postgresql+asyncpg://u:p@localhost/db",
        cognito_region="us-east-1",
        cognito_user_pool_id="us-east-1_test",
        cognito_client_ids="c",
        required_scope="nrc/api",
        aws_s3_bucket=None,
    )

    with pytest.raises(ProviderConfigError, match="AWS_S3_BUCKET"):
        AwsTranscriber.from_settings(settings)


# ---- word confidences and the language check (Vishnu's review of api#57, 10 Dec)


def test_each_spoken_words_confidence_is_read_and_a_missing_one_is_none() -> None:
    items = [
        _word("Hello", "0.04", "0.5"),
        {"type": "punctuation", "alternatives": [{"confidence": "0.0", "content": ","}]},
        {
            "type": "pronunciation",
            "start_time": "0.52",
            "end_time": "1.2",
            "alternatives": [{"content": "world"}],
        },
    ]

    details = parse_transcript_details(json.dumps(_result(items)).encode())

    assert details[3] == (0.99, None)


@pytest.mark.parametrize("confidence", ["1.5", "-0.1", "NaN", "high"])
def test_a_confidence_that_is_not_a_number_from_0_to_1_is_refused(confidence: str) -> None:
    word = _word("Hello", "0.04", "0.5")
    word["alternatives"][0]["confidence"] = confidence

    with pytest.raises(ProviderOutputError):
        parse_transcript_details(json.dumps(_result([word])).encode())


async def test_the_transcription_carries_its_word_confidences() -> None:
    result = await _transcriber(FakeTranscribe()).transcribe(MEDIA, TOKEN)

    assert result.word_confidences == (0.99, 0.99)
    assert result.language_checked is False


async def test_the_language_check_starts_a_job_with_no_language_restriction() -> None:
    transcribe = FakeTranscribe()
    s3 = FakeS3(json.dumps(_result(language_codes=[{"language_code": "fr-FR"}])).encode())

    heard = await _transcriber(transcribe, s3).identify_languages(MEDIA, TOKEN + ":language")

    [start] = transcribe.start_calls
    assert heard == {"fr"}
    assert start["IdentifyMultipleLanguages"] is True
    # The transcription job is restricted to the offered languages; this one must not be.
    assert "LanguageOptions" not in start
    assert start["TranscriptionJobName"] == job_name_for(TOKEN + ":language")
    assert s3.gets[0]["Key"] == f"{PREFIX}{job_name_for(TOKEN + ':language')}.json"


async def test_the_language_check_names_every_language_of_mixed_speech() -> None:
    codes = [{"language_code": "en-US"}, {"language_code": "hi-IN"}, {"language_code": "fr-FR"}]
    s3 = FakeS3(json.dumps(_result(language_codes=codes)).encode())

    heard = await _transcriber(FakeTranscribe(), s3).identify_languages(MEDIA, TOKEN + ":language")

    assert heard == {"en", "hi", "fr"}


async def test_a_language_check_that_heard_no_speech_names_no_language() -> None:
    s3 = FakeS3(json.dumps(_result([], transcripts=[], language_codes=[])).encode())

    heard = await _transcriber(FakeTranscribe(), s3).identify_languages(MEDIA, TOKEN + ":language")

    assert heard == frozenset()


async def test_the_language_check_resumes_its_job_and_never_starts_a_second_one() -> None:
    transcribe = FakeTranscribe()
    transcriber = _transcriber(transcribe)

    await transcriber.identify_languages(MEDIA, TOKEN + ":language")
    await transcriber.identify_languages(MEDIA, TOKEN + ":language")

    assert len(transcribe.start_calls) == 1


async def test_the_language_check_and_the_transcription_are_different_jobs() -> None:
    transcribe = FakeTranscribe()
    transcriber = _transcriber(transcribe)

    await transcriber.transcribe(MEDIA, TOKEN)
    await transcriber.identify_languages(MEDIA, TOKEN + ":language")

    names = {call["TranscriptionJobName"] for call in transcribe.start_calls}
    assert len(names) == 2


async def test_a_language_check_that_outlives_its_timeout_fails_retryably() -> None:
    transcribe = FakeTranscribe(polls_until_done=10**6)

    with pytest.raises(ProviderUnavailableError, match="still running"):
        await _transcriber(transcribe, timeout=0.05).identify_languages(MEDIA, TOKEN + ":lang")
