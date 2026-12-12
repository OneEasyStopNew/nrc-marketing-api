"""NRC-9 deterministic video checks: pure unit tests, no database."""

import math

import pytest

from app.schemas.validations import RuleResultValue
from app.services.video_checks import (
    CheckOutcome,
    DisclosureCheck,
    TextSighting,
    ValueSource,
    VideoCheckInputError,
    VideoCheckValues,
    check_disclosure,
    check_disclosures,
    contrast_ratio,
    to_rule_outcome,
)

REQUIRED = "Results not typical"
CLIP_MS = 10_000


def sighting(
    ms: int,
    text: str = REQUIRED,
    *,
    top: float = 0.25,
    bottom: float = 0.5,
    contrast: float | None = None,
) -> TextSighting:
    return TextSighting(ms=ms, text=text, box=(0.1, top, 0.9, bottom), contrast_ratio=contrast)


def values(
    min_ms: int = 3000,
    source: ValueSource = ValueSource.APPROVED,
    *,
    contrast: float | None = None,
    height: float | None = None,
) -> VideoCheckValues:
    return VideoCheckValues(
        min_visible_ms=min_ms,
        value_source=source,
        min_contrast_ratio=contrast,
        min_text_height_fraction=height,
    )


def run(
    sightings: list[TextSighting],
    *,
    interval: int = 500,
    check_values: VideoCheckValues | None = None,
    clip_ms: int = CLIP_MS,
    complete: bool = True,
    required: str = REQUIRED,
) -> DisclosureCheck:
    return check_disclosure(
        sightings,
        required_text=required,
        sample_interval_ms=interval,
        duration_ms=clip_ms,
        values=check_values or values(),
        complete_coverage=complete,
    )


def span(start: int, end: int, step: int = 500) -> list[TextSighting]:
    return [sighting(ms) for ms in range(start, end + 1, step)]


# Several required wordings, each on its own screen (api#57: joined into one phrase they never
# matched, so REC-07 blocked every study that has two)

DOCTOR = "Talk to your doctor"


def run_all(
    sightings: list[TextSighting], *, required: tuple[str, ...], complete: bool = True
) -> DisclosureCheck:
    return check_disclosures(
        sightings,
        required_texts=required,
        sample_interval_ms=500,
        duration_ms=CLIP_MS,
        values=values(),
        complete_coverage=complete,
    )


def test_two_wordings_shown_on_different_screens_are_both_met() -> None:
    shown = [*span(0, 3500), *(sighting(ms, DOCTOR) for ms in range(5000, 8501, 500))]

    check = run_all(shown, required=(REQUIRED, DOCTOR))

    assert check.overall is CheckOutcome.MET
    assert to_rule_outcome(check) is RuleResultValue.PASS
    assert [(a.first_ms, a.last_ms) for a in check.appearances] == [(0, 3500), (5000, 8500)]


def test_one_wording_that_never_appears_needs_a_person_even_when_the_other_is_met() -> None:
    check = run_all(span(0, 3500), required=(REQUIRED, DOCTOR))

    assert check.overall is CheckOutcome.MISSING
    assert to_rule_outcome(check) is RuleResultValue.NEEDS_REVIEW


def test_one_wording_not_found_in_a_partly_read_clip_cannot_be_judged() -> None:
    check = run_all(span(0, 3500), required=(REQUIRED, DOCTOR), complete=False)

    assert check.overall is CheckOutcome.UNDETERMINED
    assert to_rule_outcome(check) is RuleResultValue.UNABLE_TO_ASSESS


def test_one_wording_shown_too_briefly_is_below_the_value_whatever_the_other_does() -> None:
    shown = [*span(0, 3500), sighting(6000, DOCTOR)]

    check = run_all(shown, required=(REQUIRED, DOCTOR))

    assert check.overall is CheckOutcome.BELOW_VALUE


def test_one_wording_gives_the_same_check_as_the_single_wording_function() -> None:
    shown = span(1000, 2500)

    assert run_all(shown, required=(REQUIRED,)) == run(shown)


def test_blank_wordings_are_ignored_and_none_left_is_refused() -> None:
    assert run_all(span(0, 3500), required=(REQUIRED, "  ")) == run(span(0, 3500))
    with pytest.raises(VideoCheckInputError, match="at least one"):
        run_all([], required=("", " "))


# Duration bounds


def test_lower_bound_equal_to_minimum_is_met_and_one_ms_more_is_not() -> None:
    assert run(span(0, 3000), check_values=values(3000)).overall is CheckOutcome.MET
    result = run(span(0, 3000), check_values=values(3001))
    assert result.appearances[0].lower_ms == 3000
    assert result.overall is CheckOutcome.UNDETERMINED


def test_one_ms_short_of_the_minimum_is_not_met() -> None:
    # Two samples 2999 ms apart: lower 2999 < 3000, and the upper bound (clamped) is above it.
    result = run([sighting(0), sighting(2999)], interval=3000, check_values=values(3000))
    assert result.appearances[0].lower_ms == 2999
    assert result.overall is CheckOutcome.UNDETERMINED


def test_one_second_against_three_with_fine_sampling_is_below_value() -> None:
    result = run(span(0, 1000), interval=500)
    appearance = result.appearances[0]
    assert (appearance.lower_ms, appearance.upper_ms) == (1000, 2000)
    assert result.overall is CheckOutcome.BELOW_VALUE


def test_one_second_against_three_with_coarse_sampling_is_undetermined() -> None:
    result = run(span(0, 1000, 1000), interval=2000)
    appearance = result.appearances[0]
    assert (appearance.lower_ms, appearance.upper_ms) == (1000, 5000)
    assert result.overall is CheckOutcome.UNDETERMINED


def test_upper_bound_is_clamped_to_the_clip() -> None:
    result = run(span(0, 1000), interval=500, clip_ms=1500)
    assert result.appearances[0].upper_ms == 1500


def test_a_single_sighting_has_lower_bound_zero_and_never_meets_a_positive_minimum() -> None:
    result = run([sighting(4000)], interval=5000)
    assert result.appearances[0].lower_ms == 0
    assert result.overall is CheckOutcome.UNDETERMINED
    assert to_rule_outcome(result) is RuleResultValue.UNABLE_TO_ASSESS


def test_a_zero_minimum_is_met_by_any_sighting() -> None:
    assert run([sighting(0)], check_values=values(0)).overall is CheckOutcome.MET


# Appearance splitting


def test_gap_of_exactly_one_and_a_half_intervals_is_one_appearance() -> None:
    result = run([sighting(0), sighting(1500)], interval=1000)
    assert len(result.appearances) == 1


def test_gap_one_ms_over_one_and_a_half_intervals_splits_the_appearance() -> None:
    result = run([sighting(0), sighting(1501)], interval=1000)
    assert [(a.first_ms, a.last_ms) for a in result.appearances] == [(0, 0), (1501, 1501)]


def test_unsorted_sightings_are_grouped_by_time() -> None:
    result = run([sighting(1000), sighting(0), sighting(500)], interval=500)
    assert [(a.first_ms, a.last_ms) for a in result.appearances] == [(0, 1000)]


def test_clip_outcome_is_met_when_any_appearance_is_met() -> None:
    result = run([*span(0, 3000), sighting(8000)])
    assert [a.duration for a in result.appearances] == [CheckOutcome.MET, CheckOutcome.BELOW_VALUE]
    assert result.overall is CheckOutcome.MET


def test_clip_outcome_is_undetermined_while_any_appearance_is_undetermined() -> None:
    # The second appearance is below the minimum for sure; the first might still reach it.
    result = run([*span(0, 1000, 1000), sighting(9000)], interval=1000, check_values=values(3000))
    assert result.appearances[0].duration is CheckOutcome.UNDETERMINED
    assert result.appearances[1].duration is CheckOutcome.BELOW_VALUE
    assert result.overall is CheckOutcome.UNDETERMINED


def test_clip_outcome_is_below_value_when_every_appearance_is_below() -> None:
    result = run([sighting(0), sighting(8000)])
    assert result.overall is CheckOutcome.BELOW_VALUE


# Text matching


def test_text_inside_a_longer_word_does_not_match() -> None:
    result = run(span(0, 3000), required="cure", complete=True)
    assert result.appearances == ()
    only_secure = [sighting(ms, "secure") for ms in range(0, 3001, 500)]
    assert run(only_secure, required="cure").overall is CheckOutcome.MISSING
    assert run(only_secure, required="secure").overall is CheckOutcome.MET


def test_text_matches_whole_words_ignoring_case_and_whitespace() -> None:
    noisy = [sighting(ms, "  RESULTS\n not   Typical.  ") for ms in range(0, 3001, 500)]
    assert run(noisy).overall is CheckOutcome.MET
    reordered = [sighting(ms, "typical not results") for ms in range(0, 3001, 500)]
    assert run(reordered).overall is CheckOutcome.MISSING


def test_other_text_in_the_frame_is_ignored() -> None:
    result = run([sighting(0, "Buy now"), *span(500, 3500)])
    assert [(a.first_ms, a.last_ms) for a in result.appearances] == [(500, 3500)]


# Missing text


def _wrapped(ms: int, *, first_contrast: float | None = 9.0) -> list[TextSighting]:
    # The wording split over two OCR lines of one frame.
    return [
        sighting(ms, "Results not", top=0.70, bottom=0.76, contrast=first_contrast),
        sighting(ms, "typical", top=0.77, bottom=0.82, contrast=9.0),
    ]


def test_wording_wrapped_over_two_lines_is_found_and_timed() -> None:
    frames = [line for ms in range(0, 3501, 500) for line in _wrapped(ms)]

    check = run(frames, check_values=values(3000))

    assert check.duration is CheckOutcome.MET
    assert len(check.appearances) == 1
    assert (check.appearances[0].first_ms, check.appearances[0].last_ms) == (0, 3500)


def test_a_wrapped_disclosure_is_measured_by_its_smallest_line() -> None:
    frames = [line for ms in range(0, 3501, 500) for line in _wrapped(ms)]

    # The lines are 0.06 and 0.05 high: together 0.12, which must not pass a 0.055 minimum.
    check = run(frames, check_values=values(3000, height=0.055))

    assert check.appearances[0].height_fraction == pytest.approx(0.05)
    assert check.height is CheckOutcome.BELOW_VALUE


def test_a_wrapped_disclosure_with_one_unmeasured_line_has_no_contrast_pass() -> None:
    frames = [line for ms in range(0, 3501, 500) for line in _wrapped(ms, first_contrast=None)]

    check = run(frames, check_values=values(3000, contrast=4.5))

    assert check.appearances[0].contrast_unmeasured is True
    assert check.contrast is CheckOutcome.UNDETERMINED


def test_lines_between_the_two_halves_of_the_wording_do_not_join_them() -> None:
    frames = [
        line
        for ms in range(0, 3501, 500)
        for line in (
            sighting(ms, "Results not"),
            sighting(ms, "Buy now"),
            sighting(ms, "typical"),
        )
    ]

    assert run(frames).overall is CheckOutcome.MISSING


def test_extra_lines_around_a_one_line_disclosure_do_not_add_a_second_appearance() -> None:
    frames = [
        line
        for ms in range(0, 3501, 500)
        for line in (sighting(ms, "Learn more"), sighting(ms), sighting(ms, "Buy now"))
    ]

    check = run(frames)

    assert len(check.appearances) == 1
    assert check.appearances[0].height_fraction == pytest.approx(0.25)


def test_missing_text_with_complete_coverage_is_missing_and_needs_review() -> None:
    result = run([sighting(0, "Buy now")], complete=True)
    assert result.overall is CheckOutcome.MISSING
    assert to_rule_outcome(result) is RuleResultValue.NEEDS_REVIEW


def test_missing_text_without_complete_coverage_is_undetermined() -> None:
    result = run([], complete=False)
    assert result.overall is CheckOutcome.UNDETERMINED
    assert to_rule_outcome(result) is RuleResultValue.UNABLE_TO_ASSESS


def test_missing_text_marks_a_set_readability_check_and_leaves_the_others_unchecked() -> None:
    result = run([], check_values=values(contrast=4.5))
    assert result.contrast is CheckOutcome.MISSING
    assert result.height is CheckOutcome.NOT_CHECKED


# Readability


def test_contrast_exactly_at_the_minimum_is_met_and_just_under_is_not() -> None:
    at_limit = [sighting(ms, contrast=4.5) for ms in range(0, 3001, 500)]
    under = [sighting(ms, contrast=4.4999) for ms in range(0, 3001, 500)]
    assert run(at_limit, check_values=values(contrast=4.5)).overall is CheckOutcome.MET
    result = run(under, check_values=values(contrast=4.5))
    assert result.contrast is CheckOutcome.BELOW_VALUE
    assert result.overall is CheckOutcome.BELOW_VALUE


def test_unmeasured_contrast_with_a_minimum_is_undetermined_never_met() -> None:
    result = run(span(0, 3000), check_values=values(contrast=4.5))
    assert result.appearances[0].duration is CheckOutcome.MET
    assert result.contrast is CheckOutcome.UNDETERMINED
    assert result.appearances[0].contrast_unmeasured is True
    assert result.overall is CheckOutcome.UNDETERMINED
    assert to_rule_outcome(result) is RuleResultValue.UNABLE_TO_ASSESS


def test_one_low_contrast_reading_is_below_value_even_if_another_is_missing() -> None:
    sightings = [sighting(0, contrast=2.0), sighting(500), sighting(1000, contrast=7.0)]
    result = run(sightings, check_values=values(0, contrast=4.5))
    assert result.appearances[0].lowest_contrast == 2.0
    assert result.contrast is CheckOutcome.BELOW_VALUE


def test_contrast_is_not_checked_without_a_minimum() -> None:
    result = run(span(0, 3000))
    assert result.contrast is CheckOutcome.NOT_CHECKED
    assert result.height is CheckOutcome.NOT_CHECKED
    assert result.overall is CheckOutcome.MET


def test_text_height_at_the_minimum_is_met_and_just_under_is_not() -> None:
    at_limit = [sighting(ms, top=0.25, bottom=0.5) for ms in range(0, 3001, 500)]
    under = [sighting(ms, top=0.25, bottom=0.49) for ms in range(0, 3001, 500)]
    assert run(at_limit, check_values=values(height=0.25)).height is CheckOutcome.MET
    result = run(under, check_values=values(height=0.25))
    assert result.height is CheckOutcome.BELOW_VALUE
    assert result.appearances[0].height_fraction == pytest.approx(0.24)


def test_no_single_appearance_meeting_every_rule_is_not_a_pass() -> None:
    # Long but unreadable, then readable but short: each rule is met somewhere, together never.
    long_dim = [sighting(ms, contrast=2.0) for ms in range(0, 3001, 500)]
    short_clear = sighting(8000, contrast=7.0)
    result = run([*long_dim, short_clear], check_values=values(3000, contrast=4.5))
    assert result.duration is CheckOutcome.MET
    assert result.contrast is CheckOutcome.MET
    assert result.overall is CheckOutcome.BELOW_VALUE


# Contrast ratio


def test_contrast_ratio_known_values() -> None:
    assert contrast_ratio((0, 0, 0), (255, 255, 255)) == pytest.approx(21.0)
    assert contrast_ratio((255, 255, 255), (0, 0, 0)) == pytest.approx(21.0)
    assert contrast_ratio((10, 20, 30), (10, 20, 30)) == pytest.approx(1.0)
    # The WCAG example: #767676 on white is the lightest grey that passes 4.5:1.
    assert contrast_ratio((0x76, 0x76, 0x76), (255, 255, 255)) == pytest.approx(4.54, abs=0.01)


@pytest.mark.parametrize("colour", [(256, 0, 0), (-1, 0, 0), (0, 0, 0, 0), (0, 0)])
def test_contrast_ratio_rejects_bad_colours(colour: tuple[int, ...]) -> None:
    with pytest.raises(VideoCheckInputError, match="colour"):
        contrast_ratio(colour, (0, 0, 0))  # type: ignore[arg-type]  # wrong tuple length is the point


# Mapping to the rule vocabulary


def test_met_maps_to_pass() -> None:
    assert to_rule_outcome(run(span(0, 3000))) is RuleResultValue.PASS


def test_below_value_is_fail_with_approved_values() -> None:
    result = run(span(0, 1000), check_values=values(3000, ValueSource.APPROVED))
    assert result.overall is CheckOutcome.BELOW_VALUE
    assert to_rule_outcome(result) is RuleResultValue.FAIL


def test_below_value_is_only_needs_review_with_demo_values() -> None:
    result = run(span(0, 1000), check_values=values(3000, ValueSource.DEMO))
    assert result.overall is CheckOutcome.BELOW_VALUE
    assert to_rule_outcome(result) is RuleResultValue.NEEDS_REVIEW


def test_the_result_keeps_the_values_and_their_source_as_evidence() -> None:
    chosen = values(3000, ValueSource.DEMO, contrast=4.5, height=0.05)
    result = run(span(0, 3000), check_values=chosen)
    assert result.values == chosen
    assert result.values.value_source is ValueSource.DEMO
    assert (result.sample_interval_ms, result.duration_ms) == (500, CLIP_MS)


# Invalid input


@pytest.mark.parametrize("bad", [math.nan, math.inf, -math.inf, 0.0, 0.99, 21.01])
def test_contrast_reading_out_of_range_is_rejected(bad: float) -> None:
    with pytest.raises(VideoCheckInputError, match="contrast_ratio"):
        sighting(0, contrast=bad)


@pytest.mark.parametrize("bad", [math.nan, math.inf, -0.01, 1.01])
def test_box_edge_out_of_range_is_rejected(bad: float) -> None:
    with pytest.raises(VideoCheckInputError, match="box"):
        TextSighting(ms=0, text="x", box=(bad, 0.1, 0.9, 0.9))


@pytest.mark.parametrize("box", [(0.5, 0.1, 0.4, 0.9), (0.1, 0.5, 0.9, 0.4), (0.1, 0.1, 0.1, 0.9)])
def test_inverted_or_empty_box_is_rejected(box: tuple[float, float, float, float]) -> None:
    with pytest.raises(VideoCheckInputError, match="x0 < x1"):
        TextSighting(ms=0, text="x", box=box)


@pytest.mark.parametrize("bad", [-1, True])
def test_bad_sighting_time_is_rejected(bad: int) -> None:
    with pytest.raises(VideoCheckInputError, match="ms must be"):
        TextSighting(ms=bad, text="x", box=(0.1, 0.1, 0.9, 0.9))


def test_bad_values_are_rejected() -> None:
    with pytest.raises(VideoCheckInputError, match="min_visible_ms"):
        values(-1)
    with pytest.raises(VideoCheckInputError, match="min_contrast_ratio"):
        values(contrast=math.nan)
    with pytest.raises(VideoCheckInputError, match="min_text_height_fraction"):
        values(height=1.5)


@pytest.mark.parametrize("interval", [0, -500])
def test_an_unknown_or_non_positive_interval_is_rejected(interval: int) -> None:
    with pytest.raises(VideoCheckInputError, match="sample_interval_ms"):
        run(span(0, 3000), interval=interval)


def test_a_clip_with_no_length_is_rejected() -> None:
    with pytest.raises(VideoCheckInputError, match="duration_ms"):
        run([], clip_ms=0)


def test_a_sighting_after_the_end_of_the_clip_is_rejected() -> None:
    assert run([sighting(CLIP_MS)]).appearances[0].last_ms == CLIP_MS
    with pytest.raises(VideoCheckInputError, match="later than the end"):
        run([sighting(CLIP_MS + 1)])


@pytest.mark.parametrize("required", ["", "   \n"])
def test_blank_required_text_is_rejected(required: str) -> None:
    with pytest.raises(VideoCheckInputError, match="required_text"):
        run([], required=required)
