# The TikTok HTTP client (NRC-35) against canned answers in TikTok's documented shapes. SIMULATED:
# httpx.MockTransport answers; nothing reaches TikTok.

from collections.abc import Callable
from urllib.parse import parse_qs

import httpx
import pytest
from pydantic import SecretStr

from app.services.tiktok_api import (
    FileUploadSource,
    HttpTikTokApi,
    PullVideoSource,
    TikTokApiError,
    VideoPostInfo,
)

INFO = VideoPostInfo(
    privacy_level="SELF_ONLY",
    disable_duet=True,
    disable_comment=True,
    disable_stitch=True,
    brand_content_toggle=False,
    brand_organic_toggle=False,
    is_aigc=True,
)


def _api(
    handler: Callable[[httpx.Request], httpx.Response],
) -> tuple[HttpTikTokApi, httpx.AsyncClient]:
    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    api = HttpTikTokApi(
        http,
        api_base_url="https://open.tiktokapis.com",
        client_key="simulated-client",
        client_secret=SecretStr("simulated-secret"),
    )
    return api, http


def _envelope(data: dict[str, object], code: str = "ok", status: int = 200) -> httpx.Response:
    return httpx.Response(
        status, json={"data": data, "error": {"code": code, "message": code, "logid": "L1"}}
    )


async def test_the_code_exchange_sends_the_documented_form_and_reads_both_tokens() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(
            200,
            json={
                "open_id": "open-1",
                "scope": "user.info.basic,video.publish",
                "access_token": "act.SIMULATED",
                "expires_in": 7200,
                "refresh_token": "rft.SIMULATED",
                "refresh_expires_in": 15552000,
                "token_type": "Bearer",
            },
        )

    api, http = _api(handler)
    async with http:
        tokens = await api.exchange_code("the-code", "https://api.example.org/cb")

    form = {k: v[0] for k, v in parse_qs(seen[0].content.decode()).items()}
    assert seen[0].url.path == "/v2/oauth/token/"
    assert seen[0].headers["content-type"] == "application/x-www-form-urlencoded"
    assert form == {
        "client_key": "simulated-client",
        "client_secret": "simulated-secret",
        "code": "the-code",
        "grant_type": "authorization_code",
        "redirect_uri": "https://api.example.org/cb",
    }
    assert tokens.open_id == "open-1"
    assert tokens.scopes == frozenset({"user.info.basic", "video.publish"})
    assert "SIMULATED" not in repr(tokens)


async def test_an_oauth_error_keeps_the_code_but_not_the_secret() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400,
            json={
                "error": "invalid_grant",
                "error_description": "Refresh token is invalid",
                "log_id": "L2",
            },
        )

    api, http = _api(handler)
    async with http:
        with pytest.raises(TikTokApiError) as failure:
            await api.refresh(SecretStr("rft.SIMULATED"))

    assert (failure.value.code, failure.value.http_status) == ("invalid_grant", 400)
    assert failure.value.transient is False
    assert "SIMULATED" not in str(failure.value)


async def test_posting_calls_send_the_token_in_a_header_and_read_the_envelope() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return _envelope(
            {
                "publish_id": "v_pub_file~v2.1",
                "upload_url": "https://open-upload.tiktokapis.com/u?x=1",
            }
        )

    api, http = _api(handler)
    async with http:
        result = await api.init_direct_video(
            SecretStr("act.SIMULATED"),
            INFO,
            FileUploadSource(video_size=100, chunk_size=100, total_chunk_count=1),
        )

    assert seen[0].url.path == "/v2/post/publish/video/init/"
    assert seen[0].headers["authorization"] == "Bearer act.SIMULATED"
    assert "act.SIMULATED" not in str(seen[0].url)
    assert b'"privacy_level":"SELF_ONLY"' in seen[0].content
    assert b"video_cover_timestamp_ms" not in seen[0].content  # unset fields are left out
    assert result.publish_id == "v_pub_file~v2.1"


@pytest.mark.parametrize(
    ("answer", "code", "transient", "maybe_accepted"),
    [
        (
            lambda r: _envelope({}, "spam_risk_too_many_posts", 403),
            "spam_risk_too_many_posts",
            False,
            False,
        ),
        (lambda r: _envelope({}, "rate_limit_exceeded", 429), "rate_limit_exceeded", True, False),
        (
            lambda r: _envelope({}, "spam_risk_too_many_posts", 200),
            "spam_risk_too_many_posts",
            False,
            False,
        ),
        (lambda r: _envelope({}, "internal_error", 503), "internal_error", True, True),
        (lambda r: httpx.Response(200, text="<html>"), None, True, True),
        (lambda r: _envelope({"nothing": 1}), None, True, True),
    ],
    ids=["refused", "throttled", "200-with-error", "5xx", "not-json", "no-publish-id"],
)
async def test_init_failures_say_whether_tiktok_may_have_accepted(
    answer: Callable[[httpx.Request], httpx.Response],
    code: str | None,
    transient: bool,
    maybe_accepted: bool,
) -> None:
    api, http = _api(answer)
    async with http:
        with pytest.raises(TikTokApiError) as failure:
            await api.init_inbox_video(SecretStr("t"), PullVideoSource(video_url="https://x/y"))

    assert failure.value.code == code
    assert failure.value.transient is transient
    assert failure.value.maybe_accepted is maybe_accepted


@pytest.mark.parametrize(
    ("exc", "maybe_accepted"),
    [(httpx.ConnectError, False), (httpx.ConnectTimeout, False), (httpx.ReadTimeout, True)],
)
async def test_transport_errors_tell_not_sent_from_answer_lost(
    exc: type[httpx.TransportError], maybe_accepted: bool
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise exc("simulated", request=request)

    api, http = _api(handler)
    async with http:
        with pytest.raises(TikTokApiError) as failure:
            await api.init_inbox_video(SecretStr("t"), PullVideoSource(video_url="https://x/y"))

    assert failure.value.maybe_accepted is maybe_accepted
    assert failure.value.transient is True


@pytest.mark.parametrize(
    "url",
    [
        "http://open-upload.tiktokapis.com/u",
        "https://open-upload.tiktokapis.com.evil.test/u",
        "https://user@open-upload.tiktokapis.com/u",
        "https://169.254.169.254/latest",
    ],
)
async def test_an_upload_url_off_tiktoks_hosts_is_refused(url: str) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return _envelope({"publish_id": "p1", "upload_url": url})

    api, http = _api(handler)
    async with http:
        with pytest.raises(TikTokApiError, match="unexpected host"):
            await api.init_inbox_video(
                SecretStr("t"), FileUploadSource(video_size=1, chunk_size=1, total_chunk_count=1)
            )


async def test_chunks_carry_their_range_and_report_completion() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(206 if len(seen) == 1 else 201)

    api, http = _api(handler)
    async with http:
        first = await api.upload_chunk(
            "https://open-upload.tiktokapis.com/u?sig=s",
            b"abc",
            first_byte=0,
            total_bytes=6,
            content_type="video/mp4",
        )
        last = await api.upload_chunk(
            "https://open-upload.tiktokapis.com/u?sig=s",
            b"def",
            first_byte=3,
            total_bytes=6,
            content_type="video/mp4",
        )

    assert (first, last) == (False, True)
    assert [r.headers["content-range"] for r in seen] == ["bytes 0-2/6", "bytes 3-5/6"]
    assert seen[1].headers["content-type"] == "video/mp4"


async def test_an_expired_upload_url_is_a_clear_refusal() -> None:
    api, http = _api(lambda request: httpx.Response(403))
    async with http:
        with pytest.raises(TikTokApiError) as failure:
            await api.upload_chunk(
                "https://open-upload.tiktokapis.com/u",
                b"a",
                first_byte=0,
                total_bytes=1,
                content_type="video/mp4",
            )

    assert failure.value.code == "upload_url_expired"
    assert failure.value.maybe_accepted is False


async def test_status_reads_post_ids_and_creator_info_reads_options() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/status/fetch/"):
            return _envelope(
                {"status": "PUBLISH_COMPLETE", "publicaly_available_post_id": [7300000000000000001]}
            )
        return _envelope(
            {
                "creator_nickname": "Synthetic Clinic",
                "creator_username": "synthetic.clinic",
                "privacy_level_options": ["FOLLOWER_OF_CREATOR", "SELF_ONLY"],
                "comment_disabled": False,
                "duet_disabled": True,
                "stitch_disabled": True,
                "max_video_post_duration_sec": 300,
                "creator_avatar_url": "https://p16.example.org/a.jpeg",
            }
        )

    api, http = _api(handler)
    async with http:
        status = await api.fetch_status(SecretStr("t"), "p1")
        creator = await api.creator_info(SecretStr("t"))

    assert status.post_ids == ("7300000000000000001",)
    assert creator.privacy_level_options == ("FOLLOWER_OF_CREATOR", "SELF_ONLY")
    assert creator.max_video_post_duration_sec == 300
