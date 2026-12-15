# The published contract files must match the code.

import json
from collections.abc import Iterator, Mapping
from pathlib import Path
from types import MappingProxyType
from typing import Any, Final

import pytest
from pydantic import BaseModel

from app.api.errors import status_for
from app.core.errors import AppError
from app.models.enums import JobStage
from app.schemas.ad_accounts import (
    AdAccountHealthRead,
    MetaAdsConnectionRead,
    SocialSetAdAccountRead,
)
from app.schemas.ad_runs import (
    AdControlsRead,
    AdRunEventList,
    AdRunPage,
    AdRunRead,
    AdRunResultsRead,
    StudyAdSettingsRead,
)
from app.schemas.ad_spend import AdCampaignPage, AdPage, AdSpendSummaryRead, AdSpendSyncRequestRead
from app.schemas.analytics import GenerationAnalytics, SocialAnalytics, ValidationAnalytics
from app.schemas.analytics_exports import AnalyticsExportDownload, AnalyticsExportRead
from app.schemas.approvals import (
    ApprovalCreate,
    ApprovalHistory,
    ApprovalManifestRead,
    ApprovalRead,
)
from app.schemas.assets import ArchiveState, AssetRead, ExportManifest, MediaPage
from app.schemas.channel_accounts import (
    ChannelAccountList,
    ChannelAccountPage,
    ChannelAccountRead,
    MetaConnectionRead,
    MetaConnectStarted,
)
from app.schemas.channel_capabilities import AccountCapabilityRead, CapabilityRegistryRead
from app.schemas.common import ErrorBody
from app.schemas.creatives import (
    AttachedMedia,
    CreativeRead,
    CreativeVersionPage,
    MediaItemsRead,
)
from app.schemas.jobs import GenerationModelList, JobAccepted, JobOperatorActionRead, JobRead
from app.schemas.linkedin import (
    LinkedInAccountRead,
    LinkedInConnectionRead,
    LinkedInConnectStarted,
)
from app.schemas.policies import GenerationEligibility, PolicyBundleRead
from app.schemas.policy_admin import (
    PolicyAuditPage,
    PolicyBundleChecks,
    PolicyBundleDetail,
    PolicyClauseList,
    PolicyRuleList,
    PolicySourceRead,
)
from app.schemas.policy_alerts import PolicyAlertList, PolicyAlertRead, PolicyReminderRead
from app.schemas.policy_evidence import PolicyBundleRulesRead, ValidationContextRead
from app.schemas.publication_batches import PublicationBatchRead, PublicationBatchRefusal
from app.schemas.publication_search import PublicationSearchPage
from app.schemas.publications import PublicationPage, PublicationRead, PublishingControlsRead
from app.schemas.recruitment_results import (
    RecruitmentImportPage,
    RecruitmentImportReport,
    RecruitmentResultPage,
    RecruitmentSummaryRead,
)
from app.schemas.social_access import (
    AccessEventPage,
    AccessGroupDetail,
    AccessGroupPage,
    AccessGroupRead,
    GroupGrantRead,
    GroupMemberRead,
    PublishCheckRead,
    SetAccountBinding,
    SocialLimitsRead,
    SocialSetPage,
    SocialSetRead,
)
from app.schemas.studies import (
    PlatformCapabilities,
    StudyAvailability,
    StudyPage,
    StudyRead,
    StudySearchPage,
    StudySnapshotPage,
)
from app.schemas.study_admin import StudyImportReport, StudyImportRunPage, StudySaved
from app.schemas.tenancy import ContextRead, MeRead
from app.schemas.threads import ThreadsConnectionRead, ThreadsConnectStarted
from app.schemas.tiktok import TikTokAccountRead, TikTokConnectionRead, TikTokConnectStarted
from app.schemas.uploads import PolicyUploadRead, UploadLimits, UploadPage, UploadRead
from app.schemas.usage import (
    AttemptPage,
    Balance,
    BalanceEntryRead,
    BillingAlertList,
    Forecast,
    PriceList,
    TenantAllocationRead,
)
from app.schemas.validation_only import (
    ClientCreativeRead,
    ClientCreativeVersionRead,
    CorrectionAccepted,
    CorrectionProposalPage,
    RegenerationEstimate,
    ValidationReportRead,
)
from app.schemas.validations import (
    TextSetAccepted,
    TextSetRead,
    ValidationAccepted,
    ValidationRunRead,
)
from app.schemas.video_models import VideoModelList
from app.schemas.workspace_search import ApprovalPage, DraftPage
from app.schemas.x import XConnectionRead, XConnectStarted
from app.schemas.youtube import YouTubeConnectionRead, YouTubeConnectStarted
from scripts.export_openapi import CONTRACT_PATH, render
from tests.web_zod import (
    APPROVAL_REQUEST,
    DRAFT_SUMMARY,
    DRAFT_VALIDATION,
    REVIEW_STATE,
    Field,
    check_page,
)

# Example bodies the web app parses with its own zod schemas (web PR #17, src/api/workspace.ts).
WEB_SCHEMAS: dict[str, tuple[dict[str, Field], tuple[str, ...]]] = {
    "DraftPage": (DRAFT_SUMMARY, DRAFT_VALIDATION),
    "ApprovalPage": (APPROVAL_REQUEST, REVIEW_STATE),
}
EXAMPLE_FILES = sorted(
    (Path(__file__).resolve().parents[1] / "contracts" / "examples").glob("*.json")
)
SCHEMAS: dict[str, type[BaseModel]] = {
    model.__name__: model
    for model in (
        AccessEventPage,
        AccessGroupDetail,
        AccessGroupPage,
        AccessGroupRead,
        AccountCapabilityRead,
        AdAccountHealthRead,
        AdCampaignPage,
        AdControlsRead,
        AdPage,
        AdRunEventList,
        AdRunPage,
        AdRunRead,
        AdRunResultsRead,
        AdSpendSummaryRead,
        AdSpendSyncRequestRead,
        AnalyticsExportDownload,
        AnalyticsExportRead,
        ApprovalCreate,
        ApprovalHistory,
        ApprovalManifestRead,
        ApprovalPage,
        ApprovalRead,
        ArchiveState,
        AttemptPage,
        AssetRead,
        AttachedMedia,
        Balance,
        BalanceEntryRead,
        BillingAlertList,
        CapabilityRegistryRead,
        ChannelAccountList,
        ChannelAccountPage,
        ChannelAccountRead,
        ClientCreativeRead,
        ClientCreativeVersionRead,
        ContextRead,
        CorrectionAccepted,
        CorrectionProposalPage,
        CreativeRead,
        CreativeVersionPage,
        DraftPage,
        ErrorBody,
        ExportManifest,
        Forecast,
        GenerationAnalytics,
        GenerationEligibility,
        GenerationModelList,
        GroupGrantRead,
        GroupMemberRead,
        JobAccepted,
        JobOperatorActionRead,
        JobRead,
        LinkedInAccountRead,
        LinkedInConnectionRead,
        LinkedInConnectStarted,
        MediaItemsRead,
        MediaPage,
        MeRead,
        MetaConnectStarted,
        MetaConnectionRead,
        MetaAdsConnectionRead,
        PlatformCapabilities,
        PolicyAlertList,
        PolicyAlertRead,
        PolicyAuditPage,
        PolicyBundleChecks,
        PolicyBundleDetail,
        PolicyBundleRead,
        PolicyClauseList,
        PolicyBundleRulesRead,
        PolicyReminderRead,
        PolicyRuleList,
        PolicySourceRead,
        PolicyUploadRead,
        PriceList,
        PublicationBatchRead,
        PublicationPage,
        PublicationRead,
        PublicationSearchPage,
        PublishCheckRead,
        PublishingControlsRead,
        RecruitmentImportPage,
        RecruitmentImportReport,
        RecruitmentResultPage,
        RecruitmentSummaryRead,
        RegenerationEstimate,
        SetAccountBinding,
        SocialAnalytics,
        SocialLimitsRead,
        SocialSetPage,
        SocialSetRead,
        SocialSetAdAccountRead,
        StudyAdSettingsRead,
        StudyImportReport,
        StudyImportRunPage,
        StudyPage,
        StudyRead,
        StudySaved,
        StudySearchPage,
        StudySnapshotPage,
        TenantAllocationRead,
        TextSetAccepted,
        TextSetRead,
        ThreadsConnectionRead,
        ThreadsConnectStarted,
        TikTokAccountRead,
        TikTokConnectionRead,
        TikTokConnectStarted,
        UploadLimits,
        UploadPage,
        UploadRead,
        ValidationAccepted,
        ValidationAnalytics,
        ValidationContextRead,
        ValidationReportRead,
        ValidationRunRead,
        VideoModelList,
        XConnectionRead,
        XConnectStarted,
        YouTubeConnectionRead,
        YouTubeConnectStarted,
    )
}
# NRC-25: the fixtures must show the frontend each of these responses.
REQUIRED_STATUSES: Final = frozenset({401, 403, 409, 412, 422, 429, 503})
# Codes built by the request-validation handler rather than raised as an AppError.
HANDLER_CODES: Final[Mapping[str, int]] = MappingProxyType({"VALIDATION_FAILED": 422})


def test_published_openapi_is_current() -> None:
    assert CONTRACT_PATH.read_text(encoding="utf-8") == render(), (
        "contracts/openapi.json is stale: run `uv run python -m scripts.export_openapi`"
    )


def test_job_stage_is_a_published_enum() -> None:
    # The UI switches on stage, so the contract lists every value instead of any string.
    schemas = json.loads(CONTRACT_PATH.read_text(encoding="utf-8"))["components"]["schemas"]

    assert schemas["JobRead"]["properties"]["stage"]["anyOf"] == [
        {"$ref": "#/components/schemas/JobStage"},
        {"type": "null"},
    ]
    assert schemas["JobStage"]["enum"] == [stage.value for stage in JobStage]
    assert [stage.value for stage in JobStage] == [
        "submitting",
        "retry_wait",
        "reconcile",
        "waiting_provider",
        "output_ready",
        "fetching_output",
        "stored",
    ]


def test_study_snapshots_publish_their_approved_title_and_recruitment_dates() -> None:
    # The effective-date decision is part of the contract: per-snapshot title, nullable source
    # dates (null = unknown, never filled in) and the availability values the UI switches on.
    schemas = json.loads(CONTRACT_PATH.read_text(encoding="utf-8"))["components"]["schemas"]
    snapshot = schemas["StudySnapshotRead"]

    for name in ("recruitment_starts_at", "recruitment_ends_at"):
        assert name in snapshot["required"]
        assert snapshot["properties"][name]["anyOf"] == [
            {"type": "string", "format": "date-time"},
            {"type": "null"},
        ]
        assert "Null when the source gave" in snapshot["properties"][name]["description"]
    assert "later rename does not change it" in snapshot["properties"]["study_title"]["description"]
    assert schemas["StudyAvailability"]["enum"] == [value.value for value in StudyAvailability]
    assert [value.value for value in StudyAvailability] == [
        "recruiting",
        "not_yet_recruiting",
        "recruitment_ended",
        "closed",
        "no_approved_snapshot",
    ]


def _examples() -> list[tuple[str, str]]:
    return [
        (path.name, name)
        for path in EXAMPLE_FILES
        for name in json.loads(path.read_text(encoding="utf-8"))
        if not name.startswith("_")
    ]


def test_the_video_fields_are_optional_in_the_contract() -> None:
    # Additive only: an image or text client that ignores them keeps working, and a generated
    # client types them as optional.
    schemas = json.loads(CONTRACT_PATH.read_text(encoding="utf-8"))["components"]["schemas"]

    assert "video" in schemas["Finding"]["properties"]
    assert "video" not in schemas["Finding"]["required"]
    assert "video_coverage" in schemas["ValidationRunRead"]["properties"]
    assert "video_coverage" not in schemas["ValidationRunRead"]["required"]
    assert {"VideoEvidence", "VideoCoverage", "AudioStatus", "FrameStrategy"} <= set(schemas)
    # The manifest names every audio status the frontend must handle, as a closed set.
    assert schemas["AudioStatus"]["enum"] == [
        "PROCESSED",
        "NO_AUDIO",
        "LANGUAGE_NOT_SUPPORTED",
        "LANGUAGE_UNVERIFIED",
        "TRANSCRIPT_FAILED",
        "AUDIO_UNDECODABLE",
    ]
    assert "sampling_note" in schemas["VideoCoverage"]["required"]


def _example(file: str, name: str) -> dict[str, Any]:
    path = next(path for path in EXAMPLE_FILES if path.name == file)
    example: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))[name]
    return example


def _error_examples() -> list[tuple[str, str]]:
    return [(f, n) for f, n in _examples() if _example(f, n)["schema"] == "ErrorBody"]


def _subclasses(cls: type[AppError]) -> Iterator[type[AppError]]:
    for sub in cls.__subclasses__():
        yield sub
        yield from _subclasses(sub)


def _error_types_by_code() -> dict[str, type[AppError]]:
    by_code: dict[str, type[AppError]] = {}
    for error_type in _subclasses(AppError):
        # Subclasses that only add a default message share their parent's code and status.
        known = by_code.setdefault(error_type.code, error_type)
        assert status_for(known) == status_for(error_type), error_type.code
    return by_code


@pytest.mark.parametrize(("file", "name"), _examples())
def test_example_matches_schema(file: str, name: str) -> None:
    example = _example(file, name)

    model = SCHEMAS[example["schema"]].model_validate(example["body"])

    assert model.model_dump(mode="json") == example["body"]
    runs = model.fields if isinstance(model, TextSetRead) else [model]
    for run in runs:
        if isinstance(run, ValidationAccepted | ValidationRunRead):
            # The API uses the job's id as the run's id (test_validation_jobs._queued checks it).
            assert run.job_id == run.validation_run_id


def test_tiktok_limits_and_operator_actions_are_in_the_contract() -> None:
    # NRC-35: what the UI must show for TikTok is published, not only described in the docs.
    schemas = json.loads(CONTRACT_PATH.read_text(encoding="utf-8"))["components"]["schemas"]

    assert schemas["TikTokModeStatus"]["enum"] == [
        "AVAILABLE",
        "PRIVATE_ONLY",
        "NOT_GRANTED",
        "BLOCKED",
    ]
    assert schemas["PrivacyLevel"]["enum"] == [
        "PUBLIC_TO_EVERYONE",
        "MUTUAL_FOLLOW_FRIENDS",
        "FOLLOWER_OF_CREATOR",
        "SELF_ONLY",
    ]
    assert "Music Usage Confirmation" in schemas["TikTokCreatorOptions"]["description"]
    assert (
        "ACTION_REQUIRED" in schemas["TikTokCreatorOptions"]["properties"]["upload"]["description"]
    )


def test_examples_cover_every_required_status() -> None:
    # Some examples (NRC-7's validation runs and text sets) show a body without its status.
    examples = [_example(file, name) for file, name in _examples()]
    statuses = {example["status"] for example in examples if "status" in example}

    assert REQUIRED_STATUSES - statuses == set()
    assert any(200 <= status < 300 for status in statuses)


@pytest.mark.parametrize(("file", "name"), _error_examples())
def test_error_example_uses_the_status_the_api_sends(file: str, name: str) -> None:
    example = _example(file, name)
    code = example["body"]["code"]
    error_type = _error_types_by_code().get(code)

    if error_type is None:
        assert example["status"] == HANDLER_CODES[code]
        assert example["body"]["retryable"] is False
    else:
        assert example["status"] == status_for(error_type)
        assert example["body"]["retryable"] is error_type.retryable


def _web_examples() -> list[tuple[str, str]]:
    return [
        (file, name) for file, name in _examples() if _example(file, name)["schema"] in WEB_SCHEMAS
    ]


@pytest.mark.parametrize(("file", "name"), _web_examples())
def test_workspace_example_parses_under_the_web_apps_schema(file: str, name: str) -> None:
    # The same checks the web app's zod schemas make: field names, JSON types, nullability,
    # enum values, ISO date-times with an offset and counts keyed by enum value.
    example = _example(file, name)
    item, keys = WEB_SCHEMAS[example["schema"]]

    assert check_page(example["body"], item, keys) == []


def test_batch_refusal_example_lists_each_account_in_the_published_shape() -> None:
    # NRC-68: details.accounts of 409 PUBLICATION_BATCH_NOT_ALLOWED is typed only in the code,
    # so the example's items are checked against it here.
    example = _example("publication_batches.json", "error_batch_precheck_failed")
    accounts = example["body"]["details"]["accounts"]

    refusals = [PublicationBatchRefusal.model_validate(item) for item in accounts]

    assert [item.model_dump(mode="json") for item in refusals] == accounts
    assert len({item.channel_account_id for item in refusals}) == len(refusals) >= 2
