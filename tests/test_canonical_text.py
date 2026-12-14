"""The canonical text policy patterns are matched on (api#109)."""

import pytest

from app.services.canonical_text import canonicalise

# Built from code points: written out, they are invisible in a diff and ruff flags them (RUF001).
ZERO_WIDTH_SPACE = chr(0x200B)
ZERO_WIDTH_JOINER = chr(0x200D)
SOFT_HYPHEN = chr(0x00AD)
BYTE_ORDER_MARK = chr(0xFEFF)
NBSP = chr(0x00A0)
EM_SPACE = chr(0x2003)
LINE_SEPARATOR = chr(0x2028)
FULLWIDTH_CAPITAL_D = chr(0xFF24)
FULLWIDTH_DOLLAR = chr(0xFF04)
FULLWIDTH_FIVE = chr(0xFF15)
SMALL_DOLLAR = chr(0xFE69)
ARABIC_INDIC_FIVE = chr(0x0665)
FI_LIGATURE = chr(0xFB01)


@pytest.mark.parametrize(
    ("original", "canonical"),
    [
        ("plain text", "plain text"),
        (f"pre{ZERO_WIDTH_SPACE}ssure", "pressure"),
        (f"a{ZERO_WIDTH_JOINER}b{SOFT_HYPHEN}c{BYTE_ORDER_MARK}d", "abcd"),
        (f"{FULLWIDTH_CAPITAL_D}iabetes", "Diabetes"),
        (f"{FULLWIDTH_DOLLAR}{FULLWIDTH_FIVE}00", "$500"),
        (f"{SMALL_DOLLAR}500", "$500"),
        (f"{ARABIC_INDIC_FIVE}00", "500"),
        (f"a{NBSP}{EM_SPACE}\t\n  b", "a b"),
        (f"a{LINE_SEPARATOR}b", "a b"),
        (f"{FI_LIGATURE}rst", "first"),
        ("", ""),
    ],
    ids=[
        "plain",
        "zero-width space",
        "other format characters",
        "full-width letter",
        "full-width sign and digit",
        "small dollar sign",
        "arabic-indic digit",
        "whitespace run",
        "line separator",
        "ligature",
        "empty",
    ],
)
def test_the_canonical_form_folds_what_a_reader_sees_as_the_same(
    original: str, canonical: str
) -> None:
    assert canonicalise(original).text == canonical


def test_a_zero_width_space_between_two_spaces_does_not_split_the_run() -> None:
    assert canonicalise(f"a {ZERO_WIDTH_SPACE} b").text == "a b"


@pytest.mark.parametrize(
    ("original", "start", "end", "source"),
    [
        ("get paid", 4, 8, "paid"),
        (f"get pa{ZERO_WIDTH_SPACE}id", 4, 8, f"pa{ZERO_WIDTH_SPACE}id"),
        (
            f"x {FULLWIDTH_DOLLAR}{FULLWIDTH_FIVE}00 y",
            2,
            6,
            f"{FULLWIDTH_DOLLAR}{FULLWIDTH_FIVE}00",
        ),
        # A whitespace run is one canonical space but the whole run in the source.
        (f"get{NBSP} \n paid", 0, 8, f"get{NBSP} \n paid"),
        (f"{FI_LIGATURE}rst", 0, 2, FI_LIGATURE),
        (f"{FI_LIGATURE}rst", 1, 2, FI_LIGATURE),
    ],
    ids=[
        "plain",
        "zero-width inside the match",
        "full-width",
        "whitespace run",
        "ligature, both letters",
        "ligature, second letter",
    ],
)
def test_a_canonical_range_maps_back_to_the_original_text(
    original: str, start: int, end: int, source: str
) -> None:
    canonical = canonicalise(original)

    assert canonical.source(start, end) == source
    first, last = canonical.source_span(start, end)
    assert original[first:last] == source


def test_a_range_at_the_end_of_the_text_maps_to_the_end_of_the_original() -> None:
    original = f"ab{ZERO_WIDTH_SPACE}"
    canonical = canonicalise(original)

    assert canonical.source_span(2, 2) == (len(original), len(original))


def test_a_range_past_the_canonical_text_is_a_bug_not_a_silent_clamp() -> None:
    with pytest.raises(IndexError, match="tuple index out of range"):
        canonicalise("abc").source_span(1, 9)


def test_the_original_is_kept_unchanged() -> None:
    original = f"Do you have pre{ZERO_WIDTH_SPACE}ssure?"

    assert canonicalise(original).original == original
