# The suggestion step's answer verifier and reuse key (one-click text validation, NRC-7).

import json
from collections.abc import Mapping
from uuid import uuid4

import pytest

from app.models import ValidationRun
from app.models.enums import Severity, ValidationInputKind
from app.schemas.common import MAX_CAPTION_CHARS
from app.schemas.validations import Finding, RuleResult, RuleResultValue, SourceReference
from app.services import text_suggestions
from app.services.text_suggestions import InvalidSuggestionError, _Field, reuse_key, verify

BRIEF = ValidationInputKind.BRIEF
CAPTION = ValidationInputKind.TEXT
CAPTION_TEXT = "Guaranteed relief. Join our study."


def _field(
    kind: ValidationInputKind = CAPTION,
    text: str = CAPTION_TEXT,
    failed: tuple[str, ...] = ("REC-04",),
    key: str | None = "k1",
) -> _Field:
    results = [
        RuleResult(rule_id=rule_id, rule_version=1, mandatory=True, result=RuleResultValue.FAIL)
        for rule_id in failed
    ]
    results.append(
        RuleResult(rule_id="REC-08", rule_version=1, mandatory=True, result=RuleResultValue.PASS)
    )
    findings = [
        Finding(
            rule_id=rule_id,
            rule_version=1,
            severity=Severity.CRITICAL,
            explanation="x",
            source=SourceReference(source_id="s", clause="c"),
            offending_excerpt="Guaranteed",
            needs_human_decision=False,
        )
        for rule_id in failed
    ]
    return _Field(kind, text, ValidationRun(id=uuid4(), reuse_key=key), results, findings)


def _answer(**item: object) -> str:
    base: dict[str, object] = {
        "input_kind": "text",
        "replacement": "Join our study.",
        "scope": "FLAGGED_PART",
        "rule_ids": ["REC-04"],
        "rationale": "Removed the promise.",
    }
    return json.dumps({"suggestions": [{**base, **item}]})


def test_a_valid_answer_is_accepted_even_in_a_code_fence() -> None:
    answer = verify(f"```json\n{_answer()}\n```", False, [_field()])

    (item,) = answer.suggestions
    assert (item.input_kind, item.replacement) == (CAPTION, "Join our study.")


def test_an_empty_answer_is_valid() -> None:
    assert verify('{"suggestions": []}', False, [_field()]).suggestions == []


@pytest.mark.parametrize(
    ("raw", "cut_off", "reason"),
    [
        (_answer(), True, "truncated"),
        ("not json", False, "malformed"),
        (_answer(extra="x"), False, "malformed"),
        (_answer(scope="SOME"), False, "malformed"),
        (_answer(input_kind="brief"), False, "wrong fields"),
        (_answer(rule_ids=["REC-04", "FAKE-01"]), False, "rule not failed"),
        (_answer(rule_ids=["REC-08"]), False, "rule not failed"),
        (_answer(replacement=f"  {CAPTION_TEXT} "), False, "unchanged"),
        (_answer(replacement="x" * (MAX_CAPTION_CHARS + 1)), False, "too long"),
    ],
)
def test_an_invalid_answer_is_rejected(raw: str, cut_off: bool, reason: str) -> None:
    with pytest.raises(InvalidSuggestionError, match=reason):
        verify(raw, cut_off, [_field()])


def test_a_replacement_at_the_field_limit_is_accepted() -> None:
    answer = verify(_answer(replacement="x" * MAX_CAPTION_CHARS), False, [_field()])

    assert len(answer.suggestions[0].replacement) == MAX_CAPTION_CHARS


def _variants(*overrides: Mapping[str, object]) -> str:
    # One answer with a variant per override, all for the caption (decided 3 Dec: up to three).
    base: dict[str, object] = {
        "input_kind": "text",
        "replacement": "Join our study.",
        "scope": "FLAGGED_PART",
        "rule_ids": ["REC-04"],
        "rationale": "Removed the promise.",
    }
    return json.dumps({"suggestions": [{**base, **item} for item in overrides]})


def test_up_to_three_variants_for_one_field_are_accepted() -> None:
    answer = verify(
        _variants(
            {"replacement": "First variant."},
            {"replacement": "Whole new text.", "scope": "WHOLE_FIELD"},
            {"replacement": "Third variant."},
        ),
        False,
        [_field()],
    )

    assert len(answer.suggestions) == 3


def test_a_fourth_variant_for_one_field_is_rejected() -> None:
    with pytest.raises(InvalidSuggestionError, match="too many"):
        verify(_variants(*[{"replacement": f"Variant {n}."} for n in range(4)]), False, [_field()])


def test_variants_for_one_field_must_differ_from_each_other() -> None:
    with pytest.raises(InvalidSuggestionError, match="duplicate"):
        verify(
            _variants({"replacement": "Same text."}, {"replacement": "Same text."}),
            False,
            [_field()],
        )


def test_each_variant_is_checked_on_its_own() -> None:
    # The first variant is fine; the second names a rule that did not fail, so the answer is out.
    with pytest.raises(InvalidSuggestionError, match="rule not failed"):
        verify(_variants({}, {"replacement": "Other.", "rule_ids": ["REC-08"]}), False, [_field()])


def test_a_variant_must_name_at_least_one_failed_rule() -> None:
    # The answer schema requires at least one rule per variant, so an empty list is malformed.
    with pytest.raises(InvalidSuggestionError, match="malformed"):
        verify(_variants({"rule_ids": []}), False, [_field()])


def test_variants_fixing_more_flagged_rules_come_first() -> None:
    # Ideally a variant fixes every flagged rule; the ones that fix more come first, and the model's
    # order is kept among equals.
    answer = verify(
        _variants(
            {"replacement": "Fixes one.", "rule_ids": ["REC-04"]},
            {"replacement": "Fixes both.", "rule_ids": ["REC-04", "REC-05"]},
            {"replacement": "Fixes the other.", "rule_ids": ["REC-05"]},
        ),
        False,
        [_field(failed=("REC-04", "REC-05"))],
    )

    assert [item.replacement for item in answer.suggestions] == [
        "Fixes both.",
        "Fixes one.",
        "Fixes the other.",
    ]


def test_the_prompt_asks_for_up_to_three_variants() -> None:
    prompt = text_suggestions.SYSTEM_PROMPT.lower()

    assert "up to three" in prompt
    assert "at most one suggestion per field" not in prompt


def test_the_prompt_version_changes_with_the_variants() -> None:
    # A stored one-variant answer must not be reused for the new prompt.
    one_variant_prompt: str = "suggest-prompt-v1"

    assert one_variant_prompt != text_suggestions.PROMPT_VERSION


def test_the_reuse_key_changes_with_every_input() -> None:
    fields = [_field(BRIEF, key="b1"), _field(CAPTION, key="c1")]
    base = reuse_key(fields, "model-a")

    assert base is not None
    assert reuse_key(fields, "model-a") == base
    assert reuse_key([_field(BRIEF, key="b2"), fields[1]], "model-a") != base
    assert reuse_key([fields[0], _field(CAPTION, key="c2")], "model-a") != base
    assert reuse_key(fields[:1], "model-a") != base
    assert reuse_key(fields, "model-b") != base


def test_the_reuse_key_changes_with_the_prompt_version(monkeypatch: pytest.MonkeyPatch) -> None:
    fields = [_field()]
    base = reuse_key(fields, "model-a")

    monkeypatch.setattr(text_suggestions, "PROMPT_VERSION", "suggest-prompt-other")

    assert reuse_key(fields, "model-a") != base


def test_no_reuse_key_when_a_run_has_none() -> None:
    assert reuse_key([_field(BRIEF, key="b1"), _field(CAPTION, key=None)], "model-a") is None


def test_every_field_has_a_role_and_a_length_limit() -> None:
    assert set(text_suggestions.ROLES) == set(text_suggestions.MAX_CHARS)
