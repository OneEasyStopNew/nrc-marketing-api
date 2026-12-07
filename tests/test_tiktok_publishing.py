# Publishing to TikTok (NRC-35): the step machine NRC-14's scheduler will drive, against the
# SIMULATED TikTok (tests/fake_tiktok.py). No real TikTok call is made.

import hashlib
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import httpx
import pytest
from pydantic import SecretStr

from app.models.tiktok import PrivacyLevel
from app.services.tiktok_accounts import CreatorSnapshot, TikTokPublishTarget
from app.services.tiktok_api import FileUploadSource, HttpTikTokApi, VideoPostInfo
from app.services.tiktok_publishing import (
    CHUNK_BYTES,
    CreatorConsent,
    PostMode,
    PublishStage,
    PublishStep,
    StepOutcome,
    TikTokMedia,
    TikTokMediaType,
    TikTokPost,
    TikTokPublisher,
    TikTokPublishProgress,
    plan_chunks,
    utf16_length,
)
from tests.fake_tiktok import (
    PUBLIC_OPTIONS,
    VERIFIED_PREFIX,
    Creator,
    FakeTikTok,
)
from tests.tiktok_support import http_api

OPEN_ID = "open-id-clinic-1"
TOKEN = "act.SIMULATED.target"  # noqa: S105  # fake
START = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)
VIDEO_INIT = "/v2/post/publish/video/init/"


@dataclass
class Clock:
    now: datetime = START

    def __call__(self) -> datetime:
        return self.now


@dataclass
class Store:
    """The scheduler's durable store: what it saved, in order, logged next to TikTok's calls."""

    fake: FakeTikTok
    saved: list[TikTokPublishProgress] = field(default_factory=list)

    async def __call__(self, progress: TikTokPublishProgress) -> None:
        self.saved.append(progress)
        self.fake.log.append(("save", progress.publish_id or "init_requested"))


@dataclass
class MemoryVideo:
    data: bytes
    content_type: str = "video/mp4"
    reads: list[tuple[int, int]] = field(default_factory=list)

    @property
    def size(self) -> int:
        return len(self.data)

    async def read(self, offset: int, length: int) -> bytes:
        self.reads.append((offset, length))
        return self.data[offset : offset + length]


@pytest.fixture
def fake() -> FakeTikTok:
    tiktok = FakeTikTok()
    tiktok.add_creator(
        Creator(OPEN_ID, "Synthetic Clinic", "synthetic.clinic", max_video_post_duration_sec=180)
    )
    tiktok.access[TOKEN] = OPEN_ID
    return tiktok


@pytest.fixture
async def api(fake: FakeTikTok) -> AsyncIterator[HttpTikTokApi]:
    async for client in http_api(fake):
        yield client


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def publisher(api: HttpTikTokApi, clock: Clock) -> TikTokPublisher:
    return TikTokPublisher(
        api, verified_url_prefixes=(VERIFIED_PREFIX,), clock=clock, jitter=lambda _: 0
    )


def target(fake: FakeTikTok, *, audited: bool = False) -> TikTokPublishTarget:
    creator = fake.creators[OPEN_ID]
    return TikTokPublishTarget(
        tenant_id=uuid4(),
        account_id=uuid4(),
        open_id=OPEN_ID,
        access_token=SecretStr(TOKEN),
        granted_scopes=frozenset(creator.scopes),
        audited=audited,
        creator=CreatorSnapshot(
            nickname=creator.nickname,
            username=creator.username,
            privacy_level_options=creator.privacy_level_options,
            comment_disabled=creator.comment_disabled,
            duet_disabled=creator.duet_disabled,
            stitch_disabled=creator.stitch_disabled,
            max_video_post_duration_sec=creator.max_video_post_duration_sec,
            posting_blocked_reason=creator.blocked,
        ),
    )


CONSENT = CreatorConsent(confirmed_by="publisher-a", confirmed_at=START, music_usage_confirmed=True)


def media(
    data: bytes, name: str = "a", *, url: bool = False, expires: datetime | None = None
) -> TikTokMedia:
    return TikTokMedia(
        media_ref=f"asset-{name}",
        sha256=hashlib.sha256(data).hexdigest(),
        size_bytes=len(data),
        url=f"{VERIFIED_PREFIX}{name}.bin" if url else None,
        url_expires_at=expires,
    )


def video_post(data: bytes, **changes: object) -> TikTokPost:
    values: dict[str, object] = {
        "media_type": TikTokMediaType.VIDEO,
        "mode": PostMode.DIRECT_POST,
        "title": "Synthetic study update #research",
        "privacy_level": PrivacyLevel.SELF_ONLY,
        "is_aigc": True,
        "video_duration_seconds": 45,
        "media": (media(data),),
        "consent": CONSENT,
    }
    return TikTokPost.model_validate(values | changes)


def photo_post(count: int = 3, **changes: object) -> TikTokPost:
    values: dict[str, object] = {
        "media_type": TikTokMediaType.PHOTO,
        "mode": PostMode.DIRECT_POST,
        "title": "Synthetic clinic tour",
        "description": "Three photos from the synthetic clinic.",
        "privacy_level": PrivacyLevel.PUBLIC_TO_EVERYONE,
        "is_aigc": False,
        "media": tuple(media(bytes([n]) * 10, f"p{n}", url=True) for n in range(count)),
        "consent": CONSENT,
    }
    return TikTokPost.model_validate(values | changes)


async def drive(
    publisher: TikTokPublisher,
    tiktok_target: TikTokPublishTarget,
    post: TikTokPost,
    store: Store,
    *,
    progress: TikTokPublishProgress | None = None,
    video: MemoryVideo | None = None,
    steps: int = 8,
) -> list[PublishStep]:
    # What the scheduler does: call, store the progress, call again while there is more to do.
    current = progress or TikTokPublishProgress()
    done: list[PublishStep] = []
    for _ in range(steps):
        step = await publisher.advance(tiktok_target, post, current, save=store, video=video)
        done.append(step)
        current = TikTokPublishProgress.model_validate_json(step.progress.model_dump_json())
        if step.outcome not in (StepOutcome.CONTINUE, StepOutcome.WAIT):
            break
    return done


async def test_an_unaudited_direct_video_upload_ends_private_and_never_counts(
    publisher: TikTokPublisher, fake: FakeTikTok
) -> None:
    data = bytes(range(256)) * (CHUNK_BYTES * 2 // 256 + 4096)  # just over 2 chunks
    store = Store(fake)

    steps = await drive(publisher, target(fake), video_post(data), store, video=MemoryVideo(data))

    last = steps[-1]
    assert last.outcome is StepOutcome.PRIVATE_ONLY
    assert last.progress.stage is PublishStage.PRIVATE_ONLY
    assert last.progress.counts_as_published is False
    assert last.progress.post_ids == ()
    # Write-ahead before init, and the publish_id stored before any byte went out.
    kinds = [kind for kind, _ in fake.log]
    assert kinds[:5] == ["save", "init", "save", "chunk", "chunk"]
    assert fake.log[0] == ("save", "init_requested")
    assert fake.log[2] == ("save", last.progress.publish_id)
    chunk, count = plan_chunks(len(data))
    assert (chunk, count) == (CHUNK_BYTES, 2)
    assert [entry for kind, entry in fake.log if kind == "chunk"] == [
        f"0-{CHUNK_BYTES - 1}/{len(data)}",
        f"{CHUNK_BYTES}-{len(data) - 1}/{len(data)}",
    ]


async def test_an_audited_public_video_pulled_from_a_verified_url_is_published(
    publisher: TikTokPublisher, fake: FakeTikTok
) -> None:
    fake.audited = True
    fake.creators[OPEN_ID].privacy_level_options = PUBLIC_OPTIONS
    data = b"approved video"
    post = video_post(
        data, media=(media(data, url=True),), privacy_level=PrivacyLevel.PUBLIC_TO_EVERYONE
    )

    steps = await drive(publisher, target(fake, audited=True), post, Store(fake))

    last = steps[-1]
    assert [s.outcome for s in steps] == [StepOutcome.WAIT, StepOutcome.WAIT, StepOutcome.PUBLISHED]
    assert last.progress.counts_as_published is True
    assert len(last.progress.post_ids) == 1
    assert last.progress.publish_id is not None
    assert fake.calls("chunk") == 0


async def test_a_photo_post_with_several_images_is_published(
    publisher: TikTokPublisher, fake: FakeTikTok
) -> None:
    fake.audited = True
    fake.creators[OPEN_ID].privacy_level_options = PUBLIC_OPTIONS

    steps = await drive(publisher, target(fake, audited=True), photo_post(3), Store(fake))

    assert steps[-1].outcome is StepOutcome.PUBLISHED
    task = fake.tasks[steps[-1].progress.publish_id or ""]
    assert len(task.pulled) == 3


async def test_an_inbox_upload_stays_action_required_until_the_creator_posts_it(
    publisher: TikTokPublisher, fake: FakeTikTok
) -> None:
    data = b"approved video"
    post = video_post(
        data,
        mode=PostMode.MEDIA_UPLOAD,
        privacy_level=None,
        is_aigc=False,
        media=(media(data, url=True),),
    )
    store = Store(fake)

    first = await drive(publisher, target(fake), post, store)
    waiting = await drive(publisher, target(fake), post, store, progress=first[-1].progress)
    fake.creator_posts_inbox_draft(first[-1].progress.publish_id or "")
    done = await drive(publisher, target(fake), post, store, progress=waiting[-1].progress)

    assert first[-1].outcome is StepOutcome.ACTION_REQUIRED
    assert waiting[-1].outcome is StepOutcome.ACTION_REQUIRED
    assert waiting[-1].progress.counts_as_published is False
    assert done[-1].outcome is StepOutcome.USER_COMPLETED
    assert done[-1].progress.counts_as_published is False
    assert fake.calls("init") == 1


@pytest.mark.parametrize(
    "stage", [PublishStage.PUBLISHED, PublishStage.PRIVATE_ONLY, PublishStage.USER_COMPLETED]
)
async def test_a_duplicate_command_for_a_finished_post_sends_nothing(
    publisher: TikTokPublisher, fake: FakeTikTok, stage: PublishStage
) -> None:
    data = b"approved video"
    post = video_post(data, media=(media(data, url=True),))
    finished = TikTokPublishProgress(
        stage=stage, content_fingerprint=post.fingerprint(), publish_id="v_pub_SIMULATED~9"
    )

    step = await publisher.advance(target(fake), post, finished, save=Store(fake))

    assert step.progress == finished
    assert step.outcome.value == stage.value.upper()
    assert fake.log == []


async def test_a_worker_that_died_inside_a_pull_init_never_sends_it_again(
    publisher: TikTokPublisher, fake: FakeTikTok
) -> None:
    data = b"approved video"
    post = video_post(data, media=(media(data, url=True),))
    died = TikTokPublishProgress(content_fingerprint=post.fingerprint(), init_requested=True)

    steps = [await publisher.advance(target(fake), post, died, save=Store(fake)) for _ in range(2)]

    assert [s.outcome for s in steps] == [StepOutcome.UNKNOWN] * 2
    assert steps[0].error_code == "needs_operator"
    assert steps[0].progress.stage is PublishStage.RECONCILING
    assert fake.calls("init") == 0


async def test_a_worker_that_died_inside_a_file_init_starts_a_new_upload(
    publisher: TikTokPublisher, fake: FakeTikTok
) -> None:
    data = b"approved video"
    post = video_post(data)
    died = TikTokPublishProgress(
        content_fingerprint=post.fingerprint(), init_requested=True, file_upload=True
    )

    steps = await drive(
        publisher, target(fake), post, Store(fake), progress=died, video=MemoryVideo(data)
    )

    assert steps[0].outcome is StepOutcome.CONTINUE
    assert steps[0].progress.restarts == 1
    assert steps[-1].outcome is StepOutcome.PRIVATE_ONLY
    assert fake.calls("init") == 1


async def test_an_init_answer_lost_after_tiktok_accepted_it_is_never_sent_again(
    publisher: TikTokPublisher, fake: FakeTikTok
) -> None:
    data = b"approved video"
    post = video_post(data, media=(media(data, url=True),))
    fake.inject(VIDEO_INIT, exc=httpx.ReadTimeout, after=True)
    store = Store(fake)

    first = await drive(publisher, target(fake), post, store)
    again = await drive(publisher, target(fake), post, store, progress=first[-1].progress)

    assert first[-1].outcome is StepOutcome.UNKNOWN
    assert again[-1].outcome is StepOutcome.UNKNOWN
    assert again[-1].error_code == "needs_operator"
    assert fake.calls("init") == 1  # TikTok got it once; it is never sent twice


async def test_a_request_that_never_reached_tiktok_is_retried(
    publisher: TikTokPublisher, fake: FakeTikTok
) -> None:
    data = b"approved video"
    post = video_post(data, media=(media(data, url=True),))
    fake.inject(VIDEO_INIT, exc=httpx.ConnectError)
    store = Store(fake)

    first = await drive(publisher, target(fake), post, store)
    second = await drive(publisher, target(fake), post, store, progress=first[-1].progress)

    assert first[-1].outcome is StepOutcome.RETRY_LATER
    assert first[-1].progress.init_requested is False
    assert second[-1].outcome is StepOutcome.PRIVATE_ONLY


async def test_a_lost_answer_to_the_last_chunk_is_settled_by_the_status(
    publisher: TikTokPublisher, fake: FakeTikTok
) -> None:
    data = b"approved video"
    fake.inject("/video/", exc=httpx.ReadTimeout, after=True)

    steps = await drive(
        publisher, target(fake), video_post(data), Store(fake), video=MemoryVideo(data)
    )

    assert steps[0].outcome is StepOutcome.WAIT
    assert steps[-1].outcome is StepOutcome.PRIVATE_ONLY
    assert fake.calls("init") == 1


async def test_throttling_waits_and_sends_once(
    publisher: TikTokPublisher, fake: FakeTikTok
) -> None:
    data = b"approved video"
    post = video_post(data, media=(media(data, url=True),))
    fake.inject(VIDEO_INIT, 429, "rate_limit_exceeded")
    store = Store(fake)

    throttled = await drive(publisher, target(fake), post, store)
    sent = await drive(publisher, target(fake), post, store, progress=throttled[-1].progress)

    assert throttled[-1].outcome is StepOutcome.RETRY_LATER
    assert throttled[-1].error_code == "throttled"
    assert throttled[-1].retry_after == timedelta(minutes=1)
    assert sent[-1].outcome is StepOutcome.PRIVATE_ONLY
    assert fake.calls("init") == 1


async def test_throttling_is_retried_a_bounded_number_of_times(
    publisher: TikTokPublisher, fake: FakeTikTok
) -> None:
    data = b"approved video"
    post = video_post(data, media=(media(data, url=True),))
    progress = TikTokPublishProgress()
    for _ in range(6):
        fake.inject(VIDEO_INIT, 429, "rate_limit_exceeded")
    outcomes = []
    for _ in range(6):
        step = await publisher.advance(target(fake), post, progress, save=Store(fake))
        outcomes.append(step.outcome)
        progress = step.progress

    assert outcomes == [StepOutcome.RETRY_LATER] * 5 + [StepOutcome.FAILED]
    assert progress.error_code == "retries_exhausted"


async def test_the_creators_daily_cap_retries_later_without_failing(
    publisher: TikTokPublisher, fake: FakeTikTok
) -> None:
    data = b"approved video"
    fake.creators[OPEN_ID].posts_left = 0

    steps = await drive(
        publisher, target(fake), video_post(data, media=(media(data, url=True),)), Store(fake)
    )

    assert steps[-1].outcome is StepOutcome.RETRY_LATER
    assert steps[-1].error_code == "quota_exhausted"
    assert steps[-1].retry_after == timedelta(hours=1)


async def test_an_expired_media_link_asks_for_fresh_links_and_then_publishes(
    publisher: TikTokPublisher, fake: FakeTikTok
) -> None:
    fake.audited = True
    fake.creators[OPEN_ID].privacy_level_options = PUBLIC_OPTIONS
    post = photo_post(2)
    fake.expired_urls.add(str(post.media[0].url))
    fresh = post.model_copy(
        update={
            "media": tuple(
                item.model_copy(update={"url": f"{VERIFIED_PREFIX}fresh-{n}.bin"})
                for n, item in enumerate(post.media)
            )
        }
    )
    store = Store(fake)

    first = await drive(publisher, target(fake, audited=True), post, store)
    again = await drive(
        publisher, target(fake, audited=True), fresh, store, progress=first[-1].progress
    )

    assert first[-1].outcome is StepOutcome.MEDIA_EXPIRED
    assert first[-1].progress.restarts == 1
    assert len(first[-1].progress.abandoned_publish_ids) == 1
    assert fresh.fingerprint() == post.fingerprint()
    assert again[-1].outcome is StepOutcome.PUBLISHED


async def test_a_link_about_to_expire_is_not_sent(
    publisher: TikTokPublisher, fake: FakeTikTok
) -> None:
    data = b"approved video"
    post = video_post(data, media=(media(data, url=True, expires=START + timedelta(minutes=20)),))

    step = await publisher.advance(target(fake), post, TikTokPublishProgress(), save=Store(fake))

    assert step.outcome is StepOutcome.MEDIA_EXPIRED
    assert fake.log == []


async def test_a_changed_creative_is_refused_before_sending_and_followed_after(
    publisher: TikTokPublisher, fake: FakeTikTok
) -> None:
    data = b"approved video"
    approved = video_post(data, media=(media(data, url=True),))
    changed = approved.model_copy(update={"title": "Edited after approval"})
    before = TikTokPublishProgress(content_fingerprint=approved.fingerprint())
    sent = before.model_copy(update={"publish_id": "v_pub_SIMULATED~1"})

    refused = await publisher.advance(target(fake), changed, before, save=Store(fake))
    followed = await publisher.advance(target(fake), changed, sent, save=Store(fake))

    assert refused.outcome is StepOutcome.FAILED
    assert refused.error_code == "content_changed"
    assert followed.outcome is StepOutcome.UNKNOWN
    assert followed.error_code == "content_changed_after_send"
    assert fake.log == []


def _creator(**changes: object) -> Callable[[FakeTikTok], None]:
    def apply(fake: FakeTikTok) -> None:
        for name, value in changes.items():
            setattr(fake.creators[OPEN_ID], name, value)

    return apply


@pytest.mark.parametrize(
    ("setup", "changes", "problem"),
    [
        (_creator(), {"privacy_level": PrivacyLevel.FOLLOWER_OF_CREATOR}, "PRIVACY_NOT_OFFERED"),
        (_creator(), {"privacy_level": None}, "PRIVACY_REQUIRED"),
        (_creator(comment_disabled=True), {"allow_comment": True}, "COMMENT_DISABLED_BY_CREATOR"),
        (_creator(duet_disabled=True), {"allow_duet": True}, "DUET_DISABLED_BY_CREATOR"),
        (_creator(), {"video_duration_seconds": 181}, "VIDEO_TOO_LONG_FOR_CREATOR"),
        (_creator(), {"branded_content": True}, "BRANDED_CONTENT_PRIVATE"),
        (
            _creator(),
            {"consent": CONSENT.model_copy(update={"music_usage_confirmed": False})},
            "MUSIC_CONSENT_MISSING",
        ),
        (_creator(privacy_level_options=PUBLIC_OPTIONS), {}, "ACCOUNT_MUST_BE_PRIVATE"),
        (_creator(scopes=("video.upload",)), {}, "SCOPE_MISSING"),
        (_creator(), {"title": "😀" * 1101}, "TITLE_TOO_LONG"),  # 2,202 UTF-16 units
    ],
)
async def test_the_creators_options_are_enforced_never_adjusted(
    publisher: TikTokPublisher,
    fake: FakeTikTok,
    setup: Callable[[FakeTikTok], None],
    changes: dict[str, object],
    problem: str,
) -> None:
    setup(fake)
    data = b"approved video"
    post = video_post(data, media=(media(data, url=True),)).model_copy(update=changes)
    post = TikTokPost.model_validate(post.model_dump())

    step = await publisher.advance(target(fake), post, TikTokPublishProgress(), save=Store(fake))

    assert step.outcome is StepOutcome.FAILED
    assert problem in step.details["problems"]  # type: ignore[operator]  # a list of codes
    assert fake.log == []


async def test_a_link_outside_the_verified_prefixes_is_not_sent(
    publisher: TikTokPublisher, fake: FakeTikTok
) -> None:
    data = b"approved video"
    elsewhere = media(data).model_copy(update={"url": "https://media.example.org.evil.test/a"})
    post = video_post(data, media=(elsewhere,))

    step = await publisher.advance(target(fake), post, TikTokPublishProgress(), save=Store(fake))

    assert step.details["problems"] == ["MEDIA_URL_NOT_VERIFIED"]
    assert fake.log == []


async def test_bytes_that_differ_from_the_approved_file_never_complete_an_upload(
    publisher: TikTokPublisher, fake: FakeTikTok
) -> None:
    approved = b"a" * (CHUNK_BYTES * 2)
    tampered = approved[:-1] + b"b"

    steps = await drive(
        publisher, target(fake), video_post(approved), Store(fake), video=MemoryVideo(tampered)
    )

    assert steps[-1].outcome is StepOutcome.FAILED
    assert steps[-1].error_code == "content_changed"
    assert fake.calls("chunk") == 1  # the last chunk was never sent
    task = fake.tasks[steps[-1].progress.publish_id or ""]
    assert not task.uploaded


async def test_a_chunk_that_never_arrived_starts_a_new_upload(
    publisher: TikTokPublisher, fake: FakeTikTok
) -> None:
    data = b"approved video"
    fake.inject("/video/", exc=httpx.ConnectError)

    steps = await drive(
        publisher, target(fake), video_post(data), Store(fake), video=MemoryVideo(data)
    )

    assert steps[0].outcome is StepOutcome.RETRY_LATER
    assert steps[0].progress.restarts == 1
    assert steps[0].progress.publish_id is None


async def test_an_upload_cut_off_by_a_restart_is_started_again_after_its_window(
    publisher: TikTokPublisher, fake: FakeTikTok, clock: Clock
) -> None:
    data = b"approved video"
    post = video_post(data)
    # A worker died after init stored the publish_id, before the upload finished.
    sent = await fake_init_file(fake, len(data))
    cut_off = TikTokPublishProgress(
        stage=PublishStage.PROCESSING,
        content_fingerprint=post.fingerprint(),
        file_upload=True,
        publish_id=sent,
        sent_at=START,
    )

    within = await publisher.advance(target(fake), post, cut_off, save=Store(fake))
    clock.now = START + timedelta(hours=1, minutes=6)
    after = await publisher.advance(target(fake), post, within.progress, save=Store(fake))

    assert fake.calls("init") == 1  # nothing was sent again
    assert within.outcome is StepOutcome.WAIT
    assert after.outcome is StepOutcome.CONTINUE
    assert after.progress.publish_id is None
    assert after.progress.abandoned_publish_ids == (sent,)


async def fake_init_file(fake: FakeTikTok, size: int) -> str:
    # A file upload TikTok accepted whose bytes never came.
    async for api in http_api(fake):
        result = await api.init_direct_video(
            SecretStr(TOKEN),
            VideoPostInfo(
                privacy_level="SELF_ONLY",
                disable_duet=True,
                disable_comment=True,
                disable_stitch=True,
                brand_content_toggle=False,
                brand_organic_toggle=False,
                is_aigc=False,
            ),
            FileUploadSource(video_size=size, chunk_size=size, total_chunk_count=1),
        )
        return result.publish_id
    raise AssertionError("no client")


async def test_lost_access_while_following_a_sent_post_is_unknown_not_failed(
    publisher: TikTokPublisher, fake: FakeTikTok
) -> None:
    data = b"approved video"
    post = video_post(data, media=(media(data, url=True),))
    sent = await drive(publisher, target(fake), post, Store(fake), steps=1)
    fake.access.clear()

    step = await publisher.advance(target(fake), post, sent[-1].progress, save=Store(fake))

    assert step.outcome is StepOutcome.UNKNOWN
    assert step.reconnect_required is True
    assert step.progress.publish_id == sent[-1].progress.publish_id


@pytest.mark.parametrize(
    ("reason", "outcome", "code"),
    [
        ("internal", StepOutcome.RETRY_LATER, "tiktok_internal"),
        ("file_format_check_failed", StepOutcome.FAILED, "media_rejected"),
        ("spam_risk_text", StepOutcome.FAILED, "tiktok_rejected"),
        ("auth_removed", StepOutcome.FAILED, "access_revoked"),
    ],
)
async def test_a_failed_publish_is_mapped_by_its_reason(
    publisher: TikTokPublisher, fake: FakeTikTok, reason: str, outcome: StepOutcome, code: str
) -> None:
    data = b"approved video"
    post = video_post(data, media=(media(data, url=True),))
    sent = await drive(publisher, target(fake), post, Store(fake), steps=1)
    fake.tasks[sent[-1].progress.publish_id or ""].fail_reason = reason
    fake.tasks[sent[-1].progress.publish_id or ""].polls = 1

    step = await publisher.advance(target(fake), post, sent[-1].progress, save=Store(fake))

    assert (step.outcome, step.error_code) == (outcome, code)


def test_titles_are_counted_in_utf16_units_like_tiktok() -> None:
    assert utf16_length("abc") == 3
    assert utf16_length("😀") == 2


def test_chunks_follow_the_media_transfer_guide() -> None:
    assert plan_chunks(1000) == (1000, 1)
    assert plan_chunks(CHUNK_BYTES) == (CHUNK_BYTES, 1)
    chunk, count = plan_chunks(4_000_000_000)
    assert chunk == CHUNK_BYTES
    assert count <= 1000
    assert 4_000_000_000 - chunk * (count - 1) <= 128 * 1024 * 1024
