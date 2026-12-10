# Pinned video models (NRC-10, 9 Dec 2026): the catalogue, the per-clip cost cap, and
# GET /video-models with its audio filter and sort.

import json
from collections.abc import Iterator
from dataclasses import replace
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest

from app.core.config import get_settings
from app.main import create_app, lifespan
from app.models.enums import VideoAudioSupport
from app.schemas.video_models import VideoAudioFilter, VideoModelList, VideoSort
from app.services import video_models
from app.services.providers.pinned_video_models import (
    PINNED_VIDEO_MODELS,
    DurationRule,
    VideoQuality,
    clip_cost_usd,
    max_seconds_under_cap,
    quote_states_rates,
    unpinned_video_models,
)
from app.workers.common import WorkerConfigError
from app.workers.connector import check_worker_settings
from tests.conftest import AuthHeaders, World

VIDEO_MODELS = "/v1/marketing/video-models"
KLING_3_STD = "kling-video/v3.0/std/text-to-video"
KLING_26 = "kling-video/v2.6/pro/text-to-video"
KLING_3_PRO = "kling-video/v3.0/pro/text-to-video"
WAN_26 = "wan/v2.6/text-to-video"
WAN_30 = "alibaba/wan-3.0/text-to-video"
KLING_40 = "kling-video/v4.0/text-to-video"
SEEDANCE_25 = "bytedance/seedance-2.5/text-to-video"
CAP = Decimal("2.50")
EXAMPLES = Path(__file__).parent.parent / "contracts" / "examples"


@pytest.fixture
def three_video_models() -> Iterator[None]:
    # Cleared again on teardown, so later tests never see these cached settings.
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("VIDEO_MODEL", KLING_3_STD)
        patch.setenv("VIDEO_MODELS", f"{KLING_3_STD},{WAN_26},{KLING_26}")
        get_settings.cache_clear()
        yield
    get_settings.cache_clear()


@pytest.fixture
def typo_video_models() -> Iterator[None]:
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("VIDEO_MODELS", f"{KLING_3_STD},typo/model")
        get_settings.cache_clear()
        yield
    get_settings.cache_clear()


def _list(
    models: tuple[str, ...],
    audio: VideoAudioFilter | None = None,
    sort: VideoSort | None = None,
    default: str | None = None,
) -> VideoModelList:
    return video_models.list_video_models(models, default, CAP, audio, sort)


def test_every_pinned_video_model_has_valid_rules_and_prices() -> None:
    for endpoint, pinned in PINNED_VIDEO_MODELS.items():
        assert pinned.label.strip(), endpoint
        assert pinned.usd_per_second > 0, endpoint
        assert pinned.max_prompt_chars > 0, endpoint
        assert pinned.durations.allowed(), endpoint
        assert pinned.quality is None, "quality comes only from our own evaluation"
        has_price = pinned.usd_per_second_with_audio is not None
        assert has_price is (pinned.audio is VideoAudioSupport.OPTIONAL), endpoint
        if has_price:
            assert pinned.usd_per_second_with_audio is not None
            assert pinned.usd_per_second_with_audio > pinned.usd_per_second, endpoint


def test_the_catalogue_matches_the_nine_december_probe() -> None:
    assert len(PINNED_VIDEO_MODELS) == 10
    assert PINNED_VIDEO_MODELS[KLING_26].durations == DurationRule(fixed=(5, 10))
    assert PINNED_VIDEO_MODELS[WAN_26].durations == DurationRule(fixed=(5, 10, 15))
    assert PINNED_VIDEO_MODELS[KLING_3_STD].durations == DurationRule(min_seconds=3, max_seconds=15)
    # Quoted 10-second prices (9 Dec): audio off, then on.
    assert clip_cost_usd(PINNED_VIDEO_MODELS[KLING_3_STD], 10, audio=False) == Decimal("0.714")
    assert clip_cost_usd(PINNED_VIDEO_MODELS[KLING_3_STD], 10, audio=True) == Decimal("1.071")
    assert clip_cost_usd(PINNED_VIDEO_MODELS[SEEDANCE_25], 10, audio=False) == Decimal("2.647")


@pytest.mark.parametrize(
    ("rule", "seconds", "allowed"),
    [
        (DurationRule(fixed=(5, 10)), 5, True),
        (DurationRule(fixed=(5, 10)), 7, False),
        (DurationRule(fixed=(5, 10)), 0, False),
        (DurationRule(min_seconds=3, max_seconds=15), 3, True),
        (DurationRule(min_seconds=3, max_seconds=15), 15, True),
        (DurationRule(min_seconds=3, max_seconds=15), 2, False),
        (DurationRule(min_seconds=3, max_seconds=15), 16, False),
        (DurationRule(min_seconds=3, max_seconds=15), 0, False),
        (DurationRule(min_seconds=3, max_seconds=15), -1, False),
    ],
)
def test_a_duration_rule_allows_only_its_lengths(
    rule: DurationRule, seconds: int, allowed: bool
) -> None:
    assert rule.allows(seconds) is allowed


@pytest.mark.parametrize(
    "kwargs",
    [
        {},
        {"min_seconds": 0, "max_seconds": 0},
        {"min_seconds": 0, "max_seconds": 5},
        {"min_seconds": 6, "max_seconds": 5},
        {"fixed": (0, 5)},
        {"fixed": (-1,)},
    ],
)
def test_a_duration_rule_that_would_allow_zero_seconds_is_refused(
    kwargs: dict[str, Any],
) -> None:
    with pytest.raises(ValueError, match="DurationRule"):
        DurationRule(**kwargs)


def test_a_models_audio_support_follows_its_audio_price() -> None:
    for endpoint, pinned in PINNED_VIDEO_MODELS.items():
        priced = pinned.usd_per_second_with_audio is not None
        assert (pinned.audio is VideoAudioSupport.OPTIONAL) is priced, endpoint


def test_unknown_video_model_names_are_reported_not_skipped() -> None:
    assert unpinned_video_models((KLING_3_STD, "wan/v2.6/text-to-vdeo")) == (
        "wan/v2.6/text-to-vdeo",
    )
    assert unpinned_video_models((KLING_3_STD, WAN_26)) == ()
    assert unpinned_video_models(()) == ()


def test_the_worker_refuses_to_start_on_an_unpinned_video_model() -> None:
    settings = get_settings().model_copy(update={"video_models": (KLING_3_STD, "typo/model")})

    with pytest.raises(WorkerConfigError, match=r"VIDEO_MODELS.*typo/model"):
        check_worker_settings(settings)


@pytest.mark.usefixtures("typo_video_models")
async def test_the_api_refuses_to_start_on_an_unpinned_video_model() -> None:
    with pytest.raises(ValueError, match=r"VIDEO_MODELS.*typo/model"):
        async with lifespan(create_app()):
            pass


def test_a_model_without_an_audio_price_refuses_to_quote_sound() -> None:
    with pytest.raises(ValueError, match="no audio price"):
        PINNED_VIDEO_MODELS[WAN_26].rate(audio=True)


@pytest.mark.parametrize(
    ("model", "audio", "longest"),
    [
        (SEEDANCE_25, False, 9),  # 10 s is $2.65, over the cap
        (KLING_26, True, 10),  # fixed 5 or 10 s: $1.33 for 10 s
        (KLING_3_PRO, True, 15),  # 15 s with sound is $2.16
        (KLING_3_STD, False, 15),
        (WAN_30, False, 30),  # 30 s is $2.25
        (KLING_40, False, 19),  # 20 s is $2.52
        (WAN_26, False, 15),
    ],
)
def test_the_longest_clip_under_the_cap(model: str, audio: bool, longest: int) -> None:
    assert max_seconds_under_cap(PINNED_VIDEO_MODELS[model], CAP, audio=audio) == longest


def test_the_cost_at_the_cap_is_allowed_and_a_cent_below_it_is_not() -> None:
    pinned = PINNED_VIDEO_MODELS[SEEDANCE_25]
    cost_9s = clip_cost_usd(pinned, 9, audio=False)  # 2.385
    assert max_seconds_under_cap(pinned, cost_9s, audio=False) == 9
    assert max_seconds_under_cap(pinned, cost_9s - Decimal("0.001"), audio=False) == 8


def test_no_clip_fits_when_even_the_shortest_is_over_the_cap() -> None:
    assert (
        max_seconds_under_cap(PINNED_VIDEO_MODELS[SEEDANCE_25], Decimal("0.5"), audio=False) is None
    )


def test_the_list_keeps_the_configured_order_and_skips_unpinned_names() -> None:
    result = _list((WAN_26, "not/pinned", KLING_3_STD))
    assert [item.model for item in result.items] == [WAN_26, KLING_3_STD]
    assert result.max_cost_usd_per_clip == CAP


def test_the_list_states_lengths_prices_and_the_longest_clip_under_the_cap() -> None:
    result = _list((KLING_26, WAN_26), None, None)
    kling, wan = result.items
    assert kling.duration.is_fixed_list is True
    assert kling.duration.allowed_seconds == [5, 10]
    assert kling.audio is VideoAudioSupport.OPTIONAL
    assert kling.max_seconds_under_cap_with_audio == 10
    assert wan.audio is VideoAudioSupport.NONE
    assert wan.usd_per_second_with_audio is None
    assert wan.max_seconds_under_cap_with_audio is None
    assert wan.quality is None


@pytest.mark.parametrize(
    ("audio_filter", "expected"),
    [(VideoAudioFilter.WITH, [KLING_3_STD, KLING_26]), (VideoAudioFilter.WITHOUT, [WAN_26])],
)
def test_the_audio_filter_splits_models_by_their_audio_switch(
    audio_filter: VideoAudioFilter, expected: list[str]
) -> None:
    result = _list((KLING_3_STD, WAN_26, KLING_26), audio_filter, None)
    assert [item.model for item in result.items] == expected


def test_sorting_by_price_puts_the_cheapest_silent_clip_first() -> None:
    result = _list((KLING_26, WAN_26, KLING_3_STD), None, VideoSort.PRICE)
    assert [item.model for item in result.items] == [KLING_26, KLING_3_STD, WAN_26]


def test_sorting_by_quality_ranks_measured_first_and_unmeasured_last(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    measured = date(2026, 12, 20)
    scores = {WAN_26: Decimal("0.6"), KLING_26: Decimal("0.9")}
    patched = {
        name: (
            replace(pinned, quality=VideoQuality(scores[name], "set-1", measured))
            if name in scores
            else pinned
        )
        for name, pinned in PINNED_VIDEO_MODELS.items()
    }
    monkeypatch.setattr(video_models, "PINNED_VIDEO_MODELS", patched)

    result = _list((KLING_3_STD, WAN_26, KLING_26), None, VideoSort.QUALITY)

    assert [item.model for item in result.items] == [KLING_26, WAN_26, KLING_3_STD]
    assert result.items[0].quality is not None
    assert result.items[0].quality.score == Decimal("0.9")
    assert result.items[2].quality is None


def test_sorting_by_quality_with_nothing_measured_keeps_the_configured_order() -> None:
    result = _list((WAN_26, KLING_3_STD, KLING_26), None, VideoSort.QUALITY)
    assert [item.model for item in result.items] == [WAN_26, KLING_3_STD, KLING_26]


@pytest.mark.usefixtures("three_video_models")
async def test_the_route_lists_the_enabled_models(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders
) -> None:
    response = await client.get(VIDEO_MODELS, headers=auth("creator-a", world.a.tenant_id))

    assert response.status_code == 200
    body = response.json()
    assert [item["model"] for item in body["items"]] == [KLING_3_STD, WAN_26, KLING_26]
    assert body["max_cost_usd_per_clip"] == "2.50"


@pytest.mark.usefixtures("three_video_models")
async def test_the_route_applies_the_audio_filter_and_sort(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders
) -> None:
    headers = auth("creator-a", world.a.tenant_id)

    with_audio = await client.get(VIDEO_MODELS, params={"audio": "with"}, headers=headers)
    cheapest = await client.get(VIDEO_MODELS, params={"sort": "price"}, headers=headers)

    assert [item["model"] for item in with_audio.json()["items"]] == [KLING_3_STD, KLING_26]
    assert cheapest.json()["items"][0]["model"] == KLING_26


@pytest.mark.usefixtures("three_video_models")
@pytest.mark.parametrize("params", [{"audio": "both"}, {"sort": "newest"}, {"audio": ""}])
async def test_the_route_refuses_an_unknown_filter_or_sort(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders, params: dict[str, str]
) -> None:
    response = await client.get(
        VIDEO_MODELS, params=params, headers=auth("creator-a", world.a.tenant_id)
    )

    assert response.status_code == 422


async def test_the_route_lists_nothing_while_no_video_model_is_enabled(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders
) -> None:
    response = await client.get(VIDEO_MODELS, headers=auth("creator-a", world.a.tenant_id))

    assert response.status_code == 200
    assert response.json()["items"] == []


async def test_the_route_needs_a_signed_in_member(client: httpx.AsyncClient, world: World) -> None:
    response = await client.get(VIDEO_MODELS)

    assert response.status_code == 401


async def test_the_route_refuses_a_member_of_another_tenant(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders
) -> None:
    # Every role reads the list (it is the same for every tenant), so the tenant check is the one
    # thing that keeps it private: a token for tenant A naming tenant B is refused.
    response = await client.get(VIDEO_MODELS, headers=auth("creator-a", world.b.tenant_id))

    assert response.status_code == 403


@pytest.mark.usefixtures("three_video_models")
async def test_the_published_video_model_example_is_what_the_api_returns(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders
) -> None:
    # The frontend mocks from contracts/examples/video-models.json, so it must match the real
    # response, ordering included.
    example = json.loads((EXAMPLES / "video-models.json").read_text(encoding="utf-8"))

    response = await client.get(VIDEO_MODELS, headers=auth("creator-a", world.a.tenant_id))

    assert response.json() == example["video_models"]["body"]


KLING_3_STD_QUOTE = (
    "Standard self-serve rates in USD per second of output video at 720p: audio off (sound=off): "
    "$0.0714; audio on (sound=on): $0.1071. Total price = selected rate x output duration."
)
WAN_26_QUOTE = (
    "Standard self-serve rates in USD per video second: 720p: $0.0752; 1080p: $0.1129. Total "
    "price = selected rate x output duration in seconds."
)


def test_a_quote_that_states_the_pinned_rates_matches() -> None:
    assert quote_states_rates(PINNED_VIDEO_MODELS[KLING_3_STD], KLING_3_STD_QUOTE)
    assert quote_states_rates(PINNED_VIDEO_MODELS[WAN_26], WAN_26_QUOTE)


@pytest.mark.parametrize(
    ("model", "quote"),
    [
        (KLING_3_STD, KLING_3_STD_QUOTE.replace("$0.0714", "$0.0800")),  # silent rate changed
        (KLING_3_STD, KLING_3_STD_QUOTE.replace("$0.1071", "$0.1200")),  # audio rate changed
        (KLING_3_STD, KLING_3_STD_QUOTE.replace("$0.1071", "")),  # audio rate gone
        (WAN_26, WAN_26_QUOTE.replace("$0.0752", "$0.0900")),
        (WAN_26, ""),
        (WAN_26, "The price is not published."),
    ],
)
def test_a_quote_that_changed_or_lost_a_pinned_rate_does_not_match(model: str, quote: str) -> None:
    assert not quote_states_rates(PINNED_VIDEO_MODELS[model], quote)


def test_every_catalogue_rate_has_four_decimals_at_most() -> None:
    # They are Higgsfield's quoted rates, not a rounded guess: a stray fifth digit is a typo.
    for endpoint, pinned in PINNED_VIDEO_MODELS.items():
        for rate in (pinned.usd_per_second, pinned.usd_per_second_with_audio):
            if rate is not None:
                assert rate == rate.quantize(Decimal("0.0001")), endpoint


def test_the_default_model_is_marked_not_moved() -> None:
    result = _list((WAN_26, KLING_3_STD, KLING_26), default=KLING_3_STD)

    assert [item.model for item in result.items] == [WAN_26, KLING_3_STD, KLING_26]
    assert [item.is_default for item in result.items] == [False, True, False]


def test_no_model_is_the_default_when_none_is_set() -> None:
    assert not any(item.is_default for item in _list((WAN_26, KLING_26)).items)
