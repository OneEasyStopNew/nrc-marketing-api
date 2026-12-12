# Publishing approved creatives to Facebook Pages, and the emergency pause (NRC-14).
# Every command only records intent and answers; the connector worker sends.

import re
from datetime import datetime
from typing import Annotated, Any, Final
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, Query, Request, Response, status

from app.api.deps import (
    CreativeReader,
    DbSession,
    IdempotencyKey,
    IfMatch,
    PublicationManager,
    SettingsDep,
)
from app.core.errors import VersionRequiredError
from app.core.request_context import request_id_var
from app.models.publications import PublicationState
from app.schemas.common import ErrorBody
from app.schemas.publication_search import PublicationSearch, PublicationSearchPage
from app.schemas.publications import (
    PublicationCreate,
    PublicationPage,
    PublicationRead,
    PublicationReconcile,
    PublicationReschedule,
    PublishingControlsRead,
    PublishingPauseCreate,
)
from app.services import publication_search, publications
from app.services.publication_approval import ApprovalGuard

router = APIRouter(tags=["publications"])

_IF_MATCH: Final = re.compile(r'"([1-9][0-9]{0,8})"')
_NOT_FOUND: Final[dict[int | str, dict[str, Any]]] = {
    404: {"model": ErrorBody, "description": "Publication not found or not visible to you."}
}
_VERSIONED: Final[dict[int | str, dict[str, Any]]] = {
    **_NOT_FOUND,
    412: {"model": ErrorBody, "description": "VERSION_CONFLICT: reload; details.current_version."},
    428: {"model": ErrorBody, "description": "If-Match missing or malformed."},
}
_STATE: Final[dict[int | str, dict[str, Any]]] = {
    409: {
        "model": ErrorBody,
        "description": "PUBLICATION_STATE_CONFLICT (details.state, and details.residual_risk when "
        "the post may already be live).",
    }
}


async def get_approval_guard(request: Request) -> ApprovalGuard | None:
    # NRC-12's dispatch guard (app.services.publication_approval); None only in a build without
    # it, which records publications BLOCKED instead of sending.
    guard: ApprovalGuard | None = request.app.state.approval_guard
    return guard


ApprovalGuardDep = Annotated[ApprovalGuard | None, Depends(get_approval_guard)]


def _etag(version: int) -> str:
    return f'"{version}"'


def _expected_version(if_match: str | None) -> int:
    if if_match is None:
        raise VersionRequiredError()
    match = _IF_MATCH.fullmatch(if_match.strip())
    if match is None:
        raise VersionRequiredError('If-Match must be one quoted version number, e.g. "3".')
    return int(match.group(1))


def _answer(request: Request, response: Response, publication: PublicationRead) -> None:
    response.headers["ETag"] = _etag(publication.version)
    response.headers["Location"] = request.app.url_path_for(
        "get_publication", publication_id=str(publication.publication_id)
    )


@router.post(
    "/publications",
    status_code=status.HTTP_202_ACCEPTED,
    summary="Publish an approved creative version now or at a local time",
    description="Records the publication and its first attempt, then answers; the worker sends "
    "it when due. scheduled_local_time is a wall-clock time in timezone (IANA); a time that "
    "does not exist or happens twice at a DST change is refused (422 SCHEDULE_TIME_INVALID). "
    "NRC-12's approval guard re-checks the approval for this exact account first; the worker "
    "runs it again right before sending. A retry with the same Idempotency-Key and body returns "
    "the original with Idempotent-Replayed: true.",
    responses={
        404: {"model": ErrorBody, "description": "Creative or account not found or not visible."},
        409: {
            "model": ErrorBody,
            "description": "PUBLICATION_NOT_ALLOWED (details.reason, e.g. APPROVAL_NOT_FRESH "
            "with details.stale_reasons, or APPROVAL_PLACEMENT_MISMATCH with details.fields when "
            "the approval is for another account or link, or CONTENT_TYPE_NOT_APPROVED with "
            "details.post_format when content_type is not the approved feed or Story "
            "placement), PUBLICATION_EXISTS (details.publication_id), or Idempotency-Key reused.",
        },
    },
)
async def create_publication(
    body: PublicationCreate,
    ctx: PublicationManager,
    db: DbSession,
    settings: SettingsDep,
    guard: ApprovalGuardDep,
    idempotency_key: IdempotencyKey,
    request: Request,
    response: Response,
) -> PublicationRead:
    publication, replayed = await publications.create_publication(
        db,
        ctx,
        body,
        idempotency_key,
        guard=guard,
        settings=settings,
        correlation_id=request_id_var.get() or str(uuid4()),
    )
    _answer(request, response, publication)
    if replayed:
        response.headers["Idempotent-Replayed"] = "true"
    return publication


@router.get(
    "/publications",
    summary="Publications, newest first",
    description="Only publications of creatives in your studies and accounts you can see.",
)
async def list_publications(
    ctx: CreativeReader,
    db: DbSession,
    state: Annotated[PublicationState | None, Query()] = None,
    creative_id: Annotated[UUID | None, Query()] = None,
    channel_account_id: Annotated[UUID | None, Query()] = None,
    before: Annotated[datetime | None, Query(description="next_before from the last page.")] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
) -> PublicationPage:
    return await publications.list_publications(
        db,
        ctx,
        state=state,
        creative_id=creative_id,
        channel_account_id=channel_account_id,
        before=before,
        limit=limit,
    )


@router.post(
    "/publications/search",
    summary="Search publications: one page, with the tab counts and calendar marks",
    description="Read only: nothing is written, so no Idempotency-Key is needed and a repeat is "
    "harmless. A POST and not a GET so the search words stay out of web addresses and access "
    "logs (OR-102). Same visibility as GET /publications: creatives in your studies, accounts "
    "your groups can see. A page past the end returns the last page.",
)
async def search_publications(
    body: PublicationSearch, ctx: CreativeReader, db: DbSession
) -> PublicationSearchPage:
    return await publication_search.search_publications(db, ctx, body)


@router.get(
    "/publications/{publication_id}",
    summary="One publication with its attempts; reading never calls Meta",
    responses=_NOT_FOUND,
)
async def get_publication(
    publication_id: UUID, ctx: CreativeReader, db: DbSession, response: Response
) -> PublicationRead:
    publication = await publications.get_publication(db, ctx, publication_id)
    response.headers["ETag"] = _etag(publication.version)
    return publication


@router.post(
    "/publications/{publication_id}/reschedule",
    summary="Move a waiting publication to another time, or to now",
    description='Requires If-Match: "<version>". Only QUEUED or SCHEDULED publications.',
    responses={**_VERSIONED, **_STATE},
)
async def reschedule_publication(
    publication_id: UUID,
    body: PublicationReschedule,
    ctx: PublicationManager,
    db: DbSession,
    settings: SettingsDep,
    request: Request,
    response: Response,
    if_match: IfMatch = None,
) -> PublicationRead:
    publication = await publications.reschedule(
        db, ctx, publication_id, _expected_version(if_match), body, settings=settings
    )
    _answer(request, response, publication)
    return publication


@router.post(
    "/publications/{publication_id}/cancel",
    summary="Withdraw a publication that has not been sent",
    description='Requires If-Match: "<version>". Refused once it may be live (SUBMITTING, '
    "PROCESSING, UNKNOWN, PUBLISHED): removing a live post is not available here yet. "
    "Repeating it on a cancelled publication is harmless.",
    responses={**_VERSIONED, **_STATE},
)
async def cancel_publication(
    publication_id: UUID,
    ctx: PublicationManager,
    db: DbSession,
    request: Request,
    response: Response,
    if_match: IfMatch = None,
) -> PublicationRead:
    publication = await publications.cancel(db, ctx, publication_id, _expected_version(if_match))
    _answer(request, response, publication)
    return publication


@router.post(
    "/publications/{publication_id}/retry",
    status_code=status.HTTP_202_ACCEPTED,
    summary="Start a new attempt for a FAILED or BLOCKED publication",
    description='Requires If-Match: "<version>". Re-runs the approval guard and the publish '
    "gate. Not for UNKNOWN: reconcile it, so a post that may be live is never sent twice.",
    responses={
        **_VERSIONED,
        409: {
            "model": ErrorBody,
            "description": "PUBLICATION_STATE_CONFLICT, or PUBLICATION_NOT_ALLOWED "
            "(details.reason, e.g. APPROVAL_NOT_FRESH or APPROVAL_PLACEMENT_MISMATCH).",
        },
    },
)
async def retry_publication(
    publication_id: UUID,
    ctx: PublicationManager,
    db: DbSession,
    settings: SettingsDep,
    guard: ApprovalGuardDep,
    request: Request,
    response: Response,
    if_match: IfMatch = None,
) -> PublicationRead:
    publication = await publications.retry(
        db, ctx, publication_id, _expected_version(if_match), guard=guard, settings=settings
    )
    _answer(request, response, publication)
    return publication


@router.post(
    "/publications/{publication_id}/reconcile",
    status_code=status.HTTP_202_ACCEPTED,
    summary="Settle an UNKNOWN publication without sending it again",
    description="lookup: check the recorded Meta ids again. confirmed_published: a person found "
    "the post; give its id, which is verified with Meta before it counts. "
    "confirmed_not_published: a person checked the Page and it is not there; the attempt ends "
    "FAILED and can be retried. The person and note are kept on the attempt.",
    responses={
        **_NOT_FOUND,
        409: {
            "model": ErrorBody,
            "description": "PUBLICATION_STATE_CONFLICT, or RECONCILE_NEEDS_REVIEW (no Meta id "
            "recorded: check the Page and confirm by hand).",
        },
    },
)
async def reconcile_publication(
    publication_id: UUID,
    body: PublicationReconcile,
    ctx: PublicationManager,
    db: DbSession,
    request: Request,
    response: Response,
) -> PublicationRead:
    publication = await publications.reconcile(db, ctx, publication_id, body)
    _answer(request, response, publication)
    return publication


@router.get(
    "/publishing-controls",
    summary="Whether publishing is paused, for all tenants or for this one",
)
async def get_publishing_controls(
    ctx: CreativeReader, db: DbSession, settings: SettingsDep
) -> PublishingControlsRead:
    return await publications.publishing_controls(db, ctx, settings)


@router.post(
    "/publishing-controls/pause",
    summary="Emergency pause: stop all new dispatch for this tenant",
    description="Takes effect on the next dispatch step; nothing is cancelled. Posts already sent "
    "to Meta are not affected.",
)
async def pause_publishing(
    body: PublishingPauseCreate, ctx: PublicationManager, db: DbSession, settings: SettingsDep
) -> PublishingControlsRead:
    return await publications.set_tenant_pause(db, ctx, settings, paused=True, reason=body.reason)


@router.post(
    "/publishing-controls/resume",
    summary="Lift this tenant's emergency pause",
    description="Due posts are sent again; ones that waited longer than the missed window are "
    "BLOCKED (SCHEDULE_MISSED) for a person to retry.",
)
async def resume_publishing(
    ctx: PublicationManager, db: DbSession, settings: SettingsDep
) -> PublishingControlsRead:
    return await publications.set_tenant_pause(db, ctx, settings, paused=False, reason=None)
