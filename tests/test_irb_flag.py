# The IRB flag detector (NRC-67): pure, no database. A flag is a notice beside the outcome.

import pytest

from app.schemas.tenancy import StudyFacts
from app.schemas.validations import IrbFlag, IrbReason, IrbTermSource
from app.services import irb_flag
from scripts.seed_demo import SYNTHETIC_FACTS

BASE = StudyFacts.model_validate(SYNTHETIC_FACTS)
# Labelled synthetic names: not real products or companies.
RULE = irb_flag.IrbRule(
    rule_id="IRB-01", rule_version=1, phrases=("Examplomab", "Zorvelex", "Acme Pharma")
)


def _facts(**changes: object) -> StudyFacts:
    return StudyFacts.model_validate({**SYNTHETIC_FACTS, **changes})


def test_a_caption_with_no_name_has_no_flag() -> None:
    flag = irb_flag.detect("Join a research study about migraine.", BASE, [RULE])
    assert flag == IrbFlag(needed=False, reasons=[], terms=[])


def test_a_bundle_phrase_flags_the_post_with_the_word_and_its_place() -> None:
    text = "Try Zorvelex today."
    flag = irb_flag.detect(text, BASE, [RULE])
    assert flag.needed
    assert flag.reasons == [IrbReason.TERM_FOUND]
    [term] = flag.terms
    assert (term.text, term.span.start, term.span.end) == ("Zorvelex", 4, 12)
    assert (term.source, term.rule_id, term.rule_version) == (
        IrbTermSource.BUNDLE_RULE,
        "IRB-01",
        1,
    )


def test_matching_ignores_case_and_whitespace_runs_and_whole_words_only() -> None:
    assert irb_flag.detect("ZORVELEX works.", BASE, [RULE]).needed
    assert irb_flag.detect("acme   pharma sponsors this.", BASE, [RULE]).needed
    assert not irb_flag.detect("Zorvelexa is another word.", BASE, [RULE]).needed


def test_matching_ignores_accents_but_keeps_the_writers_text_and_ene_distinct() -> None:
    # The bundle says terms match accent-insensitively (NRC-4); n and ene stay different letters.
    rule = irb_flag.IrbRule(rule_id="IRB-01", rule_version=1, phrases=("Zorvélex", "Año Pharma"))
    text = "Pruebe ZORVELEX hoy."
    [term] = irb_flag.detect(text, BASE, [rule]).terms
    assert (term.text, term.span.start, term.span.end) == ("ZORVELEX", 7, 15)
    accented = irb_flag.detect("Pruebe Zorvélex hoy.", BASE, [rule]).terms
    assert [t.text for t in accented] == ["Zorvélex"]
    assert not irb_flag.detect("Ano Pharma patrocina.", BASE, [rule]).needed
    assert irb_flag.detect("Año Pharma patrocina.", BASE, [rule]).needed


def test_the_studys_sponsor_and_own_terms_flag_without_any_rule() -> None:
    facts = _facts(sponsor="Globex Therapeutics", irb_terms=["GX-101"])
    sponsor = irb_flag.detect("Funded by Globex Therapeutics.", facts, [])
    assert [(t.text, t.source) for t in sponsor.terms] == [
        ("Globex Therapeutics", IrbTermSource.STUDY_SPONSOR)
    ]
    own = irb_flag.detect("Testing gx-101 in adults.", facts, [])
    assert [(t.text, t.source) for t in own.terms] == [("gx-101", IrbTermSource.STUDY_TERM)]
    assert sponsor.terms[0].rule_id is None


def test_another_study_with_no_such_name_is_clean() -> None:
    assert not irb_flag.detect("Funded by Globex Therapeutics.", BASE, []).needed


def test_the_every_post_setting_flags_a_post_with_no_name() -> None:
    flag = irb_flag.detect("Join a research study.", _facts(irb_review_every_post=True), [])
    assert flag.needed
    assert flag.reasons == [IrbReason.STUDY_SETTING]
    assert flag.terms == []


def test_a_name_and_the_setting_give_both_reasons_in_a_fixed_order() -> None:
    facts = _facts(irb_review_every_post=True)
    flag = irb_flag.detect("Zorvelex.", facts, [RULE])
    assert flag.reasons == [IrbReason.STUDY_SETTING, IrbReason.TERM_FOUND]


def test_a_repeated_word_is_listed_at_each_place_in_text_order() -> None:
    flag = irb_flag.detect("Zorvelex or zorvelex.", BASE, [RULE])
    assert [t.span.start for t in flag.terms] == [0, 12]


def test_a_blank_sponsor_or_term_never_matches_everything() -> None:
    facts = _facts(sponsor="  ", irb_terms=["", " "])
    assert not irb_flag.detect("Any caption at all.", facts, []).needed


def test_every_post_setting_defaults_to_off_for_older_snapshots() -> None:
    older = {k: v for k, v in SYNTHETIC_FACTS.items() if k not in {"sponsor", "irb_terms"}}
    facts = StudyFacts.model_validate(older)
    assert facts.irb_review_every_post is False
    assert facts.sponsor is None
    assert facts.irb_terms == []


@pytest.mark.parametrize("text", ["", "   "])
def test_empty_text_only_flags_through_the_setting(text: str) -> None:
    assert not irb_flag.detect(text, BASE, [RULE]).needed
    assert irb_flag.detect(text, _facts(irb_review_every_post=True), [RULE]).needed


@pytest.mark.parametrize(
    "stored", ["Globex Therapeutics, Inc.", "Globex Therapeutics Ltd", "Globex Therapeutics"]
)
def test_a_sponsor_stored_with_a_legal_suffix_matches_the_short_name_in_a_post(stored: str) -> None:
    facts = _facts(sponsor=stored)

    flag = irb_flag.detect("Globex Therapeutics invites adults to a study.", facts, [])

    assert [(t.text, t.source) for t in flag.terms] == [
        ("Globex Therapeutics", IrbTermSource.STUDY_SPONSOR)
    ]


def test_the_full_sponsor_name_wins_over_the_short_one_at_the_same_place() -> None:
    facts = _facts(sponsor="Globex Therapeutics, Inc.")

    flag = irb_flag.detect("Funded by Globex Therapeutics, Inc. today.", facts, [])

    assert [t.text for t in flag.terms] == ["Globex Therapeutics, Inc."]


def test_a_sponsor_that_is_only_a_suffix_word_is_not_shortened_to_nothing() -> None:
    assert irb_flag._sponsor_names("Inc") == ["Inc"]
