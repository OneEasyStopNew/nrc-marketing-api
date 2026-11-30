# The synthetic image set for the NRC-8 evaluation (scripts.image_eval_fixtures): labels that
# match the committed files, boxes that match the pixels, and the rotation of boxes.

import json
from pathlib import Path

import pytest
from PIL import Image, ImageStat
from pydantic import ValidationError

from scripts import image_eval_fixtures as fixtures
from scripts.import_policy_graph import load_synthetic_graph

MIN_INK_CONTRAST = 20


def _label(**changes: object) -> dict[str, object]:
    word = {"text": "Hi", "box": [1, 1, 20, 20]}
    base: dict[str, object] = {
        "id": "x",
        "file": "x.png",
        "width": 100,
        "height": 50,
        "expect_fail": [],
        "lines": [{"text": "Hi", "box": [1, 1, 20, 20], "words": [word]}],
        "why": "w",
    }
    return {**base, **changes}


def test_the_committed_files_are_what_the_generator_makes() -> None:
    labels, images = fixtures.build()

    committed = fixtures.LabelFile.model_validate_json(
        fixtures.LABELS_FILE.read_text(encoding="utf-8")
    )
    assert committed == labels
    for image_label in labels.images:
        with Image.open(fixtures.DATA_DIR / image_label.file) as on_disk:
            assert on_disk.size == (image_label.width, image_label.height)
        assert images[image_label.file].size == (image_label.width, image_label.height)
    assert len(labels.images) >= 24


def test_every_label_names_a_rule_of_the_synthetic_graph() -> None:
    graph_rules = {rule.rule_id for rule in load_synthetic_graph().rules}

    assert set(fixtures.KNOWN_RULES) <= graph_rules


def test_the_set_covers_every_rule_and_every_kind_of_difficulty() -> None:
    labels, _ = fixtures.build()

    broken = {rule for image in labels.images for rule in image.expect_fail}
    features = {feature for image in labels.images for feature in image.features}
    assert broken == set(fixtures.KNOWN_RULES)
    assert {"imagery", "tiny-text", "low-contrast", "small-text", "wide", "tall"} <= features
    assert {"rotated-90", "rotated-8", "payment-emphasis"} <= features
    assert any(not image.expect_fail and not image.allow_fail for image in labels.images)
    ratios = {round(image.width / image.height, 2) for image in labels.images}
    assert max(ratios) > 3
    assert min(ratios) < 0.6


def test_every_word_box_encloses_ink() -> None:
    # A box that missed its word would score every OCR engine as wrong.
    labels, images = fixtures.build()

    for image_label in labels.images:
        grey = images[image_label.file].convert("L")
        for line in image_label.lines:
            for word in line.words:
                x0, y0, x1, y1 = (round(value) for value in word.box)
                crop = grey.crop((x0, y0, x1, y1))
                darkest, lightest = ImageStat.Stat(crop).extrema[0]
                assert lightest - darkest > MIN_INK_CONTRAST, (image_label.id, word.text)


@pytest.mark.parametrize("degrees", [90, 8, 180])
def test_a_rotated_canvas_moves_its_boxes_with_the_pixels(degrees: int) -> None:
    # Draw one dark rectangle, rotate, and find where the dark pixels went.
    canvas = fixtures.Canvas(400, 200)
    canvas.draw.rectangle((50, 40, 200, 80), fill=(0, 0, 0))
    canvas.lines.append(fixtures._Line("box", [("box", (50.0, 40.0, 201.0, 81.0))]))

    turned = canvas.rotated(degrees)

    ink = turned.image.convert("L").point(lambda v: 255 if v < 128 else 0)
    found = ink.getbbox()
    assert found is not None
    expected = turned.lines[0].words[0][1]
    tolerance = 3
    for got, want in zip(found, expected, strict=True):
        assert abs(got - want) <= tolerance
    assert turned.lines[0].box == expected


def test_a_quarter_turn_swaps_the_image_size() -> None:
    labels, _ = fixtures.build()

    turned = next(image for image in labels.images if image.id == "rotated-90-clean")
    assert (turned.width, turned.height) == (628, 1200)


def test_a_box_outside_the_image_is_refused() -> None:
    line = {"text": "Hi", "box": [1, 1, 200, 20], "words": [{"text": "Hi", "box": [1, 1, 20, 20]}]}

    with pytest.raises(ValidationError, match="a box lies outside the image"):
        fixtures.ImageLabel.model_validate(_label(lines=[line]))


def test_a_rule_outside_the_synthetic_graph_is_refused() -> None:
    with pytest.raises(ValidationError, match="labels name rules outside REC-01 to REC-09"):
        fixtures.ImageLabel.model_validate(_label(expect_fail=["REC-10"]))


def test_a_rule_cannot_be_both_expected_and_allowed() -> None:
    with pytest.raises(ValidationError, match="a rule is both expect_fail and allow_fail"):
        fixtures.ImageLabel.model_validate(_label(expect_fail=["REC-01"], allow_fail=["REC-01"]))


def test_duplicate_image_ids_are_refused() -> None:
    label = _label()

    with pytest.raises(ValidationError, match="image ids must be unique"):
        fixtures.LabelFile.model_validate(
            {"_note": "n", "rules": ["REC-01"], "study_facts": "f", "images": [label, label]}
        )


def test_writing_twice_gives_the_same_labels(tmp_path: Path) -> None:
    fixtures.write(tmp_path)
    first = (tmp_path / "labels.json").read_text(encoding="utf-8")
    fixtures.write(tmp_path)

    assert (tmp_path / "labels.json").read_text(encoding="utf-8") == first
    assert json.loads(first)["images"]
