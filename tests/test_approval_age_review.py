# An age range inside the approved one is left to the reviewer: the approval gate makes it a
# required adjudication, not a blocker (app.services.approval_gate). No database, no network.

from datetime import UTC, datetime
from uuid import uuid4

from app.models.enums import Outcome, ValidationInputKind
from app.schemas.policies import PolicyBundleRead, PolicyRule
from app.schemas.tenancy import StudyFacts
from app.schemas.validations import RuleResultValue
from app.services import approval_gate, rules
from scripts.seed_demo import DEMO_POLICY_NAME, DEMO_POLICY_RULES, SYNTHETIC_FACTS

TEXT = ValidationInputKind.TEXT
DISCLOSURE = "This is a research study. Taking part is voluntary."
FACTS = StudyFacts.model_validate(SYNTHETIC_FACTS)


def _stored(text: str) -> approval_gate.StoredRun:
    policy = PolicyBundleRead(
        policy_bundle_id=uuid4(),
        version=1,
        name=DEMO_POLICY_NAME,
        source_ref="synthetic:test",
        is_synthetic=True,
        approved_by="synthetic-fixture",
        approved_at=datetime(2026, 11, 1, tzinfo=UTC),
        rules=[PolicyRule.model_validate(rule) for rule in DEMO_POLICY_RULES],
    )
    evaluation = rules.evaluate_text(TEXT, text, policy, FACTS)
    return approval_gate.StoredRun(
        id=uuid4(),
        input_kind=TEXT,
        outcome=evaluation.outcome,
        input_hash="h",
        policy_bundle_id=policy.policy_bundle_id,
        policy_bundle_version=policy.version,
        rule_results=tuple(evaluation.rule_results),
        coverage_gaps=tuple(evaluation.coverage_gaps),
    )


def test_a_narrower_age_range_is_a_reviewer_adjudication_not_a_blocker() -> None:
    run = _stored(f"Adults aged 20 to 50 may join. {DISCLOSURE}")

    gate = approval_gate._result_gate(run)
    blockers, items = gate.blockers, gate.adjudications_required

    assert run.outcome is Outcome.NEEDS_REVIEW
    assert not [b for b in blockers if b.code.name == "VALIDATION_FAILED"]
    assert [(i.rule_id, i.result, i.mandatory) for i in items] == [
        ("REC-08", RuleResultValue.NEEDS_REVIEW, True)
    ]


def test_an_age_range_outside_the_approved_one_blocks_and_cannot_be_adjudicated() -> None:
    run = _stored(f"Adults aged 16 to 80 may join. {DISCLOSURE}")

    gate = approval_gate._result_gate(run)
    blockers, items = gate.blockers, gate.adjudications_required

    assert [b.code.name for b in blockers] == ["VALIDATION_FAILED"]
    assert items == []
