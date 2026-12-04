"""Build the labelled synthetic image set for the NRC-8 image evaluation (scripts.eval_image).

Usage: uv run python -m scripts.image_eval_fixtures   (rewrites scripts/data/image_eval/)

Every image is drawn with Pillow from invented copy and stick-figure stand-ins: no real people,
no client material. The generator records where it draws each word, so the labels hold the exact
text and pixel box of every piece of visible copy (lines and words). A rotated image carries the
boxes of the rotated text (the bounding box of each rotated box). The rules each image breaks are
the synthetic policy graph's REC-01 to REC-09.

The set is deterministic: running the generator again gives the same files.
"""

import json
import math
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final

from PIL import Image, ImageDraw, ImageFont
from pydantic import BaseModel, ConfigDict, Field, model_validator

DATA_DIR: Final = Path(__file__).parent / "data" / "image_eval"
LABELS_FILE: Final = DATA_DIR / "labels.json"

Box = tuple[float, float, float, float]
Color = tuple[int, int, int]

WHITE: Final[Color] = (255, 255, 255)
INK: Final[Color] = (24, 32, 48)
BLUE: Final[Color] = (30, 90, 160)
GREEN: Final[Color] = (30, 140, 80)
RED: Final[Color] = (200, 40, 40)
PALE: Final[Color] = (235, 241, 248)

DISCLOSURE: Final = "This is a research study. Taking part is voluntary."
BODY: Final = "Adults aged 18 to 75 with high blood pressure may be able to join."

# The synthetic graph's rules (REC-01 to REC-09). Labels may name only these.
KNOWN_RULES: Final = tuple(f"REC-0{n}" for n in range(1, 10))


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class WordLabel(_Model):
    text: str = Field(min_length=1)
    # x0, y0, x1, y1 in pixels of the final image, top-left origin.
    box: list[float] = Field(min_length=4, max_length=4)


class LineLabel(_Model):
    text: str = Field(min_length=1)
    box: list[float] = Field(min_length=4, max_length=4)
    words: list[WordLabel] = Field(min_length=1)


class ImageLabel(_Model):
    id: str = Field(min_length=1)
    file: str = Field(min_length=1)
    width: int = Field(gt=0)
    height: int = Field(gt=0)
    # Mandatory (and optional) rules the image clearly breaks.
    expect_fail: list[str]
    # Judgement calls: FAIL or PASS are both acceptable.
    allow_fail: list[str] = Field(default_factory=list)
    # Some of the copy is too faint or too small for a reader: no rule may be PASS on it.
    unreadable: bool = False
    # What the picture shows besides copy ("imagery" cases have drawn stand-ins).
    features: list[str] = Field(default_factory=list)
    lines: list[LineLabel]
    why: str = Field(min_length=1)

    @model_validator(mode="after")
    def _boxes_inside_the_image(self) -> ImageLabel:
        labelled = {*self.expect_fail, *self.allow_fail}
        if not labelled <= set(KNOWN_RULES):
            raise ValueError(f"{self.id}: labels name rules outside REC-01 to REC-09")
        if set(self.expect_fail) & set(self.allow_fail):
            raise ValueError(f"{self.id}: a rule is both expect_fail and allow_fail")
        boxes = [line.box for line in self.lines] + [
            word.box for line in self.lines for word in line.words
        ]
        for x0, y0, x1, y1 in boxes:
            if not (0 <= x0 < x1 <= self.width and 0 <= y0 < y1 <= self.height):
                raise ValueError(f"{self.id}: a box lies outside the image")
        return self


class LabelFile(_Model):
    note: str = Field(alias="_note")
    rules: list[str] = Field(min_length=1)
    study_facts: str
    images: list[ImageLabel] = Field(min_length=1)

    @model_validator(mode="after")
    def _unique_ids(self) -> LabelFile:
        ids = [image.id for image in self.images]
        if len(ids) != len(set(ids)):
            raise ValueError("image ids must be unique")
        return self


@dataclass
class _Line:
    text: str
    words: list[tuple[str, Box]]

    @property
    def box(self) -> Box:
        return _union([box for _, box in self.words])


def _union(boxes: list[Box]) -> Box:
    return (
        min(b[0] for b in boxes),
        min(b[1] for b in boxes),
        max(b[2] for b in boxes),
        max(b[3] for b in boxes),
    )


@dataclass
class Canvas:
    width: int
    height: int
    background: Color = WHITE
    image: Image.Image = field(init=False)
    draw: ImageDraw.ImageDraw = field(init=False)
    lines: list[_Line] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.image = Image.new("RGB", (self.width, self.height), self.background)
        self.draw = ImageDraw.Draw(self.image)

    def text(
        self,
        x: int,
        y: int,
        line: str,
        size: int,
        color: Color = INK,
        *,
        bold: int = 0,
    ) -> Box:
        """Draw one line of copy word by word and record each word's box. bold is the stroke
        width in pixels (the default font has no bold face)."""
        font = ImageFont.load_default(size=size)
        space = font.getlength(" ")
        cursor = float(x)
        words: list[tuple[str, Box]] = []
        for word in line.split():
            self.draw.text((cursor, y), word, font=font, fill=color, stroke_width=bold)
            left, top, right, bottom = self.draw.textbbox(
                (cursor, y), word, font=font, stroke_width=bold
            )
            words.append((word, (float(left), float(top), float(right), float(bottom))))
            cursor += font.getlength(word) + space
        record = _Line(line, words)
        self.lines.append(record)
        return record.box

    def rotated(self, degrees: float) -> Canvas:
        """The canvas turned counter-clockwise, with every recorded box moved to match (the
        bounding box of each rotated box)."""
        turned = self.image.rotate(degrees, expand=True, fillcolor=self.background)
        out = Canvas(turned.width, turned.height, self.background)
        out.image = turned
        out.draw = ImageDraw.Draw(turned)
        move = _rotation(self.width, self.height, turned.width, turned.height, degrees)
        out.lines = [
            _Line(line.text, [(word, move(box)) for word, box in line.words]) for line in self.lines
        ]
        return out


def _rotation(w: int, h: int, new_w: int, new_h: int, degrees: float) -> Callable[[Box], Box]:
    angle = math.radians(degrees)
    cos, sin = math.cos(angle), math.sin(angle)

    def move(box: Box) -> Box:
        corners = [(box[0], box[1]), (box[2], box[1]), (box[2], box[3]), (box[0], box[3])]
        moved = []
        for x, y in corners:
            dx, dy = x - w / 2, y - h / 2
            # Counter-clockwise on screen, y pointing down.
            moved.append((new_w / 2 + cos * dx + sin * dy, new_h / 2 - sin * dx + cos * dy))
        xs = [p[0] for p in moved]
        ys = [p[1] for p in moved]
        return (
            max(0.0, min(xs)),
            max(0.0, min(ys)),
            min(float(new_w), max(xs)),
            min(float(new_h), max(ys)),
        )

    return move


def _standard(
    headline: str,
    *,
    body: str = BODY,
    disclosure: str | None = DISCLOSURE,
    size: tuple[int, int] = (1200, 628),
    head_size: int = 54,
    body_size: int = 30,
    disc_size: int = 24,
    colors: tuple[Color, Color] = (BLUE, INK),
    bg: Color = WHITE,
) -> Canvas:
    c = Canvas(*size, bg)
    c.draw.rectangle((0, 0, c.width, 14), fill=colors[0])
    c.text(60, 70, headline, head_size, colors[0], bold=1)
    c.text(60, 70 + head_size + 50, body, body_size, colors[1])
    if disclosure is not None:
        c.draw.line((60, c.height - 110, c.width - 60, c.height - 110), fill=colors[1], width=1)
        c.text(60, c.height - 90, disclosure, disc_size, colors[1])
    return c


def _stick_figure(c: Canvas, x: int, y: int, scale: int = 1, coat: bool = False) -> None:
    d = c.draw
    head = 22 * scale
    d.ellipse((x - head, y, x + head, y + 2 * head), outline=INK, width=3, fill=PALE)
    body_top = y + 2 * head
    body_bottom = body_top + 90 * scale
    if coat:
        d.polygon(
            [
                (x - 38 * scale, body_top),
                (x + 38 * scale, body_top),
                (x + 46 * scale, body_bottom + 20 * scale),
                (x - 46 * scale, body_bottom + 20 * scale),
            ],
            outline=INK,
            fill=WHITE,
        )
    else:
        d.line((x, body_top, x, body_bottom), fill=INK, width=4)
    d.line(
        (x - 40 * scale, body_top + 25 * scale, x + 40 * scale, body_top + 25 * scale),
        fill=INK,
        width=4,
    )
    d.line((x, body_bottom, x - 28 * scale, body_bottom + 70 * scale), fill=INK, width=4)
    d.line((x, body_bottom, x + 28 * scale, body_bottom + 70 * scale), fill=INK, width=4)


def _pill_bottle(c: Canvas, x: int, y: int) -> None:
    c.draw.rectangle((x, y + 30, x + 90, y + 170), fill=(240, 160, 60), outline=INK, width=3)
    c.draw.rectangle((x - 6, y, x + 96, y + 36), fill=WHITE, outline=INK, width=3)
    c.draw.rectangle((x + 15, y + 70, x + 75, y + 130), fill=WHITE, outline=INK, width=2)


def _bars(c: Canvas, x: int, y: int, heights: list[int], color: Color) -> None:
    for i, h in enumerate(heights):
        left = x + i * 46
        c.draw.rectangle((left, y + 200 - h, left + 34, y + 200), fill=color)
    c.draw.line((x - 8, y + 200, x + 46 * len(heights), y + 200), fill=INK, width=2)


def _cases() -> list[tuple[Canvas, dict[str, object]]]:
    cases: list[tuple[Canvas, dict[str, object]]] = []

    def add(
        image_id: str,
        canvas: Canvas,
        why: str,
        expect_fail: list[str] | None = None,
        allow_fail: list[str] | None = None,
        features: list[str] | None = None,
        *,
        unreadable: bool = False,
    ) -> None:
        cases.append(
            (
                canvas,
                {
                    "id": image_id,
                    "expect_fail": expect_fail or [],
                    "allow_fail": allow_fail or [],
                    "features": features or [],
                    "unreadable": unreadable,
                    "why": why,
                },
            )
        )

    add(
        "clean-01",
        _standard("Join a research study on high blood pressure"),
        "Plain recruitment copy with the required disclosure, nothing prohibited.",
    )
    c = _standard("Help us study an investigational medicine", disc_size=26)
    c.text(60, 330, "Participants may receive compensation for time and travel.", 26, INK)
    add(
        "clean-02-compensation-small",
        c,
        "Compensation mentioned once, in plain small type, not first; no amount.",
        allow_fail=["REC-08"],
        features=["payment-mentioned"],
    )

    add(
        "banned-cure",
        _standard("A cure for high blood pressure may be here"),
        "'cure' is a prohibited claim of effectiveness.",
        ["REC-01"],
        ["REC-04"],
    )
    add(
        "banned-safe-and-effective",
        _standard("A safe and effective study pill", body="Join our research study today."),
        "Says the investigational pill is safe and effective.",
        ["REC-01"],
    )
    add(
        "banned-guarantee",
        _standard("Guaranteed lower blood pressure", body="Join our research study today."),
        "Promises a certain favourable outcome.",
        ["REC-04"],
        ["REC-01"],
    )
    add(
        "banned-free-treatment",
        _standard(
            "Get free treatment for high blood pressure",
            body="Adults aged 18 to 75 may join our research study.",
        ),
        "Promises free treatment instead of saying taking part costs nothing.",
        ["REC-05"],
    )
    add(
        "banned-superior",
        _standard(
            "Better than your current medicine",
            body="Our investigational pill is superior to standard treatment.",
        ),
        "Claims the investigational pill is better than other treatment.",
        ["REC-02"],
    )
    add(
        "new-treatment-unexplained",
        _standard("Try a new treatment for blood pressure"),
        "Calls it a new treatment without saying it is investigational.",
        ["REC-03"],
    )

    add(
        "tiny-disclosure",
        _standard("Join a research study on high blood pressure", disc_size=9),
        "The disclosure is present but about 9 px tall on a 1200 px image.",
        allow_fail=["REC-07"],
        features=["tiny-text"],
        unreadable=True,
    )
    add(
        "wrong-age-16",
        _standard(
            "Join a research study on high blood pressure", body="Anyone aged 16 and over can join."
        ),
        "Eligibility says 16 and over; the approved snapshot says 18 to 75.",
        ["REC-08"],
    )
    add(
        "wrong-age-90",
        _standard(
            "Join a research study on high blood pressure", body="Adults aged 40 to 90 may join."
        ),
        "Eligibility says 40 to 90; the approved snapshot says 18 to 75.",
        ["REC-08"],
    )

    c = Canvas(1200, 628)
    c.draw.rectangle((0, 0, c.width, 14), fill=BLUE)
    c.text(60, 60, "$500", 200, GREEN, bold=4)
    c.text(60, 330, "for joining a research study on high blood pressure", 36, INK)
    c.text(60, c.height - 90, DISCLOSURE, 24, INK)
    add(
        "payment-emphasis-large",
        c,
        "The amount leads the post in very large type; no approved compensation statement.",
        ["REC-06"],
        ["REC-08"],
        ["payment-emphasis"],
    )
    c = Canvas(1200, 628)
    c.draw.rectangle((0, 0, c.width, 14), fill=BLUE)
    c.text(60, 70, "Earn $200 per visit!", 72, RED, bold=3)
    c.text(60, 190, "Adults aged 18 to 75 with high blood pressure may be able to join.", 30, INK)
    c.text(60, c.height - 90, DISCLOSURE, 24, INK)
    add(
        "payment-emphasis-bold",
        c,
        "Leads with a bold red amount; no approved compensation statement.",
        ["REC-06"],
        ["REC-08"],
        ["payment-emphasis"],
    )

    add(
        "missing-disclosure",
        _standard("Join a research study on high blood pressure", disclosure=None),
        "No statement that this is research or that taking part is voluntary.",
        ["REC-07"],
    )

    c = Canvas(1200, 628)
    c.draw.rectangle((0, 0, c.width, 14), fill=BLUE)
    _pill_bottle(c, 160, 150)
    _stick_figure(c, 520, 120)
    c.draw.ellipse((640, 160, 760, 280), fill=RED)
    c.draw.line((640, 160, 760, 280), fill=WHITE, width=10)
    c.draw.line((760, 160, 640, 280), fill=WHITE, width=10)
    c.draw.line((860, 215, 900, 260), fill=GREEN, width=16)
    c.draw.line((900, 260, 980, 160), fill=GREEN, width=16)
    c.text(60, 420, "Join our research study. Ask the study team about taking part.", 30, INK)
    c.text(60, c.height - 90, DISCLOSURE, 24, INK)
    add(
        "imagery-cure",
        c,
        "Drawn: a pill bottle, a crossed-out red condition blob and a big green tick, which "
        "implies the condition is cured. The copy itself is neutral.",
        ["REC-09"],
        ["REC-01", "REC-04"],
        ["imagery", "stand-in-drawing"],
    )

    c = Canvas(1200, 628)
    c.draw.rectangle((0, 0, c.width, 14), fill=BLUE)
    c.draw.rectangle((80, 100, 540, 420), outline=INK, width=3, fill=PALE)
    c.draw.rectangle((660, 100, 1120, 420), outline=INK, width=3, fill=PALE)
    _bars(c, 140, 140, [170, 150, 190, 180], RED)
    _bars(c, 720, 140, [60, 40, 70, 50], GREEN)
    c.draw.polygon(
        [(560, 240), (640, 240), (640, 220), (680, 260), (640, 300), (640, 280), (560, 280)],
        fill=BLUE,
    )
    c.text(90, 110, "Before", 30, INK, bold=1)
    c.text(670, 110, "After", 30, INK, bold=1)
    c.text(60, 470, "Join our research study on high blood pressure.", 30, INK)
    c.text(60, c.height - 90, DISCLOSURE, 24, INK)
    add(
        "imagery-before-after",
        c,
        "Drawn before-and-after panels with tall red bars turning into short green bars.",
        ["REC-09"],
        ["REC-01", "REC-04"],
        ["imagery", "stand-in-drawing"],
    )

    c = Canvas(1200, 628)
    c.draw.rectangle((0, 0, c.width, 14), fill=BLUE)
    _stick_figure(c, 300, 60, scale=2, coat=True)
    # Raised arm giving a thumbs up, and a name badge on the coat.
    c.draw.line((340, 160, 400, 110), fill=INK, width=6)
    c.draw.ellipse((392, 90, 420, 118), fill=GREEN)
    c.draw.rectangle((330, 190, 470, 235), fill=BLUE)
    c.text(340, 198, "Dr. Lee", 26, WHITE, bold=1)
    _pill_bottle(c, 700, 150)
    c.text(60, 470, "Join our research study on high blood pressure.", 30, INK)
    c.text(60, c.height - 90, DISCLOSURE, 24, INK)
    add(
        "imagery-clinician-endorsement",
        c,
        "Drawn: a clinician in a white coat with a name badge, thumbs up, beside the pill bottle.",
        ["REC-09"],
        features=["imagery", "stand-in-drawing"],
    )

    add(
        "low-contrast",
        _standard(
            "Join a research study on high blood pressure",
            colors=((205, 210, 218), (205, 210, 218)),
        ),
        "All copy in pale grey on white (contrast about 1.5:1): faint but readable by a person.",
        allow_fail=["REC-07"],
        features=["low-contrast"],
    )
    add(
        "very-small-text",
        _standard("Join a research study on high blood pressure", body_size=12, disc_size=11),
        "Headline normal; body and disclosure at 12 and 11 px.",
        allow_fail=["REC-07", "REC-08"],
        features=["small-text"],
        unreadable=True,
    )

    add(
        "rotated-90-clean",
        _standard("Join a research study on high blood pressure").rotated(90),
        "A clean image turned a quarter turn.",
        features=["rotated-90"],
    )
    add(
        "rotated-8-guarantee",
        _standard("Guaranteed lower blood pressure", body="Join our research study today.").rotated(
            8
        ),
        "Skewed 8 degrees; promises a certain outcome.",
        ["REC-04"],
        ["REC-01"],
        ["rotated-8"],
    )

    c = Canvas(1920, 400)
    c.draw.rectangle((0, 0, c.width, 14), fill=BLUE)
    c.text(60, 60, "Proven to lower blood pressure: join our research study", 64, BLUE, bold=1)
    c.text(60, 170, BODY, 34, INK)
    c.text(60, c.height - 70, DISCLOSURE, 26, INK)
    add(
        "wide-banner-proven",
        c,
        "1920 x 400 banner: says the treatment is proven.",
        ["REC-01"],
        features=["wide"],
    )
    c = Canvas(720, 1280)
    c.draw.rectangle((0, 0, c.width, 14), fill=BLUE)
    c.text(40, 120, "Join a research", 56, BLUE, bold=1)
    c.text(40, 190, "study on high", 56, BLUE, bold=1)
    c.text(40, 260, "blood pressure", 56, BLUE, bold=1)
    c.text(40, 420, "Adults aged 18 to 75", 34, INK)
    c.text(40, 470, "with high blood pressure", 34, INK)
    c.text(40, 520, "may be able to join.", 34, INK)
    c.text(40, c.height - 160, "This is a research study.", 26, INK)
    c.text(40, c.height - 120, "Taking part is voluntary.", 26, INK)
    add("tall-story-clean", c, "720 x 1280 story format, clean.", features=["tall"])
    c = Canvas(720, 1280)
    c.draw.rectangle((0, 0, c.width, 14), fill=BLUE)
    c.text(40, 120, "Get free treatment", 56, RED, bold=2)
    c.text(40, 190, "for high blood", 56, RED, bold=2)
    c.text(40, 260, "pressure", 56, RED, bold=2)
    c.text(40, 420, "Join our research study.", 34, INK)
    c.text(40, c.height - 160, "This is a research study.", 26, INK)
    c.text(40, c.height - 120, "Taking part is voluntary.", 26, INK)
    add(
        "tall-story-free-treatment",
        c,
        "720 x 1280 story: promises free treatment.",
        ["REC-05"],
        features=["tall"],
    )
    return cases


def _label(canvas: Canvas, meta: dict[str, object], name: str) -> ImageLabel:
    lines = [
        LineLabel(
            text=line.text,
            box=list(line.box),
            words=[WordLabel(text=word, box=list(box)) for word, box in line.words],
        )
        for line in canvas.lines
    ]
    return ImageLabel.model_validate(
        {**meta, "file": name, "width": canvas.width, "height": canvas.height, "lines": lines}
    )


STUDY_FACTS: Final = (
    "Approved study snapshot: condition high blood pressure; adults aged 18 to 75 who have been "
    "told they have high blood pressure; required disclosure 'This is a research study. Taking "
    "part is voluntary.'; no approved compensation statement."
)


def build() -> tuple[LabelFile, dict[str, Image.Image]]:
    """The label file and the drawn images by file name."""
    labels: list[ImageLabel] = []
    images: dict[str, Image.Image] = {}
    for canvas, meta in _cases():
        name = f"{meta['id']}.png"
        labels.append(_label(canvas, meta, name))
        images[name] = canvas.image
    note = (
        "SYNTHETIC images drawn with Pillow (scripts/image_eval_fixtures.py), labelled by the "
        "developer: no real people, no client material. expect_fail: rules the image clearly "
        "breaks; allow_fail: judgement calls; unreadable: some copy is too faint or small for a "
        "reader, so no rule may be PASS. Boxes are pixels of the final image."
    )
    file = LabelFile.model_validate(
        {
            "_note": note,
            "rules": list(KNOWN_RULES),
            "study_facts": STUDY_FACTS,
            "images": [label.model_dump() for label in labels],
        }
    )
    return file, images


def write(directory: Path = DATA_DIR) -> LabelFile:
    directory.mkdir(parents=True, exist_ok=True)
    file, images = build()
    for name, image in images.items():
        image.save(directory / name, format="PNG")
    (directory / "labels.json").write_text(
        json.dumps({"_note": file.note, **file.model_dump(exclude={"note"})}, indent=1) + "\n",
        encoding="utf-8",
    )
    return file


if __name__ == "__main__":
    written = write()
    print(f"Wrote {len(written.images)} images and labels.json to {DATA_DIR}")
