"""NRC-9 contrast estimate from a frame's pixels: synthetic Pillow images, no database."""

from io import BytesIO

import pytest
from PIL import Image, ImageDraw

from app.core.errors import VideoFrameError
from app.services.video_checks import VideoCheckInputError
from app.services.video_contrast import MAX_FRAME_PIXELS, MIN_CROP_SIDE_PX, measure_contrast

WHITE = (255, 255, 255)
BLACK = (0, 0, 0)
# The box of the synthetic text block below, as fractions of the 200 x 100 frame.
TEXT_BOX = (0.2, 0.3, 0.5, 0.6)


def encoded(image: Image.Image, image_format: str = "JPEG") -> bytes:
    out = BytesIO()
    image.save(out, format=image_format)
    return out.getvalue()


def text_block(ink: tuple[int, int, int], paper: tuple[int, int, int]) -> bytes:
    # A 200 x 100 frame with a solid block where the text is (a stand-in, not a rendering).
    image = Image.new("RGB", (200, 100), paper)
    ImageDraw.Draw(image).rectangle((40, 30, 99, 59), fill=ink)
    return encoded(image, "PNG")


def test_black_text_on_white_is_about_twenty_one() -> None:
    ratio = measure_contrast(text_block(BLACK, WHITE), TEXT_BOX)

    assert ratio == pytest.approx(21.0, abs=0.01)


def test_the_estimate_is_the_same_for_light_text_on_a_dark_background() -> None:
    assert measure_contrast(text_block(WHITE, BLACK), TEXT_BOX) == pytest.approx(21.0, abs=0.01)


def test_jpeg_noise_around_black_on_white_keeps_it_near_the_maximum() -> None:
    image = Image.open(BytesIO(text_block(BLACK, WHITE))).convert("RGB")

    ratio = measure_contrast(encoded(image, "JPEG"), TEXT_BOX)

    assert ratio is not None
    assert 15.0 < ratio <= 21.0


def test_light_grey_text_on_white_is_low() -> None:
    ratio = measure_contrast(text_block((200, 200, 200), WHITE), TEXT_BOX)

    assert ratio is not None
    # WCAG ratio of 200 grey on white is about 1.7.
    assert ratio == pytest.approx(1.7, abs=0.1)
    assert ratio < 4.5


def test_a_box_over_one_flat_colour_has_no_contrast() -> None:
    assert measure_contrast(encoded(Image.new("RGB", (200, 100), WHITE), "PNG"), TEXT_BOX) == 1.0


def test_an_empty_crop_gives_none() -> None:
    # A box with no area once padded and clamped is smaller than the minimum.
    frame = text_block(BLACK, WHITE)

    assert measure_contrast(frame, (0.5, 0.5, 0.5001, 0.5001)) is None


def test_a_crop_one_pixel_under_the_minimum_gives_none_and_the_minimum_gives_a_value() -> None:
    # 100 x 100 frame: padding is 1 px a side, so a box of side s pixels crops s + 2.
    frame = encoded(Image.new("RGB", (100, 100), WHITE), "PNG")
    side_at_minimum = (MIN_CROP_SIDE_PX - 2) / 100
    side_under = (MIN_CROP_SIDE_PX - 3) / 100

    assert measure_contrast(frame, (0.4, 0.4, 0.4 + side_at_minimum, 0.4 + side_at_minimum)) == 1.0
    assert measure_contrast(frame, (0.4, 0.4, 0.4 + side_under, 0.4 + side_under)) is None


def test_a_frame_of_exactly_the_pixel_limit_is_read_and_one_pixel_wider_is_refused() -> None:
    at_limit = encoded(Image.new("L", (3840, 2160), 255), "PNG")
    over_limit = encoded(Image.new("L", (3841, 2160), 255), "PNG")
    assert MAX_FRAME_PIXELS == 3840 * 2160

    assert measure_contrast(at_limit, (0.1, 0.1, 0.2, 0.2)) == 1.0
    with pytest.raises(VideoFrameError, match="over 8294400 pixels"):
        measure_contrast(over_limit, (0.1, 0.1, 0.2, 0.2))


def test_pillows_decompression_bomb_limit_stays_in_force(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Image, "MAX_IMAGE_PIXELS", 100)
    # Over twice the limit: Pillow raises; between the limit and twice it: it warns, and the
    # test run turns warnings into errors (the worker does the same, media.configure_pillow).
    over_twice = encoded(Image.new("L", (50, 50), 255), "PNG")
    between = encoded(Image.new("L", (12, 12), 255), "PNG")

    for frame in (over_twice, between):
        with pytest.raises(VideoFrameError, match="too many pixels"):
            measure_contrast(frame, TEXT_BOX)


def test_bytes_that_are_not_an_image_give_none() -> None:
    assert measure_contrast(b"not an image", TEXT_BOX) is None
    assert measure_contrast(b"", TEXT_BOX) is None


@pytest.mark.parametrize(
    "box",
    [
        (0.5, 0.1, 0.4, 0.2),
        (0.1, 0.5, 0.2, 0.4),
        (0.1, 0.1, 0.1, 0.2),
        (-0.1, 0.1, 0.2, 0.2),
        (0.1, 0.1, 1.1, 0.2),
        (float("nan"), 0.1, 0.2, 0.2),
    ],
)
def test_a_box_that_is_not_a_box_is_refused(box: tuple[float, float, float, float]) -> None:
    with pytest.raises(VideoCheckInputError, match="box must be fractions"):
        measure_contrast(text_block(BLACK, WHITE), box)
