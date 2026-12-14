"""The text an ad shows, checked again when the ad is created (NRC-53).

The ad is the published Page post, so its copy is the approved caption and headline. Approval
already needs a passing validation, but nothing in the code checked Meta's personal attributes
rule (bundle rule CH-01, NRC control CTRL-02) for paid use, and a bundle may not apply REC-06 to
every input. This is a floor, not the compliance review: patterns catch the clear cases, never
paraphrases. It refuses only what is certain enough to refuse:

- Copy that asks or asserts the viewer's health condition ("Do you have diabetes?", "Are you
  struggling with ...", "your high blood pressure").
- Payment emphasis (REC-06: an amount or "get paid"), by the same pattern validation uses, on the
  same canonical form of the text (canonical_text.py), so both agree.

Copy that merely describes who the study is for in the third person ("Adults with high blood
pressure can join") is not refused: that wording is the study's own approved text. Whether to
refuse it for paid use is a product decision (open with Vishnu, see docs/ads.md).
English only: Spanish copy needs an approved Spanish bundle first (decisions 23 Nov).
"""

import re
from collections.abc import Mapping
from functools import lru_cache
from typing import Final

from app.core.errors import AdNotAllowedError
from app.models.enums import AdCopyRule, AdRefusalReason
from app.services.canonical_text import canonicalise
from app.services.rules import PAYMENT_CHECK

# Policy bundle rule behind the personal-attribute refusal.
PERSONAL_ATTRIBUTE_RULE: Final = "CH-01"
_MESSAGES: Final[Mapping[AdCopyRule, str]] = {
    AdCopyRule.AD_COPY_PERSONAL_ATTRIBUTE: (
        "The ad's {field} asks or states that the viewer has a health condition, which Meta's "
        "personal attributes policy does not allow. Describe who the study is for instead."
    ),
    AdCopyRule.AD_COPY_PAYMENT_EMPHASIS: (
        "The ad's {field} emphasises payment for taking part. Change the post before it runs "
        "as an ad."
    ),
}
_EXPLANATIONS: Final[Mapping[AdCopyRule, str]] = {
    AdCopyRule.AD_COPY_PERSONAL_ATTRIBUTE: "Asks or states the viewer's health condition.",
    AdCopyRule.AD_COPY_PAYMENT_EMPHASIS: PAYMENT_CHECK.explanation,
}

# Every pattern is linear (no nested quantifiers) and the caption is capped at 2,200 characters.
# re.ASCII keeps \b and \s to ASCII, as in rules.py.
_FLAGS: Final = re.IGNORECASE | re.ASCII
# Wording that is about a health condition whatever the study: no condition term needed.
_ALWAYS_HEALTH: Final = re.compile(
    r"\b(?:are|have) you (?:been )?(?:diagnosed with|suffering from|struggling with|living with)\b"
    r"|\byou (?:suffer from|have been diagnosed with|were diagnosed with|are diagnosed with)\b"
    r"|\byour (?:diagnosis|condition)\b",
    _FLAGS,
)
# Lead-ins that turn the study's own condition into a claim about the viewer.
_SECOND_PERSON: Final = (
    r"\b(?:do|did) you (?:have|suffer from|struggle with)\s+(?:(?:a|an|the|any|your)\s+)?",
    r"\byour\s+",
)


@lru_cache(maxsize=256)
def _condition_patterns(condition: str | None) -> tuple[re.Pattern[str], ...]:
    # Built once per condition: a study's condition does not change between its ads.
    # The condition is canonicalised like the copy, so the two compare in the same form.
    words = canonicalise(condition or "").text.split()
    if not words:
        return ()
    term = r"\s+".join(re.escape(word) for word in words)
    # (?!\w), not \b: a condition may end in a symbol ("Type 2 diabetes (T2D)"), where \b fails.
    return tuple(re.compile(rf"{lead}{term}(?!\w)", _FLAGS) for lead in _SECOND_PERSON)


def _refuse(rule: AdCopyRule, field: str, excerpt: str, policy_rule: str) -> AdNotAllowedError:
    return AdNotAllowedError(
        _MESSAGES[rule].format(field=field),
        details={
            "reason": AdRefusalReason.AD_COPY_NOT_ALLOWED,
            "rule": rule,
            "evidence": {
                "field": field,
                "excerpt": excerpt,
                "explanation": _EXPLANATIONS[rule],
                "policy_rule": policy_rule,
            },
        },
    )


def check_ad_copy(
    *,
    caption: str | None,
    headline: str | None,
    image_text: str | None,
    condition: str | None,
) -> None:
    """Refuse the first copy that asks the viewer's condition or emphasises payment.

    Args:
        caption: the post's caption (the ad's primary text).
        headline: the link headline under the image.
        image_text: the words rendered inside the image (a viewer reads them as part of the ad).
        condition: the study's approved condition (facts.condition), which "Do you have <it>"
            and "your <it>" are checked against.

    Raises:
        AdNotAllowedError: details.reason AD_COPY_NOT_ALLOWED, details.rule and details.evidence
            (field, excerpt, explanation, policy_rule).
    """
    health = [_ALWAYS_HEALTH, *_condition_patterns(condition)]
    # Matched on the canonical form, the same one validation uses; the excerpt shown to the
    # reviewer is the original text behind the match.
    fields = tuple(
        (name, canonicalise(text))
        for name, text in (("caption", caption), ("headline", headline), ("image_text", image_text))
        if text
    )
    # Personal attributes first, across every field: it is the rule the audience check exists for.
    for field, canonical in fields:
        for pattern in health:
            if match := pattern.search(canonical.text):
                raise _refuse(
                    AdCopyRule.AD_COPY_PERSONAL_ATTRIBUTE,
                    field,
                    canonical.source(match.start(), match.end()),
                    PERSONAL_ATTRIBUTE_RULE,
                )
    for field, canonical in fields:
        if match := PAYMENT_CHECK.pattern.search(canonical.text):
            raise _refuse(
                AdCopyRule.AD_COPY_PAYMENT_EMPHASIS,
                field,
                canonical.source(match.start(), match.end()),
                PAYMENT_CHECK.rule_id,
            )
