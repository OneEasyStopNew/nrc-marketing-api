# Database models. Importing this package registers every table on Base.metadata.

from app.models.ad_accounts import SocialSetAdAccount
from app.models.ad_runs import AdRun, AdRunEvent, StudyAdSettings, TenantAdControl
from app.models.ad_spend import AdCampaign, AdCampaignAd, AdDailyMetric, AdSpendSync
from app.models.alert_recipients import AlertRecipient
from app.models.analytics_exports import AnalyticsExport
from app.models.approvals import Approval, ApprovalInvalidation
from app.models.assets import Asset, AssetArchiveEvent
from app.models.channel_accounts import ChannelAccount, MetaConnectSession
from app.models.context_manifests import ContextManifestRecord
from app.models.creatives import Creative, CreativeMediaItem, CreativeVersion
from app.models.data_deletion import DataDeletionRequest
from app.models.idempotency import IdempotencyRecord
from app.models.jobs import CreditReservation, Job, JobOperatorAction, OutboxEvent, ProviderSpend
from app.models.linkedin import LinkedInConnectSession
from app.models.policies import PolicyBundle
from app.models.policy_alerts import PolicyAlert, PolicyReviewReminder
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
from app.models.post_insights import PostInsightCollection, PostInsightMetric
from app.models.publications import (
    Publication,
    PublicationAccountBackoff,
    PublicationAttempt,
    PublicationBatch,
    PublicationItem,
    TenantPublishingPause,
)
from app.models.recruitment_results import (
    RecruitmentResult,
    RecruitmentResultImport,
    RecruitmentResultRevision,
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
from app.models.studies import Study, StudyImportRun, StudySnapshot
from app.models.tenancy import Membership, MembershipStudy, OnePersonModeEvent, Tenant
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
from app.models.validations import (
    TextSuggestion,
    TextValidationSet,
    ValidationRun,
    ValidationSpend,
    VideoStageResult,
)
from app.models.x import XConnectSession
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
    "AlertRecipient",
    "AnalyticsExport",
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
    "CreativeMediaItem",
    "CreativeVersion",
    "CreditReservation",
    "DataDeletionRequest",
    "IdempotencyRecord",
    "Job",
    "JobOperatorAction",
    "LinkedInConnectSession",
    "MediaUpload",
    "Membership",
    "MembershipStudy",
    "MetaConnectSession",
    "OnePersonModeEvent",
    "OutboxEvent",
    "PolicyAlert",
    "PolicyAuditEvent",
    "PolicyBundle",
    "PolicyEdge",
    "PolicyIndexBuild",
    "PolicyNode",
    "PolicyNodeEmbedding",
    "PolicyReviewReminder",
    "PolicyRuleRecord",
    "PolicyRuleWording",
    "PolicySource",
    "PolicySourceClause",
    "PostInsightCollection",
    "PostInsightMetric",
    "ProviderBalanceEntry",
    "ProviderSpend",
    "ProviderUsageBucket",
    "Publication",
    "PublicationAccountBackoff",
    "PublicationAttempt",
    "PublicationBatch",
    "PublicationItem",
    "RecruitmentResult",
    "RecruitmentResultImport",
    "RecruitmentResultRevision",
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
    "StudyImportRun",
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
    "ValidationSpend",
    "VideoStageResult",
    "XConnectSession",
    "YouTubeConnectSession",
]
