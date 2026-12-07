"""Versioned style templates: the fixed wording wrapped around a creator's brief.

Approved by Vishnu on 4 Dec 2026 after the NRC-10 comparison (27 images, one per brief, template
and model): NT-A for Marketing Studio without text, TA for Ideogram 4.0 with text. Soul 2 keeps
sending the brief as typed. A version is frozen once tested: any wording change is a new version,
and the version used is recorded on each job.

The brief and the image text lines are pasted in as typed, never run through str.format, so
braces or percent signs in them stay as they are. TA quotes each line, so a line with a quote or
a line break is refused rather than allowed to end the quote early.
"""

from collections.abc import Callable, Mapping, Sequence
from enum import StrEnum
from types import MappingProxyType
from typing import Final

from app.schemas.common import MAX_IMAGE_TEXT_LINES


class PromptTemplate(StrEnum):
    # Stored in jobs.prompt_template_version: a typo here fails at import, not on a reconcile.
    NT_A_V1 = "nt-a-v1"
    TA_V1 = "ta-v1"


# Line separators str.splitlines() honours beyond \n and \r, and the quote marks TA could not
# keep inside its own quotes: any of them makes one "line" render as two or ends the quote early.
_QUOTES: Final = frozenset('"“”„‟«»″')


class PromptTemplateError(Exception):
    # Nothing was sent to the provider, so no retry changes the outcome: the worker fails the job
    # at once, like JobContentMissingError, instead of treating it as a crash.
    pass


_NT_A_COMPOSITION: Final[Mapping[str, str]] = MappingProxyType(
    {
        "1:1": "Composition: square; people in the left two thirds; the right third is plain, "
        "softly blurred background.",
        "9:16": "Composition: vertical; people in the middle third; plain, softly blurred "
        "background in the top and bottom fifths.",
    }
)
_TA_LAYOUT: Final[Mapping[str, str]] = MappingProxyType(
    {
        "1:1": "Square layout; every line readable on a phone.",
        "9:16": "Vertical layout; text in the upper half, readable on a phone.",
    }
)


def _wording_for(table: Mapping[str, str], aspect_ratio: str) -> str:
    try:
        return table[aspect_ratio]
    except KeyError:
        raise PromptTemplateError(
            f"The template has no wording for aspect ratio {aspect_ratio!r}"
        ) from None


def _nt_a(brief: str, aspect_ratio: str, image_text: Sequence[str]) -> str:
    # image_text is ignored: this template makes images without lettering.
    return "\n".join(
        [
            f"Creator brief (subject, people and setting; follow exactly): {brief}",
            "Style: photorealistic editorial photograph, soft natural light matching the brief's "
            "time of day and place, calm and welcoming mood, warm neutral palette with soft blue "
            "and sage accents, shallow depth of field.",
            "People: exactly the people, ages and roles the brief describes and no others (no "
            "extra staff, clinicians or bystanders), natural expressions, relaxed posture, "
            "dressed for their role and setting. Where the brief doesn't say, adults of varied "
            "ages and backgrounds.",
            "Framing: medium shot at eye level; every head and face fully inside the frame, with "
            "space above the heads.",
            "Setting: clean, modern and uncluttered.",
            _wording_for(_NT_A_COMPOSITION, aspect_ratio),
            "No text, letters, numbers, signs, labels, logos or watermarks anywhere in the "
            "image; screens, book covers, badges and clothing are plain.",
            "Never show: needles, syringes, pills, medical procedures, hospital beds, blood or "
            "visible symptoms; anyone ill or distressed; before/after comparisons; charts or "
            "results; thumbs-up gestures; money or cash.",
        ]
    )


def check_image_text(image_text: Sequence[str]) -> list[str]:
    """The lines TA can quote: 1 to the draft's line limit, none blank, quoted or broken.

    Also used when a job is accepted, so text TA would refuse is refused there, not by the worker.
    """
    if not 1 <= len(image_text) <= MAX_IMAGE_TEXT_LINES:
        raise PromptTemplateError(f"Image text needs 1 to {MAX_IMAGE_TEXT_LINES} lines")
    for line in image_text:
        # splitlines() splits on \n, \r, \v, \f, U+001C-1E, U+0085, U+2028 and U+2029.
        if not line.strip() or len(line.splitlines()) != 1 or not _QUOTES.isdisjoint(line):
            raise PromptTemplateError("An image text line is blank or has a quote or a line break")
    return list(image_text)


def _ta(brief: str, aspect_ratio: str, image_text: Sequence[str]) -> str:
    lines = check_image_text(image_text)
    return "\n".join(
        [
            f"Creator brief (follow exactly): {brief}",
            "Text, top to bottom, exactly as quoted (same spelling and capitals):",
            *[f'Line {number}: "{line}"' for number, line in enumerate(lines, start=1)],
            "Style: clean, modern social ad over a softly blurred, calm photo; soft blue, sage "
            "and warm neutral palette; clear sans-serif, strong hierarchy, high contrast. "
            "People, if shown: only those the brief describes.",
            _wording_for(_TA_LAYOUT, aspect_ratio),
            "No other words, letters, numbers, logos or watermarks.",
            "Never show: needles, pills, medical procedures, anyone ill, before/after, charts, "
            "money.",
        ]
    )


_BUILDERS: Final[Mapping[PromptTemplate, Callable[[str, str, Sequence[str]], str]]] = (
    MappingProxyType({PromptTemplate.NT_A_V1: _nt_a, PromptTemplate.TA_V1: _ta})
)


def stored_template(value: str) -> PromptTemplate:
    """The template a job was priced with, read back from jobs.prompt_template_version."""
    try:
        return PromptTemplate(value)
    except ValueError:
        raise PromptTemplateError(f"Unknown prompt template {value!r}") from None


def build_prompt(
    version: PromptTemplate, brief: str, aspect_ratio: str, image_text: Sequence[str] = ()
) -> str:
    """The prompt sent to the provider: template `version` around the brief.

    Raises PromptTemplateError for an aspect ratio the template has no wording for, or image
    text TA can't quote safely.
    """
    return _BUILDERS[version](brief, aspect_ratio, image_text)
