# The request body of every pinned video model comes from its VideoRequestSpec, and each spec equals
# the input schema in Higgsfield's public docs (read 14 Dec 2026). Higgsfield ignores a field a
# model does not have, so a wrong name is never an error: these tests are the only check.

import json
from dataclasses import dataclass
from decimal import Decimal
from typing import cast

import httpx
import pytest
from pydantic import SecretStr

from app.models.enums import VideoAudioSupport
from app.services.providers.base import FetchedVideo, ProviderJobStatus, VideoRequest
from app.services.providers.higgsfield_video import HiggsfieldVideoProvider
from app.services.providers.pinned_video_models import (
    PINNED_VIDEO_MODELS,
    PinnedVideoModel,
)
from app.services.video_models import list_video_models

REQUEST_ID = "d7e6c0f3-6699-4f6c-bb45-2ad7fd9158ff"


@dataclass(frozen=True)
class DocsSchema:
    # Field names and the values the docs list for the fields the catalogue depends on.
    fields: frozenset[str]
    aspect_ratios: frozenset[str]
    audio_field: str | None
    prompt_chars: int | None = None


def _schema(
    fields: str, ratios: str = "", audio: str | None = None, chars: int | None = None
) -> DocsSchema:
    return DocsSchema(frozenset(fields.split()), frozenset(ratios.split()), audio, chars)


_KLING_RATIOS = "16:9 9:16 1:1"
_WAN_RATIOS = "16:9 9:16 1:1 4:3 3:4 adaptive"
_SEEDANCE_RATIOS = "16:9 9:16 1:1 4:3 3:4 21:9"
DOCS: dict[str, DocsSchema] = {
    "kling-video/v3.0/std/text-to-video": _schema(
        "prompt duration aspect_ratio sound cfg_scale multi_shots multi_prompt elements",
        _KLING_RATIOS,
        "sound",
        2500,
    ),
    "kling-video/v3.0/pro/text-to-video": _schema(
        "prompt duration aspect_ratio sound cfg_scale multi_shots multi_prompt elements",
        _KLING_RATIOS,
        "sound",
        2500,
    ),
    "kling-video/v2.6/pro/text-to-video": _schema(
        "prompt duration aspect_ratio sound cfg_scale", _KLING_RATIOS, "sound"
    ),
    "wan/v2.7/text-to-video": _schema(
        "prompt duration resolution aspect_ratio audio_url prompt_extend negative_prompt seed",
        "16:9 9:16 1:1 4:3 3:4",
    ),
    "wan/v2.6/text-to-video": _schema(
        "prompt duration resolution audio_url multi_shots prompt_extend seed"
    ),
    "alibaba/wan-3.0/text-to-video": _schema(
        "prompt duration resolution aspect_ratio generate_audio enable_thinking seed",
        _WAN_RATIOS,
        "generate_audio",
    ),
    "bytedance/seedance-2.5/text-to-video": _schema(
        "prompt duration resolution aspect_ratio bitrate_mode output_format generate_audio",
        _SEEDANCE_RATIOS,
        "generate_audio",
    ),
    "bytedance/seedance-2.0/text-to-video": _schema(
        "prompt duration resolution aspect_ratio generate_audio",
        _SEEDANCE_RATIOS,
        "generate_audio",
    ),
}
# No public docs page (14 Dec 2026): the spec holds what the probes and the estimate accepted.
UNDOCUMENTED = frozenset({"kling-video/v4.0/text-to-video", "kling-video/v4.0-flash/text-to-video"})


def test_every_pinned_model_has_a_docs_schema_or_is_listed_as_undocumented() -> None:
    assert set(PINNED_VIDEO_MODELS) == set(DOCS) | UNDOCUMENTED


@pytest.mark.parametrize("model", sorted(DOCS))
def test_the_spec_names_exactly_the_fields_the_docs_list(model: str) -> None:
    pinned, docs = PINNED_VIDEO_MODELS[model], DOCS[model]
    spec = pinned.spec
    assert spec.sends_resolution == ("resolution" in docs.fields)
    assert spec.sends_aspect_ratio == ("aspect_ratio" in docs.fields)
    switch = spec.audio_switch
    assert (None if switch is None else switch.field) == docs.audio_field
    if docs.audio_field is not None:
        assert docs.audio_field in docs.fields


@pytest.mark.parametrize("model", sorted(DOCS))
def test_the_offered_ratios_are_ones_the_docs_list(model: str) -> None:
    pinned, docs = PINNED_VIDEO_MODELS[model], DOCS[model]
    if docs.aspect_ratios:
        assert pinned.aspect_ratios <= docs.aspect_ratios
    else:
        # No ratio field: nothing is sent and only the one shape the clip comes in is offered.
        assert pinned.aspect_ratios == {"16:9"}


@pytest.mark.parametrize("model", sorted(DOCS))
def test_a_prompt_bound_is_never_above_the_docs_limit(model: str) -> None:
    docs_limit = DOCS[model].prompt_chars
    if docs_limit is not None:
        assert PINNED_VIDEO_MODELS[model].max_prompt_chars <= docs_limit


def test_the_switch_values_match_the_field_type_the_docs_give() -> None:
    kling = PINNED_VIDEO_MODELS["kling-video/v3.0/std/text-to-video"].spec.audio_switch
    wan = PINNED_VIDEO_MODELS["alibaba/wan-3.0/text-to-video"].spec.audio_switch
    # Kling refuses a boolean; Wan 3.0 and Seedance take one.
    assert kling is not None
    assert (kling.on, kling.off) == ("on", "off")
    assert wan is not None
    assert (wan.on, wan.off) == (True, False)


def test_a_model_cannot_list_a_sound_price_without_an_audio_field() -> None:
    kling = PINNED_VIDEO_MODELS["kling-video/v3.0/std/text-to-video"]
    no_switch = PINNED_VIDEO_MODELS["wan/v2.7/text-to-video"].spec
    with pytest.raises(ValueError, match="no audio field"):
        PinnedVideoModel(
            label=kling.label,
            resolution=kling.resolution,
            audio=VideoAudioSupport.OPTIONAL,
            durations=kling.durations,
            max_prompt_chars=kling.max_prompt_chars,
            usd_per_second=kling.usd_per_second,
            usd_per_second_with_audio=kling.usd_per_second_with_audio,
            price_checked_at=kling.price_checked_at,
            spec=no_switch,
        )


async def _body_sent(model: str, *, audio: bool, ratio: str = "16:9") -> dict[str, object]:
    pinned = PINNED_VIDEO_MODELS[model]
    seen: list[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        return httpx.Response(200, json={"status": "queued", "request_id": REQUEST_ID})

    async def fetcher(url: str, *, allowed_hosts: frozenset[str], max_bytes: int) -> FetchedVideo:
        raise AssertionError("no fetch in this test")

    provider = HiggsfieldVideoProvider(
        client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        base_url="https://api.higgsfield.ai/",
        model=model,
        api_key_id=SecretStr("kid-123"),
        api_key_secret=SecretStr("ksecret-456"),
        fetcher=fetcher,
        allowed_output_hosts=frozenset({"cdn.example.com"}),
        max_output_bytes=5678,
    )
    seconds = pinned.durations.allowed()[0]
    result = await provider.submit(
        VideoRequest(
            prompt="A calm porch scene.",
            aspect_ratio=ratio,
            duration_seconds=seconds,
            audio=audio,
            idempotency_key="job-key-1",
        )
    )
    assert result.status is ProviderJobStatus.QUEUED
    return cast(dict[str, object], json.loads(seen[0].content))


@pytest.mark.parametrize("model", sorted(PINNED_VIDEO_MODELS))
async def test_a_silent_body_holds_only_the_fields_of_the_spec(model: str) -> None:
    pinned = PINNED_VIDEO_MODELS[model]
    body = await _body_sent(model, audio=False)
    expected = {"prompt", "duration"}
    if pinned.spec.sends_resolution:
        expected.add("resolution")
    if pinned.spec.sends_aspect_ratio:
        expected.add("aspect_ratio")
    if pinned.spec.audio_switch is not None:
        expected.add(pinned.spec.audio_switch.field)
    assert set(body) == expected
    if pinned.spec.audio_switch is not None:
        # A silent clip always sends the model's own off value, never leaves it to the default.
        assert body[pinned.spec.audio_switch.field] == pinned.spec.audio_switch.off


@pytest.mark.parametrize(
    ("model", "field", "off"),
    [
        ("kling-video/v3.0/pro/text-to-video", "sound", "off"),
        ("alibaba/wan-3.0/text-to-video", "generate_audio", False),
        ("bytedance/seedance-2.0/text-to-video", "generate_audio", False),
        ("bytedance/seedance-2.5/text-to-video", "generate_audio", False),
    ],
)
async def test_a_silent_request_sends_the_off_value_under_the_models_own_name(
    model: str, field: str, off: object
) -> None:
    body = await _body_sent(model, audio=False)
    assert body[field] == off
    assert type(body[field]) is type(off)


@pytest.mark.parametrize("model", ["wan/v2.7/text-to-video", "kling-video/v4.0/text-to-video"])
async def test_a_model_without_an_audio_field_sends_none_and_a_silent_request_is_accepted(
    model: str,
) -> None:
    body = await _body_sent(model, audio=False)
    assert not {"sound", "generate_audio", "audio"} & set(body)


async def test_a_model_without_a_ratio_field_sends_no_ratio() -> None:
    body = await _body_sent("wan/v2.6/text-to-video", audio=False)
    assert "aspect_ratio" not in body


async def test_a_ratio_only_some_models_have_is_sent_to_them() -> None:
    body = await _body_sent("bytedance/seedance-2.0/text-to-video", audio=False, ratio="21:9")
    assert body["aspect_ratio"] == "21:9"


def test_the_catalogue_says_which_models_may_still_carry_sound() -> None:
    listed = list_video_models(tuple(PINNED_VIDEO_MODELS), None, _cap(), None, None)
    may = {item.model for item in listed.items if item.may_contain_sound}
    assert may == {
        "wan/v2.7/text-to-video",
        "wan/v2.6/text-to-video",
        "kling-video/v4.0/text-to-video",
        "kling-video/v4.0-flash/text-to-video",
    }


def test_the_catalogue_lists_every_ratio_of_the_picked_model_and_no_other() -> None:
    listed = list_video_models(tuple(PINNED_VIDEO_MODELS), None, _cap(), None, None)
    by_model = {item.model: item.aspect_ratios for item in listed.items}
    assert by_model["wan/v2.7/text-to-video"] == ["16:9", "1:1", "3:4", "4:3", "9:16"]
    assert by_model["bytedance/seedance-2.0/text-to-video"] == [
        "16:9",
        "1:1",
        "21:9",
        "3:4",
        "4:3",
        "9:16",
    ]
    assert by_model["kling-video/v3.0/std/text-to-video"] == ["16:9", "1:1", "9:16"]
    assert by_model["wan/v2.6/text-to-video"] == ["16:9"]


def _cap() -> Decimal:
    return Decimal("2.50")
