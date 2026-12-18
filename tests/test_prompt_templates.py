import pytest

from app.models.enums import FORMAT_SPECS, Channel, PostFormat
from app.schemas.common import MAX_IMAGE_TEXT_CHARS, MAX_IMAGE_TEXT_LINES
from app.services.providers.pinned_models import PINNED_MODELS, max_brief_chars
from app.services.providers.pinned_video_models import (
    PINNED_VIDEO_MODELS,
    VIDEO_TEMPLATE_RESERVE_CHARS,
    max_video_brief_chars,
)
from app.services.providers.prompt_templates import (
    PromptTemplate,
    PromptTemplateError,
    build_prompt,
    stored_template,
    video_template,
)

SOUL = "higgsfield-ai/soul/v2/standard"
MARKETING_STUDIO = "marketing-studio/image"
IDEOGRAM = "ideogram/v4.0"

BRIEF = (
    "Adults in their 50s talking with a research nurse at a bright clinic reception, "
    "inviting people to learn about a voluntary blood pressure study."
)
TEXT_BRIEF = "A clean ad with an older couple walking in a park on the right side."
TEXT_LINES = (
    "Healthy Hearts Research Study",
    "Adults aged 45–70",  # noqa: RUF001 (the real en dash is what must survive)
    "Learn more at nrcstudies.example",
)

NT_A_SQUARE = f"""Creator brief (subject, people and setting; follow exactly): {BRIEF}
Style: photorealistic editorial photograph, soft natural light matching the brief's time of day and place, calm and welcoming mood, warm neutral palette with soft blue and sage accents, shallow depth of field.
People: exactly the people, ages and roles the brief describes and no others (no extra staff, clinicians or bystanders), natural expressions, relaxed posture, dressed for their role and setting. Where the brief doesn't say, adults of varied ages and backgrounds.
Framing: medium shot at eye level; every head and face fully inside the frame, with space above the heads.
Setting: clean, modern and uncluttered.
Composition: square; people in the left two thirds; the right third is plain, softly blurred background.
No text, letters, numbers, signs, labels, logos or watermarks anywhere in the image; screens, book covers, badges and clothing are plain.
Never show: needles, syringes, pills, medical procedures, hospital beds, blood or visible symptoms; anyone ill or distressed; before/after comparisons; charts or results; thumbs-up gestures; money or cash."""  # noqa: E501

TA_SQUARE = f"""Creator brief (follow exactly): {TEXT_BRIEF}
Text, top to bottom, exactly as quoted (same spelling and capitals):
Line 1: "{TEXT_LINES[0]}"
Line 2: "{TEXT_LINES[1]}"
Line 3: "{TEXT_LINES[2]}"
Style: clean, modern social ad over a softly blurred, calm photo; soft blue, sage and warm neutral palette; clear sans-serif, strong hierarchy, high contrast. People, if shown: only those the brief describes.
Square layout; every line readable on a phone.
No other words, letters, numbers, logos or watermarks.
Never show: needles, pills, medical procedures, anyone ill, before/after, charts, money."""  # noqa: E501


def test_each_model_names_the_templates_it_is_used_with() -> None:
    # Vishnu, 4 Dec 2026: Marketing Studio without text on NT-A, Ideogram with text on TA. Soul 2
    # kept sending the brief as typed then; Firoz, 16 Dec: every generation gets a style prompt, so
    # Soul 2 takes NT-A too (the PR says it was missing). Recraft 4.1 does both kinds.
    nt, ta = PromptTemplate.NT_A_V1, PromptTemplate.TA_V1
    expected = {
        SOUL: (nt, None),
        MARKETING_STUDIO: (nt, None),
        IDEOGRAM: (None, ta),
        "recraft/v4.1/text-to-image": (nt, ta),
        "recraft/v4.1/utility/text-to-image": (nt, None),
        "xai/grok-imagine-image-2.0": (nt, None),
    }
    assert {
        model: (pinned.no_text_template, pinned.text_template)
        for model, pinned in PINNED_MODELS.items()
    } == expected


def test_every_model_has_a_template_for_at_least_one_kind_of_draft() -> None:
    # A model with neither would send a bare brief (or nothing): it fails here, not in a worker.
    for model, pinned in PINNED_MODELS.items():
        assert pinned.no_text_template or pinned.text_template, model


def test_the_template_follows_the_draft_not_the_model() -> None:
    both = PINNED_MODELS["recraft/v4.1/text-to-image"]
    assert both.template_for(image_text=False) is PromptTemplate.NT_A_V1
    assert both.template_for(image_text=True) is PromptTemplate.TA_V1
    only_text = PINNED_MODELS[IDEOGRAM]
    assert only_text.template_for(image_text=False) is None


def _longest_image_text(line_count: int) -> list[str]:
    per_line, rest = divmod(MAX_IMAGE_TEXT_CHARS - (line_count - 1), line_count)
    lines = ["y" * per_line] * line_count
    lines[0] += "y" * rest
    return lines


@pytest.mark.parametrize("ratio", ["1:1", "9:16"])
@pytest.mark.parametrize("model", sorted(PINNED_MODELS))
def test_every_template_of_every_model_fits_its_prompt_limit_at_the_longest_brief(
    model: str, ratio: str
) -> None:
    # The estimate and the submit get this exact prompt: the template, a brief at the model's own
    # brief limit and, for a text template, the longest image text, must stay inside the model's
    # limit for each ratio the post formats use (FORMAT_SPECS: 1:1 and 9:16).
    pinned = PINNED_MODELS[model]
    brief = "x" * max_brief_chars(model)
    for template, lines in (
        (pinned.no_text_template, []),
        *(
            (pinned.text_template, _longest_image_text(count))
            for count in (1, MAX_IMAGE_TEXT_LINES)
        ),
    ):
        if template is None:
            continue
        assert len(build_prompt(template, brief, ratio, lines)) <= pinned.max_prompt_chars


def test_nt_a_is_exactly_the_tested_wording() -> None:
    assert build_prompt(PromptTemplate.NT_A_V1, BRIEF, "1:1") == NT_A_SQUARE


def test_nt_a_story_format_changes_only_the_composition_line() -> None:
    story = build_prompt(PromptTemplate.NT_A_V1, BRIEF, "9:16")

    assert story == NT_A_SQUARE.replace(
        "Composition: square; people in the left two thirds; the right third is plain, softly "
        "blurred background.",
        "Composition: vertical; people in the middle third; plain, softly blurred background in "
        "the top and bottom fifths.",
    )


def test_nt_a_never_show_list_has_the_two_additions_vishnu_approved() -> None:
    prompt = build_prompt(PromptTemplate.NT_A_V1, BRIEF, "1:1")

    assert "charts or results" in prompt
    assert "thumbs-up gestures" in prompt


def test_ta_is_exactly_the_tested_wording() -> None:
    assert build_prompt(PromptTemplate.TA_V1, TEXT_BRIEF, "1:1", TEXT_LINES) == TA_SQUARE


def test_ta_keeps_the_en_dash_and_the_capitals_of_every_line() -> None:
    lines = ("Sleep & Memory Study", "A 4-week at-home study for adults aged 60+", "NRC-SLP-0427")

    prompt = build_prompt(PromptTemplate.TA_V1, TEXT_BRIEF, "9:16", lines)

    assert all(f'"{line}"' in prompt for line in lines)
    assert "Vertical layout; text in the upper half, readable on a phone." in prompt
    assert '"Adults aged 45–70"' in build_prompt(  # noqa: RUF001
        PromptTemplate.TA_V1, TEXT_BRIEF, "1:1", TEXT_LINES
    )


@pytest.mark.parametrize("ratio", ["1:1", "9:16"])
def test_the_templates_fit_the_room_kept_for_them(ratio: str) -> None:
    # PINNED_MODELS keeps template_reserve_chars of each model's prompt limit for the template.
    nt_a = len(build_prompt(PromptTemplate.NT_A_V1, "", ratio))

    assert nt_a <= PINNED_MODELS[MARKETING_STUDIO].template_reserve_chars


@pytest.mark.parametrize("ratio", ["1:1", "9:16"])
@pytest.mark.parametrize("line_count", range(1, MAX_IMAGE_TEXT_LINES + 1))
def test_ta_worst_case_fits_the_room_kept(ratio: str, line_count: int) -> None:
    # The longest image text the drafts allow, split over every line count, plus the longest
    # brief the model's limit leaves room for, must stay inside the provider's prompt limit.
    per_line, rest = divmod(MAX_IMAGE_TEXT_CHARS - (line_count - 1), line_count)
    lines = ["y" * per_line] * line_count
    lines[0] += "y" * rest
    brief = "x" * max_brief_chars(IDEOGRAM)

    prompt = build_prompt(PromptTemplate.TA_V1, brief, ratio, lines)

    assert len(prompt) <= PINNED_MODELS[IDEOGRAM].max_prompt_chars


def test_a_brief_goes_in_as_typed_even_if_it_looks_like_a_placeholder() -> None:
    brief = "Say {brief} and {line 1}\nand % {0}"

    prompt = build_prompt(PromptTemplate.NT_A_V1, brief, "1:1")

    assert prompt.startswith(
        f"Creator brief (subject, people and setting; follow exactly): {brief}\n"
    )
    assert prompt.count("{brief}") == 1


def test_a_stored_template_version_nobody_knows_is_refused() -> None:
    assert stored_template("ta-v1") is PromptTemplate.TA_V1
    with pytest.raises(PromptTemplateError, match="Unknown prompt template"):
        stored_template("nt-a-v0")


def test_every_template_has_a_builder() -> None:
    for template in PromptTemplate:
        assert build_prompt(template, BRIEF, "1:1", TEXT_LINES)


@pytest.mark.parametrize("key", list(FORMAT_SPECS))
def test_every_post_format_ratio_has_wording_in_both_templates(
    key: tuple[Channel, PostFormat],
) -> None:
    # A format added later fails here, not in the worker after the job was accepted.
    ratio = FORMAT_SPECS[key].aspect_ratio

    assert build_prompt(PromptTemplate.NT_A_V1, BRIEF, ratio)
    assert build_prompt(PromptTemplate.TA_V1, TEXT_BRIEF, ratio, TEXT_LINES)


@pytest.mark.parametrize("ratio", ["4:5", "16:9", ""])
def test_an_aspect_ratio_the_template_has_no_wording_for_is_refused(ratio: str) -> None:
    with pytest.raises(PromptTemplateError, match="aspect ratio"):
        build_prompt(PromptTemplate.NT_A_V1, BRIEF, ratio)
    with pytest.raises(PromptTemplateError, match="aspect ratio"):
        build_prompt(PromptTemplate.TA_V1, TEXT_BRIEF, ratio, TEXT_LINES)


def test_ta_takes_as_many_lines_as_the_drafts_allow() -> None:
    # The limit is the drafts' own (GET /studies image_text_max_lines), not a copy of it.
    limit_text = tuple(f"line {number}" for number in range(1, MAX_IMAGE_TEXT_LINES + 1))
    prompt = build_prompt(PromptTemplate.TA_V1, TEXT_BRIEF, "1:1", limit_text)

    assert f'Line {MAX_IMAGE_TEXT_LINES}: "line {MAX_IMAGE_TEXT_LINES}"' in prompt
    with pytest.raises(PromptTemplateError, match=f"1 to {MAX_IMAGE_TEXT_LINES} lines"):
        build_prompt(PromptTemplate.TA_V1, TEXT_BRIEF, "1:1", (*limit_text, "one over"))
    with pytest.raises(PromptTemplateError, match=f"1 to {MAX_IMAGE_TEXT_LINES} lines"):
        build_prompt(PromptTemplate.TA_V1, TEXT_BRIEF, "1:1")
    assert "Line 1:" in build_prompt(PromptTemplate.TA_V1, TEXT_BRIEF, "1:1", ("Only one line",))


@pytest.mark.parametrize(
    "line",
    [
        "",
        "   ",
        'Say "hello"',
        "two\nlines",
        "two\rlines",
        "two lines",  # noqa: RUF001 (the real separator is what must be refused)
        "two lines",  # noqa: RUF001 (the real separator is what must be refused)
        "two\u0085lines",  # next line
        "two\x0blines",  # vertical tab
        "two\x0clines",  # form feed
        "Say “hello”",  # curly double quotes
        "Say „hello‟",  # low and reversed curly quotes
        "Say «hello»",  # guillemets
    ],
)
def test_ta_refuses_a_line_that_could_break_out_of_its_quotes(line: str) -> None:
    with pytest.raises(PromptTemplateError, match="image text line"):
        build_prompt(PromptTemplate.TA_V1, TEXT_BRIEF, "1:1", (line,))


BRIEF_WITH_BRACES = "A parent {and} child at a table, 100% calm"


def test_video_audio_template_pastes_the_brief_as_typed_and_adds_a_sound_line() -> None:
    prompt = build_prompt(PromptTemplate.VIDEO_AUDIO_V1, BRIEF_WITH_BRACES, "16:9")

    assert BRIEF_WITH_BRACES in prompt
    assert "Sound:" in prompt
    assert "speech or conversation when the brief calls for it" in prompt


def test_video_silent_template_says_there_is_no_sound_and_the_audio_one_does_not() -> None:
    audio = build_prompt(PromptTemplate.VIDEO_AUDIO_V1, BRIEF_WITH_BRACES, "16:9")
    silent = build_prompt(PromptTemplate.VIDEO_SILENT_V1, BRIEF_WITH_BRACES, "16:9")

    sentence = "No sound: no speech, voices, music or sound effects; completely silent."
    assert silent.endswith(sentence)
    assert "Sound:" not in silent
    assert sentence not in audio
    assert "completely silent" not in audio
    # Everything before the last line is the same style, so only the sound line differs.
    assert silent.removesuffix("\n" + sentence) == audio.split("\nSound:")[0]


@pytest.mark.parametrize("version", [PromptTemplate.VIDEO_AUDIO_V1, PromptTemplate.VIDEO_SILENT_V1])
@pytest.mark.parametrize("ratio", ["16:9", "9:16", "1:1", "21:9"])
def test_a_video_prompt_does_not_depend_on_the_ratio_or_image_text(
    version: PromptTemplate, ratio: str
) -> None:
    # The ratio is a request field, so no ratio has no wording to be missing.
    assert build_prompt(version, "brief", ratio, ("ignored line",)) == build_prompt(
        version, "brief", "16:9"
    )


@pytest.mark.parametrize("version", [PromptTemplate.VIDEO_AUDIO_V1, PromptTemplate.VIDEO_SILENT_V1])
def test_video_templates_leave_room_for_a_three_thousand_character_brief(
    version: PromptTemplate,
) -> None:
    # 5,000 is the bound for every video model; the template may take 2,000 of it.
    assert len(build_prompt(version, "x" * 3000, "16:9")) <= 5000


def test_the_video_template_follows_the_audio_choice() -> None:
    assert video_template(audio=True) is PromptTemplate.VIDEO_AUDIO_V1
    assert video_template(audio=False) is PromptTemplate.VIDEO_SILENT_V1


def test_video_templates_state_no_prohibitions_on_camera_and_the_audio_one_none_on_speech() -> None:
    # Firoz, 9 Dec: the template helps the model; it does not fence the brief. Since 16 Dec the
    # silent version states the one rule he asked for (no sound), and nothing else is fenced.
    for version in (PromptTemplate.VIDEO_AUDIO_V1, PromptTemplate.VIDEO_SILENT_V1):
        prompt = build_prompt(version, "brief", "16:9").lower()
        assert "no cuts" not in prompt
    audio = build_prompt(PromptTemplate.VIDEO_AUDIO_V1, "brief", "16:9").lower()
    assert "no speech" not in audio
    assert "no music" not in audio


@pytest.mark.parametrize("version", [PromptTemplate.VIDEO_AUDIO_V1, PromptTemplate.VIDEO_SILENT_V1])
def test_a_video_template_fits_the_room_kept_for_it(version: PromptTemplate) -> None:
    # The brief gets what is left of the prompt limit; a longer template would break that.
    assert len(build_prompt(version, "", "16:9")) <= VIDEO_TEMPLATE_RESERVE_CHARS


@pytest.mark.parametrize("version", [PromptTemplate.VIDEO_AUDIO_V1, PromptTemplate.VIDEO_SILENT_V1])
@pytest.mark.parametrize("model", sorted(PINNED_VIDEO_MODELS))
def test_a_video_prompt_at_the_longest_brief_fits_every_models_limit(
    version: PromptTemplate, model: str
) -> None:
    # Kling 3.0 keeps less room than the default and cuts a longer prompt silently, taking the
    # last (sound) line with it: the template plus a brief at the model's limit must fit whole.
    pinned = PINNED_VIDEO_MODELS[model]
    template = len(build_prompt(version, "", "16:9"))
    assert template <= pinned.template_reserve_chars
    assert template + max_video_brief_chars(pinned) <= pinned.max_prompt_chars


def test_kling_3_brief_room_is_the_prompt_limit_minus_its_own_reserve() -> None:
    for model in ("kling-video/v3.0/std/text-to-video", "kling-video/v3.0/pro/text-to-video"):
        assert max_video_brief_chars(PINNED_VIDEO_MODELS[model]) == 1050
    assert max_video_brief_chars(PINNED_VIDEO_MODELS["kling-video/v2.6/pro/text-to-video"]) == 3000
