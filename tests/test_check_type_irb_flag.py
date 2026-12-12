"""`irb_flag` rules (NRC-4, rule IRB-01): the check type exists and rule editors accept it.

Pure tests: no database. The column is a VARCHAR(32) (`enum_column`, native_enum=False, no CHECK
constraint in the policy_graph migration), so a new value needs no migration.
"""

from sqlalchemy import Enum

from app.models.enums import CheckType
from app.models.policy_graph import PolicyRuleRecord
from app.schemas.policy_admin import RuleCreate, RuleUpdate


def test_irb_flag_is_a_check_type() -> None:
    assert CheckType("irb_flag") is CheckType.IRB_FLAG


def test_the_rule_editor_accepts_a_non_mandatory_irb_flag_rule() -> None:
    body = RuleCreate.model_validate(
        {
            "rule_id": "IRB-01",
            "title": "Medication, lab or sponsor named: IRB review",
            "requirement": "Flag a post that names a medication, a pharma lab or the sponsor.",
            "gate": "policy",
            "severity": "minor",
            "mandatory": False,
            "check_type": "irb_flag",
            "text": "Flag a post that names a medication, a pharma lab or the sponsor.",
        }
    )
    assert body.check_type is CheckType.IRB_FLAG
    assert RuleUpdate.model_validate({"check_type": "irb_flag"}).check_type is CheckType.IRB_FLAG


def test_every_check_type_fits_the_column() -> None:
    column_type = PolicyRuleRecord.__table__.c.check_type.type
    assert isinstance(column_type, Enum)
    assert column_type.length is not None
    assert all(len(member.value) <= column_type.length for member in CheckType)
