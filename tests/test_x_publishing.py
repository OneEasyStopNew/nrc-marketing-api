# The X publish client (NRC-71) against the simulated X API in tests/fake_x.py. Nothing here
# reaches the real X API. Each step's progress goes through JSON, as the NRC-14 scheduler stores
# it, so every test also proves a restart can resume.

import hashlib
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import httpx
import pytest
from pydantic import SecretStr

from app.services.x_api import HttpXApi, XApiError
from app.services.x_publishing import (
    MAX_TRANSIENT_FAILURES,
    MediaUnavailableError,
    PublishStage,
    PublishStep,
    StepOutcome,
    XImage,
    XPost,
    XPublisher,
    XPublishProgress,
    XPublishTarget,
    check_post,
    comparable_text,
    x_text_length,
)
from tests.fake_x import BASE, CLIENT_ID, CLIENT_SECRET, USER_ID, FakeX

START = datetime(2026, 12, 10, 9, 0, tzinfo=UTC)
TERMINAL = {
    StepOutcome.PUBLISHED,
    StepOutcome.FAILED,
    StepOutcome.UNKNOWN,
    StepOutcome.RETRY_LATER,
    StepOutcome.MEDIA_UNAVAILABLE,
}
PNG = b"\x89PNG\r\n\x1a\n" + b"synthetic-image" * 100
TEXT = "Join the Synthetic Sleep Study & help us learn more about rest."


class Clock:
    def __init__(self) -> None:
        self.now = START

    def __call__(self) -> datetime:
        return self.now

    def move(self, by: timedelta) -> None:
        self.now += by


class Bytes:
    def __init__(self, data: bytes, *, fail: bool = False) -> None:
        self.data = data
        self.fail = fail
        self.reads = 0

    async def read(self) -> bytes:
        self.reads += 1
        if self.fail:
            raise MediaUnavailableError
        return self.data


class Marks:
    # The scheduler's durable store: what mark() committed, in order.
    def __init__(self, *, fail: bool = False) -> None:
        self.stored: list[XPublishProgress] = []
        self.fail = fail

    async def __call__(self, progress: XPublishProgress) -> None:
        if self.fail:
            raise RuntimeError("the commit failed")
        self.stored.append(XPublishProgress.model_validate_json(progress.model_dump_json()))


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def fake(clock: Clock) -> FakeX:
    return FakeX(now=clock)


@pytest.fixture
async def publisher(fake: FakeX, clock: Clock) -> AsyncIterator[XPublisher]:
    async with httpx.AsyncClient(transport=fake.transport(), timeout=5) as http:
        api = HttpXApi(
            http, api_base_url=BASE, client_id=CLIENT_ID, client_secret=SecretStr(CLIENT_SECRET)
        )
        yield XPublisher(api, clock=clock, jitter=lambda _: 0)


@pytest.fixture
def target(fake: FakeX) -> XPublishTarget:
    access = "x-access-SECRET-publish"
    fake.access_tokens[access] = USER_ID
    return XPublishTarget(
        tenant_id=uuid4(), account_id=uuid4(), x_user_id=USER_ID, access_token=SecretStr(access)
    )


def _image(data: bytes = PNG) -> XImage:
    return XImage(
        media_ref="asset-1",
        mime_type="image/png",
        size_bytes=len(data),
        sha256=hashlib.sha256(data).hexdigest(),
    )


async def _run(
    publisher: XPublisher,
    target: XPublishTarget,
    post: XPost,
    progress: XPublishProgress | None = None,
    *,
    image: Bytes | None = None,
    marks: Marks | None = None,
) -> PublishStep:
    progress = progress or XPublishProgress()
    marks = marks or Marks()
    for _ in range(10):
        step = await publisher.advance(target, post, progress, image=image, mark=marks)
        # Stored and read back as the scheduler would.
        progress = XPublishProgress.model_validate_json(step.progress.model_dump_json())
        if step.outcome in TERMINAL:
            return step
    raise AssertionError("the publication did not settle")


async def test_an_approved_text_post_publishes_once_with_its_post_id(
    publisher: XPublisher, target: XPublishTarget, fake: FakeX
) -> None:
    marks = Marks()

    step = await _run(publisher, target, XPost(text=TEXT), marks=marks)

    assert step.outcome is StepOutcome.PUBLISHED
    assert step.progress.post_id in fake.posts
    assert fake.posts[step.progress.post_id or ""].text == TEXT
    assert fake.calls == ["post"]
    # The mark was stored before the post was sent.
    assert [m.post_requested for m in marks.stored] == [True]
    assert marks.stored[0].post_id is None


async def test_an_approved_text_and_image_post_uploads_the_image_then_posts(
    publisher: XPublisher, target: XPublishTarget, fake: FakeX
) -> None:
    source = Bytes(PNG)

    step = await _run(publisher, target, XPost(text=TEXT, image=_image()), image=source)

    assert step.outcome is StepOutcome.PUBLISHED
    post = fake.posts[step.progress.post_id or ""]
    assert post.media_ids == (step.progress.media_id,)
    assert PNG in fake.media[post.media_ids[0]]
    assert fake.calls == ["upload", "post"]
    assert source.reads == 1


async def test_a_published_progress_sends_nothing_again(
    publisher: XPublisher, target: XPublishTarget, fake: FakeX
) -> None:
    done = await _run(publisher, target, XPost(text=TEXT))
    calls = len(fake.calls)

    again = await _run(publisher, target, XPost(text=TEXT), done.progress)

    assert again.outcome is StepOutcome.PUBLISHED
    assert again.progress.post_id == done.progress.post_id
    assert len(fake.calls) == calls


@pytest.mark.parametrize(
    ("text", "length"),
    [
        ("a" * 280, 280),
        ("é" * 280, 280),
        ("睡" * 140, 280),
        ("Read more https://example.org/a/very/long/path/that/is/long", 10 + 23),
        ("😀", 2),
    ],
    ids=["ascii", "latin", "cjk", "link", "emoji"],
)
def test_text_is_counted_the_way_x_counts_it(text: str, length: int) -> None:
    assert x_text_length(text) == length


@pytest.mark.parametrize(
    ("post", "problems"),
    [
        (XPost(text="a" * 281), ["TEXT_TOO_LONG"]),
        (XPost(text="睡" * 141), ["TEXT_TOO_LONG"]),
        (XPost(text="   "), ["TEXT_REQUIRED"]),
        (XPost(text="ok", image=_image(b"x" * (5 * 1024 * 1024 + 1))), ["IMAGE_TOO_LARGE"]),
    ],
    ids=["over-280", "cjk-over-280", "blank", "image-over-5mb"],
)
async def test_a_post_x_would_refuse_is_refused_before_anything_is_sent(
    publisher: XPublisher,
    target: XPublishTarget,
    fake: FakeX,
    post: XPost,
    problems: list[str],
) -> None:
    step = await _run(publisher, target, post, image=Bytes(PNG))

    assert check_post(post) == problems
    assert (step.outcome, step.error_code) == (StepOutcome.FAILED, "post_not_allowed")
    assert step.details == {"problems": problems}
    assert fake.calls == []


async def test_a_timeout_after_sending_is_unknown_and_reconciled_without_posting_again(
    publisher: XPublisher, target: XPublishTarget, fake: FakeX, clock: Clock
) -> None:
    post = XPost(text=TEXT, image=_image())
    fake.fail("post", ("apply", httpx.ReadTimeout("lost")))

    first = await _run(publisher, target, post, image=Bytes(PNG))
    clock.move(timedelta(minutes=5))
    second = await _run(publisher, target, post, first.progress, image=Bytes(PNG))

    assert (first.outcome, first.error_code) == (StepOutcome.UNKNOWN, "publish_unconfirmed")
    assert first.progress.stage is PublishStage.RECONCILING
    assert second.outcome is StepOutcome.PUBLISHED
    assert second.progress.post_id in fake.posts
    assert fake.calls.count("post") == 1
    assert len(fake.posts) == 1


async def test_a_post_that_never_arrived_stays_unknown_for_an_operator(
    publisher: XPublisher, target: XPublishTarget, fake: FakeX, clock: Clock
) -> None:
    fake.fail("post", httpx.ReadTimeout("lost before X created it"))

    first = await _run(publisher, target, XPost(text=TEXT))
    clock.move(timedelta(minutes=5))
    second = await _run(publisher, target, XPost(text=TEXT), first.progress)
    third = await _run(publisher, target, XPost(text=TEXT), second.progress)

    assert first.outcome is StepOutcome.UNKNOWN
    assert (second.outcome, second.error_code) == (StepOutcome.UNKNOWN, "needs_operator")
    assert second.details == {"candidates": 0}
    assert third.outcome is StepOutcome.UNKNOWN
    # Never sent again, however often the scheduler comes back.
    assert fake.calls.count("post") == 1
    assert fake.posts == {}


async def test_an_x_server_error_on_the_post_is_unknown_not_failed(
    publisher: XPublisher, target: XPublishTarget, fake: FakeX
) -> None:
    fake.fail("post", (503, {"title": "Service Unavailable", "status": 503}))

    step = await _run(publisher, target, XPost(text=TEXT))

    assert step.outcome is StepOutcome.UNKNOWN
    assert step.progress.post_requested is True


async def test_a_worker_that_died_after_the_mark_reconciles_instead_of_posting(
    publisher: XPublisher, target: XPublishTarget, fake: FakeX
) -> None:
    # What the scheduler holds after a crash inside POST /2/tweets: the mark, no post id.
    marks = Marks()
    fake.fail("post", ("apply", httpx.RemoteProtocolError("worker died")))
    await _run(publisher, target, XPost(text=TEXT), marks=marks)
    stored = marks.stored[-1]

    step = await _run(publisher, target, XPost(text=TEXT), stored)

    assert step.outcome is StepOutcome.PUBLISHED
    assert fake.calls.count("post") == 1


async def test_nothing_is_sent_when_the_mark_cannot_be_stored(
    publisher: XPublisher, target: XPublishTarget, fake: FakeX
) -> None:
    with pytest.raises(RuntimeError, match="commit failed"):
        await _run(publisher, target, XPost(text=TEXT), marks=Marks(fail=True))

    assert fake.calls == []


@pytest.mark.parametrize(
    ("answer", "code", "reconnect"),
    [
        ((401, {"title": "Unauthorized", "status": 401}), "access_revoked", True),
        (
            (403, {"title": "Forbidden", "detail": "Missing tweet.write"}),
            "permission_missing",
            True,
        ),
        ((400, {"title": "Invalid Request", "detail": "Bad text"}), "x_rejected", False),
    ],
    ids=["token-refused", "forbidden", "invalid"],
)
async def test_a_clear_refusal_fails_without_a_post(
    publisher: XPublisher,
    target: XPublishTarget,
    fake: FakeX,
    answer: tuple[int, dict[str, object]],
    code: str,
    reconnect: bool,
) -> None:
    fake.fail("post", answer)

    step = await _run(publisher, target, XPost(text=TEXT))

    assert (step.outcome, step.error_code) == (StepOutcome.FAILED, code)
    assert step.reconnect_required is reconnect
    assert step.progress.post_requested is False
    assert fake.posts == {}


async def test_x_refusing_duplicate_text_fails_with_its_own_code(
    publisher: XPublisher, target: XPublishTarget, fake: FakeX
) -> None:
    await _run(publisher, target, XPost(text=TEXT))

    step = await _run(publisher, target, XPost(text=TEXT))

    assert (step.outcome, step.error_code) == (StepOutcome.FAILED, "duplicate_content")
    assert len(fake.posts) == 1


async def test_throttling_retries_later_and_then_publishes(
    publisher: XPublisher, target: XPublishTarget, fake: FakeX
) -> None:
    fake.fail("post", (429, {"title": "Too Many Requests", "status": 429}))

    first = await _run(publisher, target, XPost(text=TEXT))
    second = await _run(publisher, target, XPost(text=TEXT), first.progress)

    assert (first.outcome, first.error_code) == (StepOutcome.RETRY_LATER, "throttled")
    assert first.retry_after == timedelta(minutes=15)
    assert second.outcome is StepOutcome.PUBLISHED
    assert len(fake.posts) == 1


async def test_upload_failures_are_retried_a_bounded_number_of_times(
    publisher: XPublisher, target: XPublishTarget, fake: FakeX
) -> None:
    post = XPost(text=TEXT, image=_image())
    fake.fail("upload", *[httpx.ConnectError("down")] * (MAX_TRANSIENT_FAILURES + 1))
    progress = XPublishProgress()
    outcomes = []
    for _ in range(MAX_TRANSIENT_FAILURES + 1):
        step = await _run(publisher, target, post, progress, image=Bytes(PNG))
        outcomes.append(step.outcome)
        progress = step.progress

    assert outcomes[:-1] == [StepOutcome.RETRY_LATER] * MAX_TRANSIENT_FAILURES
    assert (outcomes[-1], progress.error_code) == (StepOutcome.FAILED, "retries_exhausted")
    assert fake.posts == {}


async def test_an_image_that_is_not_the_approved_one_is_never_posted(
    publisher: XPublisher, target: XPublishTarget, fake: FakeX
) -> None:
    step = await _run(
        publisher, target, XPost(text=TEXT, image=_image()), image=Bytes(PNG + b"tampered")
    )

    assert (step.outcome, step.error_code) == (StepOutcome.FAILED, "media_changed")
    assert fake.calls == []


async def test_an_unreadable_image_waits_without_sending(
    publisher: XPublisher, target: XPublishTarget, fake: FakeX
) -> None:
    step = await _run(
        publisher, target, XPost(text=TEXT, image=_image()), image=Bytes(PNG, fail=True)
    )

    assert step.outcome is StepOutcome.MEDIA_UNAVAILABLE
    assert fake.calls == []


async def test_an_image_uploaded_too_long_ago_is_uploaded_again(
    publisher: XPublisher, target: XPublishTarget, fake: FakeX, clock: Clock
) -> None:
    post = XPost(text=TEXT, image=_image())
    uploaded = await publisher.advance(
        target, post, XPublishProgress(), image=Bytes(PNG), mark=Marks()
    )
    clock.move(timedelta(hours=24))

    step = await _run(publisher, target, post, uploaded.progress, image=Bytes(PNG))

    assert step.outcome is StepOutcome.PUBLISHED
    assert fake.calls == ["upload", "upload", "post"]
    assert fake.posts[step.progress.post_id or ""].media_ids == (step.progress.media_id,)
    assert step.progress.media_id != uploaded.progress.media_id


async def test_a_progress_for_other_content_is_refused(
    publisher: XPublisher, target: XPublishTarget, fake: FakeX
) -> None:
    started = XPublishProgress(content_fingerprint=XPost(text="Another text").fingerprint())

    step = await _run(publisher, target, XPost(text=TEXT), started)

    assert (step.outcome, step.error_code) == (StepOutcome.FAILED, "content_changed")
    assert fake.calls == []


async def test_lookup_reads_the_post_and_reports_a_deleted_one_as_none(
    publisher: XPublisher, target: XPublishTarget, fake: FakeX
) -> None:
    done = await _run(publisher, target, XPost(text=TEXT))

    found = await publisher.lookup(target, done.progress.post_id or "")
    gone = await publisher.lookup(target, "1")

    assert found is not None
    assert comparable_text(found.text) == comparable_text(TEXT)
    assert gone is None


def test_reconcile_compares_text_the_way_x_returns_it() -> None:
    shown = "Join the Synthetic Sleep Study &amp; help  us https://t.co/AbC learn https://t.co/Zz9"

    assert comparable_text(shown) == comparable_text(
        "Join the Synthetic Sleep Study & help us https://example.org learn"
    )


async def test_errors_never_carry_a_token(fake: FakeX) -> None:
    async with httpx.AsyncClient(transport=fake.transport(), timeout=5) as http:
        api = HttpXApi(
            http, api_base_url=BASE, client_id=CLIENT_ID, client_secret=SecretStr(CLIENT_SECRET)
        )
        fake.fail("token", httpx.ReadTimeout("https://api.x.com/2/oauth2/token?token=SECRET"))
        with pytest.raises(XApiError) as lost:
            await api.refresh(SecretStr("x-refresh-SECRET-zzz"))
        with pytest.raises(XApiError) as refused:
            await api.refresh(SecretStr("x-refresh-SECRET-zzz"))
        with pytest.raises(ValueError, match="digits only"):
            await api.get_post(SecretStr("x-access-SECRET"), "../users/me")

    assert lost.value.ambiguous is True
    assert "SECRET" not in str(lost.value)
    assert (refused.value.status, refused.value.token_invalid) == (400, True)
    assert "SECRET" not in str(refused.value)
