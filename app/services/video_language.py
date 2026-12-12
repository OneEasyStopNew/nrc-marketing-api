"""The language floor of a video's speech (NRC-9, Vishnu's review of 10 Dec).

Transcribe is offered only English and Spanish, and with a restricted list it can give the closest
allowed language to speech outside it, so "English" in a transcript is not proof the speech was
English. The speech counts as clearly in a supported language only when the engine was confident
in its words; anything less is checked by a second job that names the languages.
"""

from dataclasses import dataclass

from app.core.config import Settings
from app.services.providers.video import Transcript


@dataclass(frozen=True, slots=True)
class LanguageFloor:
    min_words: int
    min_mean_confidence: float
    low_word_confidence: float
    max_low_word_share: float

    @classmethod
    def from_settings(cls, settings: Settings) -> LanguageFloor:
        return cls(
            min_words=settings.video_language_min_words,
            min_mean_confidence=settings.video_language_min_mean_confidence,
            low_word_confidence=settings.video_language_low_word_confidence,
            max_low_word_share=settings.video_language_max_low_word_share,
        )

    def tag(self) -> str:
        # Part of the transcript checkpoint's tool version: a stored transcript is reused only
        # under the floor it was judged by.
        return (
            f"w{self.min_words}:m{self.min_mean_confidence}"
            f":l{self.low_word_confidence}:s{self.max_low_word_share}"
        )


def language_is_clear(transcript: Transcript, floor: LanguageFloor) -> bool:
    """True when the words are enough, and sure enough, to say the speech is in the languages the
    transcription was offered. A transcript with no words is not clear (there is nothing to be
    sure of, and speech the engine could not read may hide another language), and neither is one
    whose words lack a confidence."""
    words = transcript.words
    confidences = transcript.word_confidences
    if len(words) < floor.min_words or len(confidences) != len(words):
        return False
    if any(value is None for value in confidences):
        return False
    known = [value for value in confidences if value is not None]
    mean = sum(known) / len(known)
    low = sum(1 for value in known if value < floor.low_word_confidence)
    return mean >= floor.min_mean_confidence and low / len(known) <= floor.max_low_word_share
