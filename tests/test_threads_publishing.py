# The Threads publish client (NRC-34) against the simulated Threads API in tests/fake_threads.py.
# Nothing here reaches the real Threads API. Each step's progress goes through JSON, as the
# NRC-14 scheduler will store it, so every test also proves a restart can resume.

from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import httpx
import pytest
from pydantic import SecretStr, ValidationError

from app.services.threads_api import HttpThreadsApi, ThreadsMediaType
from app.services.threads_publishing import (
    MAX_TRANSIENT_FAILURES,
    PublishStage,
    PublishStep,
    StepOutcome,
    ThreadsMedia,
    ThreadsPost,
    ThreadsPublisher,
    ThreadsPublishProgress,
    ThreadsPublishTarget,
    check_post,
    threads_text_length,
)
from tests.fake_threads import APP_ID, APP_SECRET, BASE, LONG_TOKEN, USER_ID, FakeThreads

START = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)
WRITES = {"create", "publish"}
TERMINAL = {
    StepOutcome.PUBLISHED,
    StepOutcome.FAILED,
    StepOutcome.UNKNOWN,
    StepOutcome.MEDIA_EXPIRED,
    StepOutcome.RETRY_LATER,
}


class Clock:
    def __init__(self) -> None:
        self.now = START

    def __call__(self) -> datetime:
        return self.now

    def move(self, by: timedelta) -> None:
        self.now += by


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def fake(clock: Clock) -> FakeThreads:
    return FakeThreads(now=clock)


@pytest.fixture
async def publisher(fake: FakeThreads, clock: Clock) -> AsyncIterator[ThreadsPublisher]:
    async with httpx.AsyncClient(transport=fake.transport(), timeout=5) as http:
        api = HttpThreadsApi(
            http, base_url=BASE, version="v1.0", app_id=APP_ID, app_secret=SecretStr(APP_SECRET)
        )
        yield ThreadsPublisher(api, clock=clock, jitter=lambda _: 0)


TARGET = ThreadsPublishTarget(
    tenant_id=uuid4(),
    account_id=uuid4(),
    threads_user_id=USER_ID,
    access_token=SecretStr(LONG_TOKEN),
)


def _media(n: int, kind: str = "IMAGE", expires: datetime | None = None) -> ThreadsMedia:
    ext = "jpg" if kind == "IMAGE" else "mp4"
    return ThreadsMedia.model_validate(
        {
            "kind": kind,
            "media_ref": f"asset-{n}:sha256-{n:04d}",
            "url": f"https://media.example.org/a/{n}.{ext}?X-Amz-Signature=sig{n}",
            "url_expires_at": expires,
            "alt_text": f"Synthetic picture {n}",
        }
    )


TEXT_POST = ThreadsPost(
    media_type=ThreadsMediaType.TEXT,
    text="Synthetic study now recruiting. Details: https://study.example.org/join",
    link_attachment="https://study.example.org/join",
    topic_tag="Research",
    made_with_ai=True,
)
IMAGE_POST = ThreadsPost(
    media_type=ThreadsMediaType.IMAGE, text="Synthetic image post", media=(_media(1),)
)
VIDEO_POST = ThreadsPost(
    media_type=ThreadsMediaType.VIDEO, text="Synthetic video", media=(_media(1, "VIDEO"),)
)
CAROUSEL_POST = ThreadsPost(
    media_type=ThreadsMediaType.CAROUSEL,
    text="Synthetic carousel",
    media=(_media(1), _media(2, "VIDEO"), _media(3)),
    made_with_ai=True,
)


async def _step(
    publisher: ThreadsPublisher, post: ThreadsPost, progress: ThreadsPublishProgress
) -> PublishStep:
    step = await publisher.advance(TARGET, post, progress)
    # Stored and read back between calls, like the scheduler does (restart-safe).
    stored = step.progress.model_dump(mode="json")
    return PublishStep(
        outcome=step.outcome,
        progress=ThreadsPublishProgress.model_validate(stored),
        retry_after=step.retry_after,
        error_code=step.error_code,
        details=step.details,
        reconnect_required=step.reconnect_required,
    )


async def _drive(
    publisher: ThreadsPublisher,
    fake: FakeThreads,
    clock: Clock,
    post: ThreadsPost,
    progress: ThreadsPublishProgress | None = None,
    *,
    stop: frozenset[StepOutcome] = frozenset(TERMINAL),
) -> PublishStep:
    # Run steps until one in `stop`, waiting retry_after between them; each step writes once.
    progress = progress or ThreadsPublishProgress()
    for _ in range(60):
        before = len(fake.calls)
        step = await _step(publisher, post, progress)
        writes = [op for op, _ in fake.calls[before:] if op in WRITES]
        assert len(writes) <= 1, writes
        if step.outcome in stop:
            return step
        progress = step.progress
        if step.retry_after is not None:
            clock.move(step.retry_after)
    raise AssertionError("publication did not settle")


@pytest.mark.parametrize(
    ("post", "published_type"),
    [
        (TEXT_POST, "TEXT_POST"),
        (IMAGE_POST, "IMAGE"),
        (VIDEO_POST, "VIDEO"),
        (CAROUSEL_POST, "CAROUSEL_ALBUM"),
    ],
    ids=["text", "image", "video", "carousel"],
)
async def test_every_enabled_format_publishes_with_a_confirmed_id_and_permalink(
    publisher: ThreadsPublisher,
    fake: FakeThreads,
    clock: Clock,
    post: ThreadsPost,
    published_type: str,
) -> None:
    step = await _drive(publisher, fake, clock, post)

    assert step.outcome is StepOutcome.PUBLISHED, step
    [live] = fake.published()
    assert live.media_type == published_type
    assert live.text == post.text  # never shortened or rewritten
    assert step.progress.media_id == live.id
    assert step.progress.permalink is not None
    assert step.progress.permalink.endswith(live.id[-6:])
    assert step.progress.stage is PublishStage.PUBLISHED


async def test_a_carousel_sends_each_item_then_the_parent_with_the_ai_label_only_on_it(
    publisher: ThreadsPublisher, fake: FakeThreads, clock: Clock
) -> None:
    step = await _drive(publisher, fake, clock, CAROUSEL_POST)

    forms = [container.form for container in fake.containers.values()]
    items, parent = forms[:3], forms[3]
    assert step.outcome is StepOutcome.PUBLISHED
    assert [f["media_type"] for f in items] == ["IMAGE", "VIDEO", "IMAGE"]
    assert all(f["is_carousel_item"] == "true" and "is_made_with_ai" not in f for f in items)
    assert items[1]["video_url"] == str(CAROUSEL_POST.media[1].url)
    assert items[0]["alt_text"] == "Synthetic picture 1"
    assert parent["media_type"] == "CAROUSEL"
    assert parent["is_made_with_ai"] == "true"
    assert parent["children"].split(",") == list(step.progress.item_container_ids)


async def test_a_text_post_sends_link_topic_and_ai_label_exactly_as_approved(
    publisher: ThreadsPublisher, fake: FakeThreads, clock: Clock
) -> None:
    await _drive(publisher, fake, clock, TEXT_POST)

    [form] = [container.form for container in fake.containers.values()]
    assert form == {
        "media_type": "TEXT",
        "text": TEXT_POST.text,
        "link_attachment": "https://study.example.org/join",
        "topic_tag": "Research",
        "is_made_with_ai": "true",
    }


async def test_a_duplicate_command_after_publishing_sends_nothing(
    publisher: ThreadsPublisher, fake: FakeThreads, clock: Clock
) -> None:
    done = await _drive(publisher, fake, clock, IMAGE_POST)
    calls = len(fake.calls)

    again = await _step(publisher, IMAGE_POST, done.progress)

    assert again.outcome is StepOutcome.PUBLISHED
    assert again.progress == done.progress
    assert len(fake.calls) == calls
    assert len(fake.published()) == 1


async def test_a_lost_publish_answer_is_reconciled_without_publishing_again(
    publisher: ThreadsPublisher, fake: FakeThreads, clock: Clock
) -> None:
    # Threads publishes, then the connection drops before the answer arrives.
    fake.fail("publish", ("apply", httpx.ReadTimeout("lost")))

    lost = await _drive(publisher, fake, clock, IMAGE_POST)
    resumed = await _drive(publisher, fake, clock, IMAGE_POST, lost.progress)

    assert lost.outcome is StepOutcome.UNKNOWN
    assert lost.error_code == "publish_unconfirmed"
    assert lost.progress.stage is PublishStage.RECONCILING
    assert resumed.outcome is StepOutcome.PUBLISHED
    [live] = fake.published()
    assert resumed.progress.media_id == live.id
    assert [op for op, _ in fake.calls].count("publish") == 1


async def test_a_publish_that_never_reached_threads_is_sent_once_after_the_status_check(
    publisher: ThreadsPublisher, fake: FakeThreads, clock: Clock
) -> None:
    fake.fail("publish", (502, {"error": {"message": "Bad gateway", "code": 2}}))

    lost = await _drive(publisher, fake, clock, IMAGE_POST)
    resumed = await _drive(publisher, fake, clock, IMAGE_POST, lost.progress)

    assert lost.outcome is StepOutcome.UNKNOWN
    assert resumed.outcome is StepOutcome.PUBLISHED
    assert len(fake.published()) == 1


async def test_a_worker_that_dies_inside_publish_resumes_from_the_stored_progress(
    publisher: ThreadsPublisher, fake: FakeThreads, clock: Clock
) -> None:
    # Stop right after the step that stores publish_requested, then publish "in a dead worker".
    progress = ThreadsPublishProgress()
    while not progress.publish_requested:
        step = await _step(publisher, IMAGE_POST, progress)
        progress = step.progress
        if step.retry_after:
            clock.move(step.retry_after)
    container = fake.containers[str(progress.container_id)]
    async with httpx.AsyncClient(transport=fake.transport()) as http:
        dead_worker = HttpThreadsApi(
            http, base_url=BASE, version="v1.0", app_id=APP_ID, app_secret=SecretStr(APP_SECRET)
        )
        await dead_worker.publish(SecretStr(LONG_TOKEN), USER_ID, str(progress.container_id))

    resumed = await _drive(publisher, fake, clock, IMAGE_POST, progress)

    assert container.status == "PUBLISHED"
    assert resumed.outcome is StepOutcome.PUBLISHED
    assert resumed.progress.media_id == container.media_id
    assert len(fake.published()) == 1


async def test_an_unconfirmable_publication_stays_unknown_and_is_never_resent(
    publisher: ThreadsPublisher, fake: FakeThreads, clock: Clock
) -> None:
    fake.fail("publish", ("apply", httpx.ReadTimeout("lost")))
    lost = await _drive(publisher, fake, clock, TEXT_POST)
    # The same text posted again by hand: two candidates, no way to tell which is ours.
    first = fake.published()[0]
    fake.posts["18999999999999999"] = first.__class__(
        id="18999999999999999",
        user_id=first.user_id,
        media_type=first.media_type,
        text=first.text,
        timestamp=first.timestamp,
    )

    step = await _step(publisher, TEXT_POST, lost.progress)
    again = await _step(publisher, TEXT_POST, step.progress)

    assert step.outcome is StepOutcome.UNKNOWN
    assert step.error_code == "needs_operator"
    assert step.details == {"candidates": 2}
    assert again.outcome is StepOutcome.UNKNOWN
    assert [op for op, _ in fake.calls].count("publish") == 1


async def test_throttling_waits_and_then_publishes(
    publisher: ThreadsPublisher, fake: FakeThreads, clock: Clock
) -> None:
    fake.fail("create", (429, {"error": {"message": "Application request limit", "code": 4}}))

    throttled = await _drive(publisher, fake, clock, TEXT_POST)
    resumed = await _drive(publisher, fake, clock, TEXT_POST, throttled.progress)

    assert throttled.outcome is StepOutcome.RETRY_LATER
    assert throttled.error_code == "throttled"
    assert throttled.retry_after == timedelta(minutes=15)
    assert resumed.outcome is StepOutcome.PUBLISHED


async def test_transient_failures_are_retried_a_bounded_number_of_times(
    publisher: ThreadsPublisher, fake: FakeThreads, clock: Clock
) -> None:
    fake.fail("create", *[httpx.ConnectError("down")] * (MAX_TRANSIENT_FAILURES + 1))
    progress = ThreadsPublishProgress()
    waits: list[timedelta] = []
    for _ in range(MAX_TRANSIENT_FAILURES):
        step = await _drive(publisher, fake, clock, TEXT_POST, progress)
        assert step.outcome is StepOutcome.RETRY_LATER
        assert step.retry_after is not None
        waits.append(step.retry_after)
        progress = step.progress

    final = await _drive(publisher, fake, clock, TEXT_POST, progress)

    assert waits == sorted(waits)  # exponential backoff
    assert waits[0] < waits[-1] <= timedelta(minutes=15)
    assert final.outcome is StepOutcome.FAILED
    assert final.error_code == "retries_exhausted"
    assert fake.published() == []


async def test_an_exhausted_daily_quota_creates_nothing_and_retries_later(
    publisher: ThreadsPublisher, fake: FakeThreads, clock: Clock
) -> None:
    fake.quota_usage = 250

    step = await _drive(publisher, fake, clock, TEXT_POST)

    assert step.outcome is StepOutcome.RETRY_LATER
    assert step.error_code == "quota_exhausted"
    assert step.details == {"usage": 250, "total": 250}
    assert fake.containers == {}


async def test_a_media_link_about_to_expire_is_never_sent(
    publisher: ThreadsPublisher, fake: FakeThreads, clock: Clock
) -> None:
    stale = IMAGE_POST.model_copy(
        update={"media": (_media(1, expires=START + timedelta(minutes=5)),)}
    )
    fresh = IMAGE_POST.model_copy(
        update={"media": (_media(1, expires=START + timedelta(minutes=15)),)}
    )

    expired = await _drive(publisher, fake, clock, stale)
    created_before_fresh_links = dict(fake.containers)
    resumed = await _drive(publisher, fake, clock, fresh, expired.progress)

    assert expired.outcome is StepOutcome.MEDIA_EXPIRED
    assert created_before_fresh_links == {}
    # Fresh links for the same approved media: same fingerprint, so it carries on.
    assert stale.fingerprint() == fresh.fingerprint()
    assert resumed.outcome is StepOutcome.PUBLISHED


async def test_a_video_threads_could_not_download_starts_again_with_fresh_links(
    publisher: ThreadsPublisher, fake: FakeThreads, clock: Clock
) -> None:
    fake.dead_urls.add(str(VIDEO_POST.media[0].url))

    expired = await _drive(publisher, fake, clock, VIDEO_POST)
    fake.dead_urls.clear()
    resumed = await _drive(publisher, fake, clock, VIDEO_POST, expired.progress)

    assert expired.outcome is StepOutcome.MEDIA_EXPIRED
    assert expired.error_code == "media_unavailable"
    assert expired.progress.container_id is None
    assert expired.progress.restarts == 1
    assert resumed.outcome is StepOutcome.PUBLISHED
    assert len(fake.published()) == 1


async def test_media_that_keeps_failing_to_download_fails_after_bounded_restarts(
    publisher: ThreadsPublisher, fake: FakeThreads, clock: Clock
) -> None:
    fake.dead_urls.add(str(VIDEO_POST.media[0].url))
    step = await _drive(publisher, fake, clock, VIDEO_POST)
    while step.outcome is StepOutcome.MEDIA_EXPIRED:
        step = await _drive(publisher, fake, clock, VIDEO_POST, step.progress)

    assert step.outcome is StepOutcome.FAILED
    assert step.error_code == "media_unavailable"


async def test_a_changed_post_cannot_continue_a_started_publication(
    publisher: ThreadsPublisher, fake: FakeThreads, clock: Clock
) -> None:
    started = await _step(publisher, IMAGE_POST, ThreadsPublishProgress())
    edited = IMAGE_POST.model_copy(update={"text": "Edited after approval"})

    step = await _step(publisher, edited, started.progress)

    assert step.outcome is StepOutcome.FAILED
    assert step.error_code == "content_changed"


@pytest.mark.parametrize(
    ("error", "code", "reconnect"),
    [
        ({"message": "Error validating access token", "code": 190}, "access_revoked", True),
        (
            {"message": "Application does not have permission", "code": 10},
            "permission_missing",
            True,
        ),
        ({"message": "Invalid parameter", "code": 100}, "threads_rejected", False),
    ],
    ids=["revoked", "scope-removed", "rejected"],
)
async def test_refusals_fail_without_publishing_and_say_whether_to_reconnect(
    publisher: ThreadsPublisher,
    fake: FakeThreads,
    clock: Clock,
    error: dict[str, object],
    code: str,
    reconnect: bool,
) -> None:
    fake.fail("create", (400, {"error": error}))

    step = await _drive(publisher, fake, clock, TEXT_POST)

    assert step.outcome is StepOutcome.FAILED
    assert step.error_code == code
    assert step.reconnect_required is reconnect
    assert fake.published() == []


async def test_a_lost_token_after_publish_was_requested_is_unknown_not_failed(
    publisher: ThreadsPublisher, fake: FakeThreads, clock: Clock
) -> None:
    progress = ThreadsPublishProgress()
    while not progress.publish_requested:
        step = await _step(publisher, TEXT_POST, progress)
        progress = step.progress
    fake.tokens[LONG_TOKEN].valid = False

    step = await _step(publisher, TEXT_POST, progress)

    assert step.outcome is StepOutcome.UNKNOWN
    assert step.reconnect_required is True


async def test_processing_that_never_finishes_times_out(
    publisher: ThreadsPublisher, fake: FakeThreads, clock: Clock
) -> None:
    fake.processing_polls = 1000

    step = await _drive(publisher, fake, clock, VIDEO_POST)

    assert step.outcome is StepOutcome.FAILED
    assert step.error_code == "processing_timeout"
    assert fake.published() == []


async def test_a_container_left_for_a_day_is_replaced_not_published(
    publisher: ThreadsPublisher, fake: FakeThreads, clock: Clock
) -> None:
    first = await _step(publisher, CAROUSEL_POST, ThreadsPublishProgress())
    clock.move(timedelta(hours=24))

    step = await _step(publisher, CAROUSEL_POST, first.progress)
    done = await _drive(publisher, fake, clock, CAROUSEL_POST, step.progress)

    assert step.outcome is StepOutcome.CONTINUE
    assert step.error_code == "container_expired"
    assert step.progress.item_container_ids == ()
    assert done.outcome is StepOutcome.PUBLISHED


async def test_a_post_breaking_a_threads_limit_is_refused_before_any_call(
    publisher: ThreadsPublisher, fake: FakeThreads
) -> None:
    long = ThreadsPost(media_type=ThreadsMediaType.TEXT, text="x" * 501)

    step = await _step(publisher, long, ThreadsPublishProgress())

    assert step.outcome is StepOutcome.FAILED
    assert step.details == {"problems": ["TEXT_TOO_LONG"]}
    assert fake.calls == []


@pytest.mark.parametrize(
    ("post", "problems"),
    [
        (ThreadsPost(media_type=ThreadsMediaType.TEXT, text="   "), ["TEXT_REQUIRED"]),
        (ThreadsPost(media_type=ThreadsMediaType.TEXT, text="x" * 500), []),
        # 498 letters and one emoji of 4 UTF-8 bytes: 502 as Threads counts.
        (
            ThreadsPost(media_type=ThreadsMediaType.TEXT, text="x" * 498 + "\U0001f600"),
            ["TEXT_TOO_LONG"],
        ),
        # Accented letters count once each.
        (ThreadsPost(media_type=ThreadsMediaType.TEXT, text="é" * 500), []),
        (
            ThreadsPost(
                media_type=ThreadsMediaType.TEXT,
                text=" ".join(f"https://e{n}.example.org" for n in range(6)),
            ),
            ["TOO_MANY_LINKS"],
        ),
        (
            ThreadsPost(
                media_type=ThreadsMediaType.TEXT,
                text="See https://e.example.org/a",
                link_attachment="https://e.example.org/a",
            ),
            [],
        ),
        (
            ThreadsPost(
                media_type=ThreadsMediaType.IMAGE,
                media=(_media(1),),
                link_attachment="https://e.example.org",
            ),
            ["LINK_ATTACHMENT_TEXT_ONLY"],
        ),
        (
            ThreadsPost(media_type=ThreadsMediaType.TEXT, text="hi", topic_tag="a.b"),
            ["TOPIC_TAG_INVALID"],
        ),
        (ThreadsPost(media_type=ThreadsMediaType.CAROUSEL, media=(_media(1),)), ["MEDIA_COUNT"]),
        (ThreadsPost(media_type=ThreadsMediaType.IMAGE, media=()), ["MEDIA_COUNT"]),
        (ThreadsPost(media_type=ThreadsMediaType.VIDEO, media=(_media(1),)), ["MEDIA_KIND"]),
        (
            ThreadsPost(media_type=ThreadsMediaType.TEXT, text="hi", media=(_media(1),)),
            ["MEDIA_COUNT"],
        ),
    ],
    ids=[
        "blank-text",
        "500-chars",
        "emoji-bytes",
        "accents",
        "six-links",
        "attachment-same-link",
        "attachment-on-image",
        "topic-tag-dot",
        "carousel-of-one",
        "image-without-media",
        "video-with-image",
        "text-with-media",
    ],
)
def test_check_post_reports_threads_limits(post: ThreadsPost, problems: list[str]) -> None:
    assert check_post(post) == problems


def test_a_carousel_allows_two_to_twenty_items() -> None:
    ok = ThreadsPost(
        media_type=ThreadsMediaType.CAROUSEL, media=tuple(_media(n) for n in range(20))
    )

    assert check_post(ok) == []
    with pytest.raises(ValidationError):
        ThreadsPost(media_type=ThreadsMediaType.CAROUSEL, media=tuple(_media(n) for n in range(21)))


def test_media_must_be_https_and_expiry_is_checked_against_now() -> None:
    plain = ThreadsMedia.model_validate(
        {"kind": "IMAGE", "media_ref": "asset-1", "url": "http://media.example.org/1.jpg"}
    )
    post = ThreadsPost(media_type=ThreadsMediaType.IMAGE, media=(plain,))
    soon = ThreadsPost(
        media_type=ThreadsMediaType.IMAGE, media=(_media(1, expires=START + timedelta(minutes=9)),)
    )

    assert check_post(post) == ["MEDIA_URL_NOT_HTTPS"]
    assert check_post(soon, now=START) == ["MEDIA_URL_EXPIRING"]


def test_text_length_counts_emoji_as_utf8_bytes() -> None:
    assert threads_text_length("abc") == 3
    assert threads_text_length("\U0001f44d") == 4
    assert threads_text_length("\U0001f44d\U0001f3fd") == 8  # with a skin tone modifier
    assert threads_text_length("ñ") == 1


def test_the_fingerprint_ignores_links_but_not_content_or_labels() -> None:
    relinked = CAROUSEL_POST.model_copy(
        update={
            "media": tuple(
                ThreadsMedia.model_validate(
                    {**item.model_dump(), "url": f"https://other.example.org/{n}"}
                )
                for n, item in enumerate(CAROUSEL_POST.media)
            )
        }
    )
    unlabelled = CAROUSEL_POST.model_copy(update={"made_with_ai": False})

    assert relinked.fingerprint() == CAROUSEL_POST.fingerprint()
    assert unlabelled.fingerprint() != CAROUSEL_POST.fingerprint()


async def test_status_lookup_returns_the_published_post(
    publisher: ThreadsPublisher, fake: FakeThreads, clock: Clock
) -> None:
    done = await _drive(publisher, fake, clock, TEXT_POST)
    assert done.progress.media_id is not None

    info = await publisher.lookup(TARGET, done.progress.media_id)

    assert info.id == done.progress.media_id
    assert info.media_type == "TEXT_POST"
    assert info.timestamp == done.progress.published_at
