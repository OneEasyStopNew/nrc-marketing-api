"""The IRB flag rules of the active policy bundle that apply to one validation (NRC-67).

An irb_flag rule only raises the "Needs IRB" flag; it is read straight from the bundle, not
through retrieval (which keeps the best matches and could drop it), and it is never a rule
result. One narrow query per run: only the bundle's approved irb_flag rules.
"""

from uuid import UUID

from sqlalchemy import and_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import PolicyNode, PolicyRuleRecord
from app.models.enums import Applicability, CheckType
from app.schemas.policies import PolicyBundleRead
from app.schemas.tenancy import StudyFacts
from app.services.irb_flag import IrbRule
from app.services.policy_context.applicability import Conditions, evaluate
from app.services.policy_context.manifest import ContextScope


async def applicable_irb_rules(
    db: AsyncSession,
    tenant_id: UUID,
    policy: PolicyBundleRead,
    scope: ContextScope,
    study_id: UUID,
    facts: StudyFacts,
) -> list[IrbRule]:
    """The bundle's approved irb_flag rules whose conditions fit this study, kind and language.

    A condition the request can't answer (unresolved) keeps the rule: a flag errs on the side of
    asking a person, as the policy context keeps an unresolved mandatory rule. Empty for a bundle
    with no graph (older bundles) or no such rule.
    """
    rows = await db.execute(
        select(
            PolicyRuleRecord.rule_id,
            PolicyRuleRecord.rule_version,
            PolicyRuleRecord.prohibited_phrases,
            PolicyNode.input_kinds,
            PolicyNode.channels,
            PolicyNode.post_formats,
            PolicyNode.languages,
            PolicyNode.audiences,
            PolicyNode.jurisdictions,
            PolicyNode.study_ids,
            PolicyNode.effective_from,
            PolicyNode.effective_to,
            PolicyNode.required_study_fact,
        )
        .join(
            PolicyNode,
            and_(
                PolicyNode.tenant_id == PolicyRuleRecord.tenant_id,
                PolicyNode.policy_bundle_id == PolicyRuleRecord.policy_bundle_id,
                PolicyNode.id == PolicyRuleRecord.node_id,
            ),
        )
        .where(
            PolicyRuleRecord.tenant_id == tenant_id,
            PolicyRuleRecord.policy_bundle_id == policy.policy_bundle_id,
            PolicyRuleRecord.check_type == CheckType.IRB_FLAG,
            PolicyNode.approved.is_(True),
        )
        .order_by(PolicyRuleRecord.rule_id, PolicyRuleRecord.rule_version)
    )
    found: list[IrbRule] = []
    for row in rows:
        conditions = Conditions(
            input_kinds=tuple(row.input_kinds),
            channels=tuple(row.channels),
            post_formats=tuple(row.post_formats),
            languages=tuple(row.languages),
            audiences=tuple(row.audiences),
            jurisdictions=tuple(row.jurisdictions),
            study_ids=tuple(row.study_ids),
            effective_from=row.effective_from,
            effective_to=row.effective_to,
            required_study_fact=row.required_study_fact,
        )
        if evaluate(conditions, scope, study_id, facts).applies is Applicability.FALSE:
            continue
        found.append(
            IrbRule(
                rule_id=row.rule_id,
                rule_version=row.rule_version,
                phrases=tuple(row.prohibited_phrases),
            )
        )
    return found
