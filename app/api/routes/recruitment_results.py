# Recruitment results per campaign code and day (NRC-54, NRC-63): an admin's manual import (off
# by default) and reads. Handlers are thin; app.services.recruitment_results holds the rules.

from typing import Annotated, Any, Final

from fastapi import APIRouter, Depends, Query, Request

from app.api.deps import CreativeReader, DbSession, SettingsDep, require_capability
from app.auth.access import Capability, TenantContext
from app.schemas.common import ErrorBody
from app.schemas.recruitment_results import (
    MAX_CSV_BYTES,
    CsvImportQuery,
    RecruitmentImportPage,
    RecruitmentImportQuery,
    RecruitmentImportReport,
    RecruitmentImportRequest,
    RecruitmentResultPage,
    RecruitmentResultQuery,
    RecruitmentSummaryQuery,
    RecruitmentSummaryRead,
)
from app.services import recruitment_results

router = APIRouter(tags=["recruitment-results"])

# Admins only: the import is a stop-gap while NRC Connect's recruitment module (the system of
# record) is built. Reading follows the ad run results (creative:read, the runs one can see).
RecruitmentAdmin = Annotated[
    TenantContext, Depends(require_capability(Capability.MEMBERSHIP_MANAGE))
]
_IMPORT_ERRORS: Final[dict[int | str, dict[str, Any]]] = {
    413: {"model": ErrorBody, "description": "PAYLOAD_TOO_LARGE: over the API's body limit."},
    422: {
        "model": ErrorBody,
        "description": "RECRUITMENT_FILE_REJECTED: nothing saved; details.reason (NOT_CSV, "
        "NO_HEADER, PATIENT_DATA_COLUMNS, COLUMNS_NOT_AGREED, ROW_LENGTH, EMPTY, TOO_MANY_ROWS, "
        "TOO_LARGE), the column lists and details.import_id (the audit entry). Or an invalid "
        "body (VALIDATION_FAILED).",
    },
    501: {
        "model": ErrorBody,
        "description": "RECRUITMENT_IMPORT_DISABLED: the import is switched off here "
        "(RECRUITMENT_IMPORT_ENABLED, off by default). Nothing is read or audited.",
    },
}
_IMPORT_DESCRIPTION: Final = (
    "Admins only, and only where RECRUITMENT_IMPORT_ENABLED is on (501 otherwise): NRC "
    "Connect's recruitment module is the system of record. Columns: exactly campaign_code, date "
    "(YYYY-MM-DD, the ad account's day, the same days as its spend), lead, contacted, screened, "
    "enrolled, not_eligible, lost: how many people reached each stage group that day. Totals "
    "only: a column that looks like patient data (name, birth date, phone, e-mail, address, "
    "MRN, ...) or any other column refuses the whole file (422). A row whose campaign code is on "
    "no ad run in the tenant (an ad made outside the module) is skipped and listed in "
    "unknown_campaign_codes; the rest go ahead. Any other row problem (a bad date or count, a "
    "day after the ad account's today, the same code and day twice) refuses the run (outcome "
    "REFUSED, nothing saved). dry_run (the default) reports what would change and saves "
    "nothing. A row replaces that day's totals for its code, so the same file again reports "
    "every row unchanged. Every run is audited (GET /recruitment-results/imports)."
)


@router.post(
    "/recruitment-results/import",
    summary="Import recruitment totals per campaign code and day, as JSON rows (dry run first)",
    description=_IMPORT_DESCRIPTION,
    responses=_IMPORT_ERRORS,
)
async def import_recruitment_results(
    body: RecruitmentImportRequest, ctx: RecruitmentAdmin, db: DbSession, settings: SettingsDep
) -> RecruitmentImportReport:
    return await recruitment_results.import_json(db, ctx, body, settings)


@router.post(
    "/recruitment-results/import/csv",
    summary="Import recruitment totals per campaign code and day from a CSV file (dry run first)",
    description=f"The file is the request body, Content-Type text/csv (UTF-8, at most "
    f"{MAX_CSV_BYTES // 1024} KiB, header row first). " + _IMPORT_DESCRIPTION,
    responses=_IMPORT_ERRORS,
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {
                "text/csv": {
                    "schema": {"type": "string"},
                    "example": "campaign_code,date,lead,contacted,screened,enrolled,"
                    "not_eligible,lost\nnrc-3f6b2c1e8d4a,2026-12-15,14,9,6,2,3,1\n",
                }
            },
        }
    },
)
async def import_recruitment_results_csv(
    request: Request,
    query: Annotated[CsvImportQuery, Query()],
    ctx: RecruitmentAdmin,
    db: DbSession,
    settings: SettingsDep,
) -> RecruitmentImportReport:
    media_type = request.headers.get("content-type", "").split(";")[0].strip().lower()
    # The API's body limit (MAX_REQUEST_BODY_BYTES) bounds this read; the service checks the
    # file's own limit.
    raw = await request.body()
    return await recruitment_results.import_csv(
        db,
        ctx,
        raw,
        media_type=media_type,
        label=query.label,
        dry_run=query.dry_run,
        settings=settings,
    )


@router.get(
    "/recruitment-results/imports",
    summary="Write runs, newest first: imports (applied, dry runs, refused) and module writes",
    description="Admins. Who wrote which totals and when, from which source (manual_import or "
    "recruitment_module), with the outcome and counts. Readable while the import is off.",
)
async def list_recruitment_imports(
    query: Annotated[RecruitmentImportQuery, Query()], ctx: RecruitmentAdmin, db: DbSession
) -> RecruitmentImportPage:
    return await recruitment_results.list_imports(db, ctx, query)


@router.get(
    "/recruitment-results",
    summary="Recorded totals per campaign code and day, by stage group",
    description="Codes of the ad runs you can see, ordered by day then code, with the source "
    "that wrote them. A day without a row was not reported (not zero).",
)
async def list_recruitment_results(
    query: Annotated[RecruitmentResultQuery, Query()], ctx: CreativeReader, db: DbSession
) -> RecruitmentResultPage:
    return await recruitment_results.list_results(db, ctx, query)


@router.get(
    "/recruitment-results/summary",
    summary="Spend, leads, screened, enrolled and cost per enrolled per study and per site",
    description="Over the ad runs you can see that have a campaign code: each run's ad spend "
    "(synced from Meta) and the recorded totals for the window's days (the ad accounts' days). "
    "Sites are the runs' site presets. recruitment.status NOT_REPORTED means nothing recorded "
    "yet (never 0).",
)
async def get_recruitment_summary(
    query: Annotated[RecruitmentSummaryQuery, Query()], ctx: CreativeReader, db: DbSession
) -> RecruitmentSummaryRead:
    return await recruitment_results.summary(db, ctx, query)
