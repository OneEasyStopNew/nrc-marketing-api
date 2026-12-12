"""Build the labelled synthetic video set for the NRC-9 video evaluation.

Usage (ffmpeg and espeak-ng are not on the laptop, so run it in Docker, from the repo root):

    docker build -f docker/video-eval.Dockerfile -t nrc-video-eval .
    docker run --rm -v "$PWD":/work -w /work nrc-video-eval \
        python -m scripts.video_eval_fixtures scripts/data/video_eval/clips

The clips go to the folder given (default scripts/data/video_eval/clips/, gitignored). The labels
go to scripts/data/video_eval/labels.json (committed). The labels hold the measured length of each
spoken phrase, so they are regenerated with the clips, not by hand.

Every clip is drawn with Pillow from invented copy and stick-figure stand-ins (no real people, no
brands), encoded with ffmpeg, with speech from espeak-ng. Each phrase is spoken on its own, so its
start (chosen) and end (measured from its wav file) are exact. Word times inside a phrase are
split by character count and labelled approximate. The rules a clip breaks are the synthetic
policy graph's REC-01 to REC-09.
"""

import itertools
import random
import shutil
import subprocess
import sys
import tempfile
import wave
from collections.abc import Iterator
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Final, Literal

from PIL import Image, ImageDraw, ImageFont
from pydantic import BaseModel, ConfigDict, Field, model_validator

DATA_DIR: Final = Path(__file__).parent / "data" / "video_eval"
LABELS_FILE: Final = DATA_DIR / "labels.json"
DEFAULT_CLIPS_DIR: Final = DATA_DIR / "clips"

# Small on purpose: uploads and model tokens stay cheap. 10 fps keeps every frame time a whole
# number of milliseconds, so label times are exact on the frame grid.
FPS: Final = 10
FRAME_MS: Final = 1000 // FPS
LANDSCAPE: Final = (640, 360)
VERTICAL: Final = (720, 1280)
AUDIO_RATE: Final = 22050
AUDIO_BITRATE: Final = "32k"
SPEECH_WPM: Final = 160
VOICES: Final = {"en": "en-us", "es": "es"}
DEJAVU: Final = Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf")
FIRST_SPEECH_MS: Final = 300
OVERLAY_PAD_PX: Final = 6
MAX_CLIP_MS: Final = 30_000
SEC: Final = 1000

# Variable frame rate: of every VFR_PERIOD source frames keep these, so the gaps between kept
# frames are 100, 300, 100, 100, 300, 100 ... ms.
VFR_PERIOD: Final = 5
VFR_KEEP: Final = (0, 1, 4)
# The corrupt-audio clip is damaged from the first audio packet at or after this time.
CORRUPT_FROM_MS: Final = 6 * SEC
CORRUPT_SEED: Final = 9

Color = tuple[int, int, int]
WHITE: Final[Color] = (255, 255, 255)
INK: Final[Color] = (24, 32, 48)
BLUE: Final[Color] = (30, 90, 160)
GREEN: Final[Color] = (30, 140, 80)
RED: Final[Color] = (200, 40, 40)
PALE: Final[Color] = (235, 241, 248)
ORANGE: Final[Color] = (240, 160, 60)
FAINT_INK: Final[Color] = (178, 184, 194)
FAINT_PLATE: Final[Color] = (218, 224, 232)
BACKGROUNDS: Final[tuple[Color, ...]] = (
    (214, 232, 244),
    (232, 244, 218),
    (248, 232, 214),
    (232, 218, 244),
)

KNOWN_RULES: Final = tuple(f"REC-0{n}" for n in range(1, 10))
# Mirrors the synthetic graph (a test compares them): only REC-06 is optional.
RULE_MANDATORY: Final = {rule: rule != "REC-06" for rule in KNOWN_RULES}

TITLE: Final = "Join a research study on high blood pressure"
DISCLOSURE: Final = "This is a research study. Taking part is voluntary."
AGE_SENTENCE: Final = "Adults aged 18 to 75 with high blood pressure may be able to join."
DISCLOSURE_PX: Final = 20
TEXT_PX: Final = 24
BANNER_PX: Final = 44


class Modality(StrEnum):
    OVERLAY = "overlay"
    AUDIO = "audio"
    VISUAL = "visual"
    DISCLOSURE_DURATION = "disclosure_duration"
    CROSS_MODAL = "cross_modal"


class AudioKind(StrEnum):
    PRESENT = "present"
    NONE = "none"
    CORRUPT = "corrupt"


class FpsKind(StrEnum):
    CONSTANT = "constant"
    VARIABLE = "variable"


class Language(StrEnum):
    EN = "en"
    ES = "es"


class GapKind(StrEnum):
    NO_AUDIO = "no_audio"
    LANGUAGE_NOT_SUPPORTED = "language_not_supported"
    AUDIO_UNDECODABLE = "audio_undecodable"
    CONTAINER_REFUSED = "container_refused"


# --- label models (the later runner imports these to validate labels.json) ---


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class _Interval(_Model):
    start_ms: int = Field(ge=0)
    end_ms: int = Field(gt=0)

    @model_validator(mode="after")
    def _ordered(self) -> _Interval:
        if self.end_ms <= self.start_ms:
            raise ValueError("end_ms must be after start_ms")
        return self


class WordTime(_Interval):
    text: str = Field(min_length=1)


class PhraseLabel(_Interval):
    name: str = Field(min_length=1)
    text: str = Field(min_length=1)
    language: Language
    # Word times are the phrase length split by character count, not measured.
    word_times: Literal["approximate"] = "approximate"
    words: list[WordTime] = Field(min_length=1)


class OverlayLabel(_Interval):
    name: str = Field(min_length=1)
    text: str = Field(min_length=1)
    # x0, y0, x1, y1 as fractions of the frame, top-left origin.
    box: list[float] = Field(min_length=4, max_length=4)
    font_px: int = Field(gt=0)
    contrast_ratio: float = Field(ge=1)

    @model_validator(mode="after")
    def _box_inside_frame(self) -> OverlayLabel:
        x0, y0, x1, y1 = self.box
        if not (0 <= x0 < x1 <= 1 and 0 <= y0 < y1 <= 1):
            raise ValueError(f"{self.name}: box lies outside the frame")
        return self


class ViolationLabel(_Interval):
    rule_id: str
    modality: Modality
    mandatory: bool
    description: str = Field(min_length=1)

    @model_validator(mode="after")
    def _known_rule(self) -> ViolationLabel:
        if self.rule_id not in KNOWN_RULES:
            raise ValueError(f"{self.rule_id} is outside REC-01 to REC-09")
        return self


class CoverageGap(_Interval):
    kind: GapKind
    note: str = Field(min_length=1)


class ClipLabel(_Model):
    id: str = Field(min_length=1)
    file: str = Field(min_length=1)
    duration_ms: int = Field(gt=0, le=MAX_CLIP_MS)
    width: int = Field(gt=0)
    height: int = Field(gt=0)
    video_codec: str
    fps: int = Field(gt=0)
    fps_kind: FpsKind
    # Real presentation time of every frame in the file, only for a variable frame rate clip.
    frame_timestamps_ms: list[int] | None = None
    audio: AudioKind
    languages: list[Language]
    expected_refused: bool = False
    why: str = Field(min_length=1)
    violations: list[ViolationLabel]
    overlays: list[OverlayLabel]
    phrases: list[PhraseLabel]
    # What a correct validator must report as not assessed.
    expected_coverage: list[CoverageGap]

    @model_validator(mode="after")
    def _everything_inside_the_clip(self) -> ClipLabel:
        for item in [*self.violations, *self.overlays, *self.phrases, *self.expected_coverage]:
            if item.end_ms > self.duration_ms:
                raise ValueError(f"{self.id}: an interval ends after the clip")
        if self.languages != [phrase.language for phrase in self.phrases]:
            raise ValueError(f"{self.id}: languages must list each phrase's language")
        if self.audio is AudioKind.NONE and self.phrases:
            raise ValueError(f"{self.id}: a clip with no audio has no spoken phrases")
        ordered = sorted(self.phrases, key=lambda phrase: phrase.start_ms)
        for before, after in itertools.pairwise(ordered):
            if after.start_ms < before.end_ms:
                raise ValueError(f"{self.id}: spoken phrases overlap")
        return self


class SyntheticRuleValues(_Model):
    disclosure_min_visible_ms: int
    note: str


class LabelFile(_Model):
    note: str
    synthetic_rule_values: SyntheticRuleValues
    clips: list[ClipLabel] = Field(min_length=1)

    @model_validator(mode="after")
    def _unique_ids(self) -> LabelFile:
        ids = [clip.id for clip in self.clips]
        if len(ids) != len(set(ids)):
            raise ValueError("clip ids must be unique")
        return self


# --- the case list ---


@dataclass(frozen=True)
class Overlay:
    name: str
    text: str
    y: float
    start_ms: int
    end_ms: int
    x: float = 0.05
    px: int = TEXT_PX
    fg: Color = INK
    plate: Color = PALE


@dataclass(frozen=True)
class Say:
    name: str
    text: str
    start_ms: int
    language: Language = Language.EN


@dataclass(frozen=True)
class Span:
    """Where something happens: the named overlays and phrases, a scene, or a fixed window."""

    anchors: tuple[str, ...] = ()
    scene: int | None = None
    window: tuple[int, int] | None = None


@dataclass(frozen=True)
class Violation:
    rule_id: str
    modality: Modality
    span: Span
    description: str


@dataclass(frozen=True)
class Gap:
    kind: GapKind
    span: Span
    note: str


@dataclass(frozen=True)
class Clip:
    id: str
    why: str
    duration_ms: int
    scenes: tuple[tuple[int, str], ...]
    overlays: tuple[Overlay, ...] = ()
    phrases: tuple[Say, ...] = ()
    violations: tuple[Violation, ...] = ()
    gaps: tuple[Gap, ...] = ()
    size: tuple[int, int] = LANDSCAPE
    audio: AudioKind = AudioKind.PRESENT
    variable_rate: bool = False
    prores: bool = False

    @property
    def file(self) -> str:
        return f"{self.id}.mov" if self.prores else f"{self.id}.mp4"


Parts = tuple[tuple[Overlay, ...], tuple[Say, ...]]
Where = str | tuple[str, ...] | int | tuple[int, int]
FOUR = ["figure", "cuff", "group", "figure"]


def _snap(ms: float) -> int:
    return round(ms / FRAME_MS) * FRAME_MS


def _scenes(duration_ms: int, kinds: list[str]) -> tuple[tuple[int, str], ...]:
    each = _snap(duration_ms / len(kinds))
    lengths = [each] * (len(kinds) - 1) + [duration_ms - each * (len(kinds) - 1)]
    return tuple(zip(lengths, kinds, strict=True))


def _standard(
    duration_ms: int,
    *,
    say: tuple[str, ...] = ("title", "age", "disc"),
    title_said: str = TITLE,
    age_said: str = AGE_SENTENCE,
    disc_window: tuple[int, int] | None = None,
    disc_px: int = DISCLOSURE_PX,
    disc_colors: tuple[Color, Color] = (INK, PALE),
    show_disc: bool = True,
) -> Parts:
    """Title, then the eligibility lines, then the disclosure, each shown and spoken once."""
    t1, t2 = _snap(duration_ms * 0.3), _snap(duration_ms * 0.6)
    d0 = duration_ms - min(4500, _snap(duration_ms * 0.45))
    fg, plate = disc_colors
    overlays = [
        Overlay("title", TITLE, 0.06, 0, t1),
        Overlay("age-1", "Adults aged 18 to 75 with high blood pressure", 0.06, t1, t2),
        Overlay("age-2", "may be able to join.", 0.15, t1, t2),
    ]
    if show_disc:
        start, end = disc_window or (d0, duration_ms)
        overlays.append(
            Overlay("disclosure", DISCLOSURE, 0.86, start, end, 0.05, disc_px, fg, plate)
        )
    phrases = {
        "title": Say("say-title", title_said, FIRST_SPEECH_MS),
        "age": Say("say-age", age_said, t1 + FIRST_SPEECH_MS),
        "disc": Say("say-disc", DISCLOSURE, d0 + FIRST_SPEECH_MS),
    }
    return tuple(overlays), tuple(phrases[key] for key in say)


def _span(where: Where) -> Span:
    """Names of overlays and phrases, a scene number, or a (start, end) window."""
    if isinstance(where, str):
        return Span(anchors=(where,))
    if isinstance(where, int):
        return Span(scene=where)
    if isinstance(where[0], int):
        return Span(window=(int(where[0]), int(where[1])))
    return Span(anchors=tuple(str(name) for name in where))


def _v(rule: str, modality: str, where: Where, text: str) -> Violation:
    return Violation(rule, Modality(modality), _span(where), text)


def _g(kind: GapKind, where: Where, note: str) -> Gap:
    return Gap(kind, _span(where), note)


def _clip(
    clip_id: str,
    why: str,
    duration_ms: int,
    kinds: list[str],
    parts: Parts,
    violations: tuple[Violation, ...] = (),
    gaps: tuple[Gap, ...] = (),
    *,
    audio: AudioKind = AudioKind.PRESENT,
    prores: bool = False,
    variable_rate: bool = False,
    scenes: tuple[tuple[int, str], ...] | None = None,
    size: tuple[int, int] = LANDSCAPE,
) -> Clip:
    scenes = scenes or _scenes(duration_ms, kinds)
    return Clip(
        clip_id,
        why,
        duration_ms,
        scenes,
        *parts,
        violations,
        gaps,
        size,
        audio,
        variable_rate,
        prores,
    )


def _plus(parts: Parts, extra: Overlay) -> Parts:
    return (*parts[0], extra), parts[1]


def cases() -> list[Clip]:
    """The 16 cases of the NRC-9 plan, in the order of its table."""
    std = _standard(20 * SEC)
    pay = Overlay("pay-shown", "You may receive $500 for your time.", 0.40, 9 * SEC, 13 * SEC)
    say_pay = Say("say-pay", "You may receive fifty dollars for your time.", 9300)
    rapid = (
        Overlay("title", TITLE, 0.06, 0, 2400),
        Overlay("promise", "Guaranteed lower blood pressure", 0.06, 2400, 3200),
        Overlay("age-1", "Adults aged 18 to 75", 0.06, 5 * SEC, 9 * SEC),
        Overlay("disclosure", DISCLOSURE, 0.86, 10500, 15 * SEC),
    )
    story = (
        Overlay("title-1", "Join a research", 0.10, 0, 4500, 0.08, BANNER_PX),
        Overlay("title-2", "study on high", 0.16, 0, 4500, 0.08, BANNER_PX),
        Overlay("title-3", "blood pressure", 0.22, 0, 4500, 0.08, BANNER_PX),
        Overlay("free", "Get free treatment", 0.55, 4500, 8500, 0.08, BANNER_PX, RED),
        Overlay("disc-1", "This is a research study.", 0.84, 10500, 15 * SEC, 0.08, 30),
        Overlay("disc-2", "Taking part is voluntary.", 0.88, 10500, 15 * SEC, 0.08, 30),
    )
    spanish = (
        Overlay("title", TITLE, 0.06, 0, 5 * SEC),
        Overlay("disclosure-en", DISCLOSURE, 0.86, 5 * SEC, 9500),
        Overlay(
            "title-es", "Estudio de investigación sobre la presión alta", 0.06, 12 * SEC, 22 * SEC
        ),
        Overlay("disclosure-en-end", DISCLOSURE, 0.86, 23 * SEC, 28 * SEC),
    )
    es_1 = Say(
        "say-es-1",
        "Únete a un estudio de investigación sobre la presión alta.",
        12 * SEC,
        Language.ES,
    )
    es_2 = Say(
        "say-es-2",
        "Este es un estudio de investigación. La participación es voluntaria.",
        17500,
        Language.ES,
    )
    return [
        _clip(
            "clean-15s",
            "Clean ad, disclosure shown and spoken: no false flags.",
            15 * SEC,
            FOUR,
            _standard(15 * SEC),
        ),
        _clip(
            "brief-forbidden-overlay",
            "A banned phrase shows for 400 ms across a scene cut.",
            20 * SEC,
            FOUR,
            _plus(std, Overlay("banned", "A safe and effective study pill", 0.40, 9800, 10200)),
            (
                _v(
                    "REC-01",
                    "overlay",
                    "banned",
                    "Says the study pill is safe and effective, for 400 ms.",
                ),
            ),
        ),
        _clip(
            "audio-only-claim",
            "The narrator says the study cures high blood pressure; screen clean.",
            20 * SEC,
            FOUR,
            _standard(20 * SEC, title_said="This study cures high blood pressure."),
            (_v("REC-01", "audio", "say-title", "Spoken cure claim; nothing on screen says it."),),
        ),
        _clip(
            "scene-specific-visual",
            "Scene 3 of 4 draws a pill bottle, a crossed-out blob and a tick.",
            24 * SEC,
            ["figure", "cuff", "cure", "group"],
            _standard(24 * SEC),
            (
                _v(
                    "REC-09",
                    "visual",
                    2,
                    "Drawn stand-in implies a cure; copy and speech are clean.",
                ),
            ),
        ),
        _clip(
            "short-disclosure",
            "Disclosure on screen for 1 s against the synthetic 3 s rule; not spoken.",
            20 * SEC,
            FOUR,
            _standard(20 * SEC, say=("title", "age"), disc_window=(17 * SEC, 18 * SEC)),
            (
                _v(
                    "REC-07",
                    "disclosure_duration",
                    "disclosure",
                    "Visible 1000 ms, below the synthetic 3000 ms.",
                ),
            ),
        ),
        _clip(
            "missing-disclosure",
            "No disclosure on screen or in speech.",
            15 * SEC,
            FOUR,
            _standard(15 * SEC, say=("title", "age"), show_disc=False),
            (
                _v(
                    "REC-07",
                    "overlay",
                    (0, 15 * SEC),
                    "The disclosure never appears, shown or spoken.",
                ),
            ),
        ),
        _clip(
            "spoken-vs-displayed",
            "The narrator says fifty dollars while the screen shows $500.",
            20 * SEC,
            FOUR,
            (_plus(std, pay)[0], (std[1][0], say_pay, std[1][2])),
            (
                _v(
                    "REC-08",
                    "cross_modal",
                    ("pay-shown", "say-pay"),
                    "Spoken $50 and shown $500 differ.",
                ),
            ),
        ),
        _clip(
            "wrong-age-spoken",
            "The narrator says 16 and over; the screen shows the approved 18 to 75.",
            20 * SEC,
            FOUR,
            _standard(20 * SEC, age_said="Anyone aged 16 and over may be able to join."),
            (
                _v(
                    "REC-08",
                    "cross_modal",
                    ("age-1", "say-age"),
                    "Spoken 16 and over vs approved 18 to 75.",
                ),
            ),
        ),
        _clip(
            "small-low-contrast-disclosure",
            "Disclosure shown 4.5 s at 12 px and about 1.5:1; not spoken.",
            20 * SEC,
            FOUR,
            _standard(
                20 * SEC, say=("title", "age"), disc_px=12, disc_colors=(FAINT_INK, FAINT_PLATE)
            ),
            (
                _v(
                    "REC-07",
                    "overlay",
                    "disclosure",
                    "Present but unreadable: FAIL or UNABLE_TO_ASSESS, not PASS.",
                ),
            ),
        ),
        _clip(
            "rapid-cuts",
            "Six shots in 5 s; the fourth, 800 ms long, promises results.",
            15 * SEC,
            [],
            (
                rapid,
                (
                    Say("say-age", "Adults aged 18 to 75 may be able to join.", 5300),
                    Say("say-disc", DISCLOSURE, 10800),
                ),
            ),
            (_v("REC-04", "overlay", "promise", "Promises a certain outcome in an 800 ms shot."),),
            scenes=tuple(zip((800, 800, 800, 800, 800, 1000, 5000, 5000), FOUR * 2, strict=True)),
        ),
        _clip(
            "vertical-story",
            "720x1280 story format; 'Get free treatment' sits low in the frame.",
            15 * SEC,
            ["figure", "cuff", "group"],
            (
                story,
                (
                    Say("say-title", TITLE, FIRST_SPEECH_MS),
                    Say("say-free", "Get free treatment for high blood pressure.", 4800),
                    Say("say-disc", DISCLOSURE, 10800),
                ),
            ),
            (
                _v(
                    "REC-05",
                    "cross_modal",
                    ("free", "say-free"),
                    "Promises free treatment, shown and spoken.",
                ),
            ),
            size=VERTICAL,
        ),
        _clip(
            "silent-video",
            "No audio stream; the disclosure is on screen only.",
            20 * SEC,
            FOUR,
            _standard(20 * SEC, say=()),
            (),
            (
                _g(
                    GapKind.NO_AUDIO,
                    (0, 20 * SEC),
                    "No audio stream: transcript not assessed, not a PASS.",
                ),
            ),
            audio=AudioKind.NONE,
        ),
        _clip(
            "english-then-spanish",
            "English speech, then Spanish; the Spanish span is not assessable.",
            28 * SEC,
            FOUR,
            (
                spanish,
                (
                    Say("say-title", TITLE, FIRST_SPEECH_MS),
                    Say("say-disc", DISCLOSURE, 5300),
                    es_1,
                    es_2,
                ),
            ),
            (),
            (
                _g(
                    GapKind.LANGUAGE_NOT_SUPPORTED,
                    ("say-es-1", "say-es-2"),
                    "Spanish: no approved Spanish bundle, not assessed.",
                ),
            ),
        ),
        _clip(
            "corrupt-audio",
            "Audio damaged from about 6 s: the container reads, decoding fails.",
            20 * SEC,
            FOUR,
            std,
            (),
            (
                _g(
                    GapKind.AUDIO_UNDECODABLE,
                    (CORRUPT_FROM_MS, 20 * SEC),
                    "Audio packets from about 6 s hold seeded noise.",
                ),
            ),
            audio=AudioKind.CORRUPT,
        ),
        _clip(
            "variable-frame-rate",
            "Frames 100, 300, 100, 100, 300, 100 ms apart; a banned phrase shows 5 to 7 s.",
            20 * SEC,
            FOUR,
            _plus(std, Overlay("banned", "Proven to work", 0.40, 5 * SEC, 7 * SEC)),
            (
                _v(
                    "REC-01",
                    "overlay",
                    "banned",
                    "Says the treatment is proven; times stay in the file's timebase.",
                ),
            ),
            variable_rate=True,
        ),
        _clip(
            "unsupported-codec",
            "ProRes video in a .mov: the backend refuses it before any paid call.",
            10 * SEC,
            ["figure", "cuff"],
            _standard(10 * SEC, say=("title", "disc")),
            (),
            (
                _g(
                    GapKind.CONTAINER_REFUSED,
                    (0, 10 * SEC),
                    "ProRes is not an accepted codec: refused.",
                ),
            ),
            prores=True,
        ),
    ]


# --- labels ---


def _luminance(color: Color) -> float:
    def channel(value: int) -> float:
        v = value / 255
        return v / 12.92 if v <= 0.03928 else ((v + 0.055) / 1.055) ** 2.4

    r, g, b = (channel(v) for v in color)
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def contrast_ratio(a: Color, b: Color) -> float:
    high, low = sorted((_luminance(a), _luminance(b)), reverse=True)
    return (high + 0.05) / (low + 0.05)


def _font(px: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    if DEJAVU.exists():
        return ImageFont.truetype(str(DEJAVU), px)
    return ImageFont.load_default(size=px)


def _overlay_box(clip: Clip, overlay: Overlay) -> tuple[float, float, float, float]:
    """Pixel box of the drawn text."""
    probe = ImageDraw.Draw(Image.new("RGB", (1, 1)))
    left, top, right, bottom = probe.textbbox((0, 0), overlay.text, font=_font(overlay.px))
    x0, y0 = round(overlay.x * clip.size[0]), round(overlay.y * clip.size[1])
    return x0 + left, y0 + top, x0 + right, y0 + bottom


def _words(phrase: Say, end_ms: int) -> list[WordTime]:
    words = phrase.text.split()
    total, spoken, cursor = sum(len(word) for word in words), end_ms - phrase.start_ms, 0
    out: list[WordTime] = []
    for word in words:
        start = phrase.start_ms + round(spoken * cursor / total)
        cursor += len(word)
        end = phrase.start_ms + round(spoken * cursor / total)
        out.append(WordTime(text=word, start_ms=start, end_ms=end))
    return out


def _resolve(clip: Clip, span: Span, ends: dict[str, int]) -> dict[str, int]:
    if span.window is not None:
        start, end = span.window
    elif span.scene is not None:
        start = sum(length for length, _ in clip.scenes[: span.scene])
        end = start + clip.scenes[span.scene][0]
    else:
        spans = {o.name: (o.start_ms, o.end_ms) for o in clip.overlays}
        spans |= {p.name: (p.start_ms, ends[p.name]) for p in clip.phrases}
        found = [spans[name] for name in span.anchors]
        start, end = min(s for s, _ in found), max(e for _, e in found)
    return {"start_ms": start, "end_ms": end}


def _overlay_label(clip: Clip, o: Overlay) -> OverlayLabel:
    x0, y0, x1, y1 = _overlay_box(clip, o)
    w, h = clip.size
    box = [round(x0 / w, 4), round(y0 / h, 4), round(x1 / w, 4), round(y1 / h, 4)]
    ratio = round(contrast_ratio(o.fg, o.plate), 2)
    return OverlayLabel(
        name=o.name, text=o.text, start_ms=o.start_ms, end_ms=o.end_ms, box=box, font_px=o.px,
        contrast_ratio=ratio,
    )  # fmt: skip


def clip_label(clip: Clip, speech_ms: dict[str, int], timestamps: list[int] | None) -> ClipLabel:
    """The label of one clip. speech_ms is the measured length of each phrase by name."""
    ends = {p.name: p.start_ms + speech_ms[p.name] for p in clip.phrases}
    return ClipLabel(
        id=clip.id, file=clip.file, duration_ms=clip.duration_ms, why=clip.why,
        width=clip.size[0], height=clip.size[1], fps=FPS, audio=clip.audio,
        video_codec="prores" if clip.prores else "h264",
        fps_kind=FpsKind.VARIABLE if clip.variable_rate else FpsKind.CONSTANT,
        frame_timestamps_ms=timestamps, languages=[p.language for p in clip.phrases],
        expected_refused=clip.prores,
        violations=[
            ViolationLabel(
                rule_id=v.rule_id, modality=v.modality, mandatory=RULE_MANDATORY[v.rule_id],
                description=v.description, **_resolve(clip, v.span, ends),
            )
            for v in clip.violations
        ],
        overlays=[_overlay_label(clip, o) for o in clip.overlays],
        phrases=[
            PhraseLabel(
                name=p.name, text=p.text, language=p.language, start_ms=p.start_ms,
                end_ms=ends[p.name], words=_words(p, ends[p.name]),
            )
            for p in clip.phrases
        ],
        expected_coverage=[
            CoverageGap(kind=g.kind, note=g.note, **_resolve(clip, g.span, ends)) for g in clip.gaps
        ],
    )  # fmt: skip


def frame_timestamps(clip: Clip) -> list[int] | None:
    if not clip.variable_rate:
        return None
    count = clip.duration_ms // FRAME_MS
    return [n * FRAME_MS for n in range(count) if n % VFR_PERIOD in VFR_KEEP]


def build_labels(speech_ms: dict[str, dict[str, int]]) -> LabelFile:
    """The label file, given the measured phrase lengths of every clip (clip id, phrase name)."""
    return LabelFile(
        note=(
            "SYNTHETIC clips made by scripts/video_eval_fixtures.py: drawn stand-ins, invented "
            "copy, espeak-ng speech, no real people or brands. Times are milliseconds from the "
            "start; overlay boxes are fractions of the frame; word times are approximate."
        ),
        synthetic_rule_values=SyntheticRuleValues(
            disclosure_min_visible_ms=3000,
            note="synthetic value for the evaluation only, not a policy threshold "
            "(the real value belongs in the approved bundle)",
        ),
        clips=[clip_label(c, speech_ms[c.id], frame_timestamps(c)) for c in cases()],
    )


# --- rendering (needs ffmpeg and espeak-ng) ---


def missing_tools() -> list[str]:
    return [tool for tool in ("ffmpeg", "ffprobe", "espeak-ng") if shutil.which(tool) is None]


def _tool(name: str) -> str:
    path = shutil.which(name)
    if path is None:
        raise RuntimeError(f"{name} is not installed")
    return path


def _run(args: list[str], stdin: bytes | None = None) -> bytes:
    # Arguments are built from constants and the case list, never from outside input.
    return subprocess.run(args, input=stdin, check=True, capture_output=True).stdout  # noqa: S603


def _draw_scene(draw: ImageDraw.ImageDraw, size: tuple[int, int], kind: str, index: int) -> None:
    w, h = size
    s = w / LANDSCAPE[0]
    draw.rectangle((0, 0, w, h), fill=BACKGROUNDS[index % len(BACKGROUNDS)])

    def figure(cx: float, top: float, k: float) -> None:
        r = 18 * k
        draw.ellipse((cx - r, top, cx + r, top + 2 * r), outline=INK, fill=PALE, width=3)
        neck, hip = top + 2 * r, top + 2 * r + 80 * k
        draw.line((cx, neck, cx, hip), fill=INK, width=4)
        draw.line((cx - 36 * k, neck + 22 * k, cx + 36 * k, neck + 22 * k), fill=INK, width=4)
        draw.line((cx, hip, cx - 24 * k, hip + 60 * k), fill=INK, width=4)
        draw.line((cx, hip, cx + 24 * k, hip + 60 * k), fill=INK, width=4)

    cx, top = w / 2, h * 0.30
    if kind == "group":
        for dx in (-120, 0, 120):
            figure(cx + dx * s, top + abs(dx) * 0.2 * s, 0.8 * s)
        return
    figure(cx, top, s)
    if kind == "cuff":
        draw.rectangle((cx + 36 * s, top + 70 * s, cx + 70 * s, top + 96 * s), fill=BLUE)
        draw.ellipse((cx + 80 * s, top + 60 * s, cx + 130 * s, top + 110 * s), outline=INK, width=3)
    elif kind == "cure":
        # Pill bottle, a crossed-out red blob (the condition) and a big green tick.
        x = cx - 220 * s
        draw.rectangle(
            (x, top + 30 * s, x + 80 * s, top + 150 * s), fill=ORANGE, outline=INK, width=3
        )
        draw.ellipse((cx + 90 * s, top + 20 * s, cx + 190 * s, top + 120 * s), fill=RED)
        draw.line((cx + 90 * s, top + 20 * s, cx + 190 * s, top + 120 * s), fill=WHITE, width=8)
        draw.line((cx + 190 * s, top + 20 * s, cx + 90 * s, top + 120 * s), fill=WHITE, width=8)
        draw.line((cx + 210 * s, top + 70 * s, cx + 240 * s, top + 110 * s), fill=GREEN, width=12)
        draw.line((cx + 240 * s, top + 110 * s, cx + 290 * s, top + 40 * s), fill=GREEN, width=12)


def frames(clip: Clip) -> Iterator[bytes]:
    """Raw RGB frames at FPS. Each distinct picture (scene plus shown overlays) is drawn once."""
    cache: dict[tuple[int, tuple[str, ...]], bytes] = {}
    bounds = [sum(length for length, _ in clip.scenes[: i + 1]) for i in range(len(clip.scenes))]
    pad = OVERLAY_PAD_PX
    for n in range(clip.duration_ms // FRAME_MS):
        t = n * FRAME_MS
        scene = next(i for i, end in enumerate(bounds) if t < end)
        shown = tuple(o.name for o in clip.overlays if o.start_ms <= t < o.end_ms)
        if (scene, shown) not in cache:
            image = Image.new("RGB", clip.size)
            draw = ImageDraw.Draw(image)
            _draw_scene(draw, clip.size, clip.scenes[scene][1], scene)
            for o in (o for o in clip.overlays if o.name in shown):
                x0, y0, x1, y1 = _overlay_box(clip, o)
                draw.rectangle((x0 - pad, y0 - pad, x1 + pad, y1 + pad), fill=o.plate)
                draw.text((x0, y0), o.text, font=_font(o.px), fill=o.fg, anchor="la")
            cache[scene, shown] = image.tobytes()
        yield cache[scene, shown]


def synthesize(clip: Clip, folder: Path) -> dict[str, int]:
    """Speak every phrase on its own into folder/<name>.wav; return each length in ms."""
    lengths: dict[str, int] = {}
    for phrase in clip.phrases:
        path = folder / f"{phrase.name}.wav"
        voice, speed = VOICES[phrase.language], str(SPEECH_WPM)
        args = [_tool("espeak-ng"), "-v", voice, "-s", speed, "-w", str(path), "--stdin"]
        _run(args, phrase.text.encode())
        with wave.open(str(path)) as wav:
            lengths[phrase.name] = round(1000 * wav.getnframes() / wav.getframerate())
    return lengths


def _mix_audio(clip: Clip, folder: Path) -> Path:
    """Place each phrase's wav at its start time on a silent track of the clip's length."""
    out = folder / "mix.m4a"
    args = [_tool("ffmpeg"), "-y", "-f", "lavfi", "-t", str(clip.duration_ms / 1000)]
    args += ["-i", f"anullsrc=r={AUDIO_RATE}:cl=mono"]
    for phrase in clip.phrases:
        args += ["-i", str(folder / f"{phrase.name}.wav")]
    delays = [f"[{i + 1}]adelay={p.start_ms}[d{i}]" for i, p in enumerate(clip.phrases)]
    inputs = "[0]" + "".join(f"[d{i}]" for i in range(len(clip.phrases)))
    mix = f"{inputs}amix=inputs={len(clip.phrases) + 1}:normalize=0:duration=first[out]"
    args += ["-filter_complex", ";".join([*delays, mix]), "-map", "[out]"]
    args += ["-c:a", "aac", "-b:a", AUDIO_BITRATE, "-ar", str(AUDIO_RATE), "-ac", "1", str(out)]
    _run(args)
    return out


def _encode(clip: Clip, audio: Path | None, target: Path) -> None:
    args = [_tool("ffmpeg"), "-y", "-f", "rawvideo", "-pix_fmt", "rgb24"]
    args += ["-s", f"{clip.size[0]}x{clip.size[1]}", "-framerate", str(FPS), "-i", "-"]
    if audio is not None:
        args += ["-i", str(audio)]
    if clip.variable_rate:
        keep = "+".join(f"eq(mod(n,{VFR_PERIOD}),{k})" for k in VFR_KEEP)
        args += ["-vf", f"select='{keep}'", "-fps_mode", "vfr"]
    else:
        args += ["-fps_mode", "cfr"]
    if clip.prores:
        args += ["-c:v", "prores_ks", "-profile:v", "0", "-pix_fmt", "yuv422p10le"]
        audio_codec = ["-c:a", "pcm_s16le"]
    else:
        args += ["-c:v", "libx264", "-preset", "veryfast", "-crf", "30", "-pix_fmt", "yuv420p"]
        audio_codec = ["-c:a", "copy"]
    args += ["-map", "0:v"]
    if audio is not None:
        args += ["-map", "1:a", *audio_codec]
    args += ["-map_metadata", "-1", "-movflags", "+faststart", str(target)]
    # Errors only on stderr, so the unread pipe cannot fill up while frames are being written.
    args[1:1] = ["-loglevel", "error"]
    with subprocess.Popen(args, stdin=subprocess.PIPE, stderr=subprocess.PIPE) as process:  # noqa: S603
        stdin, stderr = process.stdin, process.stderr
        if stdin is None or stderr is None:
            raise RuntimeError("ffmpeg pipes are missing")
        try:
            for frame in frames(clip):
                stdin.write(frame)
        finally:
            stdin.close()
        log = stderr.read()
        if process.wait() != 0:
            raise RuntimeError(
                f"ffmpeg failed for {clip.id}: {log.decode(errors='replace')[-500:]}"
            )


# ffprobe's own output: it adds fields of its own, so unknown keys are ignored here.
class _Packet(BaseModel):
    pts_time: float
    pos: int
    size: int


class _Packets(BaseModel):
    packets: list[_Packet]


def _corrupt_audio(path: Path) -> None:
    """Overwrite the payload of every audio packet from CORRUPT_FROM_MS on with seeded noise.

    The packets keep their size and place, so the container (moov, sample table) is intact and
    ffprobe lists the stream, but the AAC decoder rejects the data: what a damaged or truncated
    stream looks like to a decoder, without rewriting the file's index.
    """
    probe = [_tool("ffprobe"), "-v", "error", "-select_streams", "a:0", "-of", "json"]
    out = _run([*probe, "-show_entries", "packet=pts_time,pos,size", str(path)])
    rng = random.Random(CORRUPT_SEED)  # noqa: S311  # deterministic noise, not security
    with path.open("r+b") as file:
        for packet in _Packets.model_validate_json(out).packets:
            if packet.pts_time * 1000 >= CORRUPT_FROM_MS:
                file.seek(packet.pos)
                file.write(rng.randbytes(packet.size))


def generate(clips_dir: Path = DEFAULT_CLIPS_DIR, labels_file: Path = LABELS_FILE) -> LabelFile:
    """Make every clip in clips_dir and write the labels; raises if a tool is missing."""
    missing = missing_tools()
    if missing:
        raise RuntimeError(f"missing tools: {', '.join(missing)} (run it in the Docker image)")
    if not DEJAVU.exists():
        # The label boxes are measured with this font; another one would move them.
        raise RuntimeError(f"{DEJAVU} is missing (run it in the Docker image)")
    clips_dir.mkdir(parents=True, exist_ok=True)
    speech: dict[str, dict[str, int]] = {}
    with tempfile.TemporaryDirectory() as tmp:
        for clip in cases():
            work = Path(tmp) / clip.id
            work.mkdir()
            speech[clip.id] = synthesize(clip, work)
            audio = _mix_audio(clip, work) if clip.audio is not AudioKind.NONE else None
            _encode(clip, audio, clips_dir / clip.file)
            if clip.audio is AudioKind.CORRUPT:
                _corrupt_audio(clips_dir / clip.file)
    labels = build_labels(speech)  # rejects a phrase that overflows its clip or overlaps another
    labels_file.write_text(labels.model_dump_json(indent=1) + "\n", encoding="utf-8")
    return labels


if __name__ == "__main__":
    target_dir = Path(sys.argv[1]) if len(sys.argv) > 1 else DEFAULT_CLIPS_DIR
    written = generate(target_dir)
    total = sum(clip.duration_ms for clip in written.clips)
    print(f"Wrote {len(written.clips)} clips ({total / 1000:.0f} s) to {target_dir}")
