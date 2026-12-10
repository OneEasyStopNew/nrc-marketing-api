# Database models. Importing this package registers every table on Base.metadata.

from app.models.ad_accounts import SocialSetAdAccount
from app.models.ad_runs import AdRun, AdRunEvent, StudyAdSettings, TenantAdControl
from app.models.ad_spend import AdCampaign, AdCampaignAd, AdDailyMetric, AdSpendSync
from app.models.approvals import Approval, ApprovalInvalidation
from app.models.assets import Asset, AssetArchiveEvent
from app.models.channel_accounts import ChannelAccount, MetaConnectSession
from app.models.context_manifests import ContextManifestRecord
from app.models.creatives import Creative, CreativeVersion
from app.models.idempotency import IdempotencyRecord
from app.models.jobs import CreditReservation, Job, JobOperatorAction, OutboxEvent, ProviderSpend
from app.models.linkedin import LinkedInConnectSession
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
from app.models.publications import (
    Publication,
    PublicationAccountBackoff,
    PublicationAttempt,
    PublicationItem,
    TenantPublishingPause,
)
from app.models.social_access import (
    AccessGroup,
    AccessGroupGrant,
    AccessGroupMember,
    SocialAccessEvent,
    SocialEntitlement,
    SocialSet,
    SocialSetAccount,
)
from app.models.studies import Study, StudySnapshot
from app.models.tenancy import Membership, MembershipStudy, Tenant
from app.models.threads import ThreadsConnectSession
from app.models.tiktok import TikTokAccountProfile, TikTokConnectSession
from app.models.uploads import (
    MediaUpload,
    StorageCleanupAudit,
    StorageCleanupCursor,
    StorageCleanupIntent,
)
from app.models.usage import (
    BillingAlert,
    ProviderBalanceEntry,
    ProviderUsageBucket,
    TenantAllocation,
    UsageBalanceRecord,
    UsageReconciliationRun,
)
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
from app.models.youtube import YouTubeConnectSession

__all__ = [
    "AccessGroup",
    "AccessGroupGrant",
    "AccessGroupMember",
    "AdCampaign",
    "AdCampaignAd",
    "AdDailyMetric",
    "AdRun",
    "AdRunEvent",
    "AdSpendSync",
    "Approval",
    "ApprovalInvalidation",
    "Asset",
    "AssetArchiveEvent",
    "BillingAlert",
    "ChannelAccount",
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
    "LinkedInConnectSession",
    "MediaUpload",
    "Membership",
    "MembershipStudy",
    "MetaConnectSession",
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
    "ProviderBalanceEntry",
    "ProviderSpend",
    "ProviderUsageBucket",
    "Publication",
    "PublicationAccountBackoff",
    "PublicationAttempt",
    "PublicationItem",
    "SocialAccessEvent",
    "SocialEntitlement",
    "SocialSet",
    "SocialSetAccount",
    "SocialSetAdAccount",
    "StorageCleanupAudit",
    "StorageCleanupCursor",
    "StorageCleanupIntent",
    "Study",
    "StudyAdSettings",
    "StudySnapshot",
    "Tenant",
    "TenantAdControl",
    "TenantAllocation",
    "TenantPublishingPause",
    "TextSuggestion",
    "TextValidationSet",
    "ThreadsConnectSession",
    "TikTokAccountProfile",
    "TikTokConnectSession",
    "UsageBalanceRecord",
    "UsageEvent",
    "UsageReconciliationRun",
    "ValidationReport",
    "ValidationRun",
    "YouTubeConnectSession",
]
