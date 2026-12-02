# The synthetic video set for the NRC-9 evaluation (scripts.video_eval_fixtures): labels that load,
# intervals that lie inside their clip, and the 16 cases of the plan. None of it needs ffmpeg;
# only the last test renders clips, and it is skipped where ffmpeg or espeak-ng is missing.

import itertools
import shutil
from pathlib import Path

import pytest
from pydantic import ValidationError

from scripts import video_eval_fixtures as fixtures
from scripts.import_policy_graph import load_synthetic_graph

# The case table of _context/tasks/NRC-9.md, "Labelled synthetic video set".
PLAN_CASES = [
    "clean-15s",
    "brief-forbidden-overlay",
    "audio-only-claim",
    "scene-specific-visual",
    "short-disclosure",
    "missing-disclosure",
    "spoken-vs-displayed",
    "wrong-age-spoken",
    "small-low-contrast-disclosure",
    "rapid-cuts",
    "vertical-story",
    "silent-video",
    "english-then-spanish",
    "corrupt-audio",
    "variable-frame-rate",
    "unsupported-codec",
]
MIN_TOTAL_MS = 270_000
MAX_TOTAL_MS = 330_000


def _committed() -> fixtures.LabelFile:
    return fixtures.LabelFile.model_validate_json(fixtures.LABELS_FILE.read_text(encoding="utf-8"))


def _clip_label(**changes: object) -> dict[str, object]:
    base: dict[str, object] = {
        "id": "x",
        "file": "x.mp4",
        "duration_ms": 10_000,
        "width": 640,
        "height": 360,
        "video_codec": "h264",
        "fps": 10,
        "fps_kind": "constant",
        "audio": "none",
        "languages": [],
        "why": "w",
        "violations": [],
        "overlays": [],
        "phrases": [],
        "expected_coverage": [],
    }
    return {**base, **changes}


def _violation(**changes: object) -> dict[str, object]:
    base: dict[str, object] = {
        "rule_id": "REC-01",
        "modality": "overlay",
        "mandatory": True,
        "description": "d",
        "start_ms": 1000,
        "end_ms": 2000,
    }
    return {**base, **changes}


def test_the_committed_labels_load_and_list_the_plan_cases_in_order() -> None:
    labels = _committed()

    assert [clip.id for clip in labels.clips] == PLAN_CASES
    assert [clip.id for clip in fixtures.cases()] == PLAN_CASES
    assert [clip.file for clip in labels.clips] == [clip.file for clip in fixtures.cases()]


def test_the_set_is_about_five_minutes_and_no_clip_is_over_thirty_seconds() -> None:
    labels = _committed()

    assert MIN_TOTAL_MS <= sum(clip.duration_ms for clip in labels.clips) <= MAX_TOTAL_MS
    assert max(clip.duration_ms for clip in labels.clips) <= fixtures.MAX_CLIP_MS


def test_every_interval_lies_inside_its_clip() -> None:
    for clip in _committed().clips:
        items = [*clip.violations, *clip.overlays, *clip.phrases, *clip.expected_coverage]
        for item in items:
            assert 0 <= item.start_ms < item.end_ms <= clip.duration_ms, clip.id


def test_the_labels_match_what_the_generator_builds_from_their_own_phrase_lengths() -> None:
    # Everything except the measured speech is deterministic: the committed file must not drift
    # from the case list.
    committed = _committed()
    lengths = {
        clip.id: {p.name: p.end_ms - p.start_ms for p in clip.phrases} for clip in committed.clips
    }

    rebuilt = fixtures.build_labels(lengths)
    if fixtures.DEJAVU.exists():
        assert rebuilt == committed
        return
    # The boxes were measured with DejaVu Sans in the Docker image; another font moves them.
    for mine, theirs in zip(rebuilt.clips, committed.clips, strict=True):
        assert mine.model_dump(exclude={"overlays"}) == theirs.model_dump(exclude={"overlays"})
        for a, b in zip(mine.overlays, theirs.overlays, strict=True):
            assert a.model_dump(exclude={"box"}) == b.model_dump(exclude={"box"})


def test_the_clean_clip_has_no_violations_and_the_others_name_real_rules() -> None:
    graph = {rule.rule_id: rule for rule in load_synthetic_graph().rules}
    labels = _committed()

    assert next(c for c in labels.clips if c.id == "clean-15s").violations == []
    for clip in labels.clips:
        for violation in clip.violations:
            assert violation.rule_id in graph, clip.id
            assert violation.mandatory == graph[violation.rule_id].mandatory, clip.id
    assert {rid: rule.mandatory for rid, rule in graph.items()} == fixtures.RULE_MANDATORY


def test_the_synthetic_disclosure_minimum_is_marked_as_not_a_policy_value() -> None:
    values = _committed().synthetic_rule_values

    assert values.disclosure_min_visible_ms == 3000
    assert "not a policy threshold" in values.note


def test_the_special_cases_are_labelled_as_the_plan_asks() -> None:
    clips = {clip.id: clip for clip in _committed().clips}

    assert clips["silent-video"].audio is fixtures.AudioKind.NONE
    assert clips["silent-video"].phrases == []
    assert clips["corrupt-audio"].audio is fixtures.AudioKind.CORRUPT
    assert clips["unsupported-codec"].expected_refused
    assert clips["unsupported-codec"].video_codec == "prores"
    assert (clips["vertical-story"].width, clips["vertical-story"].height) == (720, 1280)
    assert clips["english-then-spanish"].languages == ["en", "en", "es", "es"]
    gap = clips["english-then-spanish"].expected_coverage[0]
    spanish = [p for p in clips["english-then-spanish"].phrases if p.language == "es"]
    assert (gap.start_ms, gap.end_ms) == (spanish[0].start_ms, spanish[-1].end_ms)
    assert (
        clips["short-disclosure"].violations[0].end_ms
        - (clips["short-disclosure"].violations[0].start_ms)
        < _committed().synthetic_rule_values.disclosure_min_visible_ms
    )
    low = next(o for o in clips["small-low-contrast-disclosure"].overlays if o.name == "disclosure")
    assert low.font_px == 12
    assert 1.4 <= low.contrast_ratio <= 1.6


def test_the_variable_rate_clip_lists_its_real_frame_times() -> None:
    clip = next(c for c in _committed().clips if c.id == "variable-frame-rate")

    assert clip.fps_kind is fixtures.FpsKind.VARIABLE
    assert clip.frame_timestamps_ms is not None
    gaps = {b - a for a, b in itertools.pairwise(clip.frame_timestamps_ms)}
    assert gaps == {100, 300}
    assert all(c.frame_timestamps_ms is None for c in _committed().clips if c.id != clip.id)


def test_word_times_split_each_phrase_and_are_marked_approximate() -> None:
    for clip in _committed().clips:
        for phrase in clip.phrases:
            assert phrase.word_times == "approximate"
            assert phrase.words[0].start_ms == phrase.start_ms
            assert phrase.words[-1].end_ms == phrase.end_ms
            for before, after in itertools.pairwise(phrase.words):
                assert before.end_ms == after.start_ms


def test_an_overlay_is_drawn_exactly_while_it_is_visible() -> None:
    # The 400 ms banned phrase: four frames, and ink inside its labelled box only then.
    clip = next(c for c in fixtures.cases() if c.id == "brief-forbidden-overlay")
    label = next(o for o in clip.overlays if o.name == "banned")
    all_frames = list(fixtures.frames(clip))
    # Measured with the font that draws it, so the test holds with or without DejaVu.
    x0, y0, x1, y1 = (round(v) for v in fixtures._overlay_box(clip, label))

    def box_bytes(index: int) -> bytes:
        row = clip.size[0] * 3
        return b"".join(
            all_frames[index][y * row + x0 * 3 : y * row + x1 * 3] for y in range(y0, y1)
        )

    first, last = label.start_ms // fixtures.FRAME_MS, label.end_ms // fixtures.FRAME_MS
    assert len(all_frames) == clip.duration_ms // fixtures.FRAME_MS
    assert last - first == 4
    assert box_bytes(first - 1) != box_bytes(first)
    assert box_bytes(first) == box_bytes(last - 1)
    assert box_bytes(last - 1) != box_bytes(last)


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"violations": [_violation(end_ms=10_001)]}, "ends after the clip"),
        ({"violations": [_violation(rule_id="REC-10")]}, "outside REC-01 to REC-09"),
        ({"violations": [_violation(start_ms=2000)]}, "end_ms must be after start_ms"),
        ({"duration_ms": 30_001}, "less than or equal to 30000"),
        ({"surprise": 1}, "Extra inputs are not permitted"),
        ({"audio": "none", "languages": ["en"], "phrases": [{}]}, "Field required"),
        ({"languages": ["en"]}, "languages must list"),
    ],
)
def test_a_label_that_breaks_the_rules_of_the_set_is_rejected(
    changes: dict[str, object], message: str
) -> None:
    with pytest.raises(ValidationError, match=message):
        fixtures.ClipLabel.model_validate(_clip_label(**changes))


def test_spoken_phrases_may_not_overlap_and_silent_clips_have_none() -> None:
    def phrase(name: str, start: int, end: int) -> dict[str, object]:
        word = {"text": "hi", "start_ms": start, "end_ms": end}
        return {
            "name": name, "text": "hi", "language": "en",
            "start_ms": start, "end_ms": end, "words": [word],
        }  # fmt: skip

    overlapping = [phrase("a", 0, 2000), phrase("b", 1500, 3000)]
    with pytest.raises(ValidationError, match="spoken phrases overlap"):
        fixtures.ClipLabel.model_validate(
            _clip_label(audio="present", languages=["en", "en"], phrases=overlapping)
        )
    with pytest.raises(ValidationError, match="no audio has no spoken phrases"):
        fixtures.ClipLabel.model_validate(
            _clip_label(audio="none", languages=["en"], phrases=[phrase("a", 0, 1000)])
        )


def test_a_phrase_that_does_not_fit_its_clip_stops_the_build() -> None:
    lengths = {clip.id: {p.name: 1000 for p in clip.phrases} for clip in fixtures.cases()}
    lengths["clean-15s"]["say-disc"] = 30_000

    with pytest.raises(ValidationError, match="an interval ends after the clip"):
        fixtures.build_labels(lengths)


def test_generation_names_the_missing_tools(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(shutil, "which", lambda _name: None)

    with pytest.raises(RuntimeError, match="missing tools: ffmpeg, ffprobe, espeak-ng"):
        fixtures.generate(tmp_path / "clips", tmp_path / "labels.json")


@pytest.mark.skipif(
    bool(fixtures.missing_tools()) or not fixtures.DEJAVU.exists(),
    reason="needs ffmpeg, ffprobe, espeak-ng and DejaVu Sans (docker/video-eval.Dockerfile)",
)
def test_generation_makes_every_clip_and_labels_that_validate(tmp_path: Path) -> None:
    labels = fixtures.generate(tmp_path / "clips", tmp_path / "labels.json")

    assert {p.name for p in (tmp_path / "clips").iterdir()} == {c.file for c in labels.clips}
    assert fixtures.LabelFile.model_validate_json((tmp_path / "labels.json").read_text("utf-8"))
