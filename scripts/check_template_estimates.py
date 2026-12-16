"""Free check that every model's real prompt is accepted by Higgsfield's /estimate.

  uv run python -m scripts.check_template_estimates [--only images|videos]

For each pinned image model, each kind of draft it takes (no image text, image text) and each
ratio the post formats use, and for each pinned video model with and without sound, it builds the
request exactly as the worker does (style template around a brief at the model's own brief limit,
the longest image text) and asks /estimate for the price. Nothing is generated and nothing is
billed. A line that is not OK means a deployed job on that model would fail at the estimate.

The key, the Authorization header and every URL stay out of the output.
"""

import argparse
import asyncio
import sys
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from decimal import Decimal
from typing import Final

from app.core.config import Settings, get_settings
from app.models.enums import FORMAT_SPECS
from app.schemas.common import MAX_IMAGE_TEXT_CHARS
from app.services.providers.base import ImageRequest, ProviderError, VideoRequest
from app.services.providers.higgsfield import (
    HiggsfieldEstimateNotPricedError,
    HiggsfieldProvider,
    create_provider,
)
from app.services.providers.higgsfield_video import (
    HiggsfieldVideoProvider,
    create_video_providers,
)
from app.services.providers.pinned_models import PINNED_MODELS, max_brief_chars
from app.services.providers.pinned_video_models import (
    PINNED_VIDEO_MODELS,
    max_video_brief_chars,
)
from app.services.providers.prompt_templates import build_prompt, video_template

FAILED: Final = 1
# The ratios the post formats produce for images (FORMAT_SPECS), so a new format shows up here.
IMAGE_RATIOS: Final = tuple(sorted({spec.aspect_ratio for spec in FORMAT_SPECS.values()}))
# One line of the longest allowed text: the template quotes each line, so one long line and six
# short ones both fit the limit; the long one is the larger prompt.
LONGEST_IMAGE_TEXT: Final = ("y" * MAX_IMAGE_TEXT_CHARS,)

ImageProviderFactory = Callable[[str], HiggsfieldProvider]
VideoProviderFactory = Callable[[str], HiggsfieldVideoProvider]


@dataclass(frozen=True, slots=True)
class Line:
    ok: bool
    text: str


async def _image_lines(model: str, make: ImageProviderFactory) -> list[Line]:
    pinned = PINNED_MODELS[model]
    brief = "x" * max_brief_chars(model)
    lines: list[Line] = []
    provider = make(model)
    try:
        for kind, template, image_text in (
            ("no_text", pinned.no_text_template, ()),
            ("text", pinned.text_template, LONGEST_IMAGE_TEXT),
        ):
            if template is None:
                continue
            for ratio in IMAGE_RATIOS:
                prompt = build_prompt(template, brief, ratio, image_text)
                request = ImageRequest(
                    prompt=prompt,
                    width_px=1080,
                    height_px=1080,
                    aspect_ratio=ratio,
                    idempotency_key="nrc-template-estimate",
                )
                label = f"image {model} {kind} {ratio} chars={len(prompt)}"
                lines.append(await _estimate_image(label, provider, request, pinned.price_is_fixed))
    finally:
        await provider.aclose()
    return lines


async def _estimate_image(
    label: str, provider: HiggsfieldProvider, request: ImageRequest, price_is_fixed: bool
) -> Line:
    try:
        usd = await provider.estimate_cost_usd(request)
    except HiggsfieldEstimateNotPricedError:
        # Token-priced (Marketing Studio): no dollar quote; the job is priced at the reserve.
        return Line(not price_is_fixed, f"{label} no dollar quote (token-priced)")
    except ProviderError as error:
        return Line(False, f"{label} error={error.code}")
    return Line(usd is not None, f"{label} usd={usd}")


async def _video_lines(model: str, make: VideoProviderFactory) -> list[Line]:
    pinned = PINNED_VIDEO_MODELS[model]
    brief = "x" * max_video_brief_chars(pinned)
    seconds = pinned.durations.allowed()[0]
    lines: list[Line] = []
    # Not closed here: the video providers share one client, which `check` closes once at the end.
    provider = make(model)
    for audio in (False, True):
        if audio and pinned.usd_per_second_with_audio is None:
            continue
        prompt = build_prompt(video_template(audio=audio), brief, "16:9")
        for ratio in sorted(pinned.aspect_ratios):
            request = VideoRequest(
                prompt=prompt,
                aspect_ratio=ratio,
                duration_seconds=seconds,
                audio=audio,
                idempotency_key="nrc-template-estimate",
            )
            label = f"video {model} audio={audio} {ratio} {seconds}s chars={len(prompt)}"
            lines.append(await _estimate_video(label, provider, request))
    return lines


async def _estimate_video(
    label: str, provider: HiggsfieldVideoProvider, request: VideoRequest
) -> Line:
    try:
        usd: Decimal | None = await provider.estimate_cost_usd(request)
    except ProviderError as error:
        return Line(False, f"{label} error={error.code}")
    return Line(usd is not None, f"{label} usd={usd}")


async def check(
    make_image: ImageProviderFactory,
    make_video: VideoProviderFactory,
    *,
    images: Iterable[str],
    videos: Iterable[str],
    emit: Callable[[str], None] = print,
) -> int:
    failed = 0
    lines: list[Line] = []
    for model in images:
        lines.extend(await _image_lines(model, make_image))
    closer: HiggsfieldVideoProvider | None = None
    for model in videos:
        closer = closer or make_video(model)
        lines.extend(await _video_lines(model, make_video))
    if closer is not None:
        await closer.aclose()
    for line in lines:
        emit(("OK   " if line.ok else "FAIL ") + line.text)
        failed += not line.ok
    emit(f"{len(lines) - failed} of {len(lines)} requests accepted")
    return FAILED if failed else 0


def _factories(
    settings: Settings, videos: Iterable[str]
) -> tuple[ImageProviderFactory, VideoProviderFactory]:
    models = tuple(videos)
    # One provider set for every video model (none built when there is no video model to check).
    providers = create_video_providers(settings, models) if models else {}
    return (lambda model: create_provider(settings, model=model)), lambda model: providers[model]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--only", choices=("images", "videos"))
    args = parser.parse_args(argv)
    settings = get_settings()
    images = () if args.only == "videos" else tuple(PINNED_MODELS)
    videos = () if args.only == "images" else tuple(PINNED_VIDEO_MODELS)
    make_image, make_video = _factories(settings, videos)
    return asyncio.run(check(make_image, make_video, images=images, videos=videos))


if __name__ == "__main__":
    sys.exit(main())
