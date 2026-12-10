"""NRC-53 ad-time copy check: personal attributes (CH-01) and payment emphasis (REC-06)."""

from typing import Any

import pytest

from app.core.errors import AdNotAllowedError
from app.models.enums import AdCopyRule, AdRefusalReason
from app.services.ad_copy import _EXPLANATIONS, _MESSAGES, check_ad_copy

CONDITION = "high blood pressure"
PERSONAL = "personal attributes policy"
PAYMENT = "emphasises payment"
# Built from code points: written out, they are invisible in a diff and ruff flags them (RUF001).
NBSP = chr(0x00A0)
EM_SPACE = chr(0x2003)


def _evidence(
    rule: AdCopyRule, *, caption: str | None = None, headline: str | None = None, match: str
) -> dict[str, Any]:
    """The refusal's evidence, after checking it is this rule and the copy reason."""
    with pytest.raises(AdNotAllowedError, match=match) as refused:
        check_ad_copy(caption=caption, headline=headline, condition=CONDITION)
    details = refused.value.details
    assert details is not None
    assert details["reason"] == AdRefusalReason.AD_COPY_NOT_ALLOWED
    assert details["rule"] == rule
    evidence = details["evidence"]
    assert isinstance(evidence, dict)
    return evidence


def _passes(caption: str | None = None, headline: str | None = None, **kw: Any) -> None:
    check_ad_copy(caption=caption, headline=headline, condition=kw.get("condition", CONDITION))


# ---- Personal attributes (CH-01)


@pytest.mark.parametrize(
    ("caption", "excerpt"),
    [
        (
            "Do you have high blood pressure? Join a research study.",
            "Do you have high blood pressure",
        ),
        # The excerpt is the text with its whitespace collapsed to single spaces.
        ("do you have a high  blood pressure?", "do you have a high blood pressure"),
        ("Join today. Your high blood pressure may qualify you.", "Your high blood pressure"),
        ("Are you struggling with depression?", "Are you struggling with"),
        ("Have you been diagnosed with asthma?", "Have you been diagnosed with"),
        ("If you suffer from migraines, call us.", "you suffer from"),
        ("Tell us about your diagnosis.", "your diagnosis"),
    ],
)
def test_copy_that_asks_or_states_the_viewers_condition_is_refused(
    caption: str, excerpt: str
) -> None:
    evidence = _evidence(AdCopyRule.AD_COPY_PERSONAL_ATTRIBUTE, caption=caption, match=PERSONAL)

    assert evidence == {
        "field": "caption",
        "excerpt": excerpt,
        "explanation": "Asks or states the viewer's health condition.",
        "policy_rule": "CH-01",
    }


@pytest.mark.parametrize(
    "caption",
    [
        "Do you  have high blood pressure?",
        "Do you\nhave high blood pressure?",
        "Do\tyou have high blood pressure?",
        f"Do you{NBSP}have high blood pressure?",
        f"Do you have{EM_SPACE}high blood pressure?",
        "Are you\r\nstruggling with depression?",
        f"Have you been{NBSP}diagnosed with asthma?",
        f"Your{NBSP}high blood pressure may qualify.",
    ],
    ids=[
        "two spaces",
        "newline",
        "tab",
        "nbsp",
        "em space",
        "crlf",
        "nbsp in been",
        "nbsp in your",
    ],
)
def test_any_whitespace_between_the_words_still_matches(caption: str) -> None:
    _evidence(AdCopyRule.AD_COPY_PERSONAL_ATTRIBUTE, caption=caption, match=PERSONAL)


def test_payment_emphasis_is_found_across_a_line_break() -> None:
    evidence = _evidence(
        AdCopyRule.AD_COPY_PAYMENT_EMPHASIS, caption="Join today and get\npaid", match=PAYMENT
    )

    assert evidence["excerpt"] == "get paid"


@pytest.mark.parametrize(
    ("condition", "caption"),
    [
        ("Type 2 diabetes (T2D)", "Do you have Type 2 diabetes (T2D)?"),
        ("Type 2 diabetes (T2D)", "Your type 2 diabetes (T2D) may qualify."),
        ("Hepatitis C+", "Do you have hepatitis C+ ?"),
    ],
)
def test_a_condition_that_ends_in_a_symbol_is_still_matched(condition: str, caption: str) -> None:
    with pytest.raises(AdNotAllowedError, match=PERSONAL):
        check_ad_copy(caption=caption, headline=None, condition=condition)


def test_a_condition_ending_in_a_symbol_does_not_match_inside_a_longer_word() -> None:
    check_ad_copy(
        caption="Do you have type 2 diabetes (T2D)s of data?",
        headline=None,
        condition="Type 2 diabetes (T2D)",
    )


def test_the_headline_is_checked_and_named() -> None:
    evidence = _evidence(
        AdCopyRule.AD_COPY_PERSONAL_ATTRIBUTE,
        caption="Join a research study.",
        headline="Do you have high blood pressure?",
        match=PERSONAL,
    )

    assert evidence["field"] == "headline"


@pytest.mark.parametrize(
    "caption",
    [
        # The study's own approved wording: the third person describes who it is for.
        "Adults with high blood pressure can join this research study.",
        "This research study is for people aged 18 to 75 who have high blood pressure.",
        # A lead-in without a condition is not a claim about one.
        "Do you have time to join a research study?",
        "Do you have questions? Call us.",
        "Your time matters. Taking part is voluntary.",
        "Are you free on Saturday?",
    ],
)
def test_approved_third_person_wording_and_ordinary_questions_pass(caption: str) -> None:
    _passes(caption=caption)


def test_two_approved_sentences_are_each_fine_on_their_own_and_joined() -> None:
    first = "Adults with high blood pressure can join this research study."
    second = "Taking part is voluntary and you can leave at any time."

    _passes(caption=first)
    _passes(caption=second)
    _passes(caption=f"{first} {second}")


@pytest.mark.parametrize(
    "caption",
    [
        "Do you have high blood pressureful news? Join us.",
        "Redo you have high blood pressure notes",
        "Your high blood pressures study",
        "Are you suffering fromage",
    ],
    ids=["term in a longer word", "lead-in in a longer word", "plural", "lead-in prefix"],
)
def test_a_phrase_inside_a_longer_word_does_not_match(caption: str) -> None:
    _passes(caption=caption)


def test_without_a_known_condition_only_the_condition_free_wording_is_refused() -> None:
    _passes(caption="Your high blood pressure may qualify.", condition=None)
    with pytest.raises(AdNotAllowedError, match=PERSONAL):
        check_ad_copy(caption="Are you struggling with it?", headline=None, condition=None)


def test_a_phrase_at_the_end_of_a_full_length_caption_is_found() -> None:
    caption = ("Join a research study. " * 95)[: 2200 - len("Do you have high blood pressure")]
    caption += "Do you have high blood pressure"
    assert len(caption) == 2200

    _evidence(AdCopyRule.AD_COPY_PERSONAL_ATTRIBUTE, caption=caption, match=PERSONAL)


# ---- Payment emphasis (REC-06, the same pattern validation uses)


@pytest.mark.parametrize(
    ("caption", "excerpt"),
    [
        ("Earn $500 for taking part.", "$500"),
        ("Get $ 1,200 per visit", "$ 1,200"),
        ("Join today and get paid", "get paid"),
        ("Earn paid time off?", "Earn paid"),
    ],
)
def test_payment_emphasis_is_refused_with_the_policy_rule(caption: str, excerpt: str) -> None:
    evidence = _evidence(AdCopyRule.AD_COPY_PAYMENT_EMPHASIS, caption=caption, match=PAYMENT)

    assert evidence["excerpt"] == excerpt
    assert evidence["policy_rule"] == "REC-06"
    assert evidence["field"] == "caption"


@pytest.mark.parametrize(
    "caption",
    [
        "Compensation for your time and travel is provided.",
        "Participants may receive compensation. Ask the study team for details.",
        "The study costs $ nothing to join",
        "Do not forget paid parking is not provided",
    ],
)
def test_approved_compensation_wording_without_emphasis_passes(caption: str) -> None:
    _passes(caption=caption)


def test_payment_in_the_headline_is_refused_and_named() -> None:
    evidence = _evidence(
        AdCopyRule.AD_COPY_PAYMENT_EMPHASIS,
        caption="Join a research study.",
        headline="Earn $50 a visit",
        match=PAYMENT,
    )

    assert evidence["field"] == "headline"


# ---- Order, empties, bookkeeping


def test_a_personal_attribute_in_the_headline_is_reported_before_payment_in_the_caption() -> None:
    evidence = _evidence(
        AdCopyRule.AD_COPY_PERSONAL_ATTRIBUTE,
        caption="Earn $500 for taking part.",
        headline="Do you have high blood pressure?",
        match=PERSONAL,
    )

    assert evidence["field"] == "headline"


@pytest.mark.parametrize(("caption", "headline"), [(None, None), ("", ""), (None, "Join us")])
def test_missing_or_empty_copy_passes(caption: str | None, headline: str | None) -> None:
    _passes(caption=caption, headline=headline)


@pytest.mark.parametrize("rule", list(AdCopyRule))
def test_every_copy_rule_has_a_message_and_an_explanation(rule: AdCopyRule) -> None:
    assert _MESSAGES[rule].format(field="caption").strip()
    assert _EXPLANATIONS[rule].strip()
