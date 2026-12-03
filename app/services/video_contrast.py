"""Text contrast of a video frame (NRC-9), estimated from the pixels of the box OCR found.

Pure and synchronous: Pillow only, no I/O. It decodes and crops a JPEG, so the caller (the video
job) runs it through `asyncio.to_thread`, once per frame, never on the event loop.

This is an ESTIMATE, not a measurement of the designer's colours. The crop is turned into grey
levels (Pillow's "L": ITU-R 601 luma of the gamma-coded channels, read as an sRGB grey), the 5th
and 95th percentile levels stand for the darker and the lighter side (text and background, in
whichever order), and the WCAG 2.x ratio of the two is returned. Anti-aliasing, gradients,
video compression noise and busy backgrounds all bias it, usually towards a lower ratio, and a
box that holds little text (the percentile then lands on the background on both sides) towards 1.
A value near the threshold is a measured value to show a reviewer, not a verdict. It is never an
approved policy value: the thresholds it is compared against come from settings marked DEMO until
the approved policy bundle carries them.
"""

import math
from io import BytesIO
from typing import Final

from PIL import Image, UnidentifiedImageError

from app.core.errors import VideoFrameError
from app.services.video_checks import Box, VideoCheckInputError, contrast_ratio

# The box is widened by this fraction of the frame's width and height on each side, so the
# anti-aliased edge of the letters and a little of the background are inside the crop.
BOX_PADDING_FRACTION: Final = 0.01
# A crop with a shorter side than this (pixels) holds too few pixels to say anything.
MIN_CROP_SIDE_PX: Final = 8
# The darker and lighter side of the box, as percentiles of its grey levels: not the extremes,
# which one stray pixel of compression noise would set.
DARK_PERCENTILE: Final = 5
LIGHT_PERCENTILE: Final = 95
# A frame over this many pixels is refused before it is decoded (8,294,400 is 4K). Frames come
# from sampling, which never makes one larger than the upload limit, so this is a backstop.
MAX_FRAME_PIXELS: Final = 8_294_400
_GREY_LEVELS: Final = 256
_PERCENT: Final = 100


def _percentile_level(histogram: list[int], percentile: int) -> int:
    # The grey level at or below which `percentile` percent of the pixels lie.
    total = sum(histogram)
    rank = max(1, math.ceil(percentile * total / _PERCENT))
    seen = 0
    for level, count in enumerate(histogram):
        seen += count
        if seen >= rank:
            return level
    return _GREY_LEVELS - 1


def _crop_bounds(box: Box, width: int, height: int) -> tuple[int, int, int, int]:
    x0, y0, x1, y1 = box
    pad_x, pad_y = BOX_PADDING_FRACTION * width, BOX_PADDING_FRACTION * height
    return (
        max(0, math.floor(x0 * width - pad_x)),
        max(0, math.floor(y0 * height - pad_y)),
        min(width, math.ceil(x1 * width + pad_x)),
        min(height, math.ceil(y1 * height + pad_y)),
    )


def measure_contrast(jpeg: bytes, box: Box) -> float | None:
    """The estimated WCAG contrast ratio (1 to 21) inside `box` of the frame, or None.

    `box` is x0, y0, x1, y1 as fractions of the frame. None means no reading: the crop is smaller
    than MIN_CROP_SIDE_PX, or the bytes are not a decodable image (the caller then reports the
    contrast as unmeasured, which can never pass).

    Raises:
        VideoCheckInputError: the box is not a box.
        VideoFrameError: the frame is over MAX_FRAME_PIXELS (or Pillow's decompression-bomb
            limit): refused, not decoded.
    """
    x0, y0, x1, y1 = box
    # Checked first: ValueError below means "not an image" and must not swallow this.
    if not all(0.0 <= edge <= 1.0 for edge in box) or x0 >= x1 or y0 >= y1:
        raise VideoCheckInputError("box must be fractions from 0 to 1 with x0 < x1 and y0 < y1")
    try:
        with Image.open(BytesIO(jpeg)) as image:
            # The header gives the size without decoding any pixels.
            if image.width * image.height > MAX_FRAME_PIXELS:
                raise VideoFrameError(f"A video frame is over {MAX_FRAME_PIXELS} pixels.")
            left, upper, right, lower = _crop_bounds(box, image.width, image.height)
            if min(right - left, lower - upper) < MIN_CROP_SIDE_PX:
                return None
            grey = image.crop((left, upper, right, lower)).convert("L")
    except Image.DecompressionBombError, Image.DecompressionBombWarning:
        raise VideoFrameError("A video frame has too many pixels.") from None
    except UnidentifiedImageError, OSError, SyntaxError, ValueError:
        return None
    histogram = grey.histogram()
    dark = _percentile_level(histogram, DARK_PERCENTILE)
    light = _percentile_level(histogram, LIGHT_PERCENTILE)
    return contrast_ratio((light, light, light), (dark, dark, dark))
