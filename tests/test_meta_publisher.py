# The Graph API adapter for Page publishing (NRC-14), against httpx.MockTransport: no network.
# Response bodies follow the shapes in Meta's Pages API and Reels publishing guides.

from collections.abc import Callable

import httpx
import pytest
from pydantic import SecretStr

from app.services.providers.meta_publisher import (
    FailureKind,
    HttpMetaPublisher,
    MetaOutcomeUnknownError,
    MetaPublishError,
    ReelPhase,
    _VideoStatus,
    reel_phase,
    video_phase,
)
from app.services.providers.meta_publisher_simulator import SimulatedMetaPublisher

TOKEN = SecretStr("page-token-SECRET-9")  # fake
PAGE = "1001"

Handler = Callable[[httpx.Request], httpx.Response]


def _publisher(handler: Handler) -> tuple[HttpMetaPublisher, httpx.AsyncClient]:
    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    publisher = HttpMetaPublisher(
        http,
        graph_base_url="https://graph.facebook.com",
        version="v26.0",
        app_secret=SecretStr("app-secret"),
    )
    return publisher, http


def _form(request: httpx.Request) -> dict[str, str]:
    return dict(httpx.QueryParams(request.content.decode()))


async def test_a_text_post_goes_to_the_page_feed_with_the_token_in_a_header() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"id": f"{PAGE}_555"}, headers={"x-fb-trace-id": "T1"})

    publisher, http = _publisher(handler)
    async with http:
        receipt = await publisher.publish_text(PAGE, TOKEN, "Join the study")

    assert receipt.post_id == f"{PAGE}_555"
    assert receipt.trace_id == "T1"
    request = seen[0]
    assert request.method == "POST"
    assert request.url.path == f"/v26.0/{PAGE}/feed"
    assert request.headers["authorization"] == f"Bearer {TOKEN.get_secret_value()}"
    assert TOKEN.get_secret_value() not in str(request.url)
    assert len(request.url.params["appsecret_proof"]) == 64
    assert _form(request) == {"message": "Join the study", "published": "true"}


async def test_a_photo_is_sent_by_url_with_its_caption_and_both_ids_are_kept() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == f"/v26.0/{PAGE}/photos"
        assert _form(request) == {
            "url": "https://media.example.test/a.png?sig=x",
            "published": "true",
            "caption": "Join the study",
        }
        return httpx.Response(200, json={"id": "777", "post_id": f"{PAGE}_778"})

    publisher, http = _publisher(handler)
    async with http:
        receipt = await publisher.publish_photo(
            PAGE, TOKEN, "https://media.example.test/a.png?sig=x", "Join the study"
        )

    assert (receipt.media_id, receipt.post_id) == ("777", f"{PAGE}_778")


async def test_a_photo_send_waits_for_meta_to_fetch_the_image_but_lookups_stay_short() -> None:
    # Meta downloads the signed S3 URL and processes the image before it answers /photos; the
    # worker client's 5 s default would turn a slow but successful post into UNKNOWN.
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.method == "POST":
            return httpx.Response(200, json={"id": "777", "post_id": f"{PAGE}_778"})
        return httpx.Response(
            200,
            json={
                "id": f"{PAGE}_778",
                "permalink_url": "https://www.facebook.com/1001/posts/778",
                "is_published": True,
            },
        )

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler), timeout=5)
    publisher = HttpMetaPublisher(
        http,
        graph_base_url="https://graph.facebook.com",
        version="v26.0",
        app_secret=SecretStr("app-secret"),
        submit_timeout=45,
    )
    async with http:
        await publisher.publish_photo(PAGE, TOKEN, "https://media.example.test/a.png?sig=x", None)
        await publisher.post_status(f"{PAGE}_778", TOKEN)

    send, lookup = seen
    assert send.extensions["timeout"]["read"] == 45
    assert send.extensions["timeout"]["connect"] == 5
    assert lookup.extensions["timeout"]["read"] == 5


async def test_a_reel_starts_uploads_by_hosted_url_and_finishes() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.host == "rupload.facebook.com":
            return httpx.Response(200, json={"success": True})
        phase = _form(request)["upload_phase"]
        if phase == "start":
            return httpx.Response(200, json={"video_id": "9001", "upload_url": "https://x"})
        return httpx.Response(200, json={"success": True, "post_id": f"{PAGE}_9002"})

    publisher, http = _publisher(handler)
    async with http:
        video_id = await publisher.start_reel(PAGE, TOKEN)
        await publisher.upload_reel(video_id, TOKEN, "https://media.example.test/v.mp4?sig=x")
        receipt = await publisher.finish_reel(PAGE, TOKEN, video_id, "Join the study")

    start, upload, finish = seen
    assert start.url.path == f"/v26.0/{PAGE}/video_reels"
    assert upload.url.path == "/video-upload/v26.0/9001"
    assert upload.headers["authorization"] == f"OAuth {TOKEN.get_secret_value()}"
    assert upload.headers["file_url"] == "https://media.example.test/v.mp4?sig=x"
    assert _form(finish) == {
        "upload_phase": "finish",
        "video_id": "9001",
        "video_state": "PUBLISHED",
        "description": "Join the study",
    }
    assert (receipt.post_id, receipt.media_id) == (f"{PAGE}_9002", "9001")


@pytest.mark.parametrize(
    ("status", "code", "kind"),
    [
        (400, 190, FailureKind.TOKEN_INVALID),
        (403, 200, FailureKind.PERMISSION),
        (403, 10, FailureKind.PERMISSION),
        (400, 32, FailureKind.THROTTLED),
        (400, 4, FailureKind.THROTTLED),
        (400, 100, FailureKind.REJECTED),
    ],
)
async def test_meta_errors_are_classified_without_leaking_the_token(
    status: int, code: int, kind: FailureKind
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        body = {"error": {"message": "Refused", "code": code, "type": "OAuthException"}}
        return httpx.Response(status, json=body)

    publisher, http = _publisher(handler)
    async with http:
        with pytest.raises(MetaPublishError) as refused:
            await publisher.publish_text(PAGE, TOKEN, "Join the study")

    assert refused.value.kind is kind
    assert refused.value.code == code
    assert TOKEN.get_secret_value() not in str(refused.value)


async def test_a_transient_flag_from_meta_means_retry() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        error = {"message": "Try later", "code": 341, "is_transient": True}
        return httpx.Response(400, json={"error": error})

    publisher, http = _publisher(handler)
    async with http:
        with pytest.raises(MetaPublishError) as refused:
            await publisher.publish_text(PAGE, TOKEN, "x")

    assert refused.value.kind is FailureKind.RETRYABLE


@pytest.mark.parametrize(
    "answer",
    [
        httpx.ReadTimeout("read timed out"),
        httpx.RemoteProtocolError("connection closed"),
        httpx.Response(500, json={"error": {"message": "Unknown", "code": 1}}),
        httpx.Response(503, text="<html>busy</html>"),
        httpx.Response(200, json={"unexpected": True}),
        httpx.Response(400, json={"error": {"message": "Service unavailable", "code": 2}}),
    ],
)
async def test_a_create_without_a_reliable_answer_is_an_unknown_outcome(
    answer: httpx.Response | Exception,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if isinstance(answer, Exception):
            raise answer
        return answer

    publisher, http = _publisher(handler)
    async with http:
        with pytest.raises(MetaOutcomeUnknownError):
            await publisher.publish_text(PAGE, TOKEN, "Join the study")


@pytest.mark.parametrize(
    "answer",
    [httpx.ConnectError("refused"), httpx.ConnectTimeout("connect timed out")],
)
async def test_a_request_that_never_reached_meta_is_safe_to_retry(answer: Exception) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise answer

    publisher, http = _publisher(handler)
    async with http:
        with pytest.raises(MetaPublishError) as refused:
            await publisher.publish_text(PAGE, TOKEN, "Join the study")

    assert refused.value.kind is FailureKind.RETRYABLE


async def test_lookups_never_report_an_unknown_outcome() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("read timed out")

    publisher, http = _publisher(handler)
    async with http:
        with pytest.raises(MetaPublishError) as refused:
            await publisher.post_status(f"{PAGE}_1", TOKEN)

    assert refused.value.kind is FailureKind.RETRYABLE


async def test_a_post_lookup_reads_only_the_permalink_and_published_flag() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.url.params["fields"] == "id,permalink_url,is_published"
        return httpx.Response(
            200,
            json={
                "id": f"{PAGE}_555",
                "permalink_url": "https://www.facebook.com/1001/posts/555",
                "is_published": True,
            },
        )

    publisher, http = _publisher(handler)
    async with http:
        status = await publisher.post_status(f"{PAGE}_555", TOKEN)

    assert status.is_published
    assert status.permalink_url == "https://www.facebook.com/1001/posts/555"


@pytest.mark.parametrize(
    ("status", "phase"),
    [
        (
            {
                "video_status": "ready",
                "uploading_phase": {"status": "complete"},
                "processing_phase": {"status": "complete"},
                "publishing_phase": {"status": "complete", "publish_status": "published"},
            },
            ReelPhase.PUBLISHED,
        ),
        (
            {
                "video_status": "processing",
                "uploading_phase": {"status": "complete"},
                "processing_phase": {"status": "in_progress"},
                "publishing_phase": {"status": "not_started"},
            },
            ReelPhase.IN_PROGRESS,
        ),
        (
            {
                "video_status": "upload_complete",
                "uploading_phase": {"status": "in_progress"},
            },
            ReelPhase.UPLOAD_INCOMPLETE,
        ),
        (
            {
                "video_status": "error",
                "uploading_phase": {"status": "complete"},
                "processing_phase": {"status": "error"},
            },
            ReelPhase.FAILED,
        ),
    ],
)
def test_reel_status_maps_to_a_phase(status: dict[str, object], phase: ReelPhase) -> None:
    assert reel_phase(_VideoStatus.model_validate(status)) is phase


async def test_the_simulator_is_labelled_and_cannot_pass_for_facebook() -> None:
    simulator = SimulatedMetaPublisher()
    receipt = await simulator.publish_text(PAGE, TOKEN, "x")
    assert receipt.post_id is not None
    status = await simulator.post_status(receipt.post_id, TOKEN)

    assert simulator.simulated
    assert status.permalink_url is not None
    assert ".invalid/" in status.permalink_url


# NRC-32: multi-photo posts and Page Stories (Page photos reference v27.0 and the Page Stories
# API guide, checked 2 Dec 2026).


async def test_an_unpublished_photo_is_uploaded_by_url_and_returns_its_id() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == f"/v26.0/{PAGE}/photos"
        assert _form(request) == {
            "url": "https://media.example.test/a.jpg?s=1",
            "published": "false",
        }
        return httpx.Response(200, json={"id": "2001"})

    publisher, http = _publisher(handler)
    async with http:
        photo = await publisher.upload_unpublished_photo(
            PAGE, TOKEN, "https://media.example.test/a.jpg?s=1"
        )

    assert photo == "2001"


async def test_a_multi_photo_post_attaches_the_photos_in_order_to_one_feed_post() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == f"/v26.0/{PAGE}/feed"
        assert _form(request) == {
            "attached_media[0]": '{"media_fbid": "2001"}',
            "attached_media[1]": '{"media_fbid": "2002"}',
            "attached_media[2]": '{"media_fbid": "2003"}',
            "published": "true",
            "message": "Join the study",
        }
        return httpx.Response(200, json={"id": f"{PAGE}_3001"})

    publisher, http = _publisher(handler)
    async with http:
        receipt = await publisher.publish_multi_photo(
            PAGE, TOKEN, ["2001", "2002", "2003"], "Join the study"
        )

    assert receipt.post_id == f"{PAGE}_3001"


async def test_a_lost_multi_photo_answer_is_an_unknown_outcome() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow", request=request)

    publisher, http = _publisher(handler)
    async with http:
        with pytest.raises(MetaOutcomeUnknownError):
            await publisher.publish_multi_photo(PAGE, TOKEN, ["2001", "2002"], None)


async def test_a_photo_story_publishes_the_unpublished_photo() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == f"/v26.0/{PAGE}/photo_stories"
        assert _form(request) == {"photo_id": "2001"}
        return httpx.Response(200, json={"success": True, "post_id": f"{PAGE}_4001"})

    publisher, http = _publisher(handler)
    async with http:
        receipt = await publisher.publish_photo_story(PAGE, TOKEN, "2001")

    assert (receipt.post_id, receipt.media_id) == (f"{PAGE}_4001", "2001")


async def test_a_video_story_starts_and_finishes_on_video_stories() -> None:
    seen: list[dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == f"/v26.0/{PAGE}/video_stories"
        form = _form(request)
        seen.append(form)
        if form["upload_phase"] == "start":
            # Meta also returns an upload_url; the adapter never sends the token to it.
            return httpx.Response(
                200, json={"video_id": "5001", "upload_url": "https://rupload.facebook.com/x"}
            )
        return httpx.Response(200, json={"success": True, "post_id": f"{PAGE}_5002"})

    publisher, http = _publisher(handler)
    async with http:
        video = await publisher.start_video_story(PAGE, TOKEN)
        receipt = await publisher.finish_video_story(PAGE, TOKEN, video)

    assert video == "5001"
    assert seen == [{"upload_phase": "start"}, {"upload_phase": "finish", "video_id": "5001"}]
    assert receipt.post_id == f"{PAGE}_5002"


async def test_a_story_finish_without_success_is_an_unknown_outcome() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"success": False})

    publisher, http = _publisher(handler)
    async with http:
        with pytest.raises(MetaOutcomeUnknownError, match="Story"):
            await publisher.finish_video_story(PAGE, TOKEN, "5001")


async def test_a_story_is_confirmed_from_the_page_story_list_by_post_or_media_id() -> None:
    listing = {
        "data": [
            {"post_id": "someone_else", "status": "PUBLISHED", "media_id": "9", "url": "x"},
            {
                "post_id": f"{PAGE}_4001",
                "status": "ARCHIVED",
                "media_type": "photo",
                "media_id": "2001",
                "url": "https://www.facebook.com/stories/1001/4001",
            },
        ]
    }

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.url.path == f"/v26.0/{PAGE}/stories"
        return httpx.Response(200, json=listing)

    publisher, http = _publisher(handler)
    async with http:
        by_post = await publisher.story_status(PAGE, TOKEN, post_id=f"{PAGE}_4001", media_id=None)
        by_media = await publisher.story_status(PAGE, TOKEN, post_id=None, media_id="2001")
        missing = await publisher.story_status(PAGE, TOKEN, post_id=None, media_id="2999")

    assert by_post.is_published
    assert by_post.permalink_url == "https://www.facebook.com/stories/1001/4001"
    assert by_media.is_published
    assert not missing.is_published


# NRC-9: a feed video through /{page}/videos (Page videos reference, checked 17 Dec 2026).


async def test_a_feed_video_is_sent_by_hosted_url_and_only_the_video_id_comes_back() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"id": "9101"}, headers={"x-fb-trace-id": "T9"})

    publisher, http = _publisher(handler)
    async with http:
        receipt = await publisher.publish_video(
            PAGE, TOKEN, "https://media.example.test/v.mp4?sig=x", "Join the study"
        )

    assert (receipt.post_id, receipt.media_id, receipt.trace_id) == (None, "9101", "T9")
    [request] = seen
    assert request.url.path == f"/v26.0/{PAGE}/videos"
    assert request.headers["authorization"] == f"Bearer {TOKEN.get_secret_value()}"
    assert _form(request) == {
        "file_url": "https://media.example.test/v.mp4?sig=x",
        "published": "true",
        "description": "Join the study",
    }


async def test_a_feed_video_without_a_caption_sends_no_description() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert "description" not in _form(request)
        return httpx.Response(200, json={"id": "9101"})

    publisher, http = _publisher(handler)
    async with http:
        receipt = await publisher.publish_video(
            PAGE, TOKEN, "https://media.example.test/v.mp4", None
        )

    assert receipt.media_id == "9101"


async def test_a_feed_video_whose_answer_is_lost_is_an_unknown_outcome_never_a_retry() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("read timed out", request=request)

    publisher, http = _publisher(handler)
    async with http:
        with pytest.raises(MetaOutcomeUnknownError):
            await publisher.publish_video(PAGE, TOKEN, "https://media.example.test/v.mp4", None)


async def test_a_refused_feed_video_is_a_rejection_that_created_nothing() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"error": {"message": "Bad video", "code": 100}})

    publisher, http = _publisher(handler)
    async with http:
        with pytest.raises(MetaPublishError) as caught:
            await publisher.publish_video(PAGE, TOKEN, "https://media.example.test/v.mp4", None)

    assert caught.value.kind is FailureKind.REJECTED


async def test_a_feed_video_status_is_read_from_the_video_id() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v26.0/9101"
        assert request.url.params["fields"] == "status"
        return httpx.Response(200, json={"status": {"video_status": "ready"}})

    publisher, http = _publisher(handler)
    async with http:
        status = await publisher.video_status("9101", TOKEN)

    assert status.phase is ReelPhase.PUBLISHED


@pytest.mark.parametrize(
    ("status", "phase"),
    [
        ({"video_status": "ready"}, ReelPhase.PUBLISHED),
        ({"video_status": "processing"}, ReelPhase.IN_PROGRESS),
        # A feed video has no upload phase to read: its absence is not "upload incomplete".
        ({}, ReelPhase.IN_PROGRESS),
        ({"video_status": "error"}, ReelPhase.FAILED),
        ({"video_status": "upload_failed"}, ReelPhase.FAILED),
        ({"video_status": "ready", "processing_phase": {"status": "error"}}, ReelPhase.FAILED),
    ],
)
def test_feed_video_status_maps_to_a_phase(status: dict[str, object], phase: ReelPhase) -> None:
    assert video_phase(_VideoStatus.model_validate(status)) is phase


async def test_the_simulated_feed_video_is_visible_after_one_poll_and_has_no_post_id() -> None:
    simulator = SimulatedMetaPublisher()
    receipt = await simulator.publish_video(PAGE, TOKEN, "https://media.example.test/v.mp4", None)
    assert receipt.media_id is not None

    first = await simulator.video_status(receipt.media_id, TOKEN)
    second = await simulator.video_status(receipt.media_id, TOKEN)

    assert receipt.post_id is None
    assert (first.phase, second.phase) == (ReelPhase.IN_PROGRESS, ReelPhase.PUBLISHED)
    with pytest.raises(MetaPublishError, match="Unknown simulated video"):
        await simulator.video_status("123", TOKEN)
