# The gap text a creator reads after an image run needs review for unclear words (NRC-12). Pure
# tests, no database: the count in the text, singular and plural, and the words it must not use.

import pytest

from app.services.image_validation_jobs import low_confidence_reason


def test_one_word_is_singular() -> None:
    reason = low_confidence_reason(1)

    assert reason.startswith("1 word could not be read clearly.")
    assert "for that word." in reason
    assert "1 words" not in reason
    assert "those words" not in reason


@pytest.mark.parametrize("count", [2, 7, 120])
def test_more_words_are_plural(count: int) -> None:
    reason = low_confidence_reason(count)

    assert reason.startswith(f"{count} words could not be read clearly.")
    assert "for those words." in reason
    assert "that word" not in reason


@pytest.mark.parametrize("count", [1, 3])
def test_the_text_says_what_it_is_and_what_to_do(count: int) -> None:
    reason = low_confidence_reason(count)

    assert "small, blurred or background text" in reason
    assert "clothing, screens or signs" in reason
    assert "the checks could not be completed" in reason
    assert (
        "says nothing about the study, who can join, results or payment, send it for review"
        in reason
    )
    assert "If it could say something that matters, regenerate the image." in reason


@pytest.mark.parametrize("count", [1, 3])
def test_the_text_is_not_developer_wording(count: int) -> None:
    reason = low_confidence_reason(count).lower()

    assert "ocr" not in reason
    assert "confidence" not in reason
    assert "word(s)" not in reason
