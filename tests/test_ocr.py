# OCR for image validation (NRC-8): the words, their offsets and boxes, the Textract response
# parser and its error mapping. No network.

from typing import Any

import pytest
from botocore.exceptions import ClientError

from app.core.config import Settings
from app.services.providers.base import (
    ProviderConfigError,
    ProviderOutputError,
    ProviderRateLimitedError,
    ProviderRejectedError,
    ProviderUnavailableError,
)
from app.services.providers.ocr import (
    SIMULATED_TEXT,
    OcrResult,
    OcrWord,
    SimulatedOcr,
    ocr_from_settings,
    parse_textract,
)
from app.services.providers.textract_ocr import TextractOcr
from scripts.image_eval_fixtures import LABELS_FILE, ImageLabel, LabelFile

REQUIRED: dict[str, Any] = {
    "database_url": "postgresql+asyncpg://x:x@localhost/x",
    "worker_database_url": "postgresql+asyncpg://x:x@localhost/x",
    "cognito_region": "us-east-1",
    "cognito_user_pool_id": "us-east-1_test",
    "cognito_client_ids": "client",
    "required_scope": "nrc/api",
}


def _settings(**overrides: Any) -> Settings:
    return Settings(_env_file=None, **{**REQUIRED, **overrides})


def _word(text: str, left: float, top: float = 0.1, confidence: float | None = 99.0) -> OcrWord:
    return OcrWord(text, (left, top, left + 0.1, top + 0.05), confidence)


TWO_LINES = OcrResult(
    lines=(
        (_word("A", 0.1), _word("safe", 0.2), _word("pill", 0.3)),
        (_word("Join", 0.1, 0.3), _word("today.", 0.2, 0.3)),
    ),
    engine_version="test",
)


def _block(block_id: str, kind: str, **fields: Any) -> dict[str, Any]:
    return {"Id": block_id, "BlockType": kind, **fields}


def _geometry(left: float, top: float, width: float, height: float) -> dict[str, Any]:
    return {"BoundingBox": {"Left": left, "Top": top, "Width": width, "Height": height}}


# ---- text, offsets and regions


def test_text_joins_words_by_a_space_and_lines_by_a_newline() -> None:
    assert TWO_LINES.text() == "A safe pill\nJoin today."


def test_every_word_offset_points_at_that_word_in_the_text() -> None:
    text = TWO_LINES.text()

    offsets = TWO_LINES.word_offsets()

    assert [word.text for _, _, word in offsets] == ["A", "safe", "pill", "Join", "today."]
    for start, end, word in offsets:
        assert text[start:end] == word.text


def test_a_span_gets_the_box_around_the_words_it_touches() -> None:
    text = TWO_LINES.text()
    start = text.index("safe")

    region = TWO_LINES.region_of(start, start + len("safe pill"))

    assert region is not None
    assert (region.x, region.y) == pytest.approx((0.2, 0.1))
    assert region.width == pytest.approx(0.2)
    assert region.height == pytest.approx(0.05)


def test_a_span_across_two_lines_covers_both() -> None:
    text = TWO_LINES.text()

    region = TWO_LINES.region_of(text.index("pill"), text.index("Join") + 4)

    assert region is not None
    assert region.y == pytest.approx(0.1)
    assert region.y + region.height == pytest.approx(0.35)


def test_a_span_outside_every_word_has_no_region() -> None:
    assert TWO_LINES.region_of(500, 510) is None
    assert OcrResult(lines=(), engine_version="x").region_of(0, 3) is None


def test_a_span_touching_only_the_space_between_words_has_no_region() -> None:
    text = TWO_LINES.text()
    gap = text.index(" ")

    assert TWO_LINES.region_of(gap, gap + 1) is None


def test_a_box_leaving_the_image_is_clamped_and_a_flat_one_dropped() -> None:
    off = OcrResult(lines=(((OcrWord("x", (-0.1, 0.9, 1.2, 1.4))),),), engine_version="x")
    flat = OcrResult(lines=(((OcrWord("x", (0.5, 0.5, 0.5, 0.9))),),), engine_version="x")

    region = off.region_of(0, 1)

    assert region is not None
    assert (region.x, region.width, region.y, region.height) == pytest.approx((0, 1, 0.9, 0.1))
    assert flat.region_of(0, 1) is None


def test_low_confidence_words_are_counted_and_an_unscored_word_is_not() -> None:
    result = OcrResult(
        lines=(
            (
                _word("a", 0.1, confidence=79.9),
                _word("b", 0.2, confidence=80.0),
                _word("c", 0.3, confidence=None),
            ),
        ),
        engine_version="x",
    )

    assert result.low_confidence_words(80.0) == 1
    assert result.low_confidence_words(0.0) == 0


# ---- the Textract response


def _response() -> dict[str, Any]:
    return {
        "Blocks": [
            _block("p", "PAGE"),
            _block(
                "l1",
                "LINE",
                Text="Free treatment",
                Relationships=[{"Type": "CHILD", "Ids": ["w1", "w2"]}],
            ),
            _block(
                "w1", "WORD", Text="Free", Confidence=99.5, Geometry=_geometry(0.1, 0.2, 0.1, 0.05)
            ),
            _block(
                "w2",
                "WORD",
                Text="treatment",
                Confidence=70.0,
                Geometry=_geometry(0.25, 0.2, 0.2, 0.05),
            ),
            _block("l2", "LINE", Text="Join", Relationships=[{"Type": "CHILD", "Ids": ["w3"]}]),
            _block("w3", "WORD", Text="Join", Geometry=_geometry(0.1, 0.4, 0.1, 0.05)),
        ]
    }


def test_the_parser_builds_lines_of_words_with_fraction_boxes_and_confidence() -> None:
    result = parse_textract(_response())

    assert result.text() == "Free treatment\nJoin"
    first = result.lines[0][0]
    assert first.box == pytest.approx((0.1, 0.2, 0.2, 0.25))
    assert first.confidence == 99.5
    assert result.lines[1][0].confidence is None
    assert not result.is_simulated


def test_a_line_with_no_word_children_is_skipped() -> None:
    response = {"Blocks": [_block("l", "LINE", Text="x", Relationships=[])]}

    assert parse_textract(response).lines == ()


@pytest.mark.parametrize(
    "response",
    [{}, {"Blocks": "no"}, {"Blocks": None}],
)
def test_a_response_without_a_block_list_is_a_malformed_answer(response: dict[str, Any]) -> None:
    with pytest.raises(ProviderOutputError, match="expected shape"):
        parse_textract(response)


def test_a_null_relationships_list_is_an_empty_line_not_a_crash() -> None:
    response = {"Blocks": [_block("l", "LINE", Text="x", Relationships=None)]}

    assert parse_textract(response).lines == ()


@pytest.mark.parametrize("confidence", ["high", float("nan"), float("inf"), -1.0, 100.5])
def test_a_confidence_that_is_not_a_number_in_range_is_a_malformed_answer(
    confidence: object,
) -> None:
    response = _response()
    response["Blocks"][2]["Confidence"] = confidence

    with pytest.raises(ProviderOutputError, match="expected shape") as caught:
        parse_textract(response)

    # The text of the image is not copied into the error.
    assert "Free" not in str(caught.value)


@pytest.mark.parametrize("left", ["x", None, float("nan")])
def test_a_box_edge_that_is_not_a_finite_number_is_a_malformed_answer(left: object) -> None:
    response = _response()
    response["Blocks"][2]["Geometry"]["BoundingBox"]["Left"] = left

    with pytest.raises(ProviderOutputError, match="expected shape"):
        parse_textract(response)


def test_a_word_without_a_box_is_a_malformed_answer() -> None:
    response = _response()
    del response["Blocks"][2]["Geometry"]

    with pytest.raises(ProviderOutputError, match="word without a box"):
        parse_textract(response)


# ---- the adapter


class FakeTextract:
    def __init__(self, outcome: Any) -> None:
        self.outcome = outcome
        self.documents: list[bytes] = []

    def detect_document_text(self, *, Document: dict[str, bytes]) -> Any:
        self.documents.append(Document["Bytes"])
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return self.outcome


def _error(code: str, status: int = 400) -> ClientError:
    response: Any = {
        "Error": {"Code": code, "Message": "secret text of the request"},
        "ResponseMetadata": {"HTTPStatusCode": status},
    }
    return ClientError(response, "DetectDocumentText")


def _adapter(client: object, call_budget_seconds: float = 5) -> TextractOcr:
    return TextractOcr(
        client=client,  # type: ignore[arg-type]  # a fake with detect_document_text() only
        call_budget_seconds=call_budget_seconds,
    )


async def test_the_adapter_sends_the_bytes_and_parses_the_answer() -> None:
    client = FakeTextract(_response())

    result = await _adapter(client).read(b"PNG")

    assert client.documents == [b"PNG"]
    assert result.text() == "Free treatment\nJoin"


@pytest.mark.parametrize(
    ("code", "status", "expected", "retryable"),
    [
        ("ThrottlingException", 400, ProviderRateLimitedError, True),
        ("ProvisionedThroughputExceededException", 400, ProviderRateLimitedError, True),
        ("InternalServerError", 500, ProviderUnavailableError, True),
        ("Whatever", 503, ProviderUnavailableError, True),
        ("AccessDeniedException", 403, ProviderConfigError, False),
        ("UnrecognizedClientException", 400, ProviderConfigError, False),
        ("UnsupportedDocumentException", 400, ProviderRejectedError, False),
        ("DocumentTooLargeException", 400, ProviderRejectedError, False),
        ("BadDocumentException", 400, ProviderRejectedError, False),
        ("SomethingNew", 400, ProviderRejectedError, False),
    ],
)
async def test_each_textract_error_maps_to_retry_or_give_up(
    code: str, status: int, expected: type[Exception], retryable: bool
) -> None:
    client = FakeTextract(_error(code, status))

    with pytest.raises(expected, match=code if code != "Whatever" else "Whatever") as caught:
        await _adapter(client).read(b"PNG")

    assert caught.value.retryable is retryable  # type: ignore[attr-defined]  # ProviderError
    # The provider's own message can echo the request: only the code is kept.
    assert "secret" not in str(caught.value)


async def test_a_call_past_its_budget_is_unavailable() -> None:
    import time

    class Slow:
        def detect_document_text(self, *, Document: dict[str, bytes]) -> Any:
            time.sleep(0.3)
            return _response()

    with pytest.raises(ProviderUnavailableError, match="did not answer in time"):
        await _adapter(Slow(), 0.05).read(b"x")


# ---- the simulator and the factory


async def test_the_simulator_reads_one_labelled_line_and_says_so() -> None:
    result = await SimulatedOcr().read(b"anything")

    assert result.is_simulated
    assert result.text() == SIMULATED_TEXT
    assert result.words[0].text == "SIMULATED"


def test_the_factory_follows_the_mode() -> None:
    assert ocr_from_settings(_settings()) is None
    assert isinstance(
        ocr_from_settings(_settings(image_validation_mode="simulator", app_env="local")),
        SimulatedOcr,
    )
    live = ocr_from_settings(_settings(image_validation_mode="live"))
    assert isinstance(live, TextractOcr)
    assert not live.is_simulated


@pytest.mark.parametrize(
    ("field", "bad"),
    [
        ("ocr_timeout_seconds", 0),
        ("ocr_timeout_seconds", 121),
        ("ocr_min_word_confidence", -1),
        ("ocr_min_word_confidence", 101),
    ],
)
def test_the_ocr_settings_are_bounded(field: str, bad: float) -> None:
    with pytest.raises(ValueError, match=field):
        _settings(**{field: bad})


# ---- boxes after rotation and at every aspect ratio (acceptance criterion 3)


def _labelled() -> list[ImageLabel]:
    return LabelFile.model_validate_json(LABELS_FILE.read_text(encoding="utf-8")).images


def _read_as_textract_would(image: ImageLabel) -> OcrResult:
    # Textract answers fractions of the image it was given, whatever its size or turn; so the
    # labelled pixel boxes divided by the image size are exactly what it would return.
    lines = tuple(
        tuple(
            OcrWord(
                word.text,
                (
                    word.box[0] / image.width,
                    word.box[1] / image.height,
                    word.box[2] / image.width,
                    word.box[3] / image.height,
                ),
                99.0,
            )
            for word in line.words
        )
        for line in image.lines
    )
    return OcrResult(lines=lines, engine_version="test")


@pytest.mark.parametrize("image", _labelled(), ids=lambda image: image.id)
def test_every_words_region_is_its_box_as_fractions_of_the_stored_image(image: ImageLabel) -> None:
    # Rotated 90 and 8 degrees, 1920x400, 720x1280, and the rest of the set.
    read = _read_as_textract_would(image)

    for start, end, word in read.word_offsets():
        region = read.region_of(start, end)
        assert region is not None
        assert (region.x, region.y) == pytest.approx(word.box[:2])
        assert (region.x + region.width, region.y + region.height) == pytest.approx(word.box[2:])
        assert 0 <= region.x <= 1
        assert 0 <= region.y <= 1
        assert region.x + region.width <= 1.0 + 1e-9
        assert region.y + region.height <= 1.0 + 1e-9


@pytest.mark.parametrize(
    "image_id", ["rotated-8-guarantee", "wide-banner-proven", "tall-story-clean"]
)
def test_a_phrase_over_several_words_gets_the_box_around_them_in_any_shape_of_image(
    image_id: str,
) -> None:
    image = next(item for item in _labelled() if item.id == image_id)
    read = _read_as_textract_would(image)
    text = read.text()
    first_line = image.lines[0]
    phrase = " ".join(word.text for word in first_line.words[:2])
    start = text.index(phrase)

    region = read.region_of(start, start + len(phrase))

    assert region is not None
    left = min(w.box[0] for w in first_line.words[:2]) / image.width
    right = max(w.box[2] for w in first_line.words[:2]) / image.width
    assert (region.x, region.x + region.width) == pytest.approx((left, right))
