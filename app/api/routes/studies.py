# Studies, their approved snapshots, and the formats and limits drafts follow.

from typing import Annotated, Any, Final
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Response, status
from pydantic import AwareDatetime

from app.api.deps import CreativeReader, DbSession, RequestTime, TenantCtx, require_capability
from app.auth.access import Capability, TenantContext
from app.schemas.common import ErrorBody
from app.schemas.studies import (
    PlatformCapabilities,
    StudyPage,
    StudyRead,
    StudySearchPage,
    StudySearchQuery,
    StudySnapshotPage,
)
from app.schemas.study_admin import (
    StudyCreate,
    StudyImportReport,
    StudyImportRequest,
    StudyImportRunPage,
    StudySaved,
    StudySaveResult,
    StudySnapshotWrite,
)
from app.services import studies, study_admin

router = APIRouter(tags=["studies"])

# Studies are tenant set-up, like ad accounts: the tenant admin saves them (NRC-72).
StudyAdmin = Annotated[TenantContext, Depends(require_capability(Capability.MEMBERSHIP_MANAGE))]

_NOT_FOUND: Final[dict[int | str, dict[str, Any]]] = {
    404: {"model": ErrorBody, "description": "Study not found or not permitted."}
}
_REFUSED: Final[dict[int | str, dict[str, Any]]] = {
    409: {
        "model": ErrorBody,
        "description": "STUDY_SNAPSHOT_REFUSED: the save would change, roll back or mix approved "
        "snapshots, or leaves an optional fact unknown (reason UNKNOWN_FACTS, the facts named in "
        "details.unknown_facts: give each a value or list it in facts.confirmed_none); "
        "details.reason says which.",
    }
}


@router.get(
    "/studies",
    summary="Studies the caller may use, by title",
    description="Each study says whether it accepts new drafts (availability) and carries its "
    "latest approved snapshot. Closed studies are listed so their drafts stay reachable.",
)
async def list_studies(
    ctx: CreativeReader,
    db: DbSession,
    cursor: Annotated[UUID | None, Query(description="next_cursor from the last page.")] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
) -> StudyPage:
    return await studies.list_studies(db, ctx, after=cursor, limit=limit)


@router.post(
    "/studies",
    summary="Create a study with its first approved snapshot",
    description="Admins only. The facts must already be approved (approved_by, approved_at). "
    "Every active member of the tenant can use the new study. A source id that already has a "
    "study is refused: save a new snapshot of that study instead.",
    status_code=status.HTTP_201_CREATED,
    responses=_REFUSED,
)
async def create_study(body: StudyCreate, ctx: StudyAdmin, db: DbSession) -> StudySaved:
    return await study_admin.create_study(db, ctx, body)


@router.post(
    "/studies/import",
    summary="Import studies from an eClinPro CSV export (dry run first)",
    description="Admins only. With commit false (the default) every row is checked and the "
    "report says what would happen; nothing is saved. With commit true the file is saved only "
    "if no row is refused. Importing the same file again reports its rows unchanged. A file "
    "with an unknown or patient-data column is refused (422 STUDY_FILE_REJECTED).",
    responses={422: {"model": ErrorBody, "description": "STUDY_FILE_REJECTED or invalid body."}},
)
async def import_studies(
    body: StudyImportRequest, ctx: StudyAdmin, db: DbSession
) -> StudyImportReport:
    return await study_admin.import_csv(db, ctx, body)


# Before /studies/{study_id}, so "imports" is never read as a study id.
@router.get(
    "/studies/imports",
    summary="Committed CSV imports, newest first",
    description="Admins only. One record per import sent with commit true: who ran it, when, "
    "the file's sha256 (the file is not kept) and its row counts. A run refused whole saved "
    "nothing; its counts are what the report said. Dry runs are not recorded.",
)
async def list_study_imports(
    ctx: StudyAdmin,
    db: DbSession,
    cursor: Annotated[
        AwareDatetime | None, Query(description="next_cursor from the last page.")
    ] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
) -> StudyImportRunPage:
    return await study_admin.list_import_runs(db, ctx, before=cursor, limit=limit)


@router.post(
    "/studies/{study_id}/snapshots",
    summary="Save edited facts as the study's next snapshot",
    description="Admins only. Earlier snapshots never change: drafts, validation runs and jobs "
    "keep the snapshot they were made with. The same facts saved again are reported unchanged "
    "(200); a new version answers 201.",
    status_code=status.HTTP_201_CREATED,
    responses={
        200: {"model": StudySaved, "description": "Unchanged: nothing was saved."},
        **_NOT_FOUND,
        **_REFUSED,
    },
)
async def add_study_snapshot(
    study_id: UUID, body: StudySnapshotWrite, ctx: StudyAdmin, db: DbSession, response: Response
) -> StudySaved:
    saved = await study_admin.add_snapshot(db, ctx, study_id, body)
    if saved.result is StudySaveResult.UNCHANGED:
        response.status_code = status.HTTP_200_OK
    return saved


@router.post(
    "/studies/search",
    summary="Search the studies, one numbered page at a time",
    description="Read-only, so no Idempotency-Key; a POST like the other list searches. Lists "
    "the studies the caller may use, each as GET /studies gives it. availability is read at "
    "the time of the request. approved_from and approved_to filter on the latest snapshot's "
    "approval, as whole UTC days with both ends included; studies without an approved "
    "snapshot match no date range and sort last by approved_at in either direction. A page "
    "past the end returns the last page. Ties sort by study_id.",
    responses={422: {"model": ErrorBody, "description": "Unknown field, sort or page size."}},
)
async def search_studies(
    body: StudySearchQuery, ctx: CreativeReader, db: DbSession, now: RequestTime
) -> StudySearchPage:
    return await studies.search_studies(db, ctx, body, now)


@router.get(
    "/studies/{study_id}", summary="One study and its latest snapshot", responses=_NOT_FOUND
)
async def get_study(study_id: UUID, ctx: CreativeReader, db: DbSession) -> StudyRead:
    return await studies.get_study(db, ctx, study_id)


@router.get(
    "/studies/{study_id}/snapshots",
    summary="Approved snapshots of a study, newest first",
    description="Snapshots never change. A draft keeps the snapshot it was created with, so a "
    "newer snapshot does not change existing drafts, validation runs or jobs.",
    responses=_NOT_FOUND,
)
async def list_study_snapshots(
    study_id: UUID,
    ctx: CreativeReader,
    db: DbSession,
    cursor: Annotated[
        int | None, Query(ge=1, description="next_cursor from the last page.")
    ] = None,
    limit: Annotated[int, Query(ge=1, le=50)] = 20,
) -> StudySnapshotPage:
    return await studies.list_snapshots(db, ctx, study_id, before=cursor, limit=limit)


@router.get("/capabilities", summary="Languages, post formats and text limits for drafts")
async def get_capabilities(ctx: TenantCtx) -> PlatformCapabilities:
    # Same for every tenant today; tenant-scoped so per-tenant formats can follow.
    return studies.platform_capabilities()
