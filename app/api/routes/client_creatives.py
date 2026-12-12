# Validation-only creatives (NRC-40): client text and uploads checked without generation.

import re
from typing import Annotated, Any, Final
from uuid import UUID

from fastapi import APIRouter, Depends, Path, Query, Response, status
from pydantic import AwareDatetime

from app.api.deps import (
    ContextProviderDep,
    ContextTimeoutDep,
    CreativeReader,
    CreativeWriter,
    DbSession,
    GenerationRunner,
    IdempotencyKey,
    IfMatch,
    SettingsDep,
    ValidationRunner,
)
from app.core.errors import VersionRequiredError
from app.schemas.common import ErrorBody
from app.schemas.validation_only import (
    ClientCreativeCreate,
    ClientCreativeRead,
    ClientCreativeVersionRead,
    CorrectionAccepted,
    CorrectionDecision,
    CorrectionProposalPage,
    CorrectionProposalRead,
    ManualReplacement,
    RegenerationAccepted,
    RegenerationEstimate,
    RegenerationRequestCreate,
    ReportCreate,
    ValidationReportRead,
)
from app.services.validation_only import corrections, creatives, regeneration, reports
from app.services.validation_only.components import default_validators
from app.services.validation_only.ports import ValidationOnlyPorts

router = APIRouter(prefix="/client-creatives", tags=["validation-only"])

_IF_MATCH: Final = re.compile(r'"([1-9][0-9]{0,8})"')
_PREFIX: Final = "/v1/marketing/client-creatives"
_NOT_FOUND: Final[dict[int | str, dict[str, Any]]] = {
    404: {"model": ErrorBody, "description": "Not found, or not visible to the caller."}
}
_VERSIONED: Final[dict[int | str, dict[str, Any]]] = {
    **_NOT_FOUND,
    412: {"model": ErrorBody, "description": "VERSION_CONFLICT: details.current_version."},
    428: {"model": ErrorBody, "description": "If-Match missing or malformed."},
}


async def get_validation_only_ports(
    context_provider: ContextProviderDep, context_timeout: ContextTimeoutDep, settings: SettingsDep
) -> ValidationOnlyPorts:
    """Validators, correction engine and generation handoff; tests override this."""
    return ValidationOnlyPorts(
        validators=default_validators(context_provider, context_timeout, settings)
    )


PortsDep = Annotated[ValidationOnlyPorts, Depends(get_validation_only_ports)]


def _etag(version: int) -> str:
    return f'"{version}"'


def _expected_version(if_match: str | None) -> int:
    if if_match is None:
        raise VersionRequiredError()
    match = _IF_MATCH.fullmatch(if_match.strip())
    if match is None:
        raise VersionRequiredError('If-Match must be one quoted version number, e.g. "3".')
    return int(match.group(1))


def _replayed(response: Response, replayed: bool) -> None:
    if replayed:
        response.headers["Idempotent-Replayed"] = "true"


@router.post(
    "",
    status_code=status.HTTP_201_CREATED,
    summary="Start a validation-only creative from pasted text and uploads",
    description="No prompt, generation job, social account or publish permission is needed. "
    "media_asset_ids are READY NRC-3 uploads of the same study. A study without an approved "
    "snapshot is accepted; its reports then need review. Then call POST "
    "/client-creatives/{id}/validation-reports.",
    responses={
        **_NOT_FOUND,
        409: {"model": ErrorBody, "description": "Idempotency-Key reused with another body."},
    },
)
async def create_client_creative(
    body: ClientCreativeCreate,
    ctx: CreativeWriter,
    db: DbSession,
    idempotency_key: IdempotencyKey,
    response: Response,
) -> ClientCreativeRead:
    creative, replayed = await creatives.create(db, ctx, body, idempotency_key)
    response.headers["ETag"] = _etag(creative.version)
    response.headers["Location"] = f"{_PREFIX}/{creative.id}"
    _replayed(response, replayed)
    return creative


@router.get(
    "/{creative_id}",
    summary="Current version, content status and latest report",
    responses=_NOT_FOUND,
)
async def get_client_creative(
    creative_id: UUID, ctx: CreativeReader, db: DbSession, response: Response
) -> ClientCreativeRead:
    creative = await creatives.get(db, ctx, creative_id)
    response.headers["ETag"] = _etag(creative.version)
    return creative


@router.get(
    "/{creative_id}/versions/{version}",
    summary="One immutable version (the original stays readable)",
    responses=_NOT_FOUND,
)
async def get_client_creative_version(
    creative_id: UUID,
    version: Annotated[int, Path(ge=1)],
    ctx: CreativeReader,
    db: DbSession,
) -> ClientCreativeVersionRead:
    return await creatives.get_version(db, ctx, creative_id, version)


@router.post(
    "/{creative_id}/versions",
    status_code=status.HTTP_201_CREATED,
    summary="Manual replacement: a new caption and/or new uploads, validated at once",
    description='Requires If-Match: "<current version>". The earlier version and its bytes '
    "stay unchanged; its reports are invalidated. The new version is validated in the same "
    "request (see latest_report).",
    responses={
        **_VERSIONED,
        409: {"model": ErrorBody, "description": "Idempotency-Key reused with another body."},
        422: {"model": ErrorBody, "description": "CONTENT_NOT_ACCEPTED or invalid fields."},
    },
)
async def replace_client_creative(
    creative_id: UUID,
    body: ManualReplacement,
    ctx: CreativeWriter,
    db: DbSession,
    idempotency_key: IdempotencyKey,
    ports: PortsDep,
    response: Response,
    if_match: IfMatch = None,
) -> ClientCreativeRead:
    expected = _expected_version(if_match)
    creative, replayed = await creatives.replace_manually(
        db, ctx, creative_id, expected, body, idempotency_key, ports
    )
    response.headers["ETag"] = _etag(creative.version)
    _replayed(response, replayed)
    return creative


@router.post(
    "/{creative_id}/validation-reports",
    status_code=status.HTTP_201_CREATED,
    summary="Validate the current version into one combined report",
    description="Runs every mandatory component (caption, image, video, disclosures, "
    "cross-media). A pending component leaves state RUNNING and outcome null (POST .../refresh "
    "later); one that is not available, unreadable or without rules blocks readiness and keeps "
    "the outcome from PASS. Never calls a generation provider. A PASS is not an approval.",
    responses={
        **_NOT_FOUND,
        409: {"model": ErrorBody, "description": "Idempotency-Key reused with another body."},
        412: {"model": ErrorBody, "description": "VERSION_CONFLICT: details.current_version."},
    },
)
async def create_validation_report(
    creative_id: UUID,
    body: ReportCreate,
    ctx: ValidationRunner,
    db: DbSession,
    idempotency_key: IdempotencyKey,
    ports: PortsDep,
    response: Response,
) -> ValidationReportRead:
    report, replayed = await reports.create_report(
        db, ctx, creative_id, body, idempotency_key, ports
    )
    response.headers["Location"] = f"{_PREFIX}/{creative_id}/validation-reports/{report.report_id}"
    _replayed(response, replayed)
    return report


@router.get(
    "/{creative_id}/validation-reports/{report_id}",
    summary="A combined report: components, blockers and findings",
    responses=_NOT_FOUND,
)
async def get_validation_report(
    creative_id: UUID, report_id: UUID, ctx: CreativeReader, db: DbSession, ports: PortsDep
) -> ValidationReportRead:
    return await reports.get_report(db, ctx, creative_id, report_id, ports)


@router.post(
    "/{creative_id}/validation-reports/{report_id}/refresh",
    summary="Collect pending components of a RUNNING report",
    description="Settled components keep their result; a settled report is returned as is. "
    "Runs only while the version holds exactly the media pins (asset id, storage version, "
    "checksum) the report recorded.",
    responses={
        **_NOT_FOUND,
        409: {
            "model": ErrorBody,
            "description": "REPORT_INPUTS_CHANGED: the content is not what the report checked.",
        },
    },
)
async def refresh_validation_report(
    creative_id: UUID, report_id: UUID, ctx: ValidationRunner, db: DbSession, ports: PortsDep
) -> ValidationReportRead:
    return await reports.refresh_report(db, ctx, creative_id, report_id, ports)


@router.get(
    "/{creative_id}/correction-proposals",
    summary="Correction proposals for a version (default: current)",
    description="available is false until NRC-11 proposals are wired.",
    responses=_NOT_FOUND,
)
async def list_correction_proposals(
    creative_id: UUID,
    ctx: CreativeReader,
    db: DbSession,
    ports: PortsDep,
    version: Annotated[int | None, Query(ge=1)] = None,
    cursor: Annotated[
        AwareDatetime | None, Query(description="next_cursor from the last page.")
    ] = None,
    limit: Annotated[int, Query(ge=1, le=corrections.MAX_PAGE)] = 50,
) -> CorrectionProposalPage:
    return await corrections.list_proposals(
        db, ctx, creative_id, ports, version=version, before=cursor, limit=limit
    )


@router.post(
    "/{creative_id}/correction-proposals",
    status_code=status.HTTP_201_CREATED,
    summary="Ask NRC-11 for corrections of the current report's findings",
    responses={
        **_NOT_FOUND,
        409: {"model": ErrorBody, "description": "REPORT_REQUIRED, or Idempotency-Key reused."},
        501: {"model": ErrorBody, "description": "CORRECTIONS_NOT_AVAILABLE (NRC-11)."},
    },
)
async def request_correction_proposals(
    creative_id: UUID,
    ctx: CreativeWriter,
    db: DbSession,
    idempotency_key: IdempotencyKey,
    ports: PortsDep,
    response: Response,
) -> CorrectionProposalPage:
    page, replayed = await corrections.request_proposals(
        db, ctx, creative_id, idempotency_key, ports
    )
    _replayed(response, replayed)
    return page


@router.post(
    "/{creative_id}/correction-proposals/{proposal_id}/accept",
    summary="Accept a correction: new version, revalidated; the original is kept",
    description='Requires If-Match: "<the proposal\'s base version>". A picture repair (or an '
    "overlay the engine can't render) answers 409 AUTOMATED_EDIT_UNSUPPORTED with "
    "details.options (manual replacement, paid regeneration opt-in) and changes nothing.",
    responses={
        **_VERSIONED,
        409: {
            "model": ErrorBody,
            "description": "CORRECTION_NOT_OPEN (details.status), CORRECTION_NOT_APPLICABLE, "
            "AUTOMATED_EDIT_UNSUPPORTED (details.options), or Idempotency-Key reused.",
        },
    },
)
async def accept_correction(
    creative_id: UUID,
    proposal_id: UUID,
    body: CorrectionDecision,
    ctx: CreativeWriter,
    db: DbSession,
    idempotency_key: IdempotencyKey,
    ports: PortsDep,
    settings: SettingsDep,
    response: Response,
    if_match: IfMatch = None,
) -> CorrectionAccepted:
    expected = _expected_version(if_match)
    accepted, replayed = await corrections.accept(
        db,
        ctx,
        creative_id,
        proposal_id,
        expected,
        body,
        idempotency_key,
        ports,
        estimate_max_usd=regeneration.estimate_max_usd(settings),
    )
    response.headers["ETag"] = _etag(accepted.creative.version)
    _replayed(response, replayed)
    return accepted


@router.post(
    "/{creative_id}/correction-proposals/{proposal_id}/reject",
    summary="Reject a correction; the content stays as it is",
    responses={
        **_NOT_FOUND,
        409: {
            "model": ErrorBody,
            "description": "CORRECTION_NOT_OPEN (details.status), or Idempotency-Key reused.",
        },
    },
)
async def reject_correction(
    creative_id: UUID,
    proposal_id: UUID,
    body: CorrectionDecision,
    ctx: CreativeWriter,
    db: DbSession,
    idempotency_key: IdempotencyKey,
    response: Response,
) -> CorrectionProposalRead:
    proposal, replayed = await corrections.reject(
        db, ctx, creative_id, proposal_id, body, idempotency_key
    )
    _replayed(response, replayed)
    return proposal


@router.get(
    "/{creative_id}/regeneration-estimate",
    summary="Cost estimate shown before a paid regeneration opt-in (no provider call)",
    responses=_NOT_FOUND,
)
async def get_regeneration_estimate(
    creative_id: UUID,
    ctx: CreativeReader,
    db: DbSession,
    settings: SettingsDep,
    ports: PortsDep,
) -> RegenerationEstimate:
    return await regeneration.estimate_for(db, ctx, creative_id, settings, ports)


@router.post(
    "/{creative_id}/regeneration-requests",
    status_code=status.HTTP_202_ACCEPTED,
    summary="Opt in to a paid regeneration of one media item",
    description="Requires If-Match, confirm: true and the estimate you were shown. Answers 501 "
    "REGENERATION_NOT_AVAILABLE until the generation handoff is wired; nothing is started or "
    "charged then.",
    responses={
        **_VERSIONED,
        409: {
            "model": ErrorBody,
            "description": "ESTIMATE_CHANGED (details.estimate_max_usd), or Idempotency-Key "
            "reused.",
        },
        501: {"model": ErrorBody, "description": "REGENERATION_NOT_AVAILABLE."},
    },
)
async def request_regeneration(
    creative_id: UUID,
    body: RegenerationRequestCreate,
    ctx: GenerationRunner,
    db: DbSession,
    idempotency_key: IdempotencyKey,
    ports: PortsDep,
    settings: SettingsDep,
    response: Response,
    if_match: IfMatch = None,
) -> RegenerationAccepted:
    expected = _expected_version(if_match)
    accepted, replayed = await regeneration.request(
        db, ctx, creative_id, expected, body, idempotency_key, ports, settings
    )
    _replayed(response, replayed)
    return accepted
