# The published contract files must match the code.

import json
from pathlib import Path

import pytest
from pydantic import BaseModel

from app.models.enums import JobStage
from app.schemas.ad_accounts import (
    AdAccountHealthRead,
    MetaAdsConnectionRead,
    SocialSetAdAccountRead,
)
from app.schemas.approvals import ApprovalHistory, ApprovalManifestRead, ApprovalRead
from app.schemas.assets import ArchiveState, AssetRead, MediaPage
from app.schemas.channel_accounts import (
    ChannelAccountList,
    ChannelAccountPage,
    ChannelAccountRead,
    MetaConnectionRead,
    MetaConnectStarted,
)
from app.schemas.channel_capabilities import AccountCapabilityRead, CapabilityRegistryRead
from app.schemas.common import ErrorBody
from app.schemas.creatives import CreativeRead, CreativeVersionPage
from app.schemas.jobs import GenerationModelList, JobAccepted, JobRead
from app.schemas.policies import GenerationEligibility, PolicyBundleRead
from app.schemas.policy_admin import (
    PolicyAuditPage,
    PolicyBundleChecks,
    PolicyBundleDetail,
    PolicyClauseList,
    PolicyRuleList,
    PolicySourceRead,
)
from app.schemas.policy_evidence import PolicyBundleRulesRead, ValidationContextRead
from app.schemas.publications import PublicationPage, PublicationRead, PublishingControlsRead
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
    StudySnapshotPage,
)
from app.schemas.tenancy import ContextRead, MeRead
from app.schemas.uploads import PolicyUploadRead, UploadLimits, UploadPage, UploadRead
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
from scripts.export_openapi import CONTRACT_PATH, render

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
        ApprovalHistory,
        ApprovalManifestRead,
        ApprovalRead,
        ArchiveState,
        AssetRead,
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
        ErrorBody,
        GenerationEligibility,
        GenerationModelList,
        GroupGrantRead,
        GroupMemberRead,
        JobAccepted,
        JobRead,
        MediaPage,
        MeRead,
        MetaConnectStarted,
        MetaConnectionRead,
        MetaAdsConnectionRead,
        PlatformCapabilities,
        PolicyAuditPage,
        PolicyBundleChecks,
        PolicyBundleDetail,
        PolicyBundleRead,
        PolicyClauseList,
        PolicyBundleRulesRead,
        PolicyRuleList,
        PolicySourceRead,
        PolicyUploadRead,
        PublicationPage,
        PublicationRead,
        PublishCheckRead,
        PublishingControlsRead,
        RegenerationEstimate,
        SetAccountBinding,
        SocialLimitsRead,
        SocialSetPage,
        SocialSetRead,
        SocialSetAdAccountRead,
        StudyPage,
        StudyRead,
        StudySnapshotPage,
        TextSetAccepted,
        TextSetRead,
        UploadLimits,
        UploadPage,
        UploadRead,
        ValidationAccepted,
        ValidationContextRead,
        ValidationReportRead,
        ValidationRunRead,
    )
}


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


@pytest.mark.parametrize(("file", "name"), _examples())
def test_example_matches_schema(file: str, name: str) -> None:
    path = next(path for path in EXAMPLE_FILES if path.name == file)
    example = json.loads(path.read_text(encoding="utf-8"))[name]

    model = SCHEMAS[example["schema"]].model_validate(example["body"])

    assert model.model_dump(mode="json") == example["body"]
    runs = model.fields if isinstance(model, TextSetRead) else [model]
    for run in runs:
        if isinstance(run, ValidationAccepted | ValidationRunRead):
            # The API uses the job's id as the run's id (test_validation_jobs._queued checks it).
            assert run.job_id == run.validation_run_id
