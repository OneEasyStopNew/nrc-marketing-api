# The LinkedIn publish client (NRC-36) driven step by step, as the scheduler (NRC-14) will.
# LinkedIn is simulated (tests/linkedin_fake.py); no real LinkedIn call is made.

import base64
import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from pydantic import SecretStr

from app.schemas.channel_capabilities import ContentType
from app.services.linkedin_api import (
    HttpLinkedInApi,
    LinkedInError,
    MediaUpload,
    UploadExpiredError,
)
from app.services.linkedin_publishing import (
    ARM_WINDOW,
    MAX_TRANSIENT_FAILURES,
    LinkedInMedia,
    LinkedInMediaKind,
    LinkedInPost,
    LinkedInPublisher,
    LinkedInPublishProgress,
    LinkedInPublishTarget,
    PublishStage,
    PublishStep,
    StepOutcome,
    check_post,
    escape_commentary,
    plain_commentary,
)
from tests.linkedin_fake import ACCESS_1, ORG_ADMIN, PART, SECRETS, FakeLinkedIn

PAGE = f"urn:li:organization:{ORG_ADMIN}"
PERSON = "urn:li:person:abCdEf12"
PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNkYAAAAAYAAjCB0C8AAAAASUVORK5CYII="
)


class Clock:
    def __init__(self) -> None:
        self.now = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, delta: timedelta) -> None:
        self.now += delta


class Files:
    """The approved media bytes, as the scheduler's MediaReader would read them from storage."""

    def __init__(self) -> None:
        self.data: dict[str, bytes] = {}
        self.reads: list[tuple[str, int, int]] = []

    async def read(self, media: LinkedInMedia, first_byte: int, last_byte: int) -> bytes:
        self.reads.append((media.media_ref, first_byte, last_byte))
        return self.data[media.media_ref][first_byte : last_byte + 1]


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def fake(clock: Clock) -> FakeLinkedIn:
    return FakeLinkedIn(clock=clock)


@pytest.fixture
async def api(fake: FakeLinkedIn) -> AsyncIterator[HttpLinkedInApi]:
    async with fake.client() as http:
        yield fake.api(http)


@pytest.fixture
def files() -> Files:
    return Files()


@pytest.fixture
def publisher(api: HttpLinkedInApi, files: Files, clock: Clock) -> LinkedInPublisher:
    return LinkedInPublisher(api, files, clock=clock, jitter=lambda _: 0)


def _target(author: str = PAGE) -> LinkedInPublishTarget:
    return LinkedInPublishTarget(
        tenant_id=uuid4(),
        account_id=uuid4(),
        author_urn=author,
        access_token=SecretStr(ACCESS_1),
        readable=author.startswith("urn:li:organization:"),
    )


def _image(files: Files, ref: str, *, alt: str | None = None) -> LinkedInMedia:
    files.data[ref] = PNG
    return LinkedInMedia(
        kind=LinkedInMediaKind.IMAGE,
        media_ref=ref,
        mime_type="image/png",
        size_bytes=len(PNG),
        width=1,
        height=1,
        alt_text=alt,
    )


def _stored(progress: LinkedInPublishProgress) -> LinkedInPublishProgress:
    # What the scheduler does between calls: store as JSON, load it back.
    return LinkedInPublishProgress.model_validate(json.loads(progress.model_dump_json()))


async def _run(
    publisher: LinkedInPublisher,
    target: LinkedInPublishTarget,
    post: LinkedInPost,
    clock: Clock,
    progress: LinkedInPublishProgress | None = None,
    *,
    until: frozenset[StepOutcome] = frozenset(
        {StepOutcome.PUBLISHED, StepOutcome.FAILED, StepOutcome.UNKNOWN}
    ),
) -> tuple[PublishStep, list[StepOutcome]]:
    progress = progress or LinkedInPublishProgress()
    seen: list[StepOutcome] = []
    for _ in range(100):
        step = await publisher.advance(target, post, progress)
        seen.append(step.outcome)
        progress = _stored(step.progress)
        if step.outcome in until:
            return step, seen
        if step.retry_after is not None:
            clock.advance(step.retry_after)
    raise AssertionError(f"no end after 100 steps: {seen}")


async def test_a_text_post_is_escaped_and_published_once(
    publisher: LinkedInPublisher, fake: FakeLinkedIn, clock: Clock
) -> None:
    post = LinkedInPost(
        content_type=ContentType.TEXT,
        text="Trial update (phase 2) for @clinics: see https://example.org/t #coding",
    )

    step, seen = await _run(publisher, _target(), post, clock)
    again = await publisher.advance(_target(), post, step.progress)

    assert step.outcome is StepOutcome.PUBLISHED
    assert step.progress.post_urn == fake.posts[0].urn
    assert seen == [StepOutcome.CONTINUE, StepOutcome.CONTINUE, StepOutcome.PUBLISHED]
    body = fake.posts[0].body
    assert body["author"] == PAGE
    assert body["commentary"] == (
        "Trial update \\(phase 2\\) for \\@clinics: see https://example.org/t #coding"
    )
    assert (body["visibility"], body["lifecycleState"]) == ("PUBLIC", "PUBLISHED")
    # A duplicate command after success sends nothing.
    assert again.outcome is StepOutcome.PUBLISHED
    assert len(fake.posts) == 1


async def test_an_image_is_uploaded_stored_and_posted_once_available(
    publisher: LinkedInPublisher, fake: FakeLinkedIn, files: Files, clock: Clock
) -> None:
    fake.processing_reads = 2
    post = LinkedInPost(
        content_type=ContentType.IMAGE,
        text="New results",
        media=(_image(files, "asset-1:sha", alt="Chart of enrolment"),),
    )
    target = _target()
    progress = LinkedInPublishProgress()

    first = await publisher.advance(target, post, progress)
    step, seen = await _run(publisher, target, post, clock, _stored(first.progress))

    # The image URN is in the progress before any byte is sent.
    assert first.progress.media[0].urn == "urn:li:image:C4E10AQImg1"
    assert not first.progress.media[0].uploaded
    assert files.reads == [("asset-1:sha", 0, len(PNG) - 1)]
    assert fake.assets["urn:li:image:C4E10AQImg1"].data == PNG
    assert StepOutcome.WAIT in seen
    assert step.outcome is StepOutcome.PUBLISHED
    assert fake.posts[0].body["content"] == {
        "media": {"id": "urn:li:image:C4E10AQImg1", "altText": "Chart of enrolment"}
    }
    # Each call made at most one LinkedIn write.
    assert len(fake.writes()) == 3


async def test_a_multi_image_post_keeps_the_approved_order(
    publisher: LinkedInPublisher, fake: FakeLinkedIn, files: Files, clock: Clock
) -> None:
    post = LinkedInPost(
        content_type=ContentType.MULTI_IMAGE,
        text="Three sites",
        media=tuple(_image(files, f"asset-{n}") for n in range(3)),
    )

    step, _ = await _run(publisher, _target(), post, clock)

    assert step.outcome is StepOutcome.PUBLISHED
    assert fake.posts[0].body["content"] == {
        "multiImage": {"images": [{"id": f"urn:li:image:C4E10AQImg{n}"} for n in (1, 2, 3)]}
    }


async def test_a_video_is_sent_in_parts_and_finalized_before_posting(
    api: HttpLinkedInApi, fake: FakeLinkedIn, files: Files, clock: Clock
) -> None:
    # Video is built in the client but not enabled in the registry (no video media yet), so
    # the step machine refuses it; the upload path itself is exercised here.
    data = bytes(range(256)) * ((2 * PART + 1000) // 256 + 1)
    target = _target()
    upload = await api.initialize_video_upload(target.access_token, PAGE, len(data))
    part_ids = [
        await api.upload_video_part(part, data[part.first_byte : part.last_byte + 1])
        for part in upload.parts
    ]
    await api.finalize_video_upload(target.access_token, upload, part_ids)
    state = await api.media_state(target.access_token, upload.urn)
    refused = check_post(
        LinkedInPost(
            content_type=ContentType.VIDEO,
            media=(
                LinkedInMedia(
                    kind=LinkedInMediaKind.VIDEO,
                    media_ref="video-1",
                    mime_type="video/mp4",
                    size_bytes=len(data),
                ),
            ),
        )
    )

    assert [(p.first_byte, p.last_byte) for p in upload.parts] == [
        (0, PART - 1),
        (PART, 2 * PART - 1),
        (2 * PART, len(data) - 1),
    ]
    assert fake.assets[upload.urn].data == data
    assert state.status == "AVAILABLE"
    assert refused == ["CONTENT_TYPE_NOT_BUILT"]
    # Video part uploads carry no token (LinkedIn's instructions), versioned calls carry the header.
    parts = [r for r in fake.requests if "/part/" in r.url.path]
    assert parts
    assert all("authorization" not in r.headers for r in parts)


async def test_a_lost_answer_is_reconciled_never_sent_twice(
    publisher: LinkedInPublisher, fake: FakeLinkedIn, clock: Clock
) -> None:
    fake.post_faults = ["timeout_after_create"]
    post = LinkedInPost(content_type=ContentType.TEXT, text="Enrolment is open #coding")

    unknown, _ = await _run(publisher, _target(), post, clock)
    clock.advance(unknown.retry_after or timedelta())
    resolved = await publisher.advance(_target(), post, _stored(unknown.progress))

    assert unknown.outcome is StepOutcome.UNKNOWN
    assert unknown.error_code == "submit_unconfirmed"
    assert resolved.outcome is StepOutcome.PUBLISHED
    assert resolved.progress.post_urn == fake.posts[0].urn
    assert len(fake.posts) == 1


async def test_a_worker_that_died_inside_the_post_call_reconciles_first(
    publisher: LinkedInPublisher, fake: FakeLinkedIn, clock: Clock
) -> None:
    post = LinkedInPost(content_type=ContentType.TEXT, text="Site visit (week 4)")
    armed, _ = await _run(
        publisher, _target(), post, clock, until=frozenset({StepOutcome.CONTINUE})
    )
    armed, _ = await _run(
        publisher, _target(), post, clock, armed.progress, until=frozenset({StepOutcome.CONTINUE})
    )
    assert armed.progress.submit_requested_at is not None
    # The call was made, then the worker died before storing the answer.
    await publisher.advance(_target(), post, armed.progress)
    clock.advance(ARM_WINDOW + timedelta(seconds=1))

    resumed = await publisher.advance(_target(), post, armed.progress)

    assert resumed.outcome is StepOutcome.PUBLISHED
    assert len(fake.posts) == 1
    assert resumed.progress.post_urn == fake.posts[0].urn


async def test_an_interrupted_submit_that_never_reached_linkedin_is_sent_once(
    publisher: LinkedInPublisher, fake: FakeLinkedIn, clock: Clock
) -> None:
    post = LinkedInPost(content_type=ContentType.TEXT, text="Only once")
    step = await publisher.advance(_target(), post, LinkedInPublishProgress())
    step = await publisher.advance(_target(), post, step.progress)
    assert step.progress.submit_requested_at is not None
    clock.advance(ARM_WINDOW * 2)  # resumed late: LinkedIn has no such post

    resumed = await publisher.advance(_target(), post, step.progress)

    assert resumed.outcome is StepOutcome.PUBLISHED
    assert len(fake.posts) == 1


async def test_an_unclear_member_post_waits_for_an_operator(
    publisher: LinkedInPublisher, fake: FakeLinkedIn, clock: Clock
) -> None:
    fake.post_faults = ["500_after_create"]
    post = LinkedInPost(content_type=ContentType.TEXT, text="From my profile")

    unknown, _ = await _run(publisher, _target(PERSON), post, clock)
    again = await publisher.advance(_target(PERSON), post, _stored(unknown.progress))

    assert unknown.outcome is StepOutcome.UNKNOWN
    assert again.outcome is StepOutcome.UNKNOWN
    assert again.error_code == "needs_operator"
    assert len(fake.posts) == 1


async def test_member_images_are_posted_after_a_settling_delay(
    publisher: LinkedInPublisher, fake: FakeLinkedIn, files: Files, clock: Clock
) -> None:
    # Member tokens cannot read images back (403): the client waits, then posts.
    post = LinkedInPost(
        content_type=ContentType.IMAGE, text="Profile post", media=(_image(files, "m-1"),)
    )

    step, seen = await _run(publisher, _target(PERSON), post, clock)

    assert step.outcome is StepOutcome.PUBLISHED
    assert seen.count(StepOutcome.WAIT) >= 2
    assert fake.assets["urn:li:image:C4E10AQImg1"].owner == PERSON


async def test_a_page_that_may_not_read_its_images_fails_before_posting(
    publisher: LinkedInPublisher, fake: FakeLinkedIn, files: Files, clock: Clock
) -> None:
    fake.asset_reads_forbidden = True
    post = LinkedInPost(content_type=ContentType.IMAGE, text="x", media=(_image(files, "a"),))

    step, _ = await _run(publisher, _target(), post, clock)

    assert (step.outcome, step.error_code) == (StepOutcome.FAILED, "permission_missing")
    assert step.reconnect_required is True
    assert fake.posts == []


async def test_throttling_and_refusals_have_bounded_outcomes(
    publisher: LinkedInPublisher, fake: FakeLinkedIn, clock: Clock
) -> None:
    post = LinkedInPost(content_type=ContentType.TEXT, text="Throttled")
    fake.post_faults = ["429", "connect_error"]

    retried, seen = await _run(publisher, _target(), post, clock)
    fake.post_faults = ["429"] * (MAX_TRANSIENT_FAILURES + 1)
    exhausted, _ = await _run(
        publisher, _target(), post.model_copy(update={"text": "Again"}), clock
    )
    fake.post_faults = ["403"]
    denied, _ = await _run(publisher, _target(), post.model_copy(update={"text": "Denied"}), clock)

    assert seen.count(StepOutcome.RETRY_LATER) == 2
    assert retried.outcome is StepOutcome.PUBLISHED
    assert (exhausted.outcome, exhausted.error_code) == (StepOutcome.FAILED, "retries_exhausted")
    assert (denied.outcome, denied.error_code) == (StepOutcome.FAILED, "permission_missing")
    assert denied.reconnect_required is True
    assert [p.commentary for p in fake.posts] == ["Throttled"]


async def test_an_expired_upload_link_starts_that_upload_again(
    publisher: LinkedInPublisher, fake: FakeLinkedIn, files: Files, clock: Clock
) -> None:
    fake.upload_faults = ["expired"]
    post = LinkedInPost(content_type=ContentType.IMAGE, text="x", media=(_image(files, "a"),))

    step, _ = await _run(publisher, _target(), post, clock)

    assert step.outcome is StepOutcome.PUBLISHED
    assert step.progress.media[0].urn == "urn:li:image:C4E10AQImg2"
    assert step.progress.restarts == 1


async def test_upload_links_expire_by_the_publishers_clock_not_the_wall_clock(
    publisher: LinkedInPublisher, files: Files, clock: Clock
) -> None:
    # The API client once checked links against datetime.now(): with a clock behind the wall
    # clock, every link looked expired and each upload restarted until it failed.
    clock.now = datetime(2020, 1, 6, 9, 0, tzinfo=UTC)
    post = LinkedInPost(content_type=ContentType.IMAGE, text="x", media=(_image(files, "a"),))

    step, _ = await _run(publisher, _target(), post, clock)

    assert step.outcome is StepOutcome.PUBLISHED
    assert step.progress.restarts == 0
    assert files.reads == [("a", 0, len(PNG) - 1)]


async def test_a_changed_creative_is_refused_and_never_after_arming_resent(
    publisher: LinkedInPublisher, fake: FakeLinkedIn, clock: Clock
) -> None:
    post = LinkedInPost(content_type=ContentType.TEXT, text="Approved text")
    changed = post.model_copy(update={"text": "Edited after approval"})
    started = await publisher.advance(_target(), post, LinkedInPublishProgress())
    armed = await publisher.advance(_target(), post, started.progress)

    before_arm = await publisher.advance(_target(), changed, started.progress)
    after_arm = await publisher.advance(_target(), changed, armed.progress)

    assert (before_arm.outcome, before_arm.error_code) == (StepOutcome.FAILED, "content_changed")
    assert (after_arm.outcome, after_arm.error_code) == (StepOutcome.UNKNOWN, "needs_operator")
    assert fake.posts == []


def test_posts_outside_linkedins_rules_are_refused_before_any_call() -> None:
    image = LinkedInMedia(
        kind=LinkedInMediaKind.IMAGE, media_ref="a", mime_type="image/png", size_bytes=10
    )
    huge = image.model_copy(update={"width": 8000, "height": 5000})
    tiff = image.model_copy(update={"mime_type": "image/tiff"})

    assert check_post(LinkedInPost(content_type=ContentType.TEXT, text="  ")) == ["TEXT_REQUIRED"]
    assert check_post(LinkedInPost(content_type=ContentType.MULTI_IMAGE, media=(image,))) == [
        "MEDIA_COUNT"
    ]
    assert check_post(LinkedInPost(content_type=ContentType.IMAGE, media=(huge,))) == [
        "IMAGE_TOO_LARGE"
    ]
    assert check_post(LinkedInPost(content_type=ContentType.IMAGE, media=(tiff,))) == ["MEDIA_TYPE"]
    assert check_post(LinkedInPost(content_type=ContentType.STORY)) == ["CONTENT_TYPE_NOT_BUILT"]
    assert check_post(LinkedInPost(content_type=ContentType.LINK, text="x")) == [
        "CONTENT_TYPE_NOT_BUILT"
    ]


@pytest.mark.parametrize(
    ("text", "little"),
    [
        ("plain", "plain"),
        (
            "a (b) [c] {d} <e> @f *g* _h_ ~i~ |j| \\k",
            "a \\(b\\) \\[c\\] \\{d\\} \\<e\\> \\@f \\*g\\* \\_h\\_ \\~i\\~ \\|j\\| \\\\k",
        ),
        ("#trial and # alone and #c_d", "#trial and \\# alone and #c\\_d"),
        ("Ünïcode ✓ #Größe", "Ünïcode ✓ #Größe"),
    ],
)
def test_commentary_is_escaped_for_linkedin_and_reads_back(text: str, little: str) -> None:
    assert escape_commentary(text) == little
    assert plain_commentary(escape_commentary(text)) == text


async def test_upload_links_outside_linkedin_and_expired_links_are_refused(
    api: HttpLinkedInApi, fake: FakeLinkedIn, clock: Clock
) -> None:
    token = SecretStr(ACCESS_1)
    elsewhere = MediaUpload("urn:li:image:x", "https://evil.example/upload", None)
    # Expired by the API client's clock (the test's), not by the wall clock.
    expired = MediaUpload(
        "urn:li:image:x", "https://www.linkedin.com/dms-uploads/x", clock() - timedelta(seconds=1)
    )

    with pytest.raises(LinkedInError, match="outside"):
        await api.upload_file(token, elsewhere, b"x")
    with pytest.raises(UploadExpiredError):
        await api.upload_file(token, expired, b"x")
    assert fake.requests == []


async def test_linkedin_errors_carry_no_token(api: HttpLinkedInApi, fake: FakeLinkedIn) -> None:
    fake.valid_tokens.clear()

    with pytest.raises(LinkedInError) as failure:
        await api.organization_roles(SecretStr(ACCESS_1))

    assert failure.value.status == 401
    assert failure.value.token_invalid
    assert not any(secret in str(failure.value) for secret in SECRETS)
    assert failure.value.__cause__ is None


def test_a_stored_progress_holds_no_token(files: Files) -> None:
    progress = LinkedInPublishProgress(stage=PublishStage.UPLOADING)

    dumped = progress.model_dump_json()

    assert not any(secret in dumped for secret in SECRETS)
