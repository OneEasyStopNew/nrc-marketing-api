# The free estimate check asks Higgsfield for the price of every model's real prompt.

from decimal import Decimal
from typing import Any, cast

from app.services.providers.base import ImageRequest, ProviderRejectedError, VideoRequest
from app.services.providers.higgsfield import HiggsfieldProvider
from app.services.providers.higgsfield_video import HiggsfieldVideoProvider
from app.services.providers.pinned_models import PINNED_MODELS, max_brief_chars
from app.services.providers.pinned_video_models import PINNED_VIDEO_MODELS
from scripts import check_template_estimates as check


class _Image:
    def __init__(self, model: str, seen: list[tuple[str, ImageRequest]], refuse: bool) -> None:
        self._model, self._seen, self._refuse = model, seen, refuse
        self.closed = False

    async def estimate_cost_usd(self, request: ImageRequest) -> Decimal | None:
        self._seen.append((self._model, request))
        if self._refuse:
            raise ProviderRejectedError("refused")
        return Decimal("0.01")

    async def aclose(self) -> None:
        self.closed = True


class _Video:
    def __init__(self, model: str, seen: list[tuple[str, VideoRequest]]) -> None:
        self._model, self._seen = model, seen
        self.closes = 0

    async def estimate_cost_usd(self, request: VideoRequest) -> Decimal | None:
        self._seen.append((self._model, request))
        return Decimal("0.5")

    async def aclose(self) -> None:
        self.closes += 1


async def _run(*, refuse: bool = False) -> tuple[int, list[str], list[Any], list[Any]]:
    images: list[tuple[str, ImageRequest]] = []
    videos: list[tuple[str, VideoRequest]] = []
    printed: list[str] = []
    code = await check.check(
        lambda model: cast(HiggsfieldProvider, _Image(model, images, refuse)),
        lambda model: cast(HiggsfieldVideoProvider, _Video(model, videos)),
        images=PINNED_MODELS,
        videos=PINNED_VIDEO_MODELS,
        emit=printed.append,
    )
    return code, printed, images, videos


async def test_every_model_kind_and_ratio_is_estimated_with_its_real_prompt() -> None:
    code, printed, images, videos = await _run()

    assert code == 0
    assert printed[-1].endswith("requests accepted")
    sent = {(model, request.aspect_ratio) for model, request in images}
    for model, pinned in PINNED_MODELS.items():
        for ratio in check.IMAGE_RATIOS:
            assert (model, ratio) in sent
        # A model that takes both kinds is asked twice per ratio: once for each template.
        kinds = (pinned.no_text_template is not None) + (pinned.text_template is not None)
        assert sum(1 for name, _ in images if name == model) == kinds * len(check.IMAGE_RATIOS)
    # The longest brief the model takes goes in, so the prompt is the largest one admission lets by.
    longest = max(
        len(request.prompt) for model, request in images if model == "recraft/v4.1/text-to-image"
    )
    assert longest > max_brief_chars("recraft/v4.1/text-to-image")
    assert {model for model, _ in videos} == set(PINNED_VIDEO_MODELS)
    # A model with a sound price is asked for both; the others only silent.
    audio_models = {model for model, request in videos if request.audio}
    assert audio_models == {
        model
        for model, pinned in PINNED_VIDEO_MODELS.items()
        if pinned.usd_per_second_with_audio is not None
    }


async def test_a_refused_estimate_fails_the_check_and_names_the_model() -> None:
    code, printed, _, _ = await _run(refuse=True)

    assert code == 1
    failed = [line for line in printed if line.startswith("FAIL ")]
    assert failed
    assert all("image " in line for line in failed)
    assert any("ideogram/v4.0" in line for line in failed)


async def test_the_shared_video_client_is_closed_once() -> None:
    closers: list[_Video] = []

    def make_video(model: str) -> HiggsfieldVideoProvider:
        provider = _Video(model, [])
        closers.append(provider)
        return cast(HiggsfieldVideoProvider, provider)

    await check.check(
        lambda model: cast(HiggsfieldProvider, _Image(model, [], False)),
        make_video,
        images=[],
        videos=PINNED_VIDEO_MODELS,
        emit=lambda _: None,
    )

    assert sum(provider.closes for provider in closers) == 1
