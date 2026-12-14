"""Run a published, approved Facebook Page post as a Meta ad (NRC-52).

Flow: create (campaign, ad set, creative, ad, all PAUSED) -> a second person with
approval:decide activates -> pause / resume / budget change (second person) -> the tenant's
emergency stop pauses everything; the worker pauses ads of studies that stop recruiting.

Never twice on Meta: every Meta object's name carries the run id, the step in flight is
committed before each Meta call and its id right after. When an answer is lost the run is
UNKNOWN and reconcile looks the object up by name (or reads the campaign) instead of sending
again. Changes to live ads are claimed under the row lock with a claim id, so a pause always
wins over an activation racing it. A pause Meta did not confirm (its answer lost, or the re-pause
after a late activation failing) leaves the run UNKNOWN with a PAUSE claim, which the worker's
sweep retries until Meta confirms it.
"""

import logging
import re
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Final, Protocol
from urllib.parse import urlencode, urlsplit
from uuid import UUID, uuid4

import httpx
from pydantic import SecretStr
from sqlalchemy import ColumnElement, Row, Select, exists, func, insert, or_, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.auth.access import Capability, TenantContext
from app.core.config import Settings
from app.core.crypto import TokenCipher, TokenDecryptError
from app.core.errors import (
    AdInputError,
    AdNotAllowedError,
    AdRunExistsError,
    AdRunStateError,
    AdsStoppedError,
    AppError,
    ConflictError,
    IdempotencyKeyReusedError,
    MetaAdsRefusedError,
    NotFoundError,
    PermissionDeniedError,
    SecondPersonRequiredError,
    SpendCapExceededError,
    VersionConflictError,
    VersionRequiredError,
)
from app.db.session import bind_tenant
from app.models import (
    AdDailyMetric,
    AdRun,
    AdRunEvent,
    ChannelAccount,
    Creative,
    CreativeVersion,
    IdempotencyRecord,
    Publication,
    SocialSetAccount,
    SocialSetAdAccount,
    StudyAdSettings,
    StudySnapshot,
    TenantAdControl,
)
from app.models.ad_runs import (
    AD_STATE_MESSAGE_MAX_CHARS,
    AdOperation,
    AdRunAction,
    AdRunState,
    AdStep,
    BudgetType,
    PauseReason,
)
from app.models.ad_spend import MetricLevel
from app.models.channel_accounts import AccountChannel
from app.models.enums import RecruitmentPhase
from app.models.publications import PublicationState
from app.models.studies import STUDY_NOT_READY
from app.schemas.ad_runs import (
    AdAudienceRead,
    AdControlsRead,
    AdOperatorAction,
    AdPauseOutcome,
    AdRunCreate,
    AdRunEventList,
    AdRunEventRead,
    AdRunPage,
    AdRunRead,
    AdRunResultsRead,
    MetaIdsRead,
    PendingBudgetRead,
    StudyAdSettingsRead,
    StudyAdSettingsWrite,
)
from app.schemas.channel_capabilities import ContentType, Network
from app.schemas.tenancy import StudyFacts
from app.services import (
    account_access,
    idempotency,
    meta_ads,
    publications,
    recruitment_figures,
)
from app.services.ad_audience import (
    Audience,
    AudiencePolicy,
    AudienceRequest,
    build_audience_policy,
)
from app.services.ad_budget import RunBudget, cap_breach
from app.services.ad_copy import check_ad_copy
from app.services.creative_owners import owner_of
from app.services.paging import newest_first_page
from app.services.providers.meta_ads_api import (
    AdSetSpec,
    AdSpec,
    CampaignSpec,
    CreativeSpec,
    LinkAdSpec,
    MetaAdsApi,
    MetaAdsError,
    build_meta_ads_api,
)
from app.services.publication_approval import ApprovalGuard
from app.services.publication_checks import (
    ContentTarget,
    MediaObject,
    PublicationBlockedError,
    check_content,
)
from app.services.storage import StorageError

logger = logging.getLogger(__name__)

CREATE_ROUTE: Final = "POST /ad-runs"
OBJECT_STORY_ID: Final = re.compile(r"[0-9]{1,64}_[0-9]{1,64}", re.ASCII)
_STEP_ORDER: Final = (AdStep.CAMPAIGN, AdStep.AD_SET, AdStep.CREATIVE, AdStep.AD)
# Objective by what the post carries (docs/ads.md): a post with NRC's apply link sends traffic
# there; a post without a link can only be promoted for engagement.
TRAFFIC: Final = ("OUTCOME_TRAFFIC", "LINK_CLICKS")
ENGAGEMENT: Final = ("OUTCOME_ENGAGEMENT", "POST_ENGAGEMENT")
# A start this far in the past is a stale form, not a choice.
_START_SKEW: Final = timedelta(minutes=10)
_MIN_REMAINING: Final = timedelta(hours=1)
_DAILY_MIN_RUN: Final = timedelta(hours=24)
# Runs that can still spend: anything but a FAILED run with no ad set on Meta.
_CAN_SPEND: Final = or_(AdRun.state != AdRunState.FAILED, AdRun.meta_ad_set_id.is_not(None))
_DELIVERING: Final = frozenset({AdRunState.ACTIVE, AdRunState.UNKNOWN})
_TO_PAUSE: Final = text("SELECT ad_run_id, tenant_id, reason FROM ad_runs_to_pause(:batch)")
# A stop Meta has not confirmed: the run is UNKNOWN with a PAUSE claim until the worker's retry
# (or a pause, the emergency stop or reconcile) settles it.
PAUSE_UNCONFIRMED: Final = "PAUSE_UNCONFIRMED"
PAUSE_REFUSED: Final = "PAUSE_REFUSED"
# UNKNOWN codes where the campaign may be live on Meta.
_MAY_SPEND_CODES: Final = frozenset({"ACTIVATION_UNCONFIRMED", PAUSE_UNCONFIRMED, PAUSE_REFUSED})
_STOP_RETRYING: Final = (
    "Meta did not confirm the pause yet: the ad may still be spending. The worker keeps "
    "retrying the pause."
)
_STOP_REFUSED: Final = (
    "The ad was paused while it was being activated, and Meta refused the pause: it may still "
    "be spending. Pause the campaign in Meta Ads Manager, then press Pause again."
)
_STOP_UNCONFIRMED: Final = (
    "The ad was paused while it was being activated, but Meta did not confirm the pause: it may "
    "still be spending until Meta confirms. The worker keeps retrying the pause."
)


def utc_now() -> datetime:
    return datetime.now(UTC)


class MediaLinks(Protocol):
    """Signs a short-lived URL to a stored file (ObjectStorage)."""

    @property
    def bucket(self) -> str: ...

    async def presigned_get(
        self, key: str, *, version_id: str | None = None, expires_in: int
    ) -> str: ...


@dataclass(frozen=True, slots=True)
class AdsRuntime:
    """What changing ads needs: the Marketing API (live or the labelled simulator), the token
    key, the settings, the audience policy (NRC-53 seam) and NRC-12's approval guard."""

    api: MetaAdsApi
    cipher: TokenCipher
    settings: Settings
    audience: AudiencePolicy
    guard: ApprovalGuard | None
    clock: Callable[[], datetime] = utc_now
    # NRC-63: signs the URL Meta fetches a link ad's approved image from. None: a link ad's
    # creative step fails with MEDIA_STORAGE_UNAVAILABLE (nothing else needs it).
    media: MediaLinks | None = None


# ---- Reading


def _visible(ctx: TenantContext) -> tuple[ColumnElement[bool], ...]:
    # Tenant, the study and the Page's groups (NRC-31): anything else answers 404.
    account_visible = exists(
        select(ChannelAccount.id).where(
            ChannelAccount.tenant_id == AdRun.tenant_id,
            ChannelAccount.id == AdRun.channel_account_id,
            account_access.visible_accounts(ctx),
        )
    )
    return (AdRun.tenant_id == ctx.tenant_id, AdRun.study_id.in_(ctx.study_ids), account_visible)


def visible_runs(ctx: TenantContext) -> tuple[ColumnElement[bool], ...]:
    # The ad runs ctx may see, for readers outside this module (NRC-54's recruitment results).
    return _visible(ctx)


async def _find(db: AsyncSession, ctx: TenantContext, run_id: UUID, *, lock: bool = False) -> AdRun:
    query: Select[AdRun] = (
        select(AdRun)
        .where(*_visible(ctx), AdRun.id == run_id)
        .execution_options(populate_existing=True)
    )
    if lock:
        query = query.with_for_update(of=AdRun)
    run = await db.scalar(query)
    if run is None:
        raise NotFoundError("Ad run not found.")
    return run


async def _locked(db: AsyncSession, tenant_id: UUID, run_id: UUID) -> AdRun:
    run = await db.scalar(
        select(AdRun)
        .where(AdRun.tenant_id == tenant_id, AdRun.id == run_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if run is None:
        raise NotFoundError("Ad run not found.")
    return run


def to_read(run: AdRun) -> AdRunRead:
    pending_budget = None
    if (
        run.pending_budget_amount is not None
        and run.budget_requested_by is not None
        and run.budget_requested_at is not None
    ):
        pending_budget = PendingBudgetRead(
            budget_amount=run.pending_budget_amount,
            requested_by=run.budget_requested_by,
            requested_at=run.budget_requested_at,
        )
    return AdRunRead(
        ad_run_id=run.id,
        publication_id=run.publication_id,
        study_id=run.study_id,
        approval_id=run.approval_id,
        social_set_id=run.social_set_id,
        state=run.state,
        state_code=run.state_code,
        state_message=run.state_message,
        pause_reason=run.pause_reason,
        pending_operation=run.pending_operation,
        pending_step=run.pending_step,
        may_be_spending=run.state is AdRunState.ACTIVE
        or (run.state is AdRunState.UNKNOWN and run.state_code in _MAY_SPEND_CODES),
        operator_action=AdOperatorAction.PAUSE_IN_ADS_MANAGER
        if run.state is AdRunState.UNKNOWN and run.state_code == PAUSE_REFUSED
        else None,
        version=run.version,
        objective=run.objective,
        optimization_goal=run.optimization_goal,
        audience=AdAudienceRead(
            site_key=run.site_key,
            site_label=run.site_label,
            latitude=run.latitude,
            longitude=run.longitude,
            radius_miles=run.radius_miles,
            age_min=run.age_min,
            age_max=run.age_max,
        ),
        budget_type=run.budget_type,
        budget_amount=run.budget_amount,
        currency=run.currency,
        start_at=run.start_at,
        end_at=run.end_at,
        apply_url=run.apply_url,
        campaign_code=run.campaign_code,
        pending_budget=pending_budget,
        meta=MetaIdsRead(
            ad_account_id=run.meta_ad_account_id,
            campaign_id=run.meta_campaign_id,
            ad_set_id=run.meta_ad_set_id,
            creative_id=run.meta_creative_id,
            ad_id=run.meta_ad_id,
            object_story_id=run.object_story_id,
        ),
        simulated=run.simulated,
        created_by=run.created_by,
        created_at=run.created_at,
        activated_by=run.activated_by,
        activated_at=run.activated_at,
        paused_by=run.paused_by,
        paused_at=run.paused_at,
        updated_at=run.updated_at,
    )


async def get_run(db: AsyncSession, ctx: TenantContext, run_id: UUID) -> AdRunRead:
    return to_read(await _find(db, ctx, run_id))


async def get_results(db: AsyncSession, ctx: TenantContext, run_id: UUID) -> AdRunResultsRead:
    """What one ad brought in (NRC-63): NRC-54's synced Meta figures for the run's ad id.

    Zeros with days_synced 0 before the ad exists on Meta or before the first sync, never a
    guess. Leads, screened and enrolled are the recorded totals for the run's campaign code
    (every day), NOT_REPORTED until some are recorded; cost per enrolled is the ad's spend over
    them.
    """
    run = await _find(db, ctx, run_id)
    totals = None
    if run.meta_ad_id is not None:
        totals = (
            await db.execute(
                select(
                    func.coalesce(func.sum(AdDailyMetric.spend), 0).label("spend"),
                    func.coalesce(func.sum(AdDailyMetric.impressions), 0).label("impressions"),
                    func.coalesce(func.sum(AdDailyMetric.clicks), 0).label("clicks"),
                    func.count(AdDailyMetric.id).label("days"),
                    func.min(AdDailyMetric.metric_date).label("first_day"),
                    func.max(AdDailyMetric.metric_date).label("last_day"),
                    func.max(AdDailyMetric.synced_at).label("synced_at"),
                ).where(
                    AdDailyMetric.tenant_id == run.tenant_id,
                    AdDailyMetric.social_set_id == run.social_set_id,
                    AdDailyMetric.ad_account_id == run.meta_ad_account_id,
                    AdDailyMetric.level == MetricLevel.AD,
                    AdDailyMetric.meta_object_id == run.meta_ad_id,
                )
            )
        ).one()
    days = 0 if totals is None else int(totals.days)
    spend = Decimal(0) if totals is None else Decimal(totals.spend)
    by_code = await recruitment_figures.totals_by_code(
        db, run.tenant_id, [run.campaign_code] if run.campaign_code else [], None
    )
    recruitment = recruitment_figures.figures(
        by_code.get(run.campaign_code) if run.campaign_code else None,
        spend if days else None,
    )
    return AdRunResultsRead(
        ad_run_id=run.id,
        publication_id=run.publication_id,
        apply_url=run.apply_url,
        campaign_code=run.campaign_code,
        currency=run.currency,
        spend=spend,
        impressions=0 if totals is None else int(totals.impressions),
        clicks=0 if totals is None else int(totals.clicks),
        days_synced=days,
        first_day=None if totals is None else totals.first_day,
        last_day=None if totals is None else totals.last_day,
        last_synced_at=None if totals is None else totals.synced_at,
        # Deprecated copy for Web #27: null while NOT_REPORTED, never 0 for unknown.
        leads=recruitment.leads,
        recruitment=recruitment,
    )


async def list_runs(
    db: AsyncSession,
    ctx: TenantContext,
    *,
    state: AdRunState | None,
    study_id: UUID | None,
    before: datetime | None,
    limit: int,
) -> AdRunPage:
    query = select(AdRun).where(*_visible(ctx))
    if state is not None:
        query = query.where(AdRun.state == state)
    if study_id is not None:
        query = query.where(AdRun.study_id == study_id)
    rows, next_before = await newest_first_page(
        db,
        query,
        created_at=AdRun.created_at,
        row_id=AdRun.id,
        sort_key=lambda row: (row[0].created_at, row[0].id),
        before=before,
        limit=limit,
    )
    return AdRunPage(items=[to_read(row[0]) for row in rows], next_before=next_before)


async def list_events(db: AsyncSession, ctx: TenantContext, run_id: UUID) -> AdRunEventList:
    await _find(db, ctx, run_id)
    events = await db.scalars(
        select(AdRunEvent)
        .where(AdRunEvent.tenant_id == ctx.tenant_id, AdRunEvent.ad_run_id == run_id)
        .order_by(AdRunEvent.occurred_at, AdRunEvent.id)
        .limit(500)
    )
    return AdRunEventList(
        items=[
            AdRunEventRead(
                action=event.action,
                actor=event.actor,
                occurred_at=event.occurred_at,
                details=event.details,
            )
            for event in events
        ]
    )


# ---- Shared steps


async def _event(
    db: AsyncSession,
    tenant_id: UUID,
    action: AdRunAction,
    actor: str | None,
    *,
    run_id: UUID | None = None,
    study_id: UUID | None = None,
    details: dict[str, object] | None = None,
) -> None:
    if run_id is not None:
        # Every row of a run carries the run's simulated label, so the audit alone tells a
        # rehearsal on the labelled simulator from a live ad (usually already in the session).
        run = await db.get(AdRun, run_id)
        details = {**(details or {}), "simulated": None if run is None else run.simulated}
    # The id is made here so the INSERT needs no RETURNING (which needs SELECT): the worker role
    # may insert audit rows but not read them.
    await db.execute(
        insert(AdRunEvent).values(
            id=uuid4(),
            tenant_id=tenant_id,
            ad_run_id=run_id,
            study_id=study_id,
            action=action,
            actor=actor,
            occurred_at=func.clock_timestamp(),
            details=details or {},
        )
    )


def _message(text_: str) -> str:
    return text_[:AD_STATE_MESSAGE_MAX_CHARS]


def _not_allowed(reason: str, message: str, **details: object) -> AdNotAllowedError:
    return AdNotAllowedError(message, details={"reason": reason, **details})


def _check_version(run: AdRun, expected: int | None) -> None:
    if expected is None:
        raise VersionRequiredError()
    if run.version != expected:
        raise VersionConflictError(
            "The ad run changed since you loaded it. Reload and try again.",
            details={"current_version": run.version},
        )


def _busy(run: AdRun, action: str) -> AdRunStateError:
    details: dict[str, object] = {"state": run.state.value, "action": action}
    if run.pending_operation is not None:
        details["pending_operation"] = run.pending_operation.value
    return AdRunStateError(f"A {run.state.value} ad run cannot be {action} now.", details=details)


def _one_person_mark(alone: bool) -> dict[str, object]:
    # Audit detail of an action one person did on their own run (NRC-65).
    return {"one_person_mode": True} if alone else {}


def _require_second_person(ctx: TenantContext, other: str | None) -> bool:
    # True when the caller is "the other person" and goes ahead alone in one-person mode
    # (NRC-65); the audit event then says so.
    if Capability.APPROVAL_DECIDE not in ctx.capabilities:
        raise PermissionDeniedError("Your role does not allow approval:decide.")
    if other is None or ctx.principal.sub != other:
        return False
    if not ctx.acts_alone:
        raise SecondPersonRequiredError()
    return True


async def tenant_stopped(db: AsyncSession, tenant_id: UUID) -> bool:
    stopped = await db.scalar(
        select(TenantAdControl.stopped).where(TenantAdControl.tenant_id == tenant_id)
    )
    return bool(stopped)


async def _require_not_stopped(db: AsyncSession, tenant_id: UUID) -> None:
    if await tenant_stopped(db, tenant_id):
        raise AdsStoppedError()


async def _require_study_can_advertise(
    db: AsyncSession, tenant_id: UUID, study_id: UUID, now: datetime
) -> None:
    # The same reading as everywhere else (app.models.studies.recruitment_phase).
    latest = await db.scalar(
        select(StudySnapshot)
        .where(StudySnapshot.tenant_id == tenant_id, StudySnapshot.study_id == study_id)
        .order_by(StudySnapshot.version.desc())
        .limit(1)
    )
    phase = None if latest is None else latest.recruitment_phase(now)
    if phase is not RecruitmentPhase.ACTIVE:
        raise _not_allowed(
            "STUDY_NOT_RECRUITING",
            "The study is not recruiting, so it cannot advertise.",
            recruitment=None if phase is None else phase.value,
        )
    # An internal draft study (NRC-72, option B) never advertises.
    if latest is not None and (missing := latest.missing_wording()):
        raise _not_allowed(
            STUDY_NOT_READY,
            "The study has no approved claims or required disclosures yet, so it is an internal "
            "draft and cannot advertise.",
            missing=[wording.value for wording in missing],
        )


async def _study_settings(
    db: AsyncSession, tenant_id: UUID, study_id: UUID, *, lock: bool = False
) -> StudyAdSettings:
    query = select(StudyAdSettings).where(
        StudyAdSettings.tenant_id == tenant_id, StudyAdSettings.study_id == study_id
    )
    found = await db.scalar(query.with_for_update() if lock else query)
    # NRC-65: only the cap is required. The IRB number is optional and never blocks an ad.
    if found is None:
        raise _not_allowed(
            "SPEND_CAP_MISSING",
            "Set the study's monthly ad spend cap before advertising.",
            study_id=str(study_id),
        )
    return found


async def _check_cap(
    db: AsyncSession,
    settings: StudyAdSettings,
    candidate: RunBudget,
    *,
    currency: str,
    exclude: UUID | None,
) -> None:
    if settings.currency != currency:
        raise _not_allowed(
            "SPEND_CAP_CURRENCY_MISMATCH",
            "The study's spend cap is in another currency than the ad account.",
            cap_currency=settings.currency,
            ad_account_currency=currency,
        )
    query = select(AdRun.budget_type, AdRun.budget_amount, AdRun.start_at, AdRun.end_at).where(
        AdRun.tenant_id == settings.tenant_id, AdRun.study_id == settings.study_id, _CAN_SPEND
    )
    if exclude is not None:
        query = query.where(AdRun.id != exclude)
    others = [RunBudget(*row) for row in (await db.execute(query)).all()]
    breach = cap_breach(settings.monthly_spend_cap, others, candidate)
    if breach is not None:
        raise SpendCapExceededError(
            details={
                "month": breach.month,
                "cap": breach.cap,
                "committed": breach.committed,
                "requested": breach.requested,
                "currency": settings.currency,
            }
        )


def _check_budget(
    settings: Settings, budget_type: BudgetType, amount: int, start: datetime, end: datetime
) -> None:
    length = end - start
    if budget_type is BudgetType.DAILY:
        if length < _DAILY_MIN_RUN:
            raise AdInputError(
                "A daily budget needs a run of at least 24 hours (Meta's rule).",
                details={"field": "end_at"},
            )
        low, high = settings.ads_min_daily_budget, settings.ads_max_daily_budget
    else:
        days = -(-int(length / timedelta(seconds=1)) // 86_400)
        low, high = settings.ads_min_daily_budget * days, settings.ads_max_lifetime_budget
    if not low <= amount <= high:
        raise AdInputError(
            f"The budget must be between {low} and {high} (basic currency unit).",
            details={"field": "budget_amount", "min": low, "max": high},
        )


def _check_dates(settings: Settings, start: datetime, end: datetime, now: datetime) -> None:
    if start < now - _START_SKEW:
        raise AdInputError("The start is in the past.", details={"field": "start_at"})
    if end < now + _MIN_REMAINING:
        raise AdInputError(
            "The end must be at least an hour from now.", details={"field": "end_at"}
        )
    if end - start > timedelta(days=settings.ads_max_run_days):
        raise AdInputError(
            f"A run may last at most {settings.ads_max_run_days} days.",
            details={"field": "end_at", "max_days": settings.ads_max_run_days},
        )


def apply_link(settings: Settings, destination_url: str | None) -> str | None:
    """The post's own link if it may carry an ad (NRC-63 seam): https on an allow-listed host.

    Raises:
        AdNotAllowedError: APPLY_LINK_NOT_ALLOWED for any other link.
    """
    if destination_url is None:
        return None
    parts = urlsplit(destination_url)
    host = (parts.hostname or "").lower()
    if parts.scheme != "https" or host not in settings.ads_apply_hosts:
        raise _not_allowed(
            "APPLY_LINK_NOT_ALLOWED",
            "The post links somewhere other than NRC's apply page.",
            host=host,
            allowed_hosts=list(settings.ads_apply_hosts),
        )
    return destination_url


def _new_campaign_code(run_id: UUID) -> str:
    # One per run, readable on NRC's side: nrc-<first 12 hex of the run id>.
    return f"nrc-{run_id.hex[:12]}"


@dataclass(frozen=True, slots=True)
class _LinkCopy:
    """What a link ad copies from the approved post: its caption and its one image."""

    message: str | None
    image: MediaObject | None


async def _link_copy(db: AsyncSession, publication: Publication, now: datetime) -> _LinkCopy | None:
    """The approved caption and image a link ad copies (NRC-63), or None for a post a link ad
    can't copy (video, several images, a Story).

    Re-reads the content exactly as publishing does (NRC-14's checks), so a link ad never carries
    anything the approval didn't cover.
    """
    if publication.content_type not in (ContentType.TEXT, ContentType.IMAGE):
        return None
    # A client post (NRC-40) is owned by its validation-only creative, not a generated one.
    owner = owner_of(publication)
    try:
        content = await check_content(
            db,
            ContentTarget(
                publication.tenant_id,
                owner.creative_id,
                owner.version,
                publication.content_type,
                await publications.media_ids(db, publication),
                Network(publication.channel.value),
                owner.kind,
            ),
            now,
        )
    except PublicationBlockedError as error:
        raise _not_allowed(error.reason, error.message, **error.details) from None
    if publication.content_type is ContentType.IMAGE and len(content.items) != 1:
        return None
    return _LinkCopy(content.caption, content.media)


async def _ad_account(db: AsyncSession, run: AdRun) -> SocialSetAdAccount:
    row = await db.scalar(
        select(SocialSetAdAccount).where(
            SocialSetAdAccount.tenant_id == run.tenant_id,
            SocialSetAdAccount.id == run.ad_account_ref,
        )
    )
    if row is None or row.ad_account_id != run.meta_ad_account_id:
        raise _not_allowed(
            "AD_ACCOUNT_CHANGED",
            "The social set's ad account changed since this ad was made.",
        )
    return row


def _require_manage(row: SocialSetAdAccount) -> None:
    capabilities = meta_ads.capabilities(row)
    if not capabilities.manage_ads:
        raise _not_allowed(
            "AD_ACCOUNT_NOT_READY",
            "The ad account cannot be managed now.",
            reasons=capabilities.reasons,
        )


def _require_deliverable(row: SocialSetAdAccount) -> None:
    # Turning ads on (activate, resume) needs an account Meta will deliver on: refused while a
    # payment failed, the account is disabled, under review or closed, or its spending limit in
    # Meta is used up (an ACTIVE account at its cap delivers nothing). Creating paused ads and
    # pausing stay allowed, so nothing waits on a fix to stop spending.
    _require_manage(row)
    capabilities = meta_ads.capabilities(row)
    if not capabilities.can_deliver:
        state = meta_ads.payment(row)
        raise _not_allowed(
            "AD_ACCOUNT_NOT_READY",
            state.message or "Meta will not deliver ads on this account now.",
            reasons=capabilities.reasons,
            payment_state=state.state.value,
            spend_cap_reached=meta_ads.spend_cap_reached(row),
            billing_url=state.billing_url,
        )


async def _token(db: AsyncSession, rt: AdsRuntime, run: AdRun, *, strict: bool) -> SecretStr:
    """The ad account's token. strict: the account must be usable (create, activate, budget);
    a pause only needs a token that opens."""
    row = await _ad_account(db, run)
    if strict:
        _require_manage(row)
    try:
        return meta_ads.ad_account_token(rt.cipher, row)
    except TokenDecryptError:
        raise _not_allowed(
            "AD_ACCOUNT_NOT_READY", "The ad account's access is gone; connect it again."
        ) from None


def _refusal_code(error: MetaAdsError) -> str:
    if error.rate_limited:
        return "META_RATE_LIMITED"
    if error.token_invalid:
        return "META_TOKEN_INVALID"
    return "META_REFUSED"


def _stop_refused_message(error: MetaAdsError) -> str:
    # The action first: _message cuts the end, and Meta's text can be long.
    action = (
        "Reconnect the ad account, pause the campaign in Meta Ads Manager, then press Pause again."
        if error.token_invalid
        else "Pause the campaign in Meta Ads Manager, then press Pause again."
    )
    return _message(f"Meta refused the pause, the ad may still be spending. {action} Meta: {error}")


def _meta_details(error: MetaAdsError) -> dict[str, object]:
    return {"meta_code": error.code, "meta_subcode": error.subcode, "message": str(error)}


async def _guard(db: AsyncSession, rt: AdsRuntime, publication: Publication) -> None:
    """NRC-12's guard for the published version on its Page, as NRC-14 runs it before sending.

    Call before any write in the transaction: on a stale approval the guard commits evidence.
    """
    if rt.guard is None:
        raise _not_allowed("APPROVAL_GUARD_UNAVAILABLE", "The approval check is not available.")
    try:
        # NRC-32: the approval must cover exactly the published media, in order.
        approved = await publications.media_ids(db, publication)
        placement = await publications.publication_placement(
            db, publication.tenant_id, publication, publication.channel
        )
        await publications.check_approval(
            db, rt.guard, publication.tenant_id, publication, placement, rt.clock(), approved
        )
    except PublicationBlockedError as error:
        raise _not_allowed(error.reason, error.message, **error.details) from None


# ---- Create


async def _replayed(db: AsyncSession, tenant_id: UUID, key: str, fingerprint: str) -> UUID | None:
    # Read-only first look, so a replay never runs the guard or calls Meta again.
    record = await db.scalar(
        select(IdempotencyRecord).where(
            IdempotencyRecord.tenant_id == tenant_id,
            IdempotencyRecord.route == CREATE_ROUTE,
            IdempotencyRecord.key == key,
        )
    )
    if record is None:
        return None
    if record.request_hash != fingerprint:
        raise IdempotencyKeyReusedError()
    if record.resource_id is None:
        raise ConflictError("A request with this Idempotency-Key is still being processed.")
    return record.resource_id


async def _publication(db: AsyncSession, ctx: TenantContext, publication_id: UUID) -> Publication:
    publication = await db.scalar(
        select(Publication).where(
            *publications.visible_filters(ctx), Publication.id == publication_id
        )
    )
    if publication is None:
        raise NotFoundError("Publication not found.")
    return publication


def _object_story_id(publication: Publication, rt: AdsRuntime) -> str:
    if publication.state is not PublicationState.PUBLISHED:
        raise _not_allowed(
            "POST_NOT_PUBLISHED",
            "Only a published post can run as an ad.",
            state=publication.state.value,
        )
    if publication.channel is not AccountChannel.FACEBOOK:
        raise _not_allowed(
            "CHANNEL_NOT_SUPPORTED",
            "Only Facebook Page posts can run as ads.",
            channel=publication.channel.value,
        )
    if publication.simulated and not rt.api.simulated:
        raise _not_allowed(
            "POST_SIMULATED", "This post was published to the simulator, not to Facebook."
        )
    post_id = publication.provider_post_id
    if post_id is None or not OBJECT_STORY_ID.fullmatch(post_id):
        raise _not_allowed(
            "POST_NOT_SUPPORTED",
            "This post has no Page post id Meta can promote.",
            provider_post_id=post_id,
        )
    return post_id


async def _require_no_run(db: AsyncSession, tenant_id: UUID, publication_id: UUID) -> None:
    existing = await db.scalar(
        select(AdRun.id).where(AdRun.tenant_id == tenant_id, AdRun.publication_id == publication_id)
    )
    if existing is not None:
        raise AdRunExistsError(details={"ad_run_id": str(existing)})


# study_id, destination_url, study_snapshot_id, caption, headline, image_text
type _PinnedVersion = Row[UUID, str | None, UUID, str | None, str | None, str | None]


async def _pinned_version(
    db: AsyncSession, tenant_id: UUID, publication: Publication
) -> _PinnedVersion:
    """The creative version the publication was approved with (its study, snapshot and copy)."""
    return (
        await db.execute(
            select(
                Creative.study_id,
                CreativeVersion.destination_url,
                CreativeVersion.study_snapshot_id,
                CreativeVersion.caption,
                CreativeVersion.headline,
                CreativeVersion.image_text,
            )
            .join(
                CreativeVersion,
                (CreativeVersion.tenant_id == Creative.tenant_id)
                & (CreativeVersion.creative_id == Creative.id),
            )
            .where(
                Creative.tenant_id == tenant_id,
                Creative.id == publication.creative_id,
                CreativeVersion.version == publication.creative_version,
            )
        )
    ).one()


async def _check_paid_content(
    db: AsyncSession,
    rt: AdsRuntime,
    tenant_id: UUID,
    version: _PinnedVersion,
    requested: AudienceRequest,
) -> Audience:
    """What the ad shows and who it reaches, checked for paid use against the approved facts.

    Runs when a run is created and again when it is activated or resumed: a run made under an
    older policy, or with copy that would not pass today, must not go live. Reads the facts the
    version was approved with (its pinned snapshot), not the study's latest one.

    Raises:
        AdNotAllowedError: the copy (AD_COPY_NOT_ALLOWED) or the audience (AUDIENCE_NOT_ALLOWED).
    """
    raw_facts = (
        await db.execute(
            select(StudySnapshot.facts).where(
                StudySnapshot.tenant_id == tenant_id,
                StudySnapshot.id == version.study_snapshot_id,
            )
        )
    ).scalar_one()
    facts = StudyFacts.model_validate(raw_facts)
    check_ad_copy(
        caption=version.caption,
        headline=version.headline,
        image_text=version.image_text,
        condition=facts.condition,
    )
    return await rt.audience.check(
        tenant_id,
        version.study_id,
        replace(
            requested,
            study_min_age=facts.min_age,
            study_max_age=facts.max_age,
            study_sites=tuple(facts.sites),
            study_snapshot_id=version.study_snapshot_id,
        ),
    )


async def create_run(
    db: AsyncSession,
    ctx: TenantContext,
    rt: AdsRuntime,
    data: AdRunCreate,
    idempotency_key: str,
) -> tuple[AdRunRead, bool]:
    """Record the ad run, then create its campaign, ad set, creative and ad on Meta, PAUSED.

    Returns the run and whether it is a replay of an earlier identical request. A run whose
    creation failed or whose outcome is unknown is returned too (state FAILED/UNKNOWN).

    Raises:
        NotFoundError: publication not visible.
        AdNotAllowedError: a check refused it (details.reason).
        AdRunExistsError: the post already has an ad run.
        AdsStoppedError, SpendCapExceededError, AdInputError, IdempotencyKeyReusedError.
    """
    now = rt.clock()
    fingerprint = idempotency.request_hash(ctx.principal.sub, data)
    replayed = await _replayed(db, ctx.tenant_id, idempotency_key, fingerprint)
    if replayed is not None:
        return await get_run(db, ctx, replayed), True

    # Reads only before the guard: on a stale approval it commits its own evidence.
    publication = await _publication(db, ctx, data.publication_id)
    object_story_id = _object_story_id(publication, rt)
    await _require_no_run(db, ctx.tenant_id, publication.id)
    await _require_not_stopped(db, ctx.tenant_id)
    await _guard(db, rt, publication)

    version = await _pinned_version(db, ctx.tenant_id, publication)
    study_id: UUID = version.study_id
    await _require_study_can_advertise(db, ctx.tenant_id, study_id, now)
    post_link = apply_link(rt.settings, version.destination_url)
    _check_dates(rt.settings, data.start_at, data.end_at, now)
    _check_budget(rt.settings, data.budget_type, data.budget_amount, data.start_at, data.end_at)

    set_id = await db.scalar(
        select(SocialSetAccount.social_set_id).where(
            SocialSetAccount.tenant_id == ctx.tenant_id,
            SocialSetAccount.account_id == publication.channel_account_id,
        )
    )
    account = (
        None
        if set_id is None
        else await db.scalar(
            select(SocialSetAdAccount).where(
                SocialSetAdAccount.tenant_id == ctx.tenant_id,
                SocialSetAdAccount.social_set_id == set_id,
            )
        )
    )
    if set_id is None or account is None:
        raise _not_allowed(
            "AD_ACCOUNT_MISSING", "The Page's social set has no ad account (NRC-51)."
        )
    _require_manage(account)
    audience = await _check_paid_content(
        db,
        rt,
        ctx.tenant_id,
        version,
        AudienceRequest(
            site_key=data.audience.site_key,
            radius_miles=data.audience.radius_miles,
            age_min=data.audience.age_min,
            age_max=data.audience.age_max,
        ),
    )
    # Locked until commit: two runs of one study cannot both pass the cap. It also serialises
    # two creates for the same post, so the second sees the first here instead of hitting the
    # unique constraint.
    study_settings = await _study_settings(db, ctx.tenant_id, study_id, lock=True)
    link = post_link or apply_link(rt.settings, study_settings.apply_url)
    copy = None if link is None else await _link_copy(db, publication, rt.clock())
    if copy is None and post_link is not None:
        raise _not_allowed(
            "APPLY_LINK_NEEDS_IMAGE_POST",
            "A post with an apply link can run as a link ad only as a text or single-image post.",
            content_type=publication.content_type.value,
        )
    if copy is None:
        # The study's apply page, but a post a link ad can't copy (video, several images): the
        # run promotes the post for engagement, without a link.
        link = None
    if data.campaign_code is not None and link is None:
        raise AdInputError(
            "A campaign code needs an apply link: the post's own, or the study's apply page "
            "(NRC-63).",
            details={"field": "campaign_code"},
        )
    await _require_no_run(db, ctx.tenant_id, publication.id)
    await _check_cap(
        db,
        study_settings,
        RunBudget(data.budget_type, data.budget_amount, data.start_at, data.end_at),
        currency=account.currency,
        exclude=None,
    )

    claimed = await idempotency.claim(db, ctx.tenant_id, CREATE_ROUTE, idempotency_key, fingerprint)
    if claimed is not None:
        return await get_run(db, ctx, claimed), True
    run_id = uuid4()
    objective, goal = TRAFFIC if link is not None else ENGAGEMENT
    db.add(
        AdRun(
            id=run_id,
            tenant_id=ctx.tenant_id,
            study_id=study_id,
            publication_id=publication.id,
            approval_id=publication.approval_id,
            channel_account_id=publication.channel_account_id,
            social_set_id=set_id,
            ad_account_ref=account.id,
            meta_ad_account_id=account.ad_account_id,
            currency=account.currency,
            object_story_id=object_story_id,
            name=f"NRC-{run_id}",
            objective=objective,
            optimization_goal=goal,
            site_key=audience.site_key,
            site_label=audience.site_label,
            latitude=audience.latitude,
            longitude=audience.longitude,
            radius_miles=audience.radius_miles,
            age_min=audience.age_min,
            age_max=audience.age_max,
            budget_type=data.budget_type,
            budget_amount=data.budget_amount,
            start_at=data.start_at,
            end_at=data.end_at,
            apply_url=link,
            campaign_code=(
                None if link is None else data.campaign_code or _new_campaign_code(run_id)
            ),
            ad_message=None if copy is None else copy.message,
            ad_image_bucket=None if copy is None or copy.image is None else copy.image.bucket,
            ad_image_key=None if copy is None or copy.image is None else copy.image.key,
            ad_image_version_id=(
                None if copy is None or copy.image is None else copy.image.version_id
            ),
            state=AdRunState.CREATING,
            version=1,
            simulated=rt.api.simulated,
            created_by=ctx.principal.sub,
        )
    )
    await db.flush()
    await _event(
        db,
        ctx.tenant_id,
        AdRunAction.CREATE_REQUESTED,
        ctx.principal.sub,
        run_id=run_id,
        study_id=study_id,
        details={
            "publication_id": str(publication.id),
            "object_story_id": object_story_id,
            "ad_account_id": account.ad_account_id,
            "objective": objective,
            "budget_type": data.budget_type.value,
            "budget_amount": data.budget_amount,
            "currency": account.currency,
            "site_key": audience.site_key,
            "radius_miles": audience.radius_miles,
            "age_min": audience.age_min,
            "age_max": audience.age_max,
            "start_at": data.start_at.isoformat(),
            "end_at": data.end_at.isoformat(),
            "irb_number": study_settings.irb_number,
            "apply_url": link,
            "link_ad": copy is not None,
            "simulated": rt.api.simulated,
        },
    )
    await idempotency.complete(db, ctx.tenant_id, CREATE_ROUTE, idempotency_key, run_id)
    await db.commit()
    logger.info(
        "ad run recorded run=%s tenant=%s publication=%s simulated=%s",
        run_id,
        ctx.tenant_id,
        publication.id,
        rt.api.simulated,
    )
    await _advance(db, rt, ctx.tenant_id, run_id, ctx.principal.sub)
    return await get_run(db, ctx, run_id), False


def _next_step(run: AdRun) -> AdStep | None:
    ids = {
        AdStep.CAMPAIGN: run.meta_campaign_id,
        AdStep.AD_SET: run.meta_ad_set_id,
        AdStep.CREATIVE: run.meta_creative_id,
        AdStep.AD: run.meta_ad_id,
    }
    return next((step for step in _STEP_ORDER if ids[step] is None), None)


def _store_id(run: AdRun, step: AdStep, object_id: str) -> None:
    match step:
        case AdStep.CAMPAIGN:
            run.meta_campaign_id = object_id
        case AdStep.AD_SET:
            run.meta_ad_set_id = object_id
        case AdStep.CREATIVE:
            run.meta_creative_id = object_id
        case AdStep.AD:
            run.meta_ad_id = object_id


class MediaUnavailableError(Exception):
    """The link ad's image can't be signed for Meta right now; nothing was sent."""


async def _link_spec(rt: AdsRuntime, run: AdRun) -> LinkAdSpec:
    """The link ad's creative (NRC-63): the approved caption and image with the apply link.

    The image URL is signed here, just before Meta fetches it, and never stored or logged.
    """
    picture = None
    if run.ad_image_key is not None:
        if rt.media is None or rt.media.bucket != run.ad_image_bucket:
            raise MediaUnavailableError()
        picture = await rt.media.presigned_get(
            run.ad_image_key,
            version_id=run.ad_image_version_id,
            expires_in=rt.settings.asset_url_ttl_seconds,
        )
    return LinkAdSpec(
        page_id=run.object_story_id.split("_", 1)[0],
        link=run.apply_url or "",
        message=run.ad_message,
        picture_url=picture,
    )


def _object_name(run: AdRun, step: AdStep) -> str:
    return f"{run.name} {step.value.lower().replace('_', ' ')}"


async def _create_on_meta(
    rt: AdsRuntime,
    token: SecretStr,
    run: AdRun,
    step: AdStep,
    param: str,
    link: LinkAdSpec | None = None,
) -> str:
    name = _object_name(run, step)
    account = run.meta_ad_account_id
    match step:
        case AdStep.CAMPAIGN:
            return await rt.api.create_campaign(token, account, CampaignSpec(name, run.objective))
        case AdStep.AD_SET:
            return await rt.api.create_ad_set(
                token,
                account,
                AdSetSpec(
                    name=name,
                    campaign_id=run.meta_campaign_id or "",
                    budget_type=run.budget_type,
                    budget_amount=run.budget_amount,
                    start_at=run.start_at,
                    end_at=run.end_at,
                    optimization_goal=run.optimization_goal,
                    latitude=run.latitude,
                    longitude=run.longitude,
                    radius_miles=run.radius_miles,
                    age_min=run.age_min,
                    age_max=run.age_max,
                ),
            )
        case AdStep.CREATIVE:
            url_tags = None if run.campaign_code is None else urlencode({param: run.campaign_code})
            return await rt.api.create_creative(
                token, account, CreativeSpec(name, run.object_story_id, url_tags, link)
            )
        case AdStep.AD:
            return await rt.api.create_ad(
                token,
                account,
                AdSpec(name, run.meta_ad_set_id or "", run.meta_creative_id or ""),
            )


async def _advance(
    db: AsyncSession, rt: AdsRuntime, tenant_id: UUID, run_id: UUID, actor: str
) -> None:
    """Create the missing Meta objects one step at a time; PAUSED when all exist.

    Each step: claim it (committed), call Meta, store the id (committed). A refusal ends in
    FAILED (retry continues here); a lost answer in UNKNOWN (reconcile looks it up).
    """
    while True:
        run = await _locked(db, tenant_id, run_id)
        if run.state is not AdRunState.CREATING or run.pending_operation is not None:
            await db.rollback()
            return
        step = _next_step(run)
        if step is None:
            run.state = AdRunState.PAUSED
            run.state_code = None
            run.state_message = None
            run.version += 1
            run.updated_at = rt.clock()
            await _event(
                db,
                tenant_id,
                AdRunAction.CREATED_PAUSED,
                actor,
                run_id=run_id,
                details={
                    "campaign_id": run.meta_campaign_id,
                    "ad_set_id": run.meta_ad_set_id,
                    "creative_id": run.meta_creative_id,
                    "ad_id": run.meta_ad_id,
                },
            )
            await db.commit()
            return
        try:
            token = await _token(db, rt, run, strict=True)
        except AdNotAllowedError as error:
            await _fail(db, rt, run, "AD_ACCOUNT_NOT_READY", error.message, actor, {})
            return
        link = None
        if step is AdStep.CREATIVE and run.apply_url is not None:
            try:
                link = await _link_spec(rt, run)
            except MediaUnavailableError, StorageError:
                await _fail(
                    db,
                    rt,
                    run,
                    "MEDIA_STORAGE_UNAVAILABLE",
                    "The approved image can't be signed for Meta right now. Retry the run.",
                    actor,
                    {},
                )
                return
        run.pending_operation = AdOperation.CREATE
        run.pending_step = step
        run.pending_since = rt.clock()
        run.pending_by = actor
        run.version += 1
        run.updated_at = rt.clock()
        await db.commit()
        try:
            object_id = await _create_on_meta(
                rt, token, run, step, rt.settings.ads_campaign_code_param, link
            )
        except MetaAdsError as error:
            run = await _locked(db, tenant_id, run_id)
            if error.maybe_applied:
                await _unknown(db, rt, run, "OUTCOME_UNKNOWN", str(error), actor)
            else:
                await _fail(db, rt, run, _refusal_code(error), str(error), actor, error)
            return
        run = await _locked(db, tenant_id, run_id)
        _store_id(run, step, object_id)
        _clear_pending(run)
        run.version += 1
        run.updated_at = rt.clock()
        await _event(
            db,
            tenant_id,
            AdRunAction.META_OBJECT_CREATED,
            actor,
            run_id=run_id,
            details={"step": step.value, "meta_id": object_id},
        )
        await db.commit()


def _clear_pending(run: AdRun) -> None:
    run.pending_operation = None
    run.pending_step = None
    run.pending_claim = None
    run.pending_since = None
    run.pending_by = None


async def _fail(
    db: AsyncSession,
    rt: AdsRuntime,
    run: AdRun,
    code: str,
    message: str,
    actor: str | None,
    error: MetaAdsError | dict[str, object],
) -> None:
    details = _meta_details(error) if isinstance(error, MetaAdsError) else dict(error)
    step = run.pending_step or _next_step(run)
    _clear_pending(run)
    run.state = AdRunState.FAILED
    run.state_code = code
    run.state_message = _message(message)
    run.version += 1
    run.updated_at = rt.clock()
    await _event(
        db,
        run.tenant_id,
        AdRunAction.META_REFUSED,
        actor,
        run_id=run.id,
        details={"code": code, "step": None if step is None else step.value, **details},
    )
    await db.commit()
    logger.warning("ad run step refused run=%s code=%s", run.id, code)


async def _unknown(
    db: AsyncSession,
    rt: AdsRuntime,
    run: AdRun,
    code: str,
    message: str,
    actor: str | None,
    *,
    meta: dict[str, object] | None = None,
) -> None:
    # The pending operation and step stay: reconcile reads them.
    run.state = AdRunState.UNKNOWN
    run.state_code = code
    run.state_message = _message(message)
    run.version += 1
    run.updated_at = rt.clock()
    await _event(
        db,
        run.tenant_id,
        AdRunAction.OUTCOME_UNKNOWN,
        actor,
        run_id=run.id,
        details={
            "code": code,
            "operation": None if run.pending_operation is None else run.pending_operation.value,
            "step": None if run.pending_step is None else run.pending_step.value,
            **(meta or {}),
        },
    )
    await db.commit()
    logger.error("ad run outcome unknown run=%s code=%s", run.id, code)


async def retry(
    db: AsyncSession, ctx: TenantContext, rt: AdsRuntime, run_id: UUID, expected: int | None
) -> AdRunRead:
    """Continue creating a FAILED run from the step that failed (ids already stored are kept)."""
    run = await _find(db, ctx, run_id, lock=True)
    _check_version(run, expected)
    if run.state is not AdRunState.FAILED or run.pending_operation is not None:
        raise _busy(run, "retried")
    await _require_not_stopped(db, ctx.tenant_id)
    run.state = AdRunState.CREATING
    run.state_code = None
    run.state_message = None
    run.version += 1
    run.updated_at = rt.clock()
    await db.commit()
    await _advance(db, rt, ctx.tenant_id, run_id, ctx.principal.sub)
    return await get_run(db, ctx, run_id)


# ---- Reconcile


def _in_grace(run: AdRun, rt: AdsRuntime) -> bool:
    if run.pending_since is None:
        return False
    return rt.clock() - run.pending_since < timedelta(
        seconds=rt.settings.ads_in_flight_grace_seconds
    )


async def reconcile(
    db: AsyncSession, ctx: TenantContext, rt: AdsRuntime, run_id: UUID
) -> AdRunRead:
    """Settle a run whose Meta call may or may not have been applied, by asking Meta.

    Creation: look the step's object up by its name; found -> its id is stored, not found ->
    the step is free to run again; then creation continues. A live change (activate, pause,
    budget): read the campaign's status and the ad set's budget and record what Meta has.

    Raises:
        AdRunStateError: nothing to reconcile, or the call may still be running (wait for
            ADS_IN_FLIGHT_GRACE_SECONDS after it started).
        MetaAdsRefusedError: Meta did not answer the lookup.
    """
    run = await _find(db, ctx, run_id, lock=True)
    if run.pending_operation is None or _in_grace(run, rt):
        # Within the grace period the call may still be running at Meta: wait, then look.
        raise _busy(run, "reconciled")
    operation, step = run.pending_operation, run.pending_step
    account = run.meta_ad_account_id
    name = _object_name(run, step) if step is not None else None
    token = await _token(db, rt, run, strict=False)
    await db.rollback()  # expires run: read nothing from it until it is locked again
    if operation is AdOperation.CREATE and step is not None and name is not None:
        try:
            found = await rt.api.find_by_name(token, account, step, name)
        except MetaAdsError as error:
            raise MetaAdsRefusedError(
                "Meta did not answer the lookup; nothing changed.", details=_meta_details(error)
            ) from None
        run = await _locked(db, ctx.tenant_id, run_id)
        if run.pending_operation is not operation or run.pending_step is not step:
            busy = _busy(run, "reconciled")
            await db.rollback()
            raise busy
        if found is not None:
            _store_id(run, step, found)
        _clear_pending(run)
        run.state = AdRunState.CREATING
        run.state_code = None
        run.state_message = None
        run.version += 1
        run.updated_at = rt.clock()
        await _event(
            db,
            ctx.tenant_id,
            AdRunAction.RECONCILED,
            ctx.principal.sub,
            run_id=run_id,
            details={"operation": operation.value, "step": step.value, "found_meta_id": found},
        )
        await db.commit()
        await _advance(db, rt, ctx.tenant_id, run_id, ctx.principal.sub)
        return await get_run(db, ctx, run_id)
    await _reconcile_live(db, ctx, rt, run_id, token)
    return await get_run(db, ctx, run_id)


async def _reconcile_live(
    db: AsyncSession, ctx: TenantContext, rt: AdsRuntime, run_id: UUID, token: SecretStr
) -> None:
    run = await _locked(db, ctx.tenant_id, run_id)
    campaign_id, ad_set_id = run.meta_campaign_id, run.meta_ad_set_id
    busy = _busy(run, "reconciled")
    await db.rollback()
    if campaign_id is None or ad_set_id is None:
        raise busy
    try:
        campaign = await rt.api.read_object(token, campaign_id)
        ad_set = await rt.api.read_object(token, ad_set_id)
    except MetaAdsError as error:
        raise MetaAdsRefusedError(
            "Meta did not answer the lookup; nothing changed.", details=_meta_details(error)
        ) from None
    run = await _locked(db, ctx.tenant_id, run_id)
    operation = run.pending_operation
    now = rt.clock()
    active = campaign.status == "ACTIVE"
    # The creator activating their own run got past the second-person check only in
    # one-person mode (NRC-65).
    self_activated = (
        active and operation is AdOperation.ACTIVATE and run.pending_by == run.created_by
    )
    if active and operation is AdOperation.ACTIVATE and run.state is not AdRunState.ACTIVE:
        run.activated_by = run.pending_by
        run.activated_at = now
        run.pause_reason = None
    elif not active and operation is AdOperation.PAUSE:
        run.paused_by = run.pending_by
        run.paused_at = now
    run.state = AdRunState.ACTIVE if active else AdRunState.PAUSED
    meta_budget = (
        ad_set.daily_budget if run.budget_type is BudgetType.DAILY else ad_set.lifetime_budget
    )
    budget_applied = (
        run.pending_budget_amount is not None and meta_budget == run.pending_budget_amount
    )
    if budget_applied and run.pending_budget_amount is not None:
        await _budget_changed(db, run, run.pending_budget_amount, run.pending_by)
    _clear_pending(run)
    run.state_code = None
    run.state_message = None
    run.version += 1
    run.updated_at = now
    await _event(
        db,
        ctx.tenant_id,
        AdRunAction.RECONCILED,
        ctx.principal.sub,
        run_id=run_id,
        details={
            "operation": None if operation is None else operation.value,
            "campaign_status": campaign.status,
            "effective_status": campaign.effective_status,
            "meta_budget": meta_budget,
            "budget_applied": budget_applied,
            **_one_person_mark(self_activated),
        },
    )
    await db.commit()


# ---- Live changes: activate, resume, pause, budget


@dataclass(frozen=True, slots=True)
class _Claim:
    claim_id: UUID
    token: SecretStr


class _SupersededError(Exception):
    """A pause took the run over while this change was being sent to Meta."""


async def _claim_live(
    db: AsyncSession,
    rt: AdsRuntime,
    run: AdRun,
    operation: AdOperation,
    actor: str | None,
) -> _Claim:
    # Run row locked by the caller; committed before Meta is called.
    token = await _token(db, rt, run, strict=operation is not AdOperation.PAUSE)
    claim = _Claim(uuid4(), token)
    run.pending_operation = operation
    run.pending_step = None
    run.pending_claim = claim.claim_id
    run.pending_since = rt.clock()
    run.pending_by = actor
    run.version += 1
    run.updated_at = rt.clock()
    await db.commit()
    return claim


async def _send_live(
    db: AsyncSession,
    rt: AdsRuntime,
    tenant_id: UUID,
    run_id: UUID,
    claim: _Claim,
    send: Callable[[], Awaitable[None]],
    *,
    unknown_code: str,
    actor: str | None,
) -> AdRun | None:
    """Call Meta for a claimed change.

    Returns the locked run when Meta applied it and the claim is still this one, or None when
    the answer was lost (the run is then UNKNOWN for reconcile).

    Raises:
        _SupersededError: a pause took the run over meanwhile (it records its own outcome).
        MetaAdsRefusedError: Meta refused; the claim is cleared and the state kept.
    """
    try:
        await send()
    except MetaAdsError as error:
        run = await _locked(db, tenant_id, run_id)
        if run.pending_claim != claim.claim_id:
            await db.rollback()
            raise _SupersededError from None
        if error.maybe_applied:
            await _unknown(db, rt, run, unknown_code, str(error), actor)
            return None
        operation = run.pending_operation
        if operation is AdOperation.PAUSE and error.retryable:
            # A stop must hold: Meta was unreachable, busy or throttling. Keep the claim so the
            # worker sends it again after ADS_IN_FLIGHT_GRACE_SECONDS.
            await _unknown(
                db, rt, run, PAUSE_UNCONFIRMED, _STOP_RETRYING, actor, meta=_meta_details(error)
            )
            return None
        # Refusing to stop a run that may be spending keeps it UNKNOWN and visible for a person:
        # a stop already unconfirmed, or the worker's own stop (the sweep must not resend it).
        stop_refused = operation is AdOperation.PAUSE and (
            run.state is AdRunState.UNKNOWN or actor is None
        )
        _clear_pending(run)
        if stop_refused:
            run.state = AdRunState.UNKNOWN
            run.state_code = PAUSE_REFUSED
            run.state_message = _stop_refused_message(error)
        else:
            run.state_code = _refusal_code(error)
            run.state_message = _message(str(error))
        run.version += 1
        run.updated_at = rt.clock()
        await _event(
            db,
            tenant_id,
            AdRunAction.META_REFUSED,
            actor,
            run_id=run_id,
            details={
                "operation": None if operation is None else operation.value,
                **_meta_details(error),
                **(
                    {"code": PAUSE_REFUSED, "operator_action": "PAUSE_IN_ADS_MANAGER"}
                    if stop_refused
                    else {}
                ),
            },
        )
        await db.commit()
        raise MetaAdsRefusedError(
            details={"code": _refusal_code(error), **_meta_details(error)}
        ) from None
    run = await _locked(db, tenant_id, run_id)
    if run.pending_claim != claim.claim_id:
        await db.rollback()
        raise _SupersededError
    return run


async def activate(
    db: AsyncSession,
    ctx: TenantContext,
    rt: AdsRuntime,
    run_id: UUID,
    expected: int | None,
    *,
    resume: bool = False,
) -> AdRunRead:
    """Turn a PAUSED run on: ad, ad set, then campaign ACTIVE (the campaign is the switch).

    Only a second person with approval:decide, never the run's creator, unless the creator
    acts alone in one-person mode (NRC-65; the event says so). Re-runs every check that can
    change after creation: the emergency stop, the approval guard, the ad copy and audience
    rules, recruitment, the study's spend cap, the ad account and the end date.

    Raises:
        SecondPersonRequiredError, AdsStoppedError, AdNotAllowedError, SpendCapExceededError,
        AdRunStateError, VersionConflictError, MetaAdsRefusedError.
    """
    action = "resumed" if resume else "activated"
    run = await _find(db, ctx, run_id)
    alone = _require_second_person(ctx, run.created_by)
    _check_version(run, expected)
    if run.state is not AdRunState.PAUSED or run.pending_operation is not None:
        raise _busy(run, action)
    await _require_not_stopped(db, ctx.tenant_id)
    publication = await _publication(db, ctx, run.publication_id)
    # The guard first: it may commit evidence of a stale approval before refusing.
    await _guard(db, rt, publication)
    # The stored audience and the pinned copy against today's rules: a run created before they
    # changed (or under NRC-52's preset policy) is refused here instead of going live.
    await _check_paid_content(
        db,
        rt,
        ctx.tenant_id,
        await _pinned_version(db, ctx.tenant_id, publication),
        AudienceRequest(
            site_key=run.site_key,
            radius_miles=run.radius_miles,
            age_min=run.age_min,
            age_max=run.age_max,
        ),
    )
    now = rt.clock()
    if run.end_at <= now:
        raise _not_allowed("RUN_ENDED", "The run's end date has passed.")
    await _require_study_can_advertise(db, ctx.tenant_id, run.study_id, now)
    study_settings = await _study_settings(db, ctx.tenant_id, run.study_id, lock=True)
    await _check_cap(
        db,
        study_settings,
        RunBudget(run.budget_type, run.budget_amount, run.start_at, run.end_at),
        currency=run.currency,
        exclude=run.id,
    )
    run = await _locked(db, ctx.tenant_id, run_id)
    _check_version(run, expected)
    if run.state is not AdRunState.PAUSED or run.pending_operation is not None:
        raise _busy(run, action)
    if await tenant_stopped(db, ctx.tenant_id):
        raise AdsStoppedError()
    _require_deliverable(await _ad_account(db, run))
    claim = await _claim_live(db, rt, run, AdOperation.ACTIVATE, ctx.principal.sub)
    campaign_id = run.meta_campaign_id
    ids = [i for i in (run.meta_ad_id, run.meta_ad_set_id, campaign_id) if i is not None]

    async def send() -> None:
        for object_id in ids:
            await rt.api.set_status(claim.token, object_id, "ACTIVE")

    try:
        done = await _send_live(
            db,
            rt,
            ctx.tenant_id,
            run_id,
            claim,
            send,
            unknown_code="ACTIVATION_UNCONFIRMED",
            actor=ctx.principal.sub,
        )
    except _SupersededError:
        # A pause or stop arrived while this was sent; the campaign may have gone ACTIVE after
        # the pause did. Pause it again so the pause wins, and keep the stop open if Meta did
        # not confirm it.
        error = await _repause(rt, claim.token, campaign_id, run_id)
        held = None
        if error is not None:
            held = await _hold_unconfirmed_stop(
                db, rt, ctx.tenant_id, run_id, error, ctx.principal.sub
            )
        if held is not None:
            raise AdRunStateError(
                _STOP_REFUSED if held == PAUSE_REFUSED else _STOP_UNCONFIRMED,
                details={
                    "state": AdRunState.UNKNOWN.value,
                    "state_code": held,
                    "action": action,
                },
            ) from None
        raise AdRunStateError(
            "The ad was paused while it was being activated; it stays paused.",
            details={"state": AdRunState.PAUSED.value, "action": action},
        ) from None
    if done is None:
        return await get_run(db, ctx, run_id)
    _clear_pending(done)
    done.state = AdRunState.ACTIVE
    done.state_code = None
    done.state_message = None
    done.pause_reason = None
    done.activated_by = ctx.principal.sub
    done.activated_at = rt.clock()
    done.version += 1
    done.updated_at = rt.clock()
    await _event(
        db,
        ctx.tenant_id,
        AdRunAction.ACTIVATED,
        ctx.principal.sub,
        run_id=run_id,
        details={
            "resumed": resume,
            "created_by": done.created_by,
            "campaign_id": done.meta_campaign_id,
            "budget_type": done.budget_type.value,
            "budget_amount": done.budget_amount,
            **_one_person_mark(alone),
        },
    )
    await db.commit()
    logger.warning("ad run activated run=%s tenant=%s", run_id, ctx.tenant_id)
    return to_read(done)


async def _repause(
    rt: AdsRuntime, token: SecretStr, campaign_id: str | None, run_id: UUID
) -> MetaAdsError | None:
    # Returns Meta's error when the pause is not confirmed (refused, or its answer was lost).
    if campaign_id is None:
        return None
    try:
        await rt.api.set_status(token, campaign_id, "PAUSED")
    except MetaAdsError as error:
        logger.error("re-pause after an overtaken activation unconfirmed run=%s", run_id)
        return error
    return None


async def _hold_unconfirmed_stop(
    db: AsyncSession,
    rt: AdsRuntime,
    tenant_id: UUID,
    run_id: UUID,
    error: MetaAdsError,
    actor: str,
) -> str | None:
    """Record that a stop may not hold on Meta, and return the state_code it recorded.

    Retryable (timeout, throttled, transient): UNKNOWN/PAUSE_UNCONFIRMED with a PAUSE claim,
    which the worker retries until Meta confirms. A pause in flight is taken over the same way.
    Refused for good on a settled PAUSED run: UNKNOWN/PAUSE_REFUSED with no claim, Meta's reason
    and an operator action. Only while the run is still being stopped; returns None, changing
    nothing, when a later change has taken the run since.
    """
    run = await _locked(db, tenant_id, run_id)
    stopping = run.pending_operation is AdOperation.PAUSE or (
        run.state is AdRunState.PAUSED and run.pending_operation is None
    )
    if not stopping:
        await db.rollback()
        return None
    now = rt.clock()
    if not error.retryable and run.pending_operation is None:
        run.state = AdRunState.UNKNOWN
        run.state_code = PAUSE_REFUSED
        run.state_message = _stop_refused_message(error)
        run.version += 1
        run.updated_at = now
        await _event(
            db,
            tenant_id,
            AdRunAction.META_REFUSED,
            actor,
            run_id=run_id,
            details={
                "code": PAUSE_REFUSED,
                "operation": AdOperation.PAUSE.value,
                "cause": "LATE_ACTIVATION",
                "campaign_id": run.meta_campaign_id,
                "operator_action": "PAUSE_IN_ADS_MANAGER",
                **_meta_details(error),
            },
        )
        await db.commit()
        logger.error("ad run stop refused after a late activation run=%s", run_id)
        return PAUSE_REFUSED
    requested_by = run.pending_by if run.pending_operation is AdOperation.PAUSE else run.paused_by
    run.pending_operation = AdOperation.PAUSE
    run.pending_step = None
    run.pending_claim = uuid4()
    run.pending_since = now
    run.pending_by = requested_by
    run.state = AdRunState.UNKNOWN
    run.state_code = PAUSE_UNCONFIRMED
    run.state_message = _message(_STOP_UNCONFIRMED)
    run.version += 1
    run.updated_at = now
    await _event(
        db,
        tenant_id,
        AdRunAction.OUTCOME_UNKNOWN,
        actor,
        run_id=run_id,
        details={
            "code": PAUSE_UNCONFIRMED,
            "operation": AdOperation.PAUSE.value,
            "cause": "LATE_ACTIVATION",
            "campaign_id": run.meta_campaign_id,
            "maybe_applied": error.maybe_applied,
            **_meta_details(error),
        },
    )
    await db.commit()
    logger.error("ad run stop unconfirmed after a late activation run=%s", run_id)
    return PAUSE_UNCONFIRMED


async def pause(
    db: AsyncSession,
    ctx: TenantContext,
    rt: AdsRuntime,
    run_id: UUID,
) -> AdRunRead:
    """Pause the campaign on Meta. Always allowed while something may deliver; wins over an
    activation in flight. No If-Match: stopping spend must not wait for a reload."""
    await _find(db, ctx, run_id)
    await db.rollback()
    await pause_run(
        db, rt, ctx.tenant_id, run_id, actor=ctx.principal.sub, reason=PauseReason.MANUAL
    )
    return await get_run(db, ctx, run_id)


async def pause_run(
    db: AsyncSession,
    rt: AdsRuntime,
    tenant_id: UUID,
    run_id: UUID,
    *,
    actor: str | None,
    reason: PauseReason,
) -> bool:
    """Pause one run's campaign; shared by the API, the emergency stop and the worker.

    Takes over any change in flight. Returns True when Meta confirmed the pause (or nothing on
    Meta was ever activated), False when its answer was lost (the run is UNKNOWN) or, for the
    worker (actor None), when a pause claimed under ADS_IN_FLIGHT_GRACE_SECONDS ago is left
    to finish: another sweep may be sending it, and a missed one waits that long to retry.

    Raises:
        MetaAdsRefusedError: Meta refused (the run keeps its state, with a state_code).
    """
    run = await _locked(db, tenant_id, run_id)
    never_live = run.meta_campaign_id is None or (
        run.state in (AdRunState.CREATING, AdRunState.FAILED) and run.activated_at is None
    )
    settled = run.state is AdRunState.PAUSED and run.pending_operation is None
    if never_live or settled:
        # Everything on Meta was created PAUSED and never activated, or it is paused already.
        await db.rollback()
        return True
    retrying = run.pending_operation is AdOperation.PAUSE
    if actor is None and retrying and _in_grace(run, rt):
        await db.rollback()
        return False
    # A retried stop stays the person's who asked for it; the event names the worker.
    requested_by = run.pending_by if retrying and actor is None else actor
    unconfirmed = run.state_code if run.state is AdRunState.UNKNOWN else None
    campaign_id = run.meta_campaign_id
    claim = await _claim_live(db, rt, run, AdOperation.PAUSE, requested_by)

    async def send() -> None:
        if campaign_id is not None:
            await rt.api.set_status(claim.token, campaign_id, "PAUSED")

    try:
        done = await _send_live(
            db, rt, tenant_id, run_id, claim, send, unknown_code=PAUSE_UNCONFIRMED, actor=actor
        )
    except _SupersededError:
        # A later pause took over; it records the outcome. This one reached Meta.
        return True
    if done is None:
        return False
    _clear_pending(done)
    done.state = AdRunState.PAUSED
    done.state_code = None if reason is PauseReason.MANUAL else reason.value
    done.state_message = None
    done.pause_reason = reason
    done.paused_by = requested_by
    done.paused_at = rt.clock()
    done.version += 1
    done.updated_at = rt.clock()
    # confirmed_after: the UNKNOWN code this confirmed pause settles (e.g. PAUSE_UNCONFIRMED).
    await _event(
        db,
        tenant_id,
        AdRunAction.PAUSED,
        actor,
        run_id=run_id,
        details={
            "reason": reason.value,
            "campaign_id": campaign_id,
            "meta_status": "PAUSED",
            "confirmed_after": unconfirmed,
        },
    )
    await db.commit()
    logger.warning("ad run paused run=%s tenant=%s reason=%s", run_id, tenant_id, reason.value)
    return True


async def request_budget_change(
    db: AsyncSession,
    ctx: TenantContext,
    rt: AdsRuntime,
    run_id: UUID,
    amount: int,
    expected: int | None,
) -> AdRunRead:
    """Ask for a new budget (same type). Nothing changes on Meta until a second person
    approves it. Checked against the bounds and the monthly cap now and again at approval."""
    run = await _find(db, ctx, run_id, lock=True)
    _check_version(run, expected)
    if run.state not in (AdRunState.PAUSED, AdRunState.ACTIVE) or (
        run.pending_operation is not None
    ):
        raise _busy(run, "given a new budget")
    _check_budget(rt.settings, run.budget_type, amount, run.start_at, run.end_at)
    study_settings = await _study_settings(db, ctx.tenant_id, run.study_id)
    await _check_cap(
        db,
        study_settings,
        RunBudget(run.budget_type, amount, run.start_at, run.end_at),
        currency=run.currency,
        exclude=run.id,
    )
    run.pending_budget_amount = amount
    run.budget_requested_by = ctx.principal.sub
    run.budget_requested_at = rt.clock()
    run.version += 1
    run.updated_at = rt.clock()
    await _event(
        db,
        ctx.tenant_id,
        AdRunAction.BUDGET_CHANGE_REQUESTED,
        ctx.principal.sub,
        run_id=run_id,
        details={"from": run.budget_amount, "to": amount, "budget_type": run.budget_type.value},
    )
    await db.commit()
    return to_read(run)


async def reject_budget_change(
    db: AsyncSession, ctx: TenantContext, rt: AdsRuntime, run_id: UUID, expected: int | None
) -> AdRunRead:
    """Drop a waiting budget change: an approver declines it, or the requester withdraws it."""
    run = await _find(db, ctx, run_id, lock=True)
    _check_version(run, expected)
    if run.pending_budget_amount is None or run.pending_operation is AdOperation.BUDGET:
        raise _busy(run, "changed")
    if (
        Capability.APPROVAL_DECIDE not in ctx.capabilities
        and ctx.principal.sub != run.budget_requested_by
    ):
        raise PermissionDeniedError("Only an approver or the requester can drop this change.")
    await _event(
        db,
        ctx.tenant_id,
        AdRunAction.BUDGET_CHANGE_REJECTED,
        ctx.principal.sub,
        run_id=run_id,
        details={"to": run.pending_budget_amount, "requested_by": run.budget_requested_by},
    )
    run.pending_budget_amount = None
    run.budget_requested_by = None
    run.budget_requested_at = None
    run.version += 1
    run.updated_at = rt.clock()
    await db.commit()
    return to_read(run)


async def _budget_changed(
    db: AsyncSession, run: AdRun, amount: int, approved_by: str | None
) -> None:
    await _event(
        db,
        run.tenant_id,
        AdRunAction.BUDGET_CHANGED,
        approved_by,
        run_id=run.id,
        details={
            "from": run.budget_amount,
            "to": amount,
            "budget_type": run.budget_type.value,
            "requested_by": run.budget_requested_by,
            "approved_by": approved_by,
            # The requester approving their own change: one-person mode only (NRC-65).
            **_one_person_mark(approved_by is not None and approved_by == run.budget_requested_by),
        },
    )
    run.budget_amount = amount
    run.pending_budget_amount = None
    run.budget_requested_by = None
    run.budget_requested_at = None


async def approve_budget_change(
    db: AsyncSession, ctx: TenantContext, rt: AdsRuntime, run_id: UUID, expected: int | None
) -> AdRunRead:
    """A second person (approval:decide, not the requester) applies the waiting budget on Meta.

    The requester may approve their own change only when acting alone in one-person mode
    (NRC-65); the BUDGET_CHANGED event then says so.

    Raises:
        SecondPersonRequiredError, SpendCapExceededError, AdRunStateError, MetaAdsRefusedError.
    """
    run = await _find(db, ctx, run_id)
    # The budget event marks one-person mode itself (requested_by == approved_by).
    _require_second_person(ctx, run.budget_requested_by)
    _check_version(run, expected)
    amount = run.pending_budget_amount
    if (
        amount is None
        or run.meta_ad_set_id is None
        or run.pending_operation is not None
        or run.state not in (AdRunState.PAUSED, AdRunState.ACTIVE)
    ):
        raise _busy(run, "given a new budget")
    await _require_not_stopped(db, ctx.tenant_id)
    study_settings = await _study_settings(db, ctx.tenant_id, run.study_id, lock=True)
    await _check_cap(
        db,
        study_settings,
        RunBudget(run.budget_type, amount, run.start_at, run.end_at),
        currency=run.currency,
        exclude=run.id,
    )
    run = await _locked(db, ctx.tenant_id, run_id)
    _check_version(run, expected)
    claim = await _claim_live(db, rt, run, AdOperation.BUDGET, ctx.principal.sub)
    ad_set_id, budget_type = run.meta_ad_set_id, run.budget_type

    async def send() -> None:
        if ad_set_id is not None:
            await rt.api.set_budget(claim.token, ad_set_id, budget_type, amount)

    try:
        done = await _send_live(
            db,
            rt,
            ctx.tenant_id,
            run_id,
            claim,
            send,
            unknown_code="BUDGET_UNCONFIRMED",
            actor=ctx.principal.sub,
        )
    except _SupersededError:
        # Meta took the budget; a pause took over the run meanwhile. Record the budget and
        # leave the pause's claim alone.
        done = await _locked(db, ctx.tenant_id, run_id)
        await _budget_changed(db, done, amount, ctx.principal.sub)
        done.version += 1
        done.updated_at = rt.clock()
        await db.commit()
        return to_read(done)
    if done is None:
        return await get_run(db, ctx, run_id)
    _clear_pending(done)
    await _budget_changed(db, done, amount, ctx.principal.sub)
    done.state_code = None
    done.state_message = None
    done.version += 1
    done.updated_at = rt.clock()
    await db.commit()
    return to_read(done)


# ---- Tenant emergency stop


async def controls(
    db: AsyncSession,
    ctx: TenantContext,
    settings: Settings,
    results: Sequence[AdPauseOutcome] = (),
) -> AdControlsRead:
    control = await db.scalar(
        select(TenantAdControl).where(TenantAdControl.tenant_id == ctx.tenant_id)
    )
    return AdControlsRead(
        ads_mode=settings.ads_mode,
        stopped=control is not None and control.stopped,
        reason=None if control is None else control.reason,
        changed_by=None if control is None else control.changed_by,
        changed_at=None if control is None else control.changed_at,
        pause_results=list(results),
    )


async def _set_stop(
    db: AsyncSession, ctx: TenantContext, *, stopped: bool, reason: str | None
) -> None:
    await db.execute(
        pg_insert(TenantAdControl)
        .values(
            tenant_id=ctx.tenant_id,
            stopped=stopped,
            reason=reason,
            changed_by=ctx.principal.sub,
            changed_at=func.now(),
        )
        .on_conflict_do_update(
            index_elements=[TenantAdControl.tenant_id],
            set_={
                "stopped": stopped,
                "reason": reason,
                "changed_by": ctx.principal.sub,
                "changed_at": func.now(),
            },
        )
    )
    await _event(
        db,
        ctx.tenant_id,
        AdRunAction.EMERGENCY_STOP if stopped else AdRunAction.EMERGENCY_STOP_LIFTED,
        ctx.principal.sub,
        details={"reason": reason},
    )
    await db.commit()


async def emergency_stop(
    db: AsyncSession, ctx: TenantContext, rt: AdsRuntime, reason: str
) -> AdControlsRead:
    """Stop all ads of the tenant: record the stop (nothing can be activated from now on), then
    pause every run that may be delivering. Failures are listed and the worker keeps trying."""
    await _set_stop(db, ctx, stopped=True, reason=reason)
    logger.warning("ads emergency stop tenant=%s by=%s", ctx.tenant_id, ctx.principal.sub)
    run_ids = list(
        await db.scalars(
            select(AdRun.id).where(
                AdRun.tenant_id == ctx.tenant_id,
                AdRun.meta_campaign_id.is_not(None),
                or_(AdRun.state.in_(_DELIVERING), AdRun.pending_operation.is_not(None)),
            )
        )
    )
    await db.rollback()
    results: list[AdPauseOutcome] = []
    for run_id in run_ids:
        try:
            paused = await pause_run(
                db,
                rt,
                ctx.tenant_id,
                run_id,
                actor=ctx.principal.sub,
                reason=PauseReason.EMERGENCY_STOP,
            )
        except AppError as error:
            await db.rollback()
            results.append(AdPauseOutcome(ad_run_id=run_id, paused=False, error_code=error.code))
            continue
        results.append(
            AdPauseOutcome(
                ad_run_id=run_id, paused=paused, error_code=None if paused else "UNCONFIRMED"
            )
        )
    return await controls(db, ctx, rt.settings, results)


async def lift_stop(db: AsyncSession, ctx: TenantContext, settings: Settings) -> AdControlsRead:
    """Lift the stop. Nothing is resumed: each run needs a second person to activate it."""
    await _set_stop(db, ctx, stopped=False, reason=None)
    return await controls(db, ctx, settings)


# ---- Worker: auto-pause


def worker_runtime(settings: Settings, http: httpx.AsyncClient) -> AdsRuntime | None:
    """What the connector worker's auto-pause needs, or None when it has nothing to do.

    Only for ADS_MODE=live: the simulator keeps its objects in the API process's memory, so a
    worker could not pause them.
    """
    if settings.ads_mode != "live" or settings.token_encryption_key is None:
        return None
    api = build_meta_ads_api(settings, http)
    if api is None:
        return None
    return AdsRuntime(
        api=api,
        cipher=TokenCipher(settings.token_encryption_key),
        settings=settings,
        audience=build_audience_policy(settings),
        guard=None,
    )


async def pause_due_runs(
    sessions: async_sessionmaker[AsyncSession], rt: AdsRuntime, *, batch: int = 50
) -> int:
    """Pause runs whose study stopped recruiting, and runs still delivering in a stopped
    tenant. Run by the connector worker every ADS_SWEEP_INTERVAL_SECONDS. Returns how many
    Meta confirmed."""
    async with sessions() as db:
        rows = (await db.execute(_TO_PAUSE, {"batch": batch})).all()
        await db.commit()
    paused = 0
    for row in rows:
        async with sessions() as db:
            await bind_tenant(db, row.tenant_id)
            try:
                if await pause_run(
                    db, rt, row.tenant_id, row.ad_run_id, actor=None, reason=PauseReason(row.reason)
                ):
                    paused += 1
            except AppError as error:
                await db.rollback()
                logger.warning(
                    "auto-pause failed run=%s tenant=%s code=%s",
                    row.ad_run_id,
                    row.tenant_id,
                    error.code,
                )
    return paused


# ---- Study ad settings


def _settings_read(row: StudyAdSettings) -> StudyAdSettingsRead:
    return StudyAdSettingsRead(
        study_id=row.study_id,
        irb_number=row.irb_number,
        monthly_spend_cap=row.monthly_spend_cap,
        currency=row.currency,
        apply_url=row.apply_url,
        version=row.version,
        updated_by=row.updated_by,
        updated_at=row.updated_at,
    )


def _require_study(ctx: TenantContext, study_id: UUID) -> None:
    if study_id not in ctx.study_ids:
        raise NotFoundError("Study not found.")


async def get_study_settings(
    db: AsyncSession, ctx: TenantContext, study_id: UUID
) -> StudyAdSettingsRead:
    _require_study(ctx, study_id)
    row = await db.scalar(
        select(StudyAdSettings).where(
            StudyAdSettings.tenant_id == ctx.tenant_id, StudyAdSettings.study_id == study_id
        )
    )
    if row is None:
        raise NotFoundError("This study has no ad settings yet.")
    return _settings_read(row)


async def put_study_settings(
    db: AsyncSession,
    ctx: TenantContext,
    study_id: UUID,
    body: StudyAdSettingsWrite,
    expected: int | None,
    settings: Settings,
) -> StudyAdSettingsRead:
    """Set the study's monthly cap, optional IRB number and apply page. Updating needs If-Match.
    Lowering the cap does not touch running ads; it applies to every later create, activate and
    budget change. Leaving the IRB number out clears it (PUT replaces the whole row). A changed
    apply page applies to ads created afterwards.

    Raises:
        AdNotAllowedError: APPLY_LINK_NOT_ALLOWED, the apply page's host isn't allowed.
    """
    _require_study(ctx, study_id)
    apply_url = apply_link(settings, None if body.apply_url is None else str(body.apply_url))
    row = await db.scalar(
        select(StudyAdSettings)
        .where(StudyAdSettings.tenant_id == ctx.tenant_id, StudyAdSettings.study_id == study_id)
        .with_for_update()
    )
    before: dict[str, object] | None = None
    if row is None:
        row = StudyAdSettings(
            tenant_id=ctx.tenant_id,
            study_id=study_id,
            irb_number=body.irb_number,
            monthly_spend_cap=body.monthly_spend_cap,
            currency=body.currency,
            apply_url=apply_url,
            version=1,
            updated_by=ctx.principal.sub,
        )
        db.add(row)
    else:
        if expected is None:
            raise VersionRequiredError()
        if row.version != expected:
            raise VersionConflictError(
                "The study's ad settings changed. Reload and try again.",
                details={"current_version": row.version},
            )
        before = {
            "irb_number": row.irb_number,
            "monthly_spend_cap": row.monthly_spend_cap,
            "currency": row.currency,
            "apply_url": row.apply_url,
        }
        row.irb_number = body.irb_number
        row.monthly_spend_cap = body.monthly_spend_cap
        row.currency = body.currency
        row.apply_url = apply_url
        row.version += 1
        row.updated_by = ctx.principal.sub
        row.updated_at = utc_now()
    await db.flush()
    await _event(
        db,
        ctx.tenant_id,
        AdRunAction.STUDY_AD_SETTINGS_CHANGED,
        ctx.principal.sub,
        study_id=study_id,
        details={"before": before, "after": body.model_dump(mode="json")},
    )
    await db.commit()
    return _settings_read(row)
