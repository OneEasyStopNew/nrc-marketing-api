"""OCR for image validation (NRC-8): what the image says, and where each word is.

Amazon Textract DetectDocumentText reads the text with a box and a confidence for every word
(measured on 24 synthetic images on 30 Nov 2026: 611 of 615 words, mean box overlap 0.9; no
vision model placed boxes reliably, _context/NRC-8-image-eval-2026-11-30.md). The text goes
through the text rules, and the boxes are what the frontend draws. Confidence is a diagnostic,
never a compliance claim.

Runs only in workers. The Textract adapter (app.services.providers.textract_ocr) is imported only
for live mode, so the API process never loads boto3 through here.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final, Protocol

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.core.config import Settings
from app.schemas.validations import ImageRegion
from app.services.providers.base import ProviderOutputError

# Recorded on each image job and run and part of the reuse key, so a result can be traced to the
# engine and the way its output is used. Change it when the call or the parsing changes.
TEXTRACT_ENGINE_VERSION: Final = "textract-detect-document-text-v1"
SIMULATED_ENGINE_VERSION: Final = "simulator:ocr-v1"
SIMULATED_TEXT: Final = "SIMULATED OCR: no text was read from this image."


@dataclass(frozen=True, slots=True)
class OcrWord:
    text: str
    # x0, y0, x1, y1 as fractions (0..1) of the image's width and height, top-left origin.
    box: tuple[float, float, float, float]
    confidence: float | None = None


@dataclass(frozen=True, slots=True)
class OcrResult:
    """The text read, line by line in reading order, with each word's box."""

    lines: tuple[tuple[OcrWord, ...], ...]
    engine_version: str
    is_simulated: bool = False
    # Pages the engine billed for this read (DocumentMetadata.Pages; an image is one).
    pages: int = 1

    @property
    def words(self) -> tuple[OcrWord, ...]:
        return tuple(word for line in self.lines for word in line)

    def text(self) -> str:
        """Lines joined by a newline, words by a space: the text the rules read."""
        return "\n".join(" ".join(word.text for word in line) for line in self.lines)

    def word_offsets(self) -> list[tuple[int, int, OcrWord]]:
        """Each word with its [start, end) code-point offsets in text()."""
        offsets: list[tuple[int, int, OcrWord]] = []
        position = 0
        for index, line in enumerate(self.lines):
            if index:
                position += 1  # the newline
            for word_index, word in enumerate(line):
                if word_index:
                    position += 1  # the space
                offsets.append((position, position + len(word.text), word))
                position += len(word.text)
        return offsets

    def region_of(self, start: int, end: int) -> ImageRegion | None:
        """The box around the words that overlap [start, end), or None when none does."""
        boxes = [
            word.box for first, last, word in self.word_offsets() if first < end and last > start
        ]
        return _union(boxes)

    def low_confidence_words(self, minimum: float) -> int:
        return sum(
            1 for word in self.words if word.confidence is not None and word.confidence < minimum
        )


def _union(boxes: Sequence[tuple[float, float, float, float]]) -> ImageRegion | None:
    if not boxes:
        return None
    x0 = max(0.0, min(box[0] for box in boxes))
    y0 = max(0.0, min(box[1] for box in boxes))
    x1 = min(1.0, max(box[2] for box in boxes))
    y1 = min(1.0, max(box[3] for box in boxes))
    if x1 <= x0 or y1 <= y0:
        return None
    return ImageRegion(x=x0, y=y0, width=x1 - x0, height=y1 - y0)


class OcrProvider(Protocol):
    """One OCR engine. Implementations hold no per-image state."""

    engine_version: str
    is_simulated: bool

    async def read(self, image: bytes) -> OcrResult:
        """The text of one image. Raises a ProviderError subclass on failure."""
        ...


class _Box(BaseModel):
    # Textract's boxes can lie a little outside 0..1 for rotated text; the union clamps them.
    model_config = ConfigDict(extra="ignore", frozen=True)
    Left: float = Field(ge=-1, le=2, allow_inf_nan=False)
    Top: float = Field(ge=-1, le=2, allow_inf_nan=False)
    Width: float = Field(ge=0, le=2, allow_inf_nan=False)
    Height: float = Field(ge=0, le=2, allow_inf_nan=False)


class _Geometry(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True)
    BoundingBox: _Box


class _Relationship(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True)
    Type: str | None = None
    Ids: list[str] | None = None


class _Block(BaseModel):
    # Only the fields the parser reads; a block the response leaves a field out of, or sets to
    # null, is checked where it is used (a WORD needs its text and box).
    model_config = ConfigDict(extra="ignore", frozen=True)
    Id: str | None = None
    BlockType: str | None = None
    Text: str | None = None
    Confidence: float | None = Field(default=None, ge=0, le=100, allow_inf_nan=False)
    Geometry: _Geometry | None = None
    Relationships: list[_Relationship] | None = None


class _Metadata(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True)
    Pages: int = Field(default=1, ge=1, le=3000)


class _Response(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True)
    Blocks: list[_Block]
    DocumentMetadata: _Metadata = _Metadata()


def parse_textract(response: Mapping[str, Any]) -> OcrResult:
    """Lines of words with fraction boxes from a DetectDocumentText response.

    Raises:
        ProviderOutputError: the response is not the shape Textract documents (no block list, a
            null where a value is needed, a box or confidence that is not a finite number in
            range). The job fails at once: another try gives the same answer.
    """
    try:
        parsed = _Response.model_validate(response)
    except ValidationError:
        # Not chained: pydantic's message echoes the input, which holds the image's text.
        raise ProviderOutputError("The OCR response is not in the expected shape") from None
    blocks = parsed.Blocks
    by_id = {block.Id: block for block in blocks if block.Id is not None}
    lines: list[tuple[OcrWord, ...]] = []
    for block in blocks:
        if block.BlockType != "LINE":
            continue
        words: list[OcrWord] = []
        for relation in block.Relationships or []:
            if relation.Type != "CHILD":
                continue
            for child_id in relation.Ids or []:
                child = by_id.get(child_id)
                if child is not None and child.BlockType == "WORD":
                    words.append(_word(child))
        if words:
            lines.append(tuple(words))
    return OcrResult(
        lines=tuple(lines),
        engine_version=TEXTRACT_ENGINE_VERSION,
        pages=parsed.DocumentMetadata.Pages,
    )


def _word(block: _Block) -> OcrWord:
    if block.Text is None or block.Geometry is None:
        raise ProviderOutputError("The OCR response has a word without a box")
    raw = block.Geometry.BoundingBox
    box = (raw.Left, raw.Top, raw.Left + raw.Width, raw.Top + raw.Height)
    return OcrWord(text=block.Text, box=box, confidence=block.Confidence)


class SimulatedOcr:
    """SIMULATED OCR for local runs and tests: reads nothing, returns one labelled line. Never
    evidence; the run carries a coverage gap saying so."""

    engine_version = SIMULATED_ENGINE_VERSION
    is_simulated = True

    async def read(self, image: bytes) -> OcrResult:
        words = tuple(
            OcrWord(text=part, box=(0.05, 0.05, 0.95, 0.1)) for part in SIMULATED_TEXT.split()
        )
        return OcrResult(lines=(words,), engine_version=self.engine_version, is_simulated=True)


def _engine_version(mode: str) -> str | None:
    if mode == "live":
        return TEXTRACT_ENGINE_VERSION
    if mode == "simulator":
        return SIMULATED_ENGINE_VERSION
    return None


def engine_version_for(settings: Settings) -> str | None:
    """The engine version an image job pins for IMAGE_VALIDATION_MODE: a simulator run is never
    recorded (or reused) as a Textract run."""
    return _engine_version(settings.image_validation_mode)


def video_engine_version_for(settings: Settings) -> str | None:
    # The same for a video job: its frames are read by the engine VIDEO_VALIDATION_MODE names, even
    # when IMAGE_VALIDATION_MODE is another mode or off.
    return _engine_version(settings.video_validation_mode)


def ocr_from_settings(settings: Settings, *, mode: str | None = None) -> OcrProvider | None:
    """The OCR engine for a validation mode (IMAGE_VALIDATION_MODE unless `mode` names the video
    one); None when it is off.

    Raises:
        ProviderConfigError: never falls back to the simulator in live mode.
    """
    mode = settings.image_validation_mode if mode is None else mode
    if mode == "off":
        return None
    if mode == "simulator":
        return SimulatedOcr()
    # Imported here so the API process never loads boto3 or the adapter.
    from app.services.providers.textract_ocr import TextractOcr

    return TextractOcr.from_settings(settings)
