# The timeline of a video's on-screen text and speech (NRC-9): the one text the code rules run over
# and the judge's quotes are checked against. Pure functions, no database.

from app.models.enums import VideoFindingSource
from app.services.providers.video import TimedWord, Transcript
from app.services.video_timeline import (
    FrameText,
    TextLine,
    build_timeline,
    sentences,
)


def _line(text: str) -> TextLine:
    return TextLine(text=text, box=(0.1, 0.1, 0.5, 0.2), min_confidence=99.0, contrast=10.0)


def _frame(ms: int, *texts: str) -> FrameText:
    return FrameText(ms=ms, lines=tuple(_line(text) for text in texts))


def _speech(*words: tuple[str, int, int]) -> Transcript:
    return Transcript(
        text=" ".join(text for text, _, _ in words),
        languages=frozenset({"en"}),
        words=tuple(TimedWord(*word) for word in words),
        engine_version="test",
        latency_ms=0,
    )


def test_a_line_seen_in_consecutive_frames_is_one_interval_and_a_single_sample_a_point() -> None:
    frames = [
        _frame(0, "Join our study"),
        _frame(1000, "Join our study", "Call now"),
        _frame(2000, "Join our study"),
        _frame(3000),
    ]

    timeline = build_timeline(frames, None)

    assert timeline.text == ("[0-2000 ms] ON-SCREEN: Join our study\n[1000 ms] ON-SCREEN: Call now")


def test_a_line_that_comes_back_is_a_new_interval() -> None:
    frames = [_frame(0, "Hello"), _frame(1000), _frame(2000, "Hello")]

    assert build_timeline(frames, None).text == (
        "[0 ms] ON-SCREEN: Hello\n[2000 ms] ON-SCREEN: Hello"
    )


def test_a_frame_that_could_not_be_read_ends_the_open_intervals() -> None:
    # What was on screen across it is not known, so the interval is not stretched over it.
    frames = [_frame(0, "Hello"), FrameText(ms=1000, failed=True), _frame(2000, "Hello")]

    assert build_timeline(frames, None).text == (
        "[0 ms] ON-SCREEN: Hello\n[2000 ms] ON-SCREEN: Hello"
    )


def test_speech_is_grouped_into_sentences_after_a_pause() -> None:
    transcript = _speech(
        ("Talk", 0, 300), ("to", 400, 600), ("us", 700, 900), ("Today", 2500, 2900)
    )

    assert sentences(transcript) == [(0, 900, "Talk to us"), (2500, 2900, "Today")]


def test_words_out_of_order_or_blank_are_tidied_not_lost() -> None:
    transcript = _speech(("two", 500, 700), ("one", 0, 300), ("  ", 800, 900))

    assert sentences(transcript) == [(0, 700, "one two")]


def test_items_are_in_time_order_with_on_screen_first_at_a_tie_and_notes_last() -> None:
    frames = [_frame(1000, "Call now")]
    transcript = _speech(("Hello", 1000, 1400), ("there", 3000, 3300))

    timeline = build_timeline(frames, transcript, ["NOTE: the video has no audio track."])

    assert timeline.text.split("\n") == [
        "[1000 ms] ON-SCREEN: Call now",
        "[1000-1400 ms] SPOKEN: Hello",
        "[3000-3300 ms] SPOKEN: there",
        "NOTE: the video has no audio track.",
    ]


def test_each_entry_points_at_its_own_words_and_the_source_that_made_them() -> None:
    frames = [_frame(0, "Call now")]
    transcript = _speech(("Hello", 500, 900))

    timeline = build_timeline(frames, transcript)

    [screen, speech] = timeline.entries
    assert timeline.text[screen.first : screen.last] == "Call now"
    assert (screen.start_ms, screen.end_ms, screen.source) == (
        0,
        0,
        VideoFindingSource.OVERLAY,
    )
    assert timeline.text[speech.first : speech.last] == "Hello"
    assert (speech.start_ms, speech.end_ms, speech.source) == (
        500,
        900,
        VideoFindingSource.AUDIO,
    )


def test_a_text_span_finds_the_entries_it_overlaps_and_not_the_ones_it_only_touches() -> None:
    timeline = build_timeline([_frame(0, "Call now")], _speech(("Hello", 500, 900)))
    [screen, speech] = timeline.entries

    assert timeline.entries_at(screen.first + 1, screen.first + 3) == (screen,)
    assert timeline.entries_at(speech.first, speech.last) == (speech,)
    assert timeline.entries_at(screen.first, speech.last) == (screen, speech)
    # A span that ends where an entry's words begin does not overlap them.
    assert timeline.entries_at(0, screen.first) == ()
    assert timeline.entries_at(screen.last, speech.first) == ()


def test_whitespace_in_what_was_read_never_splits_an_item_over_two_lines() -> None:
    frames = [_frame(0, "Join   our\nstudy")]

    assert build_timeline(frames, None).text == "[0 ms] ON-SCREEN: Join our study"


def test_nothing_recognised_is_empty_text_not_a_placeholder() -> None:
    timeline = build_timeline([], None)

    assert (timeline.text, timeline.entries) == ("", ())
