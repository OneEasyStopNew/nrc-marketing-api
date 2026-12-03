# The Instagram Graph adapter (NRC-15), against httpx.MockTransport: no network. Response bodies
# follow Meta's IG User Media, IG Container, media_publish, content_publishing_limit and error
# code references (checked 1 Dec 2026).

from collections.abc import Callable

import httpx
import pytest
from pydantic import SecretStr

from app.services.providers.instagram_publisher import (
    ContainerKind,
    ContainerPhase,
    HttpInstagramPublisher,
    container_phase,
    error_subcode,
)
from app.services.providers.instagram_publisher_simulator import (
    SIMULATED_PERMALINK_BASE,
    SimulatedInstagramPublisher,
)
from app.services.providers.meta_publisher import (
    FailureKind,
    MetaOutcomeUnknownError,
    MetaPublishError,
)

TOKEN = SecretStr("page-token-SECRET-ig15")  # fake
IG_USER = "17841400000000001"
CONTAINER = "17889600000000002"
MEDIA = "17900000000000003"

Handler = Callable[[httpx.Request], httpx.Response]


def _publisher(handler: Handler) -> tuple[HttpInstagramPublisher, httpx.AsyncClient]:
    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    publisher = HttpInstagramPublisher(
        http,
        graph_base_url="https://graph.facebook.com",
        version="v26.0",
        app_secret=SecretStr("app-secret"),
    )
    return publisher, http


def _form(request: httpx.Request) -> dict[str, str]:
    return dict(httpx.QueryParams(request.content.decode()))


def _error(code: int, subcode: int | None, message: str = "Meta said no") -> dict[str, object]:
    error: dict[str, object] = {"message": message, "type": "OAuthException", "code": code}
    if subcode is not None:
        error["error_subcode"] = subcode
    return {"error": error}


async def test_an_image_container_is_created_by_url_with_the_caption() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"id": CONTAINER}, headers={"x-fb-trace-id": "T1"})

    publisher, http = _publisher(handler)
    async with http:
        container = await publisher.create_container(
            IG_USER, TOKEN, ContainerKind.IMAGE, "https://media.example.test/a.jpg?sig=x", "Join"
        )

    assert container == CONTAINER
    request = seen[0]
    assert request.method == "POST"
    assert request.url.host == "graph.facebook.com"
    assert request.url.path == f"/v26.0/{IG_USER}/media"
    assert request.headers["authorization"] == f"Bearer {TOKEN.get_secret_value()}"
    assert TOKEN.get_secret_value() not in str(request.url)
    assert len(request.url.params["appsecret_proof"]) == 64
    assert _form(request) == {
        "image_url": "https://media.example.test/a.jpg?sig=x",
        "caption": "Join",
    }


async def test_a_reel_container_names_reels_the_video_url_and_shares_to_feed() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert _form(request) == {
            "media_type": "REELS",
            "video_url": "https://media.example.test/v.mp4?sig=x",
            "share_to_feed": "true",
        }
        return httpx.Response(200, json={"id": CONTAINER})

    publisher, http = _publisher(handler)
    async with http:
        container = await publisher.create_container(
            IG_USER, TOKEN, ContainerKind.REELS, "https://media.example.test/v.mp4?sig=x", None
        )

    assert container == CONTAINER


async def test_container_status_reads_the_status_code_and_the_error_subcode() -> None:
    answers = iter(
        [
            {"status_code": "IN_PROGRESS", "id": CONTAINER},
            {"status_code": "FINISHED", "id": CONTAINER},
            {"status_code": "ERROR", "status": "Error: 2207026", "id": CONTAINER},
            {"status_code": "EXPIRED", "id": CONTAINER},
        ]
    )

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.url.path == f"/v26.0/{CONTAINER}"
        assert request.url.params["fields"] == "status_code,status"
        return httpx.Response(200, json=next(answers))

    publisher, http = _publisher(handler)
    async with http:
        phases = [await publisher.container_status(CONTAINER, TOKEN) for _ in range(4)]

    assert [p.phase for p in phases] == [
        ContainerPhase.IN_PROGRESS,
        ContainerPhase.FINISHED,
        ContainerPhase.ERROR,
        ContainerPhase.EXPIRED,
    ]
    assert phases[2].error_subcode == 2207026
    assert "MP4 or MOV" in phases[2].message


@pytest.mark.parametrize(
    ("value", "phase"),
    [
        ("PUBLISHED", ContainerPhase.PUBLISHED),
        ("FINISHED", ContainerPhase.FINISHED),
        (None, ContainerPhase.IN_PROGRESS),
        ("SOMETHING_NEW", ContainerPhase.IN_PROGRESS),
    ],
)
def test_an_unknown_status_code_is_never_taken_as_ready_or_published(
    value: str | None, phase: ContainerPhase
) -> None:
    assert container_phase(value) is phase


@pytest.mark.parametrize(
    ("status", "subcode"),
    [("Error: 2207026", 2207026), ("2207004", 2207004), ("Error", None), (None, None)],
)
def test_the_error_subcode_is_read_from_the_status_text(
    status: str | None, subcode: int | None
) -> None:
    assert error_subcode(status) == subcode


async def test_the_publishing_quota_is_read_per_account() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == f"/v26.0/{IG_USER}/content_publishing_limit"
        assert request.url.params["fields"] == "quota_usage,config"
        return httpx.Response(
            200,
            json={
                "data": [
                    {"quota_usage": 50, "config": {"quota_total": 50, "quota_duration": 86400}}
                ]
            },
        )

    publisher, http = _publisher(handler)
    async with http:
        quota = await publisher.publishing_quota(IG_USER, TOKEN)

    assert (quota.used, quota.total, quota.window_seconds) == (50, 50, 86400)
    assert quota.exhausted


async def test_publish_sends_the_container_and_returns_the_ig_media_id() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == f"/v26.0/{IG_USER}/media_publish"
        assert _form(request) == {"creation_id": CONTAINER}
        return httpx.Response(200, json={"id": MEDIA}, headers={"x-fb-trace-id": "T9"})

    publisher, http = _publisher(handler)
    async with http:
        receipt = await publisher.publish_container(IG_USER, TOKEN, CONTAINER)

    assert (receipt.media_id, receipt.trace_id) == (MEDIA, "T9")


@pytest.mark.parametrize(
    "answer",
    [
        httpx.ReadTimeout("read timed out"),
        httpx.Response(500, text="<html>oops</html>"),
        httpx.Response(200, json={"unexpected": True}),
        httpx.Response(400, json=_error(-1, 2207001, "Instagram server error")),
        httpx.Response(400, json=_error(2, None, "Service temporarily unavailable")),
    ],
)
async def test_a_lost_or_ambiguous_publish_answer_is_an_unknown_outcome(
    answer: httpx.Response | Exception,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if isinstance(answer, Exception):
            raise answer
        return answer

    publisher, http = _publisher(handler)
    async with http:
        with pytest.raises(MetaOutcomeUnknownError):
            await publisher.publish_container(IG_USER, TOKEN, CONTAINER)


async def test_a_lost_container_answer_is_safe_to_retry_because_nothing_is_published() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("read timed out")

    publisher, http = _publisher(handler)
    async with http:
        with pytest.raises(MetaPublishError) as caught:
            await publisher.create_container(
                IG_USER, TOKEN, ContainerKind.IMAGE, "https://media.example.test/a.jpg", None
            )

    assert caught.value.kind is FailureKind.RETRYABLE


@pytest.mark.parametrize(
    ("code", "subcode", "kind", "says"),
    [
        (36000, 2207004, FailureKind.REJECTED, "8 MB"),
        (36001, 2207005, FailureKind.REJECTED, "JPEG only"),
        (36003, 2207009, FailureKind.REJECTED, "4:5 to 1.91:1"),
        (36004, 2207010, FailureKind.REJECTED, "30 hashtags"),
        (100, 2207040, FailureKind.REJECTED, "20 @mentions"),
        (352, 2207026, FailureKind.REJECTED, "MP4 or MOV"),
        (4, 2207051, FailureKind.REJECTED, "spam"),
        (25, 2207050, FailureKind.REJECTED, "restricted"),
        (9, 2207042, FailureKind.THROTTLED, "daily publishing limit"),
        (9004, 2207052, FailureKind.RETRYABLE, "could not fetch"),
        (24, 2207008, FailureKind.RETRYABLE, "expired"),
        (9007, 2207027, FailureKind.RETRYABLE, "not ready"),
        (10, None, FailureKind.PERMISSION, "Meta said no"),
        (200, None, FailureKind.PERMISSION, "Meta said no"),
        (190, None, FailureKind.TOKEN_INVALID, "Meta said no"),
    ],
)
async def test_instagram_refusals_are_classified_with_a_clear_reason(
    code: int, subcode: int | None, kind: FailureKind, says: str
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json=_error(code, subcode))

    publisher, http = _publisher(handler)
    async with http:
        with pytest.raises(MetaPublishError) as caught:
            await publisher.create_container(
                IG_USER, TOKEN, ContainerKind.IMAGE, "https://media.example.test/a.jpg", "Hi"
            )

    assert caught.value.kind is kind
    assert says in caught.value.message
    assert caught.value.subcode == subcode
    assert TOKEN.get_secret_value() not in caught.value.message


async def test_a_media_lookup_returns_meta_permalink_and_refuses_another_accounts_media() -> None:
    answers = iter(
        [
            {
                "id": MEDIA,
                "permalink": "https://www.instagram.com/p/AbC123/",
                "owner": {"id": IG_USER},
            },
            {"id": MEDIA, "permalink": "https://www.instagram.com/p/XyZ/", "owner": {"id": "999"}},
        ]
    )

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.params["fields"] == "id,permalink,owner"
        return httpx.Response(200, json=next(answers))

    publisher, http = _publisher(handler)
    async with http:
        ours = await publisher.media_status(IG_USER, MEDIA, TOKEN)
        with pytest.raises(MetaPublishError, match="another account"):
            await publisher.media_status(IG_USER, MEDIA, TOKEN)

    assert ours.is_published
    assert ours.permalink_url == "https://www.instagram.com/p/AbC123/"


async def test_the_simulator_is_labelled_and_never_publishes_an_unfinished_container() -> None:
    simulator = SimulatedInstagramPublisher()
    reel = await simulator.create_container(
        IG_USER, TOKEN, ContainerKind.REELS, "https://media.example.test/v.mp4", None
    )

    first = await simulator.container_status(reel, TOKEN)
    with pytest.raises(MetaPublishError, match="not ready"):
        await simulator.publish_container(IG_USER, TOKEN, reel)
    second = await simulator.container_status(reel, TOKEN)
    receipt = await simulator.publish_container(IG_USER, TOKEN, reel)
    media = await simulator.media_status(IG_USER, receipt.media_id, TOKEN)

    assert simulator.simulated
    assert first.phase is ContainerPhase.IN_PROGRESS
    assert second.phase is ContainerPhase.FINISHED
    assert (await simulator.container_status(reel, TOKEN)).phase is ContainerPhase.PUBLISHED
    assert receipt.media_id.startswith("9100")
    assert media.permalink_url is not None
    assert media.permalink_url.startswith(SIMULATED_PERMALINK_BASE)
    assert ".invalid/" in media.permalink_url


# NRC-32: carousel items, the carousel container and Stories (IG User Media reference, checked
# 2 Dec 2026).


@pytest.mark.parametrize(
    ("kind", "url", "form"),
    [
        (
            ContainerKind.CAROUSEL_IMAGE,
            "https://media.example.test/a.jpg?sig=x",
            {"image_url": "https://media.example.test/a.jpg?sig=x", "is_carousel_item": "true"},
        ),
        (
            ContainerKind.CAROUSEL_VIDEO,
            "https://media.example.test/v.mp4?sig=x",
            {
                "media_type": "VIDEO",
                "video_url": "https://media.example.test/v.mp4?sig=x",
                "is_carousel_item": "true",
            },
        ),
        (
            ContainerKind.STORY_IMAGE,
            "https://media.example.test/s.jpg?sig=x",
            {"media_type": "STORIES", "image_url": "https://media.example.test/s.jpg?sig=x"},
        ),
        (
            ContainerKind.STORY_VIDEO,
            "https://media.example.test/s.mp4?sig=x",
            {"media_type": "STORIES", "video_url": "https://media.example.test/s.mp4?sig=x"},
        ),
    ],
)
async def test_carousel_items_and_stories_are_made_without_a_caption(
    kind: ContainerKind, url: str, form: dict[str, str]
) -> None:
    seen: list[dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == f"/v26.0/{IG_USER}/media"
        seen.append(_form(request))
        return httpx.Response(200, json={"id": CONTAINER})

    publisher, http = _publisher(handler)
    async with http:
        # A caption passed by mistake is still not sent: these kinds take none.
        container = await publisher.create_container(IG_USER, TOKEN, kind, url, "Join")

    assert container == CONTAINER
    assert seen == [form]


async def test_the_carousel_container_lists_its_items_in_order_with_the_caption() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert request.url.path == f"/v26.0/{IG_USER}/media"
        assert _form(request) == {
            "media_type": "CAROUSEL",
            "children": "17889600000000011,17889600000000012,17889600000000013",
            "caption": "Join the study",
        }
        return httpx.Response(200, json={"id": CONTAINER})

    publisher, http = _publisher(handler)
    async with http:
        container = await publisher.create_carousel(
            IG_USER,
            TOKEN,
            ["17889600000000011", "17889600000000012", "17889600000000013"],
            "Join the study",
        )

    assert container == CONTAINER


async def test_a_lost_carousel_container_answer_is_safe_to_retry() -> None:
    # Creating a container publishes nothing, so a timeout is retryable, not an unknown outcome.
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow", request=request)

    publisher, http = _publisher(handler)
    async with http:
        with pytest.raises(MetaPublishError) as caught:
            await publisher.create_carousel(IG_USER, TOKEN, ["1", "2"], None)

    assert caught.value.kind is FailureKind.RETRYABLE


async def test_the_simulator_publishes_a_carousel_only_through_its_finished_items() -> None:
    simulator = SimulatedInstagramPublisher()
    image = await simulator.create_container(
        IG_USER, TOKEN, ContainerKind.CAROUSEL_IMAGE, "https://media.example.test/a.jpg", None
    )
    video = await simulator.create_container(
        IG_USER, TOKEN, ContainerKind.CAROUSEL_VIDEO, "https://media.example.test/v.mp4", None
    )

    with pytest.raises(MetaPublishError, match="Unusable"):
        await simulator.create_carousel(IG_USER, TOKEN, [image, video], None)
    await simulator.container_status(image, TOKEN)
    await simulator.container_status(video, TOKEN)
    await simulator.container_status(video, TOKEN)
    carousel = await simulator.create_carousel(IG_USER, TOKEN, [image, video], "Join")
    with pytest.raises(MetaPublishError, match="alone"):
        await simulator.publish_container(IG_USER, TOKEN, image)
    ready = await simulator.container_status(carousel, TOKEN)
    receipt = await simulator.publish_container(IG_USER, TOKEN, carousel)

    assert ready.phase is ContainerPhase.FINISHED
    assert receipt.media_id.startswith("9100")
    assert (await simulator.publishing_quota(IG_USER, TOKEN)).used == 1
