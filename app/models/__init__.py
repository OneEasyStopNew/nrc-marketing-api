# Database models. Importing this package registers every table on Base.metadata.

from app.models.assets import Asset
from app.models.context_manifests import ContextManifestRecord
from app.models.creatives import Creative, CreativeVersion
from app.models.idempotency import IdempotencyRecord
from app.models.jobs import CreditReservation, Job, JobOperatorAction, OutboxEvent, ProviderSpend
from app.models.policies import PolicyBundle
from app.models.policy_audit import PolicyAuditEvent
from app.models.policy_graph import (
    PolicyEdge,
    PolicyIndexBuild,
    PolicyNode,
    PolicyNodeEmbedding,
    PolicyRuleRecord,
    PolicyRuleWording,
    PolicySource,
    PolicySourceClause,
)
from app.models.studies import Study, StudySnapshot
from app.models.tenancy import Membership, MembershipStudy, Tenant
from app.models.uploads import MediaUpload
from app.models.validation_only import (
    ClientCreative,
    ClientCreativeMedia,
    ClientCreativeReplay,
    ClientCreativeVersion,
    CorrectionProposal,
    UsageEvent,
    ValidationReport,
)
from app.models.validations import TextSuggestion, TextValidationSet, ValidationRun

__all__ = [
    "Asset",
    "ClientCreative",
    "ClientCreativeMedia",
    "ClientCreativeReplay",
    "ClientCreativeVersion",
    "ContextManifestRecord",
    "CorrectionProposal",
    "Creative",
    "CreativeVersion",
    "CreditReservation",
    "IdempotencyRecord",
    "Job",
    "JobOperatorAction",
    "MediaUpload",
    "Membership",
    "MembershipStudy",
    "OutboxEvent",
    "PolicyAuditEvent",
    "PolicyBundle",
    "PolicyEdge",
    "PolicyIndexBuild",
    "PolicyNode",
    "PolicyNodeEmbedding",
    "PolicyRuleRecord",
    "PolicyRuleWording",
    "PolicySource",
    "PolicySourceClause",
    "ProviderSpend",
    "Study",
    "StudySnapshot",
    "Tenant",
    "TextSuggestion",
    "TextValidationSet",
    "UsageEvent",
    "ValidationReport",
    "ValidationRun",
]
