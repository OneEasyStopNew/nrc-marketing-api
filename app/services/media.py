# Decoded-signature image checks. The claimed type and file extension are never trusted.

import math
import warnings
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from fractions import Fraction
from io import BytesIO
from types import MappingProxyType
from typing import Final

from PIL import ExifTags, Image, ImageCms, ImageOps, UnidentifiedImageError

from app.core.config import Settings
from app.core.media_types import IMAGE_EXTENSIONS
from app.models.enums import ImageAdjustment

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
    except MediaRejectedError:
        # The caller's own refusal (a ValueError too): kept as it is.
        raise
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
                image = _flatten(image)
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


def _flatten(image: Image.Image) -> Image.Image:
    # An RGBA image laid on _JPEG_BACKGROUND, as RGB.
    flat = Image.new("RGB", image.size, _JPEG_BACKGROUND)
    flat.paste(image, mask=image.getchannel("A"))
    return flat


# ---- Uploaded images made ready for Instagram (NRC-15)
# Meta's IG User Media reference: JPEG, 8 MB, 4:5 to 1.91:1, 320 to 1440 px wide, sRGB; the
# content publishing guide: JPEG only, no extended JPEG such as MPO or JPS. Meta would rescale
# and convert colours itself, but then the post would differ from what was approved, so every
# change is made here, before validation and approval.

# Saved at the first of these qualities that fits the size limit.
_QUALITY_STEPS: Final = (_JPEG_QUALITY, 85, 80, 75, 70, 65, 60)
# Upscaling a tiny image to the minimum width more than this many times gives a blur nobody
# would approve: refused instead.
_MAX_UPSCALE: Final = 4
_ORIENTATION_TAG: Final = ExifTags.Base.Orientation
# Modes the colour conversion reads directly; anything else is converted to RGB(A) first.
_ICC_MODES: Final = frozenset({"RGB", "RGBA", "CMYK", "L"})


@dataclass(frozen=True, slots=True)
class JpegTarget:
    # What the network takes for one post format (from its capability record).
    min_width_px: int
    max_width_px: int
    min_aspect_ratio: Fraction
    max_aspect_ratio: Fraction
    max_bytes: int


@dataclass(frozen=True, slots=True)
class ConvertedImage:
    content: bytes
    # The image as uploaded (decoded type and size) and as stored.
    source: ImageInfo
    stored: ImageInfo
    quality: int
    adjustments: tuple[ImageAdjustment, ...]


def to_baseline_jpeg(content: bytes, *, target: JpegTarget, max_pixels: int) -> ConvertedImage:
    """Re-encode an uploaded image as one baseline sRGB JPEG inside target, decoding it once.

    The first picture only (MPO, multi-frame), turned upright from its EXIF orientation, colours
    converted to sRGB from an embedded ICC profile, transparency laid on white, no metadata. The
    width is brought into target's range keeping the aspect ratio, and an image narrower or
    wider than target's ratios gets white bars, never a crop, so approved text or faces stay
    whole. The quality steps down from 90 until the file fits. The same input always gives the
    same bytes (with the same Pillow, libjpeg and LittleCMS builds). CPU-bound: call through
    asyncio.to_thread from async code.

    Raises:
        MediaRejectedError: not a usable image, too small to upscale (MEDIA_TOO_SMALL), or over
            the size limit even at the lowest quality (MEDIA_TOO_LARGE).
    """
    adjustments: list[ImageAdjustment] = []
    with _decoded(content, max_pixels=max_pixels) as (source, opened):
        if getattr(opened, "n_frames", 1) > 1:
            # _decoded loaded the first frame; nothing reads the others.
            adjustments.append(ImageAdjustment.FIRST_FRAME_ONLY)
        if opened.getexif().get(_ORIENTATION_TAG, 1) != 1:
            adjustments.append(ImageAdjustment.ROTATED_UPRIGHT)
        icc_profile = opened.info.get("icc_profile")
        image = ImageOps.exif_transpose(opened)
        image = _to_srgb(image, icc_profile, adjustments)
        image = _fit_width_and_ratio(image, target, adjustments)
        # Nothing of the source's info (ICC, EXIF, XMP, comments) may reach the encoder.
        image.info.clear()
        encoded, quality = _encode_within(image, target.max_bytes)
    if quality != _QUALITY_STEPS[0]:
        adjustments.append(ImageAdjustment.QUALITY_REDUCED)
    width, height = image.size
    stored = ImageInfo(
        mime_type="image/jpeg",
        ext=IMAGE_EXTENSIONS["image/jpeg"],
        width_px=width,
        height_px=height,
    )
    return ConvertedImage(
        content=encoded,
        source=source,
        stored=stored,
        quality=quality,
        adjustments=tuple(adjustments),
    )


def _to_srgb(
    image: Image.Image, icc_profile: bytes | None, adjustments: list[ImageAdjustment]
) -> Image.Image:
    # RGB with no alpha left: from the ICC profile when there is a usable one, else read as
    # sRGB (what browsers and Instagram assume for an untagged image).
    original_mode = image.mode
    has_alpha = "A" in image.getbands() or "transparency" in image.info
    if image.mode not in _ICC_MODES:
        image = image.convert("RGBA" if has_alpha else "RGB")
    if icc_profile:
        try:
            # Not in place, so it returns the converted copy (None only with inPlace=True).
            converted = ImageCms.profileToProfile(
                image,
                ImageCms.ImageCmsProfile(BytesIO(icc_profile)),
                ImageCms.createProfile("sRGB"),
                outputMode="RGBA" if image.mode == "RGBA" else "RGB",
            )
        except ImageCms.PyCMSError, OSError, ValueError, TypeError:
            # A damaged profile, or one that does not match the pixels (an RGB profile on a
            # greyscale image): the pixels are read as sRGB, like an untagged image.
            converted = None
        if converted is not None:
            image = converted
            adjustments.append(ImageAdjustment.CONVERTED_TO_SRGB)
    if image.mode == "RGBA":
        if image.getchannel("A").getextrema() != (255, 255):
            adjustments.append(ImageAdjustment.ALPHA_FLATTENED)
        return _flatten(image)
    if original_mode not in {"RGB", "RGBA"}:
        adjustments.append(ImageAdjustment.CONVERTED_TO_RGB)
    return image if image.mode == "RGB" else image.convert("RGB")


def _scaled(value: int, numerator: int, denominator: int) -> int:
    # value * numerator / denominator rounded half up, in integers: no float differences.
    return (value * numerator + denominator // 2) // denominator


def _fit_width_and_ratio(
    image: Image.Image, target: JpegTarget, adjustments: list[ImageAdjustment]
) -> Image.Image:
    width, height = image.size
    shape = Fraction(width, height)
    too_narrow = shape < target.min_aspect_ratio
    too_wide = shape > target.max_aspect_ratio
    # The canvas at the image's own scale: the image plus white bars when its ratio is outside.
    canvas_width = math.ceil(height * target.min_aspect_ratio) if too_narrow else width
    canvas_height = math.ceil(width / target.max_aspect_ratio) if too_wide else height
    out_width = min(max(canvas_width, target.min_width_px), target.max_width_px)
    if out_width > canvas_width * _MAX_UPSCALE:
        raise MediaRejectedError(
            "MEDIA_TOO_SMALL",
            "The image is too small to enlarge for this post: it needs to be at least "
            f"{math.ceil(target.min_width_px / _MAX_UPSCALE)} px wide",
        )
    # The height at the new width, kept inside the ratios after rounding.
    out_height = min(
        max(
            _scaled(canvas_height, out_width, canvas_width),
            math.ceil(out_width / target.max_aspect_ratio),
        ),
        math.floor(out_width / target.min_aspect_ratio),
    )
    if too_narrow:
        content_size = (min(out_width, max(1, _scaled(width, out_height, height))), out_height)
    elif too_wide:
        content_size = (out_width, min(out_height, max(1, _scaled(height, out_width, width))))
    else:
        content_size = (out_width, out_height)
    if content_size != image.size:
        adjustments.append(
            ImageAdjustment.DOWNSCALED if content_size[0] < width else ImageAdjustment.UPSCALED
        )
        image = image.resize(content_size, Image.Resampling.LANCZOS)
    if content_size == (out_width, out_height):
        return image
    adjustments.append(ImageAdjustment.PADDED)
    canvas = Image.new("RGB", (out_width, out_height), _JPEG_BACKGROUND)
    canvas.paste(image, ((out_width - content_size[0]) // 2, (out_height - content_size[1]) // 2))
    return canvas


def _encode_within(image: Image.Image, max_bytes: int) -> tuple[bytes, int]:
    for quality in _QUALITY_STEPS:
        out = BytesIO()
        # Baseline (not progressive), fixed 4:2:0 chroma subsampling, no optimisation pass: the
        # same settings every time, so the same pixels give the same bytes.
        image.save(
            out,
            format="JPEG",
            quality=quality,
            subsampling="4:2:0",
            progressive=False,
            optimize=False,
        )
        if out.tell() <= max_bytes:
            return out.getvalue(), quality
    raise MediaRejectedError(
        "MEDIA_TOO_LARGE", "The image does not fit the network's file size limit"
    )
