# The YouTube upload client (NRC-37) against a SIMULATED YouTube (tests/fake_youtube.py). Nothing
# here calls Google.

import base64
import hashlib
import json
from collections.abc import AsyncIterator
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import httpx
import pytest
from pydantic import SecretStr, ValidationError

from app.core.crypto import TokenCipher
from app.services.youtube_api import YouTubeApiError
from app.services.youtube_publishing import (
    MAX_TRANSIENT_FAILURES,
    MediaUnavailableError,
    PrivacyStatus,
    StepOutcome,
    UploadStage,
    UploadStep,
    VideoStatus,
    YouTubeFormat,
    YouTubeMedia,
    YouTubePublisher,
    YouTubePublishTarget,
    YouTubeUploadProgress,
    YouTubeVideo,
    check_video,
    tags_length,
)
from tests.fake_youtube import CHANNEL_ID, FakeYouTube

KEY = "k1:" + base64.b64encode(b"0" * 32).decode()
CHUNK = 262_144
ALL_PRIVACY = frozenset(PrivacyStatus)
PRIVATE_ONLY = frozenset({PrivacyStatus.PRIVATE})


class BytesSource:
    """The approved video's bytes, as a ranged S3 read would return them."""

    def __init__(self, data: bytes) -> None:
        self.data = data
        self.unavailable = False
        self.reads: list[tuple[int, int]] = []

    async def read(self, offset: int, length: int) -> bytes:
        if self.unavailable:
            raise MediaUnavailableError("simulated expired link")
        self.reads.append((offset, length))
        return self.data[offset : offset + length]


def _video(data: bytes, **changes: object) -> YouTubeVideo:
    media = YouTubeMedia(
        media_ref="asset:synthetic-clinic-tour:v1",
        sha256=hashlib.sha256(data).hexdigest(),
        size_bytes=len(data),
        mime_type="video/mp4",
        duration_ms=42_000,
        width=1080,
        height=1920,
    )
    fields: dict[str, object] = {
        "format": YouTubeFormat.VIDEO,
        "title": "[SYNTHETIC] Join our heart health study",
        "description": "Adults 40-65 with high blood pressure. Synthetic test upload.",
        "tags": ("clinical research", "heart"),
        "privacy_status": PrivacyStatus.PRIVATE,
        "made_for_kids": False,
        "contains_synthetic_media": True,
        "has_paid_product_placement": False,
        "media": media,
    }
    fields.update(changes)
    return YouTubeVideo.model_validate(fields)


@dataclass
class Rig:
    fake: FakeYouTube
    publisher: YouTubePublisher
    target: YouTubePublishTarget
    data: bytes
    source: BytesSource


@pytest.fixture
async def rig() -> AsyncIterator[Rig]:
    fake = FakeYouTube()
    async with httpx.AsyncClient(transport=fake.transport()) as http:
        api = fake.api(http)
        tokens = await api.refresh(SecretStr(fake.grant_for()))
        target = YouTubePublishTarget(
            tenant_id=uuid4(),
            account_id=uuid4(),
            channel_id=CHANNEL_ID,
            access_token=tokens.access_token,
            access_expires_at=tokens.expires_at,
            allowed_privacy=ALL_PRIVACY,
        )
        data = bytes(range(256)) * (CHUNK * 2 // 256) + b"tail-bytes"
        yield Rig(
            fake,
            YouTubePublisher(api, TokenCipher(SecretStr(KEY)), chunk_bytes=CHUNK),
            target,
            data,
            BytesSource(data),
        )


async def _drive(
    rig: Rig,
    video: YouTubeVideo,
    progress: YouTubeUploadProgress | None = None,
    *,
    max_steps: int = 30,
) -> list[UploadStep]:
    """Call advance() like the scheduler: store the progress as JSON after every step."""
    progress = progress or YouTubeUploadProgress()
    steps: list[UploadStep] = []
    for _ in range(max_steps):
        step = await rig.publisher.advance(rig.target, video, progress, rig.source)
        steps.append(step)
        progress = YouTubeUploadProgress.model_validate_json(step.progress.model_dump_json())
        if step.outcome not in (StepOutcome.CONTINUE, StepOutcome.WAIT):
            break
    return steps


async def test_a_multi_chunk_upload_is_confirmed_by_videos_list(rig: Rig) -> None:
    video = _video(rig.data)

    steps = await _drive(rig, video)

    final = steps[-1]
    assert final.outcome is StepOutcome.COMPLETED
    assert final.progress.status is VideoStatus.PRIVATE
    assert final.progress.is_public is False
    assert final.progress.video_id in rig.fake.videos
    assert len(rig.fake.videos) == 1
    assert rig.fake.uploads_started() == 1
    # Uploaded (video id stored) before it was confirmed, then confirmed.
    uploaded = next(s for s in steps if s.progress.video_id is not None)
    assert uploaded.progress.status is VideoStatus.UPLOADED
    assert rig.source.reads == [(0, CHUNK), (CHUNK, CHUNK), (2 * CHUNK, len(b"tail-bytes"))]


async def test_every_audience_and_disclosure_flag_is_sent_explicitly(rig: Rig) -> None:
    await _drive(rig, _video(rig.data, privacy_status=PrivacyStatus.UNLISTED))

    session = next(iter(rig.fake.sessions.values()))
    start = next(r for r in rig.fake.requests if r.method == "POST" and "upload" in r.url.path)
    assert session.resource["status"] == {
        "privacyStatus": "unlisted",
        "selfDeclaredMadeForKids": False,
        "containsSyntheticMedia": True,
    }
    assert session.resource["paidProductPlacementDetails"] == {"hasPaidProductPlacement": False}
    assert start.url.params["notifySubscribers"] == "false"
    assert start.url.params["part"] == "snippet,status,paidProductPlacementDetails"


async def test_a_public_request_that_youtube_keeps_private_is_not_a_public_post(rig: Rig) -> None:
    rig.fake.final_privacy = "private"

    final = (await _drive(rig, _video(rig.data, privacy_status=PrivacyStatus.PUBLIC)))[-1]

    assert final.outcome is StepOutcome.COMPLETED
    assert final.progress.status is VideoStatus.PRIVATE
    assert final.progress.is_public is False


async def test_public_needs_an_audited_project(rig: Rig) -> None:
    rig.target = replace(rig.target, allowed_privacy=PRIVATE_ONLY)

    final = (await _drive(rig, _video(rig.data, privacy_status=PrivacyStatus.PUBLIC)))[-1]

    assert final.outcome is StepOutcome.FAILED
    assert final.details == {"problems": ["PRIVACY_NOT_ALLOWED"]}
    assert rig.fake.uploads_started() == 0


async def test_an_interrupted_upload_resumes_in_the_same_session(rig: Rig) -> None:
    # Chunk 2's answer is lost after YouTube stored it; then a worker restarts from the stored
    # progress. The client asks YouTube what it has and goes on from there.
    rig.fake.chunk_faults = [None, "lost_after_store"]

    steps = await _drive(rig, _video(rig.data))

    retry = next(s for s in steps if s.outcome is StepOutcome.RETRY_LATER)
    assert retry.progress.status_check_needed is True
    resumed = await _drive(rig, _video(rig.data), retry.progress)
    assert resumed[-1].outcome is StepOutcome.COMPLETED
    assert rig.fake.uploads_started() == 1
    assert len(rig.fake.videos) == 1
    # The lost chunk was not sent again: YouTube already had it.
    assert rig.source.reads.count((CHUNK, CHUNK)) == 1


async def test_a_lost_answer_to_the_last_chunk_is_reconciled_not_resent(rig: Rig) -> None:
    rig.fake.chunk_faults = [None, None, "lost_after_store"]

    first = await _drive(rig, _video(rig.data))
    again = await _drive(rig, _video(rig.data), first[-1].progress)

    assert first[-1].outcome is StepOutcome.UNKNOWN
    assert first[-1].progress.status is VideoStatus.UNKNOWN
    assert again[-1].outcome is StepOutcome.COMPLETED
    assert len(rig.fake.videos) == 1
    assert rig.fake.uploads_started() == 1


async def test_an_expired_session_after_the_last_chunk_needs_an_operator(rig: Rig) -> None:
    rig.fake.chunk_faults = [None, None, "lost_after_store"]
    first = await _drive(rig, _video(rig.data))
    for session in rig.fake.sessions.values():
        session.expired = True

    again = await _drive(rig, _video(rig.data), first[-1].progress)
    third = await _drive(rig, _video(rig.data), again[-1].progress)

    assert again[-1].outcome is StepOutcome.UNKNOWN
    assert again[-1].error_code == "needs_operator"
    assert third[-1].outcome is StepOutcome.UNKNOWN
    assert rig.fake.uploads_started() == 1  # never started over


async def test_an_expired_session_before_the_last_chunk_starts_a_new_one(rig: Rig) -> None:
    steps = await _drive(rig, _video(rig.data), max_steps=2)  # session + first chunk
    for session in rig.fake.sessions.values():
        session.expired = True

    final = (await _drive(rig, _video(rig.data), steps[-1].progress))[-1]

    assert final.outcome is StepOutcome.COMPLETED
    assert rig.fake.uploads_started() == 2
    assert len(rig.fake.videos) == 1
    assert final.progress.restarts == 1


async def test_a_duplicate_call_after_completion_sends_nothing(rig: Rig) -> None:
    done = (await _drive(rig, _video(rig.data)))[-1]
    before = len(rig.fake.requests)

    again = await rig.publisher.advance(rig.target, _video(rig.data), done.progress, rig.source)

    assert again.outcome is StepOutcome.COMPLETED
    assert len(rig.fake.requests) == before


async def test_quota_and_throttling_retry_later_without_creating_anything(rig: Rig) -> None:
    rig.fake.start_errors = [(403, "quotaExceeded"), (429, "rateLimitExceeded")]

    quota = await rig.publisher.advance(
        rig.target, _video(rig.data), YouTubeUploadProgress(), rig.source
    )
    throttled = await rig.publisher.advance(
        rig.target, _video(rig.data), quota.progress, rig.source
    )

    assert (quota.outcome, quota.error_code) == (StepOutcome.RETRY_LATER, "quota_exhausted")
    assert quota.retry_after is not None
    assert quota.retry_after >= timedelta(hours=1)
    assert (throttled.outcome, throttled.error_code) == (StepOutcome.RETRY_LATER, "throttled")
    assert rig.fake.uploads_started() == 0


async def test_transient_failures_are_bounded(rig: Rig) -> None:
    rig.fake.start_errors = [(503, "backendError")] * (MAX_TRANSIENT_FAILURES + 1)
    progress = YouTubeUploadProgress()
    outcomes = []
    for _ in range(MAX_TRANSIENT_FAILURES + 1):
        step = await rig.publisher.advance(rig.target, _video(rig.data), progress, rig.source)
        outcomes.append(step.outcome)
        progress = step.progress

    assert outcomes[:-1] == [StepOutcome.RETRY_LATER] * MAX_TRANSIENT_FAILURES
    assert outcomes[-1] is StepOutcome.FAILED
    assert progress.error_code == "retries_exhausted"


async def test_a_clear_refusal_fails_without_retrying(rig: Rig) -> None:
    rig.fake.start_errors = [(400, "invalidTitle")]

    step = await rig.publisher.advance(
        rig.target, _video(rig.data), YouTubeUploadProgress(), rig.source
    )

    assert step.outcome is StepOutcome.FAILED
    assert step.details["youtube_reason"] == "invalidTitle"


async def test_an_expired_media_link_pauses_the_upload_without_losing_progress(rig: Rig) -> None:
    steps = await _drive(rig, _video(rig.data), max_steps=2)
    rig.source.unavailable = True

    paused = await rig.publisher.advance(
        rig.target, _video(rig.data), steps[-1].progress, rig.source
    )
    rig.source.unavailable = False
    final = (await _drive(rig, _video(rig.data), paused.progress))[-1]

    assert paused.outcome is StepOutcome.MEDIA_UNAVAILABLE
    assert paused.progress == steps[-1].progress
    assert final.outcome is StepOutcome.COMPLETED
    assert rig.fake.uploads_started() == 1


async def test_a_rejected_access_token_asks_for_a_fresh_target(rig: Rig) -> None:
    rig.target = replace(rig.target, access_token=SecretStr("access-revoked-SECRET"))

    step = await rig.publisher.advance(
        rig.target, _video(rig.data), YouTubeUploadProgress(), rig.source
    )

    assert (step.outcome, step.error_code) == (StepOutcome.RETRY_LATER, "access_token_rejected")


async def test_changed_content_is_refused(rig: Rig) -> None:
    started = await _drive(rig, _video(rig.data), max_steps=2)
    changed = _video(rig.data, title="[SYNTHETIC] A different approved title")

    before_last = await rig.publisher.advance(rig.target, changed, started[-1].progress, rig.source)
    done = (await _drive(rig, _video(rig.data)))[-1]
    after_upload = await rig.publisher.advance(rig.target, changed, done.progress, rig.source)

    assert (before_last.outcome, before_last.error_code) == (StepOutcome.FAILED, "content_changed")
    # A finished upload reports what it uploaded; it is never re-sent for new content.
    assert after_upload.outcome is StepOutcome.COMPLETED


async def test_the_session_uri_is_stored_encrypted(rig: Rig) -> None:
    steps = await _drive(rig, _video(rig.data), max_steps=1)

    stored = steps[-1].progress.model_dump_json()
    upload_id = next(iter(rig.fake.sessions))
    assert steps[-1].progress.session_uri_encrypted is not None
    assert upload_id not in stored
    assert "googleapis" not in stored


async def test_processing_is_polled_until_youtube_finishes(rig: Rig) -> None:
    rig.fake.polls_until_processed = 2

    steps = await _drive(rig, _video(rig.data))

    waits = [s for s in steps if s.outcome is StepOutcome.WAIT]
    assert [s.progress.status for s in waits[-2:]] == [VideoStatus.PROCESSING] * 2
    assert steps[-1].outcome is StepOutcome.COMPLETED


@pytest.mark.parametrize(
    ("status", "reason", "expected"),
    [("rejected", "duplicate", "duplicate"), ("failed", "codec", "codec")],
)
async def test_a_video_youtube_rejects_is_reported_as_rejected(
    rig: Rig, status: str, reason: str, expected: str
) -> None:
    rig.fake.final_upload_status = status
    rig.fake.final_reason = reason

    final = (await _drive(rig, _video(rig.data)))[-1]

    assert final.outcome is StepOutcome.REJECTED
    assert final.progress.status is VideoStatus.REJECTED
    assert final.progress.rejection_reason == expected


@pytest.mark.parametrize(
    ("streams", "eligible"),
    [((1080, 1920, None), True), ((1920, 1080, "clockwise"), True), ((1920, 1080, None), False)],
    ids=["vertical", "rotated-to-vertical", "horizontal"],
)
async def test_short_eligibility_comes_from_what_youtube_measured(
    rig: Rig, streams: tuple[int, int, str | None], eligible: bool
) -> None:
    rig.fake.video_streams = streams

    final = (await _drive(rig, _video(rig.data, format=YouTubeFormat.SHORT)))[-1]

    assert final.outcome is StepOutcome.COMPLETED
    assert final.progress.short_eligible is eligible


async def test_a_long_video_needs_a_verified_channel(rig: Rig) -> None:
    data = rig.data
    long_video = _video(
        data, media=_video(data).media.model_copy(update={"duration_ms": 16 * 60 * 1000})
    )

    step = await rig.publisher.advance(rig.target, long_video, YouTubeUploadProgress(), rig.source)

    assert step.outcome is StepOutcome.FAILED
    assert step.details == {"long_uploads_status": "eligible"}
    assert rig.fake.uploads_started() == 0


@pytest.mark.parametrize(
    ("changes", "problem"),
    [
        ({"title": "x" * 101}, "TITLE_TOO_LONG"),
        ({"title": "   "}, "TITLE_REQUIRED"),
        ({"title": "Study <b>now</b>"}, "TITLE_INVALID_CHARACTERS"),
        ({"description": "é" * 2501}, "DESCRIPTION_TOO_LONG"),
        ({"description": "a > b"}, "DESCRIPTION_INVALID_CHARACTERS"),
        ({"tags": ("long tag name",) * 34}, "TAGS_TOO_LONG"),
        ({"format": YouTubeFormat.SHORT, "media_duration_ms": 181_000}, "SHORT_TOO_LONG"),
        ({"format": YouTubeFormat.SHORT, "media_width": 2000}, "SHORT_NOT_VERTICAL"),
        ({"media_mime_type": "image/png"}, "MEDIA_TYPE"),
    ],
)
def test_check_video_names_each_problem(changes: dict[str, object], problem: str) -> None:
    data = b"synthetic"
    media_changes = {
        k.removeprefix("media_"): v for k, v in changes.items() if k.startswith("media_")
    }
    other = {k: v for k, v in changes.items() if not k.startswith("media_")}
    media = _video(data).media.model_copy(update=media_changes)

    problems = check_video(_video(data, media=media, **other), allowed_privacy=ALL_PRIVACY)

    assert problems == [problem]


def test_tags_are_counted_the_way_youtube_counts_them() -> None:
    # "Foo-Baz" is 7, "Foo Baz" is 9 (quotes), and the comma between them is 1.
    assert tags_length(("Foo-Baz", "Foo Baz")) == 7 + 9 + 1
    assert tags_length(()) == 0


def test_a_video_needs_every_declaration_and_a_valid_media_hash() -> None:
    data = b"synthetic"
    fields = json.loads(_video(data).model_dump_json())
    del fields["made_for_kids"]

    with pytest.raises(ValidationError, match="made_for_kids"):
        YouTubeVideo.model_validate(fields)
    with pytest.raises(ValidationError, match="sha256"):
        YouTubeMedia.model_validate({**fields["media"], "sha256": "not-a-hash"})


def test_the_fingerprint_binds_every_approved_field() -> None:
    data = b"synthetic"
    base = _video(data)

    assert base.fingerprint() == _video(data).fingerprint()
    assert base.fingerprint() != _video(data, contains_synthetic_media=False).fingerprint()
    assert base.fingerprint() != _video(data, notify_subscribers=True).fingerprint()


async def test_a_session_on_another_host_is_refused() -> None:
    fake = FakeYouTube(location_host="evil.example.org")
    async with httpx.AsyncClient(transport=fake.transport()) as http:
        api = fake.api(http)
        tokens = await api.refresh(SecretStr(fake.grant_for()))
        with pytest.raises(YouTubeApiError, match="usable upload session"):
            await api.start_upload(
                tokens.access_token,
                {"snippet": {"title": "t"}},
                size_bytes=10,
                mime_type="video/mp4",
                notify_subscribers=False,
            )


async def test_tokens_travel_in_headers_and_never_appear_in_errors() -> None:
    fake = FakeYouTube()
    async with httpx.AsyncClient(transport=fake.transport()) as http:
        api = fake.api(http)
        refresh = fake.grant_for()
        tokens = await api.refresh(SecretStr(refresh))
        await api.my_channels(tokens.access_token)
        fake.refresh_tokens.clear()
        with pytest.raises(YouTubeApiError) as failure:
            await api.refresh(SecretStr(refresh))

    channels = next(r for r in fake.requests if r.url.path == "/youtube/v3/channels")
    assert channels.headers["authorization"] == f"Bearer {tokens.access_token.get_secret_value()}"
    assert tokens.access_token.get_secret_value() not in str(channels.url)
    assert failure.value.token_invalid
    assert refresh not in str(failure.value)
    assert failure.value.__cause__ is None


async def test_a_network_failure_is_an_error_without_the_url() -> None:
    fake = FakeYouTube(down=True, location_host="never")
    async with httpx.AsyncClient(transport=fake.transport()) as http:
        with pytest.raises(YouTubeApiError) as failure:
            await fake.api(http).refresh(SecretStr("refresh-SECRET"))

    assert failure.value.no_response
    assert failure.value.retryable
    assert "SECRET" not in str(failure.value)


def test_stored_progress_is_read_strictly() -> None:
    progress = YouTubeUploadProgress(stage=UploadStage.UPLOADING, final_chunk_requested=True)

    assert progress.status is VideoStatus.UPLOADING
    with pytest.raises(ValidationError):
        YouTubeUploadProgress.model_validate({"stage": "uploading", "unexpected": 1})
    with pytest.raises(ValidationError):
        YouTubeUploadProgress.model_validate({"video_id": "../../etc"})


def test_progress_timestamps_must_be_aware() -> None:
    with pytest.raises(ValidationError):
        YouTubeUploadProgress(uploaded_at=datetime(2026, 12, 1))  # noqa: DTZ001  # proving naive is refused
    assert YouTubeUploadProgress(uploaded_at=datetime(2026, 12, 1, tzinfo=UTC)).uploaded_at
