# Decoded-signature image checks. The claimed type and file extension are never trusted.

import warnings
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from io import BytesIO
from types import MappingProxyType
from typing import Final

from PIL import Image, ImageOps, UnidentifiedImageError

from app.core.config import Settings
from app.core.media_types import IMAGE_EXTENSIONS

# Pillow format name to MIME type; extensions come from app.core.media_types.
_FORMAT_TYPES = {
    "PNG": "image/png",
    "JPEG": "image/jpeg",
    # Some cameras and phones write JPEGs that Pillow reports as MPO.
    "MPO": "image/jpeg",
}
_FORMATS = {name: (mime, IMAGE_EXTENSIONS[mime]) for name, mime in _FORMAT_TYPES.items()}


@dataclass(frozen=True, slots=True)
class ImageInfo:
    mime_type: str
    ext: str
    width_px: int
    height_px: int


class MediaRejectedError(ValueError):
    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(message)


def configure_pillow(settings: Settings) -> None:
    # Process-wide, so every Image.open() in the API or worker has a limit, not only ours.
    # Call once at startup (API lifespan, worker main), before any image is opened.
    Image.MAX_IMAGE_PIXELS = settings.max_image_pixels
    # Pillow only warns between the limit and twice the limit; refuse those images too.
    warnings.simplefilter("error", Image.DecompressionBombWarning)


def inspect_header(content: bytes) -> ImageInfo:
    # Format and size from the header, plus Pillow's structural verify(). Never decodes pixels.
    if not content:
        raise MediaRejectedError("MEDIA_EMPTY", "The file is empty")
    try:
        with Image.open(BytesIO(content)) as probe:
            image_format = probe.format or ""
            if image_format not in _FORMATS:
                raise MediaRejectedError(
                    "MEDIA_UNSUPPORTED_TYPE", "This image type is not supported"
                )
            width, height = probe.size
            probe.verify()
    except MediaRejectedError:
        raise
    except (Image.DecompressionBombWarning, Image.DecompressionBombError) as exc:
        raise MediaRejectedError("MEDIA_TOO_LARGE", "The image has too many pixels") from exc
    except (UnidentifiedImageError, OSError, SyntaxError, ValueError) as exc:
        raise MediaRejectedError(
            "MEDIA_CORRUPT", "The file is not a valid, complete image"
        ) from exc
    mime_type, ext = _FORMATS[image_format]
    return ImageInfo(mime_type=mime_type, ext=ext, width_px=width, height_px=height)


@contextmanager
def _decoded(content: bytes, *, max_pixels: int) -> Iterator[tuple[ImageInfo, Image.Image]]:
    """Check the header and the pixel cap, then decode fully; one place maps Pillow's errors.

    Errors raised while the caller works on the image are mapped the same way.
    """
    info = inspect_header(content)
    if info.width_px * info.height_px > max_pixels:
        raise MediaRejectedError("MEDIA_TOO_LARGE", "The image has too many pixels")
    try:
        with Image.open(BytesIO(content)) as image:
            # Decode fully so truncated data is caught, not just a valid header.
            image.load()
            yield info, image
    except (Image.DecompressionBombWarning, Image.DecompressionBombError) as exc:
        raise MediaRejectedError("MEDIA_TOO_LARGE", "The image has too many pixels") from exc
    except (UnidentifiedImageError, OSError, SyntaxError, ValueError) as exc:
        raise MediaRejectedError(
            "MEDIA_CORRUPT", "The file is not a valid, complete image"
        ) from exc


def inspect_image(content: bytes, *, max_pixels: int) -> ImageInfo:
    # CPU-bound: call through asyncio.to_thread from async code.
    with _decoded(content, max_pixels=max_pixels) as (info, _):
        return info


# Generated images are re-encoded as one of these (the format spec's mime_type).
_STORED_FORMATS: Final[Mapping[str, str]] = MappingProxyType(
    {"image/png": "PNG", "image/jpeg": "JPEG"}
)
# JPEG has no alpha: transparent pixels are laid on white, like most viewers show them.
_JPEG_BACKGROUND: Final = (255, 255, 255)
_JPEG_QUALITY: Final = 90


@dataclass(frozen=True, slots=True)
class FittedImage:
    content: bytes
    # The image as received (decoded type and size) and as stored (at the format's size and
    # stored type).
    source: ImageInfo
    stored: ImageInfo


def fit_to_format(
    content: bytes, *, width_px: int, height_px: int, max_pixels: int, mime_type: str
) -> FittedImage:
    """Verify the image, center-crop it to the format's aspect ratio, resize it to the format's
    exact size and re-encode it as mime_type (PNG, or JPEG for Instagram), decoding it once.

    The same input always gives the same bytes (so checksums are stable) and no metadata
    survives. CPU-bound: call through asyncio.to_thread from async code.

    Raises:
        MediaRejectedError: the input is not a usable image.
        ValueError: mime_type is not a stored image type (a format spec bug).
    """
    stored_format = _STORED_FORMATS.get(mime_type)
    if stored_format is None:
        raise ValueError(f"unsupported stored image type {mime_type!r}")
    with _decoded(content, max_pixels=max_pixels) as (source, opened):
        image = ImageOps.exif_transpose(opened)
        # Pillow only writes ICC and EXIF data it finds in info, so a fresh copy drops them.
        has_alpha = "A" in image.getbands() or "transparency" in image.info
        image = image.convert("RGBA" if has_alpha else "RGB")
        image.info.clear()
        width, height = image.size
        # Integer math on purpose: no float rounding differences between machines.
        if width * height_px > height * width_px:
            crop_width = height * width_px // height_px
            left = (width - crop_width) // 2
            box = (left, 0, left + crop_width, height)
        else:
            crop_height = width * height_px // width_px
            top = (height - crop_height) // 2
            box = (0, top, width, top + crop_height)
        image = image.crop(box).resize((width_px, height_px), Image.Resampling.LANCZOS)
        out = BytesIO()
        if stored_format == "JPEG":
            if image.mode == "RGBA":
                flat = Image.new("RGB", image.size, _JPEG_BACKGROUND)
                flat.paste(image, mask=image.getchannel("A"))
                image = flat
            # Baseline JPEG, sRGB assumed (no ICC profile), which is what Instagram expects.
            image.save(out, format="JPEG", quality=_JPEG_QUALITY)
        else:
            image.save(out, format="PNG", compress_level=6)
    stored = ImageInfo(
        mime_type=mime_type,
        ext=IMAGE_EXTENSIONS[mime_type],
        width_px=width_px,
        height_px=height_px,
    )
    return FittedImage(content=out.getvalue(), source=source, stored=stored)
