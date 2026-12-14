# Running a published Page post as a Meta ad (NRC-52): ad runs, the emergency stop and the
# study's ad settings. Handlers are thin; app.services.ad_runs holds the rules.

import re
from datetime import datetime
from typing import Annotated, Any, Final
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, Response, status

from app.api.deps import (
    ApprovalDecider,
    CreativeReader,
    DbSession,
    IdempotencyKey,
    IfMatch,
    OptionalStorageDep,
    PublicationManager,
    SettingsDep,
    require_any_capability,
    require_capability,
)
from app.auth.access import Capability, TenantContext
from app.core.crypto import TokenCipher
from app.core.errors import FeatureNotAvailableError, VersionRequiredError
from app.models.ad_runs import AdRunState
from app.schemas.ad_runs import (
    AdBudgetChangeCreate,
    AdControlsRead,
    AdRunCreate,
    AdRunEventList,
    AdRunPage,
    AdRunRead,
    AdRunResultsRead,
    AdStopCreate,
    StudyAdSettingsRead,
    StudyAdSettingsWrite,
)
from app.schemas.common import ErrorBody
from app.services import ad_runs
from app.services.ad_audience import build_audience_policy
from app.services.providers.meta_ads_api import MetaAdsApi

router = APIRouter(tags=["ads"])

_IF_MATCH: Final = re.compile(r'"([1-9][0-9]{0,8})"')
AdsAdmin = Annotated[TenantContext, Depends(require_capability(Capability.MEMBERSHIP_MANAGE))]
# Pausing and stopping stop spend: publishers and approvers may both do it; admins may stop.
AdsPauser = Annotated[
    TenantContext,
    Depends(require_any_capability(Capability.PUBLICATION_MANAGE, Capability.APPROVAL_DECIDE)),
]
AdsStopper = Annotated[
    TenantContext,
    Depends(
        require_any_capability(
            Capability.PUBLICATION_MANAGE,
            Capability.APPROVAL_DECIDE,
            Capability.MEMBERSHIP_MANAGE,
        )
    ),
]
_RUN: Final[dict[int | str, dict[str, Any]]] = {
    404: {"model": ErrorBody, "description": "Ad run not found or not visible to you."}
}
_VERSIONED: Final[dict[int | str, dict[str, Any]]] = {
    **_RUN,
    412: {"model": ErrorBody, "description": "VERSION_CONFLICT: reload; details.current_version."},
    428: {"model": ErrorBody, "description": "If-Match missing or malformed."},
}
_META: Final[dict[int | str, dict[str, Any]]] = {
    501: {"model": ErrorBody, "description": "Ads are off here (ADS_MODE=off)."},
    502: {
        "model": ErrorBody,
        "description": "META_REFUSED: Meta refused the change (details.meta_code); nothing "
        "changed.",
    },
}
_STATE: Final[dict[int | str, dict[str, Any]]] = {
    409: {
        "model": ErrorBody,
        "description": "AD_RUN_STATE_CONFLICT (details.state, details.pending_operation), "
        "AD_NOT_ALLOWED (details.reason), ADS_STOPPED or SPEND_CAP_EXCEEDED.",
    }
}


async def get_ads_runtime(
    request: Request, settings: SettingsDep, storage: OptionalStorageDep
) -> ad_runs.AdsRuntime:
    """The Marketing API (live or the labelled simulator) and what changing ads needs."""
    api: MetaAdsApi | None = request.app.state.meta_ads_api
    if settings.ads_mode == "off" or api is None or settings.token_encryption_key is None:
        raise FeatureNotAvailableError("Running ads is not enabled here (ADS_MODE).")
    return ad_runs.AdsRuntime(
        api=api,
        cipher=TokenCipher(settings.token_encryption_key),
        settings=settings,
        audience=build_audience_policy(settings),
        guard=request.app.state.approval_guard,
        media=storage,
    )


AdsRuntimeDep = Annotated[ad_runs.AdsRuntime, Depends(get_ads_runtime)]


def _version(if_match: str | None) -> int | None:
    if if_match is None:
        return None
    match = _IF_MATCH.fullmatch(if_match.strip())
    if match is None:
        raise VersionRequiredError('If-Match must be one quoted version number, e.g. "3".')
    return int(match.group(1))


def _answer(request: Request, response: Response, run: AdRunRead) -> AdRunRead:
    response.headers["ETag"] = f'"{run.version}"'
    response.headers["Location"] = request.app.url_path_for(
        "get_ad_run", ad_run_id=str(run.ad_run_id)
    )
    return run


@router.post(
    "/ad-runs",
    status_code=status.HTTP_201_CREATED,
    summary="Run a published, approved Facebook post as a Meta ad, created PAUSED",
    description="Creates a campaign, ad set, creative (the existing post, object_story_id) and "
    "ad on the social set's ad account (NRC-51), all PAUSED: nothing delivers until a second "
    "person activates it. Checks first: post PUBLISHED, NRC-12 approval still fresh, study "
    "recruiting with a monthly spend cap (the IRB number is optional, NRC-65), ad account "
    "manageable, the post's caption, headline and image text (NRC-53), audience (NRC-53: the "
    "study's sites and approved ages), budget and dates, cap. A failed or unknown Meta step "
    "is returned as state FAILED or UNKNOWN (retry or reconcile). The same Idempotency-Key and "
    "body return the original with Idempotent-Replayed: true and call Meta again never.",
    responses={
        404: {"model": ErrorBody, "description": "Publication not found or not visible."},
        409: {
            "model": ErrorBody,
            "description": "AD_NOT_ALLOWED (details.reason), AD_RUN_EXISTS "
            "(details.ad_run_id), ADS_STOPPED, SPEND_CAP_EXCEEDED, or Idempotency-Key reused. "
            "details.reason AUDIENCE_NOT_ALLOWED carries details.rule (SITE_PRESET_UNKNOWN, "
            "SITE_NOT_IN_STUDY, RADIUS, AGE_RANGE, STUDY_AGE_RANGE_MISSING, AGE_RANGE_EMPTY, "
            "AGE_OUTSIDE_STUDY, AUDIENCE_INTERESTS_NOT_ALLOWED, AUDIENCE_INTEREST_DENIED) and "
            "details.evidence (an object; its keys depend on the rule). details.reason "
            "AD_COPY_NOT_ALLOWED carries details.rule (AD_COPY_PERSONAL_ATTRIBUTE, "
            "AD_COPY_PAYMENT_EMPHASIS) and details.evidence {field, excerpt, explanation, "
            "policy_rule}; the post's own copy must change first.",
        },
        422: {"model": ErrorBody, "description": "AD_INPUT_INVALID (details.field)."},
        501: _META[501],
    },
)
async def create_ad_run(
    body: AdRunCreate,
    ctx: PublicationManager,
    db: DbSession,
    rt: AdsRuntimeDep,
    idempotency_key: IdempotencyKey,
    request: Request,
    response: Response,
) -> AdRunRead:
    run, replayed = await ad_runs.create_run(db, ctx, rt, body, idempotency_key)
    if replayed:
        response.headers["Idempotent-Replayed"] = "true"
    return _answer(request, response, run)


@router.get("/ad-runs", summary="Ad runs, newest first; reading never calls Meta")
async def list_ad_runs(
    ctx: CreativeReader,
    db: DbSession,
    state: Annotated[AdRunState | None, Query()] = None,
    study_id: Annotated[UUID | None, Query()] = None,
    before: Annotated[datetime | None, Query(description="next_before from the last page.")] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
) -> AdRunPage:
    return await ad_runs.list_runs(
        db, ctx, state=state, study_id=study_id, before=before, limit=limit
    )


@router.get("/ad-runs/{ad_run_id}", summary="One ad run", responses=_RUN)
async def get_ad_run(
    ad_run_id: UUID, ctx: CreativeReader, db: DbSession, response: Response
) -> AdRunRead:
    run = await ad_runs.get_run(db, ctx, ad_run_id)
    response.headers["ETag"] = f'"{run.version}"'
    return run


@router.get(
    "/ad-runs/{ad_run_id}/results",
    summary="What one ad brought in: spend, clicks, leads, screened, enrolled (NRC-63, NRC-54)",
    description="From NRC-54's synced Meta figures for the run's ad; reading never calls Meta. "
    "days_synced 0 means no figures yet (the ad isn't on Meta or the first sync hasn't run). "
    "recruitment has NRC's imported totals for the run's campaign code (every day) and the cost "
    "per enrolled; status NOT_REPORTED (null counts) until NRC's figures are imported.",
    responses=_RUN,
)
async def get_ad_run_results(
    ad_run_id: UUID, ctx: CreativeReader, db: DbSession
) -> AdRunResultsRead:
    return await ad_runs.get_results(db, ctx, ad_run_id)


@router.get(
    "/ad-runs/{ad_run_id}/events",
    summary="Audit of an ad run: who did what and when",
    responses=_RUN,
)
async def list_ad_run_events(ad_run_id: UUID, ctx: CreativeReader, db: DbSession) -> AdRunEventList:
    return await ad_runs.list_events(db, ctx, ad_run_id)


@router.post(
    "/ad-runs/{ad_run_id}/activate",
    summary="Activate a PAUSED ad (second person, approval:decide)",
    description="Requires If-Match. Not the person who created it (403 SECOND_PERSON_REQUIRED). "
    "Re-checks the stop, the approval, the copy and audience rules (NRC-53: 409 AD_NOT_ALLOWED "
    "with details.reason AD_COPY_NOT_ALLOWED or AUDIENCE_NOT_ALLOWED, details.rule and "
    "details.evidence, as on create), recruitment, the spend cap and ad account, then sets "
    "ad, ad set and campaign ACTIVE on Meta. Who and when are recorded.",
    responses={**_VERSIONED, **_STATE, **_META},
)
async def activate_ad_run(
    ad_run_id: UUID,
    ctx: ApprovalDecider,
    db: DbSession,
    rt: AdsRuntimeDep,
    request: Request,
    response: Response,
    if_match: IfMatch = None,
) -> AdRunRead:
    run = await ad_runs.activate(db, ctx, rt, ad_run_id, _version(if_match))
    return _answer(request, response, run)


@router.post(
    "/ad-runs/{ad_run_id}/resume",
    summary="Resume a paused ad (same rules as activate)",
    description="A paused ad only spends again when a second person with approval:decide "
    "resumes it; every activation check runs again, including the copy and audience rules "
    "(409 AD_NOT_ALLOWED with details.reason AD_COPY_NOT_ALLOWED or AUDIENCE_NOT_ALLOWED, "
    "details.rule and details.evidence).",
    responses={**_VERSIONED, **_STATE, **_META},
)
async def resume_ad_run(
    ad_run_id: UUID,
    ctx: ApprovalDecider,
    db: DbSession,
    rt: AdsRuntimeDep,
    request: Request,
    response: Response,
    if_match: IfMatch = None,
) -> AdRunRead:
    run = await ad_runs.activate(db, ctx, rt, ad_run_id, _version(if_match), resume=True)
    return _answer(request, response, run)


@router.post(
    "/ad-runs/{ad_run_id}/pause",
    summary="Pause an ad (its campaign) on Meta",
    description="No If-Match: stopping spend never waits for a reload. Takes over an "
    "activation or budget change in flight. Harmless on a paused ad.",
    responses={**_RUN, **_META},
)
async def pause_ad_run(
    ad_run_id: UUID,
    ctx: AdsPauser,
    db: DbSession,
    rt: AdsRuntimeDep,
    request: Request,
    response: Response,
) -> AdRunRead:
    run = await ad_runs.pause(db, ctx, rt, ad_run_id)
    return _answer(request, response, run)


@router.post(
    "/ad-runs/{ad_run_id}/retry",
    summary="Continue creating a FAILED ad run from the step that failed",
    description="Requires If-Match. Objects already on Meta are kept, never created again.",
    responses={**_VERSIONED, **_STATE, **_META},
)
async def retry_ad_run(
    ad_run_id: UUID,
    ctx: PublicationManager,
    db: DbSession,
    rt: AdsRuntimeDep,
    request: Request,
    response: Response,
    if_match: IfMatch = None,
) -> AdRunRead:
    run = await ad_runs.retry(db, ctx, rt, ad_run_id, _version(if_match))
    return _answer(request, response, run)


@router.post(
    "/ad-runs/{ad_run_id}/reconcile",
    summary="Settle an UNKNOWN ad run by asking Meta, never by sending again",
    description="Creation: looks the step's object up by its name and stores it if found, then "
    "creation continues. Activate, pause or budget: reads the campaign status and ad set "
    "budget. Refused while the call may still be running (ADS_IN_FLIGHT_GRACE_SECONDS).",
    responses={**_RUN, **_STATE, **_META},
)
async def reconcile_ad_run(
    ad_run_id: UUID,
    ctx: PublicationManager,
    db: DbSession,
    rt: AdsRuntimeDep,
    request: Request,
    response: Response,
) -> AdRunRead:
    run = await ad_runs.reconcile(db, ctx, rt, ad_run_id)
    return _answer(request, response, run)


@router.post(
    "/ad-runs/{ad_run_id}/budget-change",
    summary="Ask for a new budget; a second person approves it",
    description="Requires If-Match. Same budget type. Checked against the bounds and the "
    "study's monthly cap now and again at approval. Nothing changes on Meta yet.",
    responses={
        **_VERSIONED,
        **_STATE,
        422: {"model": ErrorBody, "description": "AD_INPUT_INVALID."},
        501: _META[501],
    },
)
async def request_ad_budget_change(
    ad_run_id: UUID,
    body: AdBudgetChangeCreate,
    ctx: PublicationManager,
    db: DbSession,
    rt: AdsRuntimeDep,
    request: Request,
    response: Response,
    if_match: IfMatch = None,
) -> AdRunRead:
    run = await ad_runs.request_budget_change(
        db, ctx, rt, ad_run_id, body.budget_amount, _version(if_match)
    )
    return _answer(request, response, run)


@router.post(
    "/ad-runs/{ad_run_id}/budget-change/approve",
    summary="Approve the waiting budget change and apply it on Meta (second person)",
    description="Requires If-Match. approval:decide, not the requester (403 "
    "SECOND_PERSON_REQUIRED).",
    responses={**_VERSIONED, **_STATE, **_META},
)
async def approve_ad_budget_change(
    ad_run_id: UUID,
    ctx: ApprovalDecider,
    db: DbSession,
    rt: AdsRuntimeDep,
    request: Request,
    response: Response,
    if_match: IfMatch = None,
) -> AdRunRead:
    run = await ad_runs.approve_budget_change(db, ctx, rt, ad_run_id, _version(if_match))
    return _answer(request, response, run)


@router.post(
    "/ad-runs/{ad_run_id}/budget-change/reject",
    summary="Drop the waiting budget change (an approver, or the requester withdrawing it)",
    responses={**_VERSIONED, **_STATE, 501: _META[501]},
)
async def reject_ad_budget_change(
    ad_run_id: UUID,
    ctx: AdsPauser,
    db: DbSession,
    rt: AdsRuntimeDep,
    request: Request,
    response: Response,
    if_match: IfMatch = None,
) -> AdRunRead:
    run = await ad_runs.reject_budget_change(db, ctx, rt, ad_run_id, _version(if_match))
    return _answer(request, response, run)


@router.get("/ad-controls", summary="Ads mode and whether this tenant's ads are stopped")
async def get_ad_controls(
    ctx: CreativeReader, db: DbSession, settings: SettingsDep
) -> AdControlsRead:
    return await ad_runs.controls(db, ctx, settings)


@router.post(
    "/ad-controls/stop",
    summary="Emergency stop: pause every ad of this tenant on Meta",
    description="Recorded first (nothing can be activated while stopped), then every ad that "
    "may be delivering is paused; pause_results lists each, and the worker keeps pausing any "
    "that failed.",
    responses={501: _META[501]},
)
async def stop_ads(
    body: AdStopCreate, ctx: AdsStopper, db: DbSession, rt: AdsRuntimeDep
) -> AdControlsRead:
    return await ad_runs.emergency_stop(db, ctx, rt, body.reason)


@router.post(
    "/ad-controls/lift",
    summary="Lift the emergency stop; nothing is resumed",
    description="Each ad stays paused until a second person activates it again.",
)
async def lift_ad_stop(ctx: AdsStopper, db: DbSession, settings: SettingsDep) -> AdControlsRead:
    return await ad_runs.lift_stop(db, ctx, settings)


@router.get(
    "/studies/{study_id}/ad-settings",
    summary="A study's monthly ad spend cap, optional IRB number and apply page",
    responses={404: {"model": ErrorBody, "description": "Study or its ad settings not found."}},
)
async def get_study_ad_settings(
    study_id: UUID, ctx: CreativeReader, db: DbSession, response: Response
) -> StudyAdSettingsRead:
    found = await ad_runs.get_study_settings(db, ctx, study_id)
    response.headers["ETag"] = f'"{found.version}"'
    return found


@router.put(
    "/studies/{study_id}/ad-settings",
    summary="Set a study's monthly ad spend cap, optional IRB number and apply page (tenant admin)",
    description="The first write needs no If-Match; changing them needs it. The cap is in the "
    "ad account currency's basic unit (cents for USD) per calendar month (UTC). The IRB number "
    "is optional (NRC-65): omit it, or send null or blank, when the study has none; a PUT "
    "without it clears a stored one. Ads never wait for it. apply_url is the study's page on "
    "NRC's Apply to Study site; its host must be in ADS_APPLY_HOSTS.",
    responses={
        404: {"model": ErrorBody, "description": "Study not found."},
        409: {
            "model": ErrorBody,
            "description": "AD_NOT_ALLOWED with details.reason APPLY_LINK_NOT_ALLOWED: the apply "
            "page's host is not allowed.",
        },
        412: _VERSIONED[412],
        428: _VERSIONED[428],
    },
)
async def put_study_ad_settings(
    study_id: UUID,
    body: StudyAdSettingsWrite,
    ctx: AdsAdmin,
    db: DbSession,
    response: Response,
    settings: SettingsDep,
    if_match: IfMatch = None,
) -> StudyAdSettingsRead:
    saved = await ad_runs.put_study_settings(db, ctx, study_id, body, _version(if_match), settings)
    response.headers["ETag"] = f'"{saved.version}"'
    return saved
