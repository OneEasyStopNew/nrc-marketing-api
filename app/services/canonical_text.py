"""One canonical form of free text for matching policy patterns (api#109).

A pattern written for plain ASCII is dodged by how the text is typed: a zero-width space inside a
word, a full-width letter or dollar sign, a no-break space, digits from another script. Validation
(`rules.py`) and the paid-copy check (`ad_copy.py`) match on this form, so they agree on what a
phrase is. It is for matching only: the reader-facing excerpt and span always point at the
original text, so a reviewer sees what the author wrote.

The form: NFKC (look-alike and compatibility characters fold to plain ones), format characters
(category Cf: zero-width space, joiners, soft hyphen) dropped, any other decimal digit written as
its ASCII digit, and any whitespace run as one space. NFKC runs per character so each canonical
character keeps the original position it came from; a combining mark stays separate from its
letter (it is not composed), which no phrase pattern here depends on.
"""

import unicodedata
from dataclasses import dataclass

_FORMAT: str = "Cf"
_DECIMAL_DIGIT: str = "Nd"
_SPACE: str = " "


@dataclass(frozen=True, slots=True)
class CanonicalText:
    """The canonical form of a text and, for each of its characters, where it came from."""

    original: str
    text: str
    _starts: tuple[int, ...]
    _ends: tuple[int, ...]

    def source_span(self, start: int, end: int) -> tuple[int, int]:
        """The original offsets (end exclusive) behind canonical offsets start..end.

        An empty range (a zero-width match) is the point it sits at. A range past the end of the
        canonical text is a caller bug and fails as an IndexError.
        """
        first = self._starts[start] if start < len(self._starts) else len(self.original)
        return first, (self._ends[end - 1] if end > start else first)

    def source(self, start: int, end: int) -> str:
        """The original text behind canonical offsets start..end."""
        first, last = self.source_span(start, end)
        return self.original[first:last]


def canonicalise(original: str) -> CanonicalText:
    """The canonical form of `original`, remembering where each character came from."""
    characters: list[str] = []
    starts: list[int] = []
    ends: list[int] = []
    for index, character in enumerate(original):
        for folded in unicodedata.normalize("NFKC", character):
            category = unicodedata.category(folded)
            if category == _FORMAT:
                continue
            if folded.isspace():
                if characters and characters[-1] == _SPACE:
                    # The run goes on: the one space stands for all of it.
                    ends[-1] = index + 1
                    continue
                written = _SPACE
            elif category == _DECIMAL_DIGIT:
                written = str(unicodedata.decimal(folded))
            else:
                written = folded
            characters.append(written)
            starts.append(index)
            ends.append(index + 1)
    return CanonicalText(original, "".join(characters), tuple(starts), tuple(ends))
