# The language floor (NRC-9, Vishnu's review of api#57, 10 Dec): when the words are sure enough to
# say the speech is in an offered language, and when a second job must name the languages.

import pytest

from app.services.providers.video import TimedWord, Transcript
from app.services.video_language import LanguageFloor, language_is_clear

FLOOR = LanguageFloor(
    min_words=5, min_mean_confidence=0.9, low_word_confidence=0.5, max_low_word_share=0.2
)


def _transcript(confidences: tuple[float | None, ...]) -> Transcript:
    words = tuple(TimedWord(f"w{i}", i * 400, i * 400 + 300) for i in range(len(confidences)))
    return Transcript(
        text=" ".join(word.text for word in words),
        languages=frozenset({"en"}),
        words=words,
        engine_version="synthetic-engine-v1",
        latency_ms=0,
        word_confidences=confidences,
    )


def test_enough_confident_words_are_clear() -> None:
    assert language_is_clear(_transcript((0.99,) * 5), FLOOR)


def test_the_floor_is_met_exactly_at_each_limit() -> None:
    # Five words: mean exactly 0.9 (0.9 each), and one of five (0.2) below the low-word line.
    assert language_is_clear(_transcript((0.9,) * 5), FLOOR)
    assert language_is_clear(
        _transcript((1.0, 1.0, 1.0, 1.0, 0.45)), LanguageFloor(5, 0.8, 0.5, 0.2)
    )


@pytest.mark.parametrize(
    ("confidences", "why"),
    [
        ((0.99,) * 4, "one word short of the minimum"),
        ((0.99,) * 4 + (None,), "a word with no confidence"),
        ((0.89,) * 5, "mean just under the floor"),
        ((1.0, 1.0, 1.0, 0.49, 0.49), "two of five words low: share 0.4 over 0.2"),
        ((), "no words at all"),
    ],
)
def test_anything_less_is_not_clear(confidences: tuple[float | None, ...], why: str) -> None:
    assert not language_is_clear(_transcript(confidences), FLOOR), why


def test_confidences_that_do_not_match_the_words_are_not_clear() -> None:
    transcript = _transcript((0.99,) * 5)
    short = Transcript(
        transcript.text,
        transcript.languages,
        transcript.words,
        transcript.engine_version,
        0,
        word_confidences=(0.99,) * 4,
    )

    assert not language_is_clear(short, FLOOR)


def test_a_transcript_whose_engine_gave_no_confidences_is_not_clear() -> None:
    plain = Transcript("a b c d e", frozenset({"en"}), _transcript((0.9,) * 5).words, "e", 0)

    assert not language_is_clear(plain, FLOOR)


def test_a_floor_tag_changes_with_each_limit() -> None:
    tags = {
        FLOOR.tag(),
        LanguageFloor(6, 0.9, 0.5, 0.2).tag(),
        LanguageFloor(5, 0.95, 0.5, 0.2).tag(),
        LanguageFloor(5, 0.9, 0.6, 0.2).tag(),
        LanguageFloor(5, 0.9, 0.5, 0.1).tag(),
    }

    assert len(tags) == 5
