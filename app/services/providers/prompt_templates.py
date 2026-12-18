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
    # Video (NRC-10, draft 3 of 9 Dec 2026; the silent one states "no sound" since 16 Dec): one for
    # a clip with sound, one without. The ratio, duration and audio are request fields too.
    VIDEO_AUDIO_V1 = "video-audio-v1"
    VIDEO_SILENT_V1 = "video-silent-v1"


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


# The silent clip's sound line, stated as a rule and kept as short as possible: it is the last line
# of the prompt and Kling 3.0 cuts a prompt at 2,500 characters.
_SILENT_SOUND: Final = "No sound: no speech, voices, music or sound effects; completely silent."


def _video(brief: str, *, with_sound: bool) -> str:
    # aspect_ratio and image_text are not part of a video prompt: the ratio is sent as the model's
    # own field, and a video has no image text.
    lines = [
        f"Creator brief (subject, people, action and setting; follow it closely): {brief}",
        "Visual style: photorealistic live-action footage with the look of a quality editorial "
        "film: soft natural light that matches the brief's time of day and place, a calm and "
        "welcoming mood, a warm neutral palette with soft blue and sage accents, shallow depth of "
        "field, natural skin tones and true-to-life colour.",
        "People: the people, ages and roles the brief describes, with natural expressions, "
        "relaxed posture and clothing suited to their role and setting. When the brief leaves it "
        "open, adults of varied ages and backgrounds.",
        "Action and motion: one continuous shot; slow, smooth, natural movement with a clear "
        "beginning, middle and end inside the clip; the camera may hold steady, push in slowly "
        "or pan slowly; every face stays fully in frame and well lit.",
        "Setting: clean, modern and uncluttered, with believable props and details that fit the "
        "scene.",
        "On-screen details: screens, book covers, badges, signs and clothing are plain and "
        "unlettered, so the footage stays free of text, captions and logos.",
        "Content: suitable for a general audience; everyday health, clinics, check-ups and care "
        "are welcome; blood, gore and graphic injury stay out of the frame.",
    ]
    if with_sound:
        lines.append(
            "Sound: a natural soundtrack that fits the scene: ambient room sound, gentle "
            "movement, and speech or conversation when the brief calls for it, in clear, calm, "
            "natural voices."
        )
    else:
        # Some models have no request field that turns sound off (Wan 2.7, Wan 2.6, Kling 4.0),
        # so for them this sentence is the whole instruction; it is also sent with the others.
        lines.append(_SILENT_SOUND)
    return "\n".join(lines)


def _video_audio(brief: str, aspect_ratio: str, image_text: Sequence[str]) -> str:
    del aspect_ratio, image_text
    return _video(brief, with_sound=True)


def _video_silent(brief: str, aspect_ratio: str, image_text: Sequence[str]) -> str:
    del aspect_ratio, image_text
    return _video(brief, with_sound=False)


def video_template(*, audio: bool) -> PromptTemplate:
    # The clip's audio choice picks the template.
    return PromptTemplate.VIDEO_AUDIO_V1 if audio else PromptTemplate.VIDEO_SILENT_V1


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
    MappingProxyType(
        {
            PromptTemplate.NT_A_V1: _nt_a,
            PromptTemplate.TA_V1: _ta,
            PromptTemplate.VIDEO_AUDIO_V1: _video_audio,
            PromptTemplate.VIDEO_SILENT_V1: _video_silent,
        }
    )
)


def stored_template(value: str) -> PromptTemplate:
    # The template a job was priced with, read back from jobs.prompt_template_version.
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
