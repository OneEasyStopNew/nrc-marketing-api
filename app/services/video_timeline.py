"""The timeline of a video's on-screen text and speech (NRC-9), as one text.

Pure functions. The timeline is BOTH the text the code rules (phrases, exact wording, study facts)
run over AND the evidence the video judge reads and whose quotes are verified against, so a
finding's words are always somewhere in it. Layout, one line per item in time order, then notes on
what could not be read (ported from the evaluation, scripts/eval_video.py):

    [1000-3000 ms] ON-SCREEN: This is a research study.
    [1200-3400 ms] SPOKEN: Taking part is voluntary.

A line seen in consecutive sampled frames is one interval (a single sample is a point, not a
duration). A frame whose text could not be read ends the open intervals, and a note says so.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Final

from app.models.enums import VideoFindingSource
from app.services.providers.video import Transcript
from app.services.video_checks import Box

ON_SCREEN: Final = "ON-SCREEN"
SPOKEN: Final = "SPOKEN"
# Spoken words further apart than this start a new sentence.
SENTENCE_GAP_MS: Final = 700


@dataclass(frozen=True, slots=True)
class TextLine:
    # One line of text OCR read in a frame. box is x0, y0, x1, y1 as fractions of the frame, None
    # when OCR gave none that can be used; contrast is the estimate measured inside the box.
    text: str
    box: Box | None
    # The lowest confidence (0-100) of the line's words; None when the engine reports none.
    min_confidence: float | None
    contrast: float | None


@dataclass(frozen=True, slots=True)
class FrameText:
    # The text of the frame sampled at `ms`; a failed frame has no lines (its OCR did not work).
    ms: int
    failed: bool = False
    lines: tuple[TextLine, ...] = ()


@dataclass(frozen=True, slots=True)
class TimelineEntry:
    start_ms: int
    end_ms: int
    source: VideoFindingSource
    # [first, last): where the item's own words lie in Timeline.text (after its time label).
    first: int
    last: int


@dataclass(frozen=True, slots=True)
class Timeline:
    text: str
    entries: tuple[TimelineEntry, ...]

    def entries_at(self, start: int, end: int) -> tuple[TimelineEntry, ...]:
        # The items whose words overlap the span [start, end) of the text.
        return tuple(entry for entry in self.entries if entry.first < end and entry.last > start)


@dataclass(slots=True)
class _Open:
    first_ms: int
    last_ms: int


def _clean(text: str) -> str:
    # One line per item: whitespace runs (and any newline) become one space.
    return " ".join(text.split())


def sentences(transcript: Transcript, gap_ms: int = SENTENCE_GAP_MS) -> list[tuple[int, int, str]]:
    """The words as (start_ms, end_ms, text): a new sentence after a pause."""
    out: list[tuple[int, int, str]] = []
    for word in sorted(transcript.words, key=lambda item: item.start_ms):
        text = _clean(word.text)
        if not text:
            continue
        if out and word.start_ms - out[-1][1] <= gap_ms:
            start, _, spoken = out[-1]
            out[-1] = (start, max(out[-1][1], word.end_ms), f"{spoken} {text}")
        else:
            out.append((word.start_ms, word.end_ms, text))
    return out


def _screen_intervals(frames: Sequence[FrameText]) -> list[tuple[int, int, str]]:
    intervals: list[tuple[int, int, str]] = []
    open_lines: dict[str, _Open] = {}
    for frame in sorted(frames, key=lambda item: item.ms):
        seen = {_clean(line.text) for line in frame.lines} - {""}
        for text in [text for text in open_lines if text not in seen]:
            done = open_lines.pop(text)
            intervals.append((done.first_ms, done.last_ms, text))
        for text in sorted(seen):
            if text in open_lines:
                open_lines[text].last_ms = frame.ms
            else:
                open_lines[text] = _Open(frame.ms, frame.ms)
    intervals.extend((item.first_ms, item.last_ms, text) for text, item in open_lines.items())
    return intervals


def _label(first: int, last: int, kind: str) -> str:
    when = f"{first} ms" if first == last else f"{first}-{last} ms"
    return f"[{when}] {kind}: "


def build_timeline(
    frames: Sequence[FrameText], transcript: Transcript | None, notes: Sequence[str] = ()
) -> Timeline:
    """On-screen intervals and spoken sentences in time order (on-screen first at a tie), then
    the notes. Empty text when there is nothing at all."""
    items = [(start, 0, end, ON_SCREEN, text) for start, end, text in _screen_intervals(frames)]
    if transcript is not None:
        items += [(start, 1, end, SPOKEN, text) for start, end, text in sentences(transcript)]
    lines: list[str] = []
    entries: list[TimelineEntry] = []
    offset = 0
    for start, _, end, kind, text in sorted(items, key=lambda item: (item[0], item[1], item[4])):
        label = _label(start, end, kind)
        source = VideoFindingSource.OVERLAY if kind == ON_SCREEN else VideoFindingSource.AUDIO
        entries.append(
            TimelineEntry(start, end, source, offset + len(label), offset + len(label + text))
        )
        lines.append(label + text)
        offset += len(label + text) + 1
    return Timeline(text="\n".join([*lines, *notes]), entries=tuple(entries))
