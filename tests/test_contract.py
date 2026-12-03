# The published contract files must match the code.

import json
from pathlib import Path

import pytest
from pydantic import BaseModel

from app.models.enums import JobStage
from app.schemas.assets import ArchiveState, AssetRead, MediaPage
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
from app.schemas.tenancy import ContextRead, MeRead
from app.schemas.uploads import PolicyUploadRead, UploadLimits, UploadPage, UploadRead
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
        ArchiveState,
        AssetRead,
        ContextRead,
        CreativeRead,
        CreativeVersionPage,
        ErrorBody,
        GenerationEligibility,
        GenerationModelList,
        JobAccepted,
        JobRead,
        MediaPage,
        MeRead,
        PolicyAuditPage,
        PolicyBundleChecks,
        PolicyBundleDetail,
        PolicyBundleRead,
        PolicyClauseList,
        PolicyBundleRulesRead,
        PolicyRuleList,
        PolicySourceRead,
        PolicyUploadRead,
        TextSetAccepted,
        TextSetRead,
        UploadLimits,
        UploadPage,
        UploadRead,
        ValidationAccepted,
        ValidationContextRead,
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
        "TRANSCRIPT_FAILED",
        "AUDIO_UNDECODABLE",
    ]
    assert "sampling_note" in schemas["VideoCoverage"]["required"]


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
