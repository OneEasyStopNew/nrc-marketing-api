"""Publications (NRC-14, Instagram NRC-15, carousels and Stories NRC-32): schedule, reschedule,
cancel, retry and reconcile, plus the pause.

The API only records intent: every command commits the publication, its attempt, the attempt's
carrier job and the dispatch outbox event in one transaction and answers; the connector worker
(app.workers.publications) does the sending. The database is the schedule authority: an outbox
event becomes due at dispatch_at, and schedule_version tells the worker which events are stale.
"""

import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from types import MappingProxyType
from typing import Final
from uuid import UUID, uuid4

from sqlalchemy import ColumnElement, Select, exists, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.access import TenantContext
from app.core.config import Settings
from app.core.errors import (
    ConflictError,
    IdempotencyKeyReusedError,
    NotFoundError,
    PublicationExistsError,
    PublicationNotAllowedError,
    PublicationStateError,
    ReconcileNeedsReviewError,
    VersionConflictError,
)
from app.models import (
    ChannelAccount,
    ClientCreative,
    ClientCreativeVersion,
    Creative,
    CreativeVersion,
    IdempotencyRecord,
    Job,
    OutboxEvent,
    Publication,
    PublicationAttempt,
    PublicationItem,
    StudySnapshot,
    TenantPublishingPause,
)
from app.models.channel_accounts import AccountChannel
from app.models.enums import Channel, CreativeKind, ExecutionState
from app.models.publications import (
    PUBLICATION_JOB_KIND,
    RESOLUTION_NOTE_MAX_CHARS,
    PublicationState,
)
from app.schemas.channel_capabilities import ContentType, Network
from app.schemas.publications import (
    PublicationAttemptRead,
    PublicationCreate,
    PublicationPage,
    PublicationRead,
    PublicationReconcile,
    PublicationSummary,
    PublishingControlsRead,
    ReconcileResolution,
    ScheduleInput,
)
from app.schemas.social_access import DispatchAuthorization
from app.services import (
    account_access,
    channel_capabilities,
    creatives,
    dispatch_gate,
    idempotency,
    jobs,
    scheduling,
)
from app.services.approval_placement import (
    CONTENT_TYPES_BY_FORMAT,
    DispatchPlacement,
    approved_content_type,
    placement_refusal,
    sends_link,
)
from app.services.creative_owners import Owner, owner_columns, owner_of
from app.services.paging import newest_first_page
from app.services.publication_approval import ApprovalClearance, ApprovalGuard
from app.services.publication_checks import (
    MESSAGES,
    BlockReason,
    ContentTarget,
    PublicationBlockedError,
    blocked,
    check_content,
    check_version_format,
)
from app.services.validation_only import versions as client_versions

logger = logging.getLogger(__name__)

CREATE_ROUTE: Final = "POST /publications"
# Outbox event type of a dispatch; payload: publication_id, attempt_id, schedule_version.
PUBLICATION_EVENT: Final = "publication.dispatch"
WAITING: Final = frozenset({PublicationState.QUEUED, PublicationState.SCHEDULED})
IN_FLIGHT: Final = WAITING | {
    PublicationState.VALIDATING,
    PublicationState.SUBMITTING,
    PublicationState.PROCESSING,
}
# Nothing was sent (or the attempt ended without publishing): safe to withdraw.
CANCELLABLE: Final = WAITING | {
    PublicationState.VALIDATING,
    PublicationState.BLOCKED,
    PublicationState.FAILED,
}
RETRYABLE: Final = frozenset({PublicationState.FAILED, PublicationState.BLOCKED})
MAY_BE_LIVE: Final = frozenset(
    {
        PublicationState.SUBMITTING,
        PublicationState.PROCESSING,
        PublicationState.UNKNOWN,
        PublicationState.PUBLISHED,
    }
)
# Channels this app publishes to (NRC-14 Facebook Pages, NRC-15 Instagram, NRC-34 Threads, NRC-36
# LinkedIn, NRC-71 X), from the registry so
# publishing_available on accounts always agrees. One publication per creative version and
# account: a post to both is two publications with separate attempts.
PUBLISHING_CHANNELS: Final = frozenset(
    AccountChannel(network.value) for network in channel_capabilities.PUBLISH_FLOW_NETWORKS
)
RESIDUAL_RISK: Final = (
    "Meta may already show this post. It cannot be withdrawn from this app (removal is not built "
    "yet); remove it on the Facebook Page if needed."
)
INSTAGRAM_RESIDUAL_RISK: Final = (
    "Instagram may already show this post. It cannot be withdrawn from this app (removal is not "
    "built yet); remove it in the Instagram account if needed."
)
OUTCOME_CONFIRMED_NOT_PUBLISHED: Final = "OUTCOME_CONFIRMED_NOT_PUBLISHED"
# The guard's refusal codes and the message a publication shows for each.
_GUARD_REFUSALS: Final[Mapping[str, BlockReason]] = MappingProxyType(
    {
        BlockReason.APPROVAL_NOT_FRESH.value: BlockReason.APPROVAL_NOT_FRESH,
        BlockReason.APPROVAL_PLACEMENT_MISSING.value: BlockReason.APPROVAL_PLACEMENT_MISSING,
        BlockReason.APPROVAL_PLACEMENT_MISMATCH.value: BlockReason.APPROVAL_PLACEMENT_MISMATCH,
    }
)


def dispatch_event(
    tenant_id: UUID,
    job_id: UUID,
    publication_id: UUID,
    attempt_id: UUID,
    schedule_version: int,
    available_at: datetime | ColumnElement[datetime],
) -> OutboxEvent:
    # Ids and the schedule version only: never post text or URLs.
    return OutboxEvent(
        tenant_id=tenant_id,
        job_id=job_id,
        event_type=PUBLICATION_EVENT,
        payload={
            "publication_id": str(publication_id),
            "attempt_id": str(attempt_id),
            "schedule_version": schedule_version,
        },
        available_at=available_at,
        attempts=0,
    )


def resolve_dispatch_at(schedule: ScheduleInput, settings: Settings, now: datetime) -> datetime:
    """UTC instant the post is due: now, or the scheduled local time resolved in its zone.

    Raises:
        ScheduleTimeInvalidError: unknown zone, a DST gap or overlap, too soon or too far.
    """
    if schedule.publish_now:
        return now
    # The schema guarantees both fields when publish_now is false.
    if schedule.scheduled_local_time is None or schedule.timezone is None:
        raise ValueError("scheduled_local_time and timezone are required")
    dispatch_at = scheduling.resolve_local_time(schedule.scheduled_local_time, schedule.timezone)
    scheduling.check_window(
        dispatch_at,
        now,
        min_lead_seconds=settings.publication_min_lead_seconds,
        max_days=settings.publication_max_schedule_days,
    )
    return dispatch_at


def _not_allowed(error: PublicationBlockedError) -> PublicationNotAllowedError:
    return PublicationNotAllowedError(
        error.message, details={"reason": error.reason, **error.details}
    )


async def publication_placement(
    db: AsyncSession,
    tenant_id: UUID,
    publication: Publication | PublicationCreate,
    channel: AccountChannel,
) -> DispatchPlacement:
    """Where a publication posts, in the terms of NRC-12's approval placement. A read only, so
    it may run before the guard.

    The channel and account are the publication's. Audience and site are the version's brief
    (NRC-2): a Page or Instagram post has no targeting of its own, it is published for what the
    version says.
    The destination is the link the post carries: the version's link on a Threads text post
    (sends_link, NRC-34), none elsewhere, so there an approval whose version has a link does not
    cover the publication (APPROVAL_PLACEMENT_MISMATCH) until posting the link is built.

    Raises:
        PublicationBlockedError: CHANNEL_NOT_SUPPORTED, for a channel approvals do not cover.
    """
    try:
        approved_channel = Channel(channel.value)
    except ValueError:
        raise blocked(BlockReason.CHANNEL_NOT_SUPPORTED, channel=channel.value) from None
    owner = target_of(publication)
    if owner.kind is CreativeKind.CLIENT_CREATIVE:
        # A validation-only post has no brief: no audience, site or link (NRC-40).
        return DispatchPlacement(
            channel=approved_channel,
            channel_account_id=publication.channel_account_id,
            audience=None,
            site=None,
            destination_url=None,
        )
    brief = (
        await db.execute(
            select(
                CreativeVersion.audience,
                CreativeVersion.site,
                CreativeVersion.destination_url,
                CreativeVersion.post_format,
            ).where(
                CreativeVersion.tenant_id == tenant_id,
                CreativeVersion.creative_id == owner.creative_id,
                CreativeVersion.version == owner.version,
            )
        )
    ).one_or_none()
    return DispatchPlacement(
        channel=approved_channel,
        channel_account_id=publication.channel_account_id,
        audience=None if brief is None else brief.audience,
        site=None if brief is None else brief.site,
        destination_url=brief.destination_url
        if brief is not None and sends_link(approved_channel, brief.post_format)
        else None,
    )


async def check_approval(
    db: AsyncSession,
    guard: ApprovalGuard,
    tenant_id: UUID,
    publication: Publication | PublicationCreate,
    placement: DispatchPlacement,
    now: datetime,
    asset_ids: tuple[UUID, ...],
) -> ContentType:
    """Run NRC-12's guard for this placement and compare what it cleared with what will be
    published.

    Call it before any write in the transaction: on a stale approval the guard commits its own
    evidence. asset_ids are the publication's media in order; the approval must cover exactly
    those, in that order (a carousel shown in another order is another post). The publication's
    content type must be one the approved post format covers (NRC-32).

    Returns:
        The content type to publish as: the publication's, or the approved format's default
        when a new publication names none.

    Raises:
        PublicationBlockedError: APPROVAL_NOT_FOUND, APPROVAL_NOT_FRESH (with the guard's
            stale_reasons), APPROVAL_PLACEMENT_MISSING / APPROVAL_PLACEMENT_MISMATCH (with the
            guard's fields, or when the cleared placement is not this one), APPROVAL_MISMATCH
            or CONTENT_TYPE_NOT_APPROVED.
    """
    try:
        clearance = await guard(
            db, tenant_id, publication.approval_id, placement=placement, now=now
        )
    except NotFoundError:
        raise blocked(BlockReason.APPROVAL_NOT_FOUND) from None
    except ConflictError as error:
        reason = _GUARD_REFUSALS.get(error.code, BlockReason.APPROVAL_NOT_FRESH)
        raise PublicationBlockedError(
            error.code, MESSAGES[reason], dict(error.details or {})
        ) from None
    owner = target_of(publication)
    cleared = (
        clearance.creative_kind,
        clearance.creative_id,
        clearance.creative_version,
        clearance.manifest_sha256,
        tuple(clearance.asset_ids),
    )
    wanted = (
        owner.kind,
        owner.creative_id,
        owner.version,
        publication.approval_manifest_hash,
        asset_ids,
    )
    if cleared != wanted:
        raise blocked(BlockReason.APPROVAL_MISMATCH)
    # NRC-12 refuses a dispatch elsewhere itself; comparing the placement it cleared keeps that
    # true here even if a guard stopped checking (defence in depth, same rules).
    refusal = placement_refusal(clearance.placement, placement)
    if refusal is not None:
        details: dict[str, object] = {
            "approval_id": str(clearance.approval_id),
            "fields": [field.value for field in refusal.fields],
        }
        if refusal.missing_from is not None:
            raise blocked(
                BlockReason.APPROVAL_PLACEMENT_MISSING,
                **details,
                missing_from=refusal.missing_from.value,
            )
        raise blocked(BlockReason.APPROVAL_PLACEMENT_MISMATCH, **details)
    requested = publication.content_type
    return _approved_content_type(
        clearance, None if requested is None else ContentType(requested.value)
    )


def _approved_content_type(
    clearance: ApprovalClearance, requested: ContentType | None
) -> ContentType:
    # The approved manifest's post format decides feed or Story, never the live version's.
    post_format = clearance.post_format
    content_type = approved_content_type(post_format, requested)
    if content_type is None:
        covered = CONTENT_TYPES_BY_FORMAT.get(post_format, frozenset())
        raise blocked(
            BlockReason.CONTENT_TYPE_NOT_APPROVED,
            approval_id=str(clearance.approval_id),
            post_format=post_format.value,
            content_type=None if requested is None else requested.value,
            approved_content_types=sorted(kind.value for kind in covered),
        )
    return content_type


def target_of(publication: Publication | PublicationCreate) -> Owner:
    """The creative version a publication (or a request for one) is for, of either kind."""
    if isinstance(publication, PublicationCreate):
        return Owner(
            publication.creative_kind, publication.creative_id, publication.creative_version
        )
    return owner_of(publication)


async def _snapshot_of(
    db: AsyncSession, ctx: TenantContext, data: PublicationCreate
) -> tuple[UUID, int]:
    """The study snapshot the version was written against, for the carrier job.

    Raises:
        NotFoundError: the creative is not visible to the caller.
        PublicationNotAllowedError: a validation-only version written without a snapshot (its
            report can't pass, so its approval can't exist either).
    """
    if data.creative_kind is CreativeKind.CREATIVE:
        creative = await creatives.get_creative(db, ctx, data.creative_id)
        return creative.study_snapshot_id, creative.study_snapshot_version
    row = (
        await db.execute(
            select(ClientCreativeVersion.study_snapshot_id, StudySnapshot.version)
            .join(
                ClientCreative,
                (ClientCreative.tenant_id == ClientCreativeVersion.tenant_id)
                & (ClientCreative.id == ClientCreativeVersion.creative_id),
            )
            .outerjoin(
                StudySnapshot,
                (StudySnapshot.tenant_id == ClientCreativeVersion.tenant_id)
                & (StudySnapshot.id == ClientCreativeVersion.study_snapshot_id),
            )
            .where(
                *client_versions.visible_to(ctx),
                ClientCreativeVersion.creative_id == data.creative_id,
                ClientCreativeVersion.version == data.creative_version,
            )
        )
    ).one_or_none()
    if row is None:
        raise NotFoundError("Creative not found.")
    if row.study_snapshot_id is None or row.version is None:
        raise _not_allowed(blocked(BlockReason.VALIDATION_NOT_CURRENT, status="STUDY_CHANGED"))
    return row.study_snapshot_id, row.version


async def find_replay(
    db: AsyncSession, tenant_id: UUID, route: str, key: str, fingerprint: str
) -> UUID | None:
    # Read-only first look, so a replay never runs the approval guard (which may lock and
    # commit). A concurrent first request is still caught by idempotency.claim later.
    record = await db.scalar(
        select(IdempotencyRecord).where(
            IdempotencyRecord.tenant_id == tenant_id,
            IdempotencyRecord.route == route,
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


async def publishable_account(
    db: AsyncSession, ctx: TenantContext, account_id: UUID
) -> ChannelAccount:
    """The account a publication goes to, visible to the caller and on a channel published to.

    Raises:
        NotFoundError: outside the caller's groups or tenant (404, like NRC-31's endpoints).
        PublicationNotAllowedError: CHANNEL_NOT_SUPPORTED.
    """
    account = await db.scalar(
        select(ChannelAccount).where(
            ChannelAccount.tenant_id == ctx.tenant_id,
            ChannelAccount.id == account_id,
            account_access.visible_accounts(ctx),
        )
    )
    if account is None:
        raise NotFoundError("Account not found.")
    if account.channel not in PUBLISHING_CHANNELS:
        # connection_state says why too, e.g. waiting_for_platform_approval for X (NRC-31).
        record = channel_capabilities.capability_record(account.channel)
        shown = channel_capabilities.connection_state(account.state, record)
        raise _not_allowed(
            blocked(
                BlockReason.CHANNEL_NOT_SUPPORTED,
                channel=account.channel,
                connection_state=shown.value,
            )
        )
    return account


async def clear_approval(
    db: AsyncSession,
    ctx: TenantContext,
    data: PublicationCreate,
    account: ChannelAccount,
    *,
    guard: ApprovalGuard | None,
    now: datetime,
) -> tuple[PublicationBlockedError | None, ContentType]:
    """NRC-12's guard for one account, and the content type to publish as (NRC-32: the
    requested one if the approved post format covers it, else the format's default).

    Returns APPROVAL_GUARD_UNAVAILABLE as the first item in a build without a guard (the
    publication is then recorded BLOCKED with the requested content type), else None once
    cleared. Reads only before it: on a stale approval the guard commits its own evidence.

    Raises:
        PublicationNotAllowedError: the guard refused it (details.reason, see check_approval),
            or there is no guard and no content_type to record.
    """
    if guard is None:
        unavailable = blocked(BlockReason.APPROVAL_GUARD_UNAVAILABLE)
        if data.content_type is None:
            # Only the guard reads the approved post format; without it nothing derives one.
            raise _not_allowed(unavailable)
        return unavailable, ContentType(data.content_type.value)
    try:
        placement = await publication_placement(db, ctx.tenant_id, data, account.channel)
        if data.content_type is not None:
            # Before the guard: a text post sent as an image (or the reverse) would otherwise
            # read as APPROVAL_MISMATCH, since its media differ from the approved ones.
            await check_version_format(
                db,
                data.creative_id,
                data.creative_version,
                ContentType(data.content_type.value),
                creatives.visible_to(ctx),
            )
        content_type = await check_approval(
            db, guard, ctx.tenant_id, data, placement, now, data.media_ids
        )
    except PublicationBlockedError as error:
        raise _not_allowed(error) from None
    return None, content_type


async def check_target(
    db: AsyncSession,
    ctx: TenantContext,
    data: PublicationCreate,
    account: ChannelAccount,
    content_type: ContentType,
    now: datetime,
) -> DispatchAuthorization:
    """The content checks on the account's network, NRC-31's publish gate and the duplicate
    check. Returns the gate's authorization, kept for dispatch.

    Raises:
        PublicationNotAllowedError: a content check or the gate refused it (details.reason).
        PublicationExistsError: this version already has a publication for the account.
    """
    target = ContentTarget(
        ctx.tenant_id,
        data.creative_id,
        data.creative_version,
        content_type,
        data.media_ids,
        Network(account.channel.value),
        data.creative_kind,
    )
    try:
        content = await check_content(db, target, now)
    except PublicationBlockedError as error:
        raise _not_allowed(error) from None
    authorization = await _authorize(db, ctx, account.id, content_type, content.study_id)
    await _refuse_duplicate(db, ctx.tenant_id, data)
    return authorization


async def _authorize(
    db: AsyncSession,
    ctx: TenantContext,
    account_id: UUID,
    content_type: ContentType,
    study_id: UUID,
) -> DispatchAuthorization:
    """NRC-31's publish gate for the scheduling user; its authorization is kept for dispatch.

    Raises:
        PublicationNotAllowedError: details.reason is the gate's DispatchBlock value.
    """
    decision = await dispatch_gate.evaluate(
        db,
        tenant_id=ctx.tenant_id,
        actor_sub=ctx.principal.sub,
        target=dispatch_gate.PublishTarget(account_id, content_type, study_id),
    )
    if decision.reason is not None or decision.authorization is None:
        reason = decision.reason
        raise PublicationNotAllowedError(
            dispatch_gate.MESSAGES[reason] if reason is not None else None,
            details={"reason": None if reason is None else reason.value, **decision.details},
        )
    return decision.authorization


async def create_publication(
    db: AsyncSession,
    ctx: TenantContext,
    data: PublicationCreate,
    idempotency_key: str,
    *,
    guard: ApprovalGuard | None,
    settings: Settings,
    correlation_id: str,
    now: datetime | None = None,
) -> tuple[PublicationRead, bool]:
    """Record one publication, its first attempt, carrier job and dispatch event; commit.

    In a build without an approval guard it is recorded BLOCKED with APPROVAL_GUARD_UNAVAILABLE
    and nothing is queued: dispatch fails closed.

    Raises:
        NotFoundError: creative or account not visible to the caller.
        ScheduleTimeInvalidError: the scheduled time cannot be used (422).
        PublicationNotAllowedError: a scheduling check refused it (details.reason), including
            APPROVAL_NOT_FRESH with the guard's stale_reasons and CONTENT_TYPE_NOT_APPROVED
            when the approved post format does not cover content_type.
        PublicationExistsError: this version already has a publication for the account.
        IdempotencyKeyReusedError: the key was used with another payload.
    """
    now = datetime.now(UTC) if now is None else now
    fingerprint = idempotency.request_hash(ctx.principal.sub, data)
    replayed = await find_replay(db, ctx.tenant_id, CREATE_ROUTE, idempotency_key, fingerprint)
    if replayed is not None:
        return await get_publication(db, ctx, replayed), True

    account = await publishable_account(db, ctx, data.channel_account_id)
    blocked_by, content_type = await clear_approval(db, ctx, data, account, guard=guard, now=now)
    snapshot = await _snapshot_of(db, ctx, data)
    dispatch_at = resolve_dispatch_at(data, settings, now)
    authorization = await check_target(db, ctx, data, account, content_type, now)

    existing = await idempotency.claim(
        db, ctx.tenant_id, CREATE_ROUTE, idempotency_key, fingerprint
    )
    if existing is not None:
        return await get_publication(db, ctx, existing), True
    publication_id = await record_publication(
        db,
        ctx,
        NewPublication(
            data, account, content_type, authorization, blocked_by, dispatch_at, correlation_id
        ),
        snapshot,
        settings,
    )
    await idempotency.complete(db, ctx.tenant_id, CREATE_ROUTE, idempotency_key, publication_id)
    await db.commit()
    return await get_publication(db, ctx, publication_id), False


@dataclass(frozen=True, slots=True)
class NewPublication:
    # One publication that passed every check, ready to be recorded.
    data: PublicationCreate
    account: ChannelAccount
    # What the approval's post format publishes it as (NRC-32), from clear_approval.
    content_type: ContentType
    authorization: DispatchAuthorization
    blocked_by: PublicationBlockedError | None
    dispatch_at: datetime
    correlation_id: str
    batch_id: UUID | None = None


async def record_publication(
    db: AsyncSession,
    ctx: TenantContext,
    new: NewPublication,
    snapshot: tuple[UUID, int],
    settings: Settings,
) -> UUID:
    """Add the publication, its items, first attempt, carrier job and dispatch event to the
    caller's transaction (flushed, not committed); returns the publication id. snapshot is the
    study snapshot (id, version) the version was written against, for the carrier job.

    Raises:
        PublicationExistsError: a concurrent request created the same version/account first
            (the transaction is rolled back).
    """
    data, account, blocked_by, dispatch_at = new.data, new.account, new.blocked_by, new.dispatch_at
    media = data.media_ids
    publication_id, attempt_id, job_id = uuid4(), uuid4(), uuid4()
    state = PublicationState.QUEUED if data.publish_now else PublicationState.SCHEDULED
    if blocked_by is not None:
        state = PublicationState.BLOCKED
    db.add(
        _carrier_job(
            ctx,
            job_id,
            target_of(data),
            *snapshot,
            dispatch_at,
            settings,
            blocked_by,
        )
    )
    await db.flush()
    db.add(
        Publication(
            id=publication_id,
            tenant_id=ctx.tenant_id,
            **owner_columns(data.creative_kind, data.creative_id, data.creative_version),
            approval_id=data.approval_id,
            approval_manifest_hash=data.approval_manifest_hash,
            batch_id=new.batch_id,
            channel_account_id=account.id,
            channel=account.channel,
            content_type=new.content_type,
            asset_id=media[0] if media else None,
            state=state,
            state_code=None if blocked_by is None else blocked_by.reason,
            state_message=None if blocked_by is None else blocked_by.message,
            version=1,
            schedule_version=1,
            publish_now=data.publish_now,
            scheduled_local_time=data.scheduled_local_time,
            timezone=data.timezone,
            dispatch_at=dispatch_at,
            capability_version=new.authorization.capability_version,
            dispatch_authorization=new.authorization.model_dump(mode="json"),
            current_attempt_id=attempt_id,
            attempt_count=1,
            simulated=False,
            correlation_id=new.correlation_id,
            created_by=ctx.principal.sub,
        )
    )
    try:
        await db.flush()
    except IntegrityError:
        # Another request created the same version/account publication first.
        await db.rollback()
        await _refuse_duplicate(db, ctx.tenant_id, data)
        raise
    if data.asset_ids is not None:
        # The carousel's items in the approved order; position 0 is also asset_id.
        db.add_all(
            PublicationItem(
                tenant_id=ctx.tenant_id,
                publication_id=publication_id,
                position=position,
                asset_id=asset_id,
            )
            for position, asset_id in enumerate(data.asset_ids)
        )
    db.add(_new_attempt(ctx, attempt_id, publication_id, 1, job_id, state, "create", dispatch_at))
    if blocked_by is None:
        db.add(dispatch_event(ctx.tenant_id, job_id, publication_id, attempt_id, 1, dispatch_at))
    logger.info(
        "publication accepted publication=%s tenant=%s account=%s state=%s dispatch_at=%s "
        "batch=%s correlation_id=%s",
        publication_id,
        ctx.tenant_id,
        account.id,
        state.value,
        dispatch_at.isoformat(),
        new.batch_id,
        new.correlation_id,
    )
    return publication_id


async def _refuse_duplicate(db: AsyncSession, tenant_id: UUID, data: PublicationCreate) -> None:
    client = data.creative_kind is CreativeKind.CLIENT_CREATIVE
    owner = Publication.client_creative_id if client else Publication.creative_id
    version = Publication.client_creative_version if client else Publication.creative_version
    existing = await db.scalar(
        select(Publication.id).where(
            Publication.tenant_id == tenant_id,
            owner == data.creative_id,
            version == data.creative_version,
            Publication.channel_account_id == data.channel_account_id,
            Publication.state != PublicationState.CANCELLED,
        )
    )
    if existing is not None:
        raise PublicationExistsError(details={"publication_id": str(existing)})


def _carrier_job(
    ctx: TenantContext,
    job_id: UUID,
    owner: Owner,
    snapshot_id: UUID,
    snapshot_version: int,
    dispatch_at: datetime,
    settings: Settings,
    blocked_by: PublicationBlockedError | None,
) -> Job:
    # The durable job the attempt's outbox events belong to (jobs.kind 'publication'). Its state
    # follows the attempt coarsely; the publication holds the real delivery state.
    return Job(
        id=job_id,
        tenant_id=ctx.tenant_id,
        kind=PUBLICATION_JOB_KIND,
        **owner_columns(owner.kind, owner.creative_id, owner.version),
        study_snapshot_id=snapshot_id,
        study_snapshot_version=snapshot_version,
        state=ExecutionState.QUEUED if blocked_by is None else ExecutionState.FAILED,
        attempt_count=0,
        max_attempts=settings.publication_max_failed_leases,
        deadline_at=dispatch_at + timedelta(seconds=settings.publication_missed_window_seconds),
        failure_code=None if blocked_by is None else blocked_by.reason,
        completed_at=None if blocked_by is None else func.now(),
        created_by=ctx.principal.sub,
    )


def _new_attempt(
    ctx: TenantContext,
    attempt_id: UUID,
    publication_id: UUID,
    number: int,
    job_id: UUID,
    state: PublicationState,
    trigger: str,
    due_at: datetime,
) -> PublicationAttempt:
    return PublicationAttempt(
        id=attempt_id,
        tenant_id=ctx.tenant_id,
        publication_id=publication_id,
        number=number,
        job_id=job_id,
        state=state,
        trigger=trigger,
        due_at=due_at,
        submit_tries=0,
        simulated=False,
        created_by=ctx.principal.sub,
    )


def visible_filters(ctx: TenantContext) -> tuple[ColumnElement[bool], ...]:
    # Tenant, the creative's study and the account's groups: anything else answers 404. Every
    # read uses it (GET /publications and POST /publications/search), so they see the same rows.
    account_visible = exists(
        select(ChannelAccount.id).where(
            ChannelAccount.tenant_id == Publication.tenant_id,
            ChannelAccount.id == Publication.channel_account_id,
            account_access.visible_accounts(ctx),
        )
    )
    creative_visible = exists(
        select(Creative.id).where(
            Creative.tenant_id == Publication.tenant_id,
            Creative.id == Publication.creative_id,
            Creative.study_id.in_(ctx.study_ids),
        )
    )
    # A validation-only creative's publication (NRC-40): the same study rule.
    client_visible = exists(
        select(ClientCreative.id).where(
            ClientCreative.tenant_id == Publication.tenant_id,
            ClientCreative.id == Publication.client_creative_id,
            ClientCreative.study_id.in_(ctx.study_ids),
        )
    )
    return (
        Publication.tenant_id == ctx.tenant_id,
        or_(creative_visible, client_visible),
        account_visible,
    )


async def _find(
    db: AsyncSession, ctx: TenantContext, publication_id: UUID, *, lock: bool = False
) -> Publication:
    # populate_existing: the worker may have moved it since this session last read it.
    query: Select[Publication] = (
        select(Publication)
        .where(*visible_filters(ctx), Publication.id == publication_id)
        .execution_options(populate_existing=True)
    )
    if lock:
        query = query.with_for_update(of=Publication)
    publication = await db.scalar(query)
    if publication is None:
        raise NotFoundError("Publication not found.")
    return publication


def residual_risk(state: PublicationState, channel: AccountChannel) -> str | None:
    if state not in MAY_BE_LIVE:
        return None
    return INSTAGRAM_RESIDUAL_RISK if channel is AccountChannel.INSTAGRAM else RESIDUAL_RISK


async def media_by_publication(
    db: AsyncSession, tenant_id: UUID, publications: Sequence[Publication]
) -> dict[UUID, tuple[UUID, ...]]:
    """Each publication's media in the approved order, in one query for the whole batch.

    Carousels and multi-photo posts read publication_items; a single image or video is its
    asset_id; text has none.
    """
    several = {p.id for p in publications if p.content_type is ContentType.MULTI_IMAGE}
    items: dict[UUID, list[UUID]] = {}
    if several:
        rows = await db.execute(
            select(PublicationItem.publication_id, PublicationItem.asset_id)
            .where(
                PublicationItem.tenant_id == tenant_id,
                PublicationItem.publication_id.in_(several),
            )
            .order_by(PublicationItem.publication_id, PublicationItem.position)
        )
        for row in rows:
            items.setdefault(row.publication_id, []).append(row.asset_id)
    media: dict[UUID, tuple[UUID, ...]] = {}
    for publication in publications:
        if publication.id in several:
            media[publication.id] = tuple(items.get(publication.id, ()))
        elif publication.asset_id is not None:
            media[publication.id] = (publication.asset_id,)
        else:
            media[publication.id] = ()
    return media


async def media_ids(db: AsyncSession, publication: Publication) -> tuple[UUID, ...]:
    """One publication's media in the approved order (see media_by_publication)."""
    found = await media_by_publication(db, publication.tenant_id, [publication])
    return found[publication.id]


def to_summary(publication: Publication, asset_ids: tuple[UUID, ...]) -> PublicationSummary:
    owner = owner_of(publication)
    return PublicationSummary(
        publication_id=publication.id,
        batch_id=publication.batch_id,
        creative_kind=owner.kind,
        creative_id=owner.creative_id,
        creative_version=owner.version,
        approval_id=publication.approval_id,
        approval_manifest_hash=publication.approval_manifest_hash,
        channel_account_id=publication.channel_account_id,
        channel=publication.channel,
        content_type=publication.content_type,
        asset_id=publication.asset_id,
        asset_ids=list(asset_ids),
        state=publication.state,
        state_code=publication.state_code,
        state_message=publication.state_message,
        version=publication.version,
        publish_now=publication.publish_now,
        scheduled_local_time=publication.scheduled_local_time,
        timezone=publication.timezone,
        dispatch_at=publication.dispatch_at,
        provider_post_id=publication.provider_post_id,
        permalink_url=publication.permalink_url,
        simulated=publication.simulated,
        published_at=publication.published_at,
        unknown_since=publication.unknown_since,
        created_by=publication.created_by,
        created_at=publication.created_at,
        updated_at=publication.updated_at,
        cancelled_at=publication.cancelled_at,
    )


def _attempt_read(attempt: PublicationAttempt) -> PublicationAttemptRead:
    return PublicationAttemptRead(
        attempt_id=attempt.id,
        number=attempt.number,
        state=attempt.state,
        trigger=attempt.trigger,
        due_at=attempt.due_at,
        validating_at=attempt.validating_at,
        submitted_at=attempt.submitted_at,
        finished_at=attempt.finished_at,
        due_to_submit_ms=attempt.due_to_submit_ms,
        provider_post_id=attempt.provider_post_id,
        provider_media_id=attempt.provider_media_id,
        provider_container_id=attempt.provider_container_id,
        provider_child_ids=list(attempt.provider_child_ids or ()),
        publish_requested_at=attempt.publish_requested_at,
        provider_trace_id=attempt.provider_trace_id,
        simulated=attempt.simulated,
        failure_code=attempt.failure_code,
        failure_message=attempt.failure_message,
        outcome_source=attempt.outcome_source,
        resolved_by=attempt.resolved_by,
        resolution_note=attempt.resolution_note,
        created_at=attempt.created_at,
    )


async def get_publication(
    db: AsyncSession, ctx: TenantContext, publication_id: UUID
) -> PublicationRead:
    publication = await _find(db, ctx, publication_id)
    attempts = await db.scalars(
        select(PublicationAttempt)
        .where(
            PublicationAttempt.tenant_id == ctx.tenant_id,
            PublicationAttempt.publication_id == publication.id,
        )
        .order_by(PublicationAttempt.number.desc())
        .execution_options(populate_existing=True)
    )
    return PublicationRead(
        **to_summary(publication, await media_ids(db, publication)).model_dump(),
        residual_risk=residual_risk(publication.state, publication.channel),
        attempts=[_attempt_read(attempt) for attempt in attempts],
    )


async def list_publications(
    db: AsyncSession,
    ctx: TenantContext,
    *,
    state: PublicationState | None,
    creative_id: UUID | None,
    channel_account_id: UUID | None,
    before: datetime | None,
    limit: int,
) -> PublicationPage:
    query = select(Publication).where(*visible_filters(ctx))
    if state is not None:
        query = query.where(Publication.state == state)
    if creative_id is not None:
        query = query.where(Publication.creative_id == creative_id)
    if channel_account_id is not None:
        query = query.where(Publication.channel_account_id == channel_account_id)
    rows, next_before = await newest_first_page(
        db,
        query,
        created_at=Publication.created_at,
        row_id=Publication.id,
        sort_key=lambda row: (row[0].created_at, row[0].id),
        before=before,
        limit=limit,
    )
    found = [row[0] for row in rows]
    media = await media_by_publication(db, ctx.tenant_id, found)
    return PublicationPage(
        items=[to_summary(publication, media[publication.id]) for publication in found],
        next_before=next_before,
    )


def _check_version(publication: Publication, expected: int) -> None:
    if publication.version != expected:
        raise VersionConflictError(
            "The publication changed since you loaded it. Reload and try again.",
            details={"current_version": publication.version},
        )


def _state_conflict(publication: Publication, action: str) -> PublicationStateError:
    details: dict[str, object] = {"state": publication.state.value, "action": action}
    risk = residual_risk(publication.state, publication.channel)
    if risk is not None:
        details["residual_risk"] = risk
    return PublicationStateError(
        f"A {publication.state.value} publication cannot be {action}.", details=details
    )


async def _current_attempt(db: AsyncSession, publication: Publication) -> PublicationAttempt:
    attempt = await db.scalar(
        select(PublicationAttempt)
        .where(
            PublicationAttempt.tenant_id == publication.tenant_id,
            PublicationAttempt.id == publication.current_attempt_id,
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if attempt is None:
        raise NotFoundError("Publication attempt not found.")
    return attempt


def _bump(publication: Publication, *, schedule: bool) -> None:
    publication.version += 1
    if schedule:
        publication.schedule_version += 1
    publication.updated_at = datetime.now(UTC)


async def reschedule(
    db: AsyncSession,
    ctx: TenantContext,
    publication_id: UUID,
    expected_version: int,
    schedule: ScheduleInput,
    *,
    settings: Settings,
    now: datetime | None = None,
) -> PublicationRead:
    """Move a waiting publication to a new time (or now). Events of the old time are suppressed.

    Raises:
        NotFoundError, VersionConflictError (412), PublicationStateError (not waiting),
        ScheduleTimeInvalidError (422), PublicationNotAllowedError (publish gate).
    """
    now = datetime.now(UTC) if now is None else now
    publication = await _find(db, ctx, publication_id, lock=True)
    _check_version(publication, expected_version)
    if publication.state not in WAITING:
        raise _state_conflict(publication, "rescheduled")
    dispatch_at = resolve_dispatch_at(schedule, settings, now)
    study_id = DispatchAuthorization.model_validate(publication.dispatch_authorization).study_id
    authorization = await _authorize(
        db, ctx, publication.channel_account_id, publication.content_type, study_id
    )
    attempt = await _current_attempt(db, publication)
    publication.publish_now = schedule.publish_now
    publication.scheduled_local_time = schedule.scheduled_local_time
    publication.timezone = schedule.timezone
    publication.dispatch_at = dispatch_at
    publication.state = (
        PublicationState.QUEUED if schedule.publish_now else PublicationState.SCHEDULED
    )
    publication.state_code = None
    publication.state_message = None
    publication.dispatch_authorization = authorization.model_dump(mode="json")
    publication.capability_version = authorization.capability_version
    _bump(publication, schedule=True)
    attempt.state = publication.state
    attempt.due_at = dispatch_at
    attempt.updated_at = now
    await db.execute(
        update(Job)
        .where(Job.tenant_id == ctx.tenant_id, Job.id == attempt.job_id)
        .values(
            deadline_at=dispatch_at + timedelta(seconds=settings.publication_missed_window_seconds),
            updated_at=func.now(),
        )
        .execution_options(synchronize_session=False)
    )
    db.add(
        dispatch_event(
            ctx.tenant_id,
            attempt.job_id,
            publication.id,
            attempt.id,
            publication.schedule_version,
            dispatch_at,
        )
    )
    await db.commit()
    logger.info(
        "publication rescheduled publication=%s tenant=%s dispatch_at=%s schedule_version=%s",
        publication.id,
        ctx.tenant_id,
        dispatch_at.isoformat(),
        publication.schedule_version,
    )
    return await get_publication(db, ctx, publication.id)


async def cancel(
    db: AsyncSession, ctx: TenantContext, publication_id: UUID, expected_version: int
) -> PublicationRead:
    """Withdraw a publication that has not been sent. Repeating it on a cancelled one is a no-op.

    Raises:
        NotFoundError, VersionConflictError (412), PublicationStateError: it may already be live
            (details.residual_risk).
    """
    publication = await _find(db, ctx, publication_id, lock=True)
    if publication.state is PublicationState.CANCELLED:
        return await get_publication(db, ctx, publication.id)
    _check_version(publication, expected_version)
    if publication.state not in CANCELLABLE:
        raise _state_conflict(publication, "cancelled")
    attempt = await _current_attempt(db, publication)
    publication.state = PublicationState.CANCELLED
    publication.state_code = None
    publication.state_message = None
    publication.cancelled_by = ctx.principal.sub
    publication.cancelled_at = datetime.now(UTC)
    _bump(publication, schedule=True)
    if attempt.state in IN_FLIGHT:
        attempt.state = PublicationState.CANCELLED
        attempt.finished_at = publication.cancelled_at
        attempt.updated_at = publication.cancelled_at
    await jobs.transition(
        db, attempt.job_id, allowed_from=jobs.NON_TERMINAL_STATES, to=ExecutionState.CANCELLED
    )
    await db.commit()
    logger.info(
        "publication cancelled publication=%s tenant=%s by=%s",
        publication.id,
        ctx.tenant_id,
        ctx.principal.sub,
    )
    return await get_publication(db, ctx, publication.id)


async def retry(
    db: AsyncSession,
    ctx: TenantContext,
    publication_id: UUID,
    expected_version: int,
    *,
    guard: ApprovalGuard | None,
    settings: Settings,
    now: datetime | None = None,
) -> PublicationRead:
    """Start a new attempt for a FAILED or BLOCKED publication. Never for UNKNOWN: reconcile it.

    Raises:
        NotFoundError, VersionConflictError (412), PublicationStateError,
        PublicationNotAllowedError (approval guard missing or refusing, publish gate).
    """
    now = datetime.now(UTC) if now is None else now
    found = await _find(db, ctx, publication_id)
    if guard is None:
        raise _not_allowed(blocked(BlockReason.APPROVAL_GUARD_UNAVAILABLE))
    try:
        # The guard is the first write in the transaction: on a stale approval it commits its
        # own evidence.
        approved = await media_ids(db, found)
        placement = await publication_placement(db, ctx.tenant_id, found, found.channel)
        await check_approval(db, guard, ctx.tenant_id, found, placement, now, approved)
    except PublicationBlockedError as error:
        raise _not_allowed(error) from None
    publication = await _find(db, ctx, publication_id, lock=True)
    _check_version(publication, expected_version)
    if publication.state not in RETRYABLE:
        raise _state_conflict(publication, "retried")
    study_id = DispatchAuthorization.model_validate(publication.dispatch_authorization).study_id
    authorization = await _authorize(
        db, ctx, publication.channel_account_id, publication.content_type, study_id
    )
    still_ahead = not publication.publish_now and publication.dispatch_at > now
    dispatch_at = publication.dispatch_at if still_ahead else now
    snapshot = (
        await db.execute(
            select(Job.study_snapshot_id, Job.study_snapshot_version)
            .join(
                PublicationAttempt,
                (PublicationAttempt.tenant_id == Job.tenant_id)
                & (PublicationAttempt.job_id == Job.id),
            )
            .where(
                PublicationAttempt.tenant_id == ctx.tenant_id,
                PublicationAttempt.id == publication.current_attempt_id,
            )
        )
    ).one()
    attempt_id, job_id = uuid4(), uuid4()
    number = publication.attempt_count + 1
    db.add(
        _carrier_job(
            ctx,
            job_id,
            owner_of(publication),
            snapshot.study_snapshot_id,
            snapshot.study_snapshot_version,
            dispatch_at,
            settings,
            None,
        )
    )
    await db.flush()
    state = PublicationState.SCHEDULED if still_ahead else PublicationState.QUEUED
    db.add(
        _new_attempt(ctx, attempt_id, publication.id, number, job_id, state, "retry", dispatch_at)
    )
    publication.state = state
    publication.state_code = None
    publication.state_message = None
    publication.dispatch_at = dispatch_at
    publication.current_attempt_id = attempt_id
    publication.attempt_count = number
    publication.unknown_since = None
    # The next send says again whether it is simulated.
    publication.simulated = False
    publication.dispatch_authorization = authorization.model_dump(mode="json")
    publication.capability_version = authorization.capability_version
    _bump(publication, schedule=True)
    await db.flush()
    db.add(
        dispatch_event(
            ctx.tenant_id,
            job_id,
            publication.id,
            attempt_id,
            publication.schedule_version,
            dispatch_at,
        )
    )
    await db.commit()
    logger.info(
        "publication retried publication=%s tenant=%s attempt=%s by=%s",
        publication.id,
        ctx.tenant_id,
        number,
        ctx.principal.sub,
    )
    return await get_publication(db, ctx, publication.id)


async def reconcile(
    db: AsyncSession,
    ctx: TenantContext,
    publication_id: UUID,
    body: PublicationReconcile,
) -> PublicationRead:
    """Settle an UNKNOWN (or unconfirmed PROCESSING) publication without resending it.

    lookup and confirmed_published queue a status lookup by provider id (the worker verifies
    with Meta before anything is shown as published; for Instagram the post id is the IG media
    id, or the recorded container is asked); confirmed_not_published ends the attempt as FAILED
    so it can be retried. Who resolved it and their note stay on the attempt.

    Raises:
        NotFoundError, PublicationStateError, ReconcileNeedsReviewError (no id to look up).
    """
    publication = await _find(db, ctx, publication_id, lock=True)
    allowed = {PublicationState.UNKNOWN}
    if body.resolution is ReconcileResolution.LOOKUP:
        allowed.add(PublicationState.PROCESSING)
    if publication.state not in allowed:
        raise _state_conflict(publication, "reconciled")
    attempt = await _current_attempt(db, publication)
    now = datetime.now(UTC)
    if body.resolution is ReconcileResolution.CONFIRMED_NOT_PUBLISHED:
        _resolve_not_published(publication, attempt, ctx, body, now)
        await jobs.transition(
            db,
            attempt.job_id,
            allowed_from=jobs.NON_TERMINAL_STATES,
            to=ExecutionState.FAILED,
            failure_code=OUTCOME_CONFIRMED_NOT_PUBLISHED,
        )
    else:
        if body.provider_post_id is not None:
            if attempt.provider_post_id not in (None, body.provider_post_id):
                raise PublicationStateError(
                    "Another post id is already recorded for this attempt.",
                    details={"state": publication.state.value, "action": "reconciled"},
                )
            attempt.provider_post_id = body.provider_post_id
            attempt.resolved_by = ctx.principal.sub
            attempt.resolution_note = _note(body)
        if not has_provider_id(attempt):
            raise ReconcileNeedsReviewError(details={"state": publication.state.value})
        attempt.updated_at = now
        _bump(publication, schedule=False)
        db.add(
            dispatch_event(
                ctx.tenant_id,
                attempt.job_id,
                publication.id,
                attempt.id,
                publication.schedule_version,
                func.now(),
            )
        )
    await db.commit()
    logger.info(
        "publication reconcile requested publication=%s tenant=%s resolution=%s by=%s",
        publication.id,
        ctx.tenant_id,
        body.resolution.value,
        ctx.principal.sub,
    )
    return await get_publication(db, ctx, publication.id)


def has_provider_id(attempt: PublicationAttempt) -> bool:
    """Whether the attempt recorded an id the provider can be asked about (post, media or
    container), or a Threads, LinkedIn or X step progress its publisher reconciles from."""
    return any(
        value is not None
        for value in (
            attempt.provider_post_id,
            attempt.provider_media_id,
            attempt.provider_container_id,
            attempt.provider_progress,
        )
    )


def _note(body: PublicationReconcile) -> str | None:
    return None if body.note is None else body.note[:RESOLUTION_NOTE_MAX_CHARS]


def _resolve_not_published(
    publication: Publication,
    attempt: PublicationAttempt,
    ctx: TenantContext,
    body: PublicationReconcile,
    now: datetime,
) -> None:
    message = "A person checked the account and found no post from this attempt."
    publication.state = PublicationState.FAILED
    publication.state_code = OUTCOME_CONFIRMED_NOT_PUBLISHED
    publication.state_message = message
    _bump(publication, schedule=True)
    attempt.state = PublicationState.FAILED
    attempt.failure_code = OUTCOME_CONFIRMED_NOT_PUBLISHED
    attempt.failure_message = message
    attempt.outcome_source = "operator"
    attempt.resolved_by = ctx.principal.sub
    attempt.resolution_note = _note(body)
    attempt.finished_at = now
    attempt.updated_at = now


async def publishing_controls(
    db: AsyncSession, ctx: TenantContext, settings: Settings
) -> PublishingControlsRead:
    pause = await db.scalar(
        select(TenantPublishingPause).where(TenantPublishingPause.tenant_id == ctx.tenant_id)
    )
    return PublishingControlsRead(
        publishing_mode=settings.publishing_mode,
        global_paused=settings.publishing_paused,
        tenant_paused=pause is not None and pause.paused,
        reason=None if pause is None else pause.reason,
        changed_by=None if pause is None else pause.changed_by,
        changed_at=None if pause is None else pause.changed_at,
    )


async def set_tenant_pause(
    db: AsyncSession,
    ctx: TenantContext,
    settings: Settings,
    *,
    paused: bool,
    reason: str | None,
) -> PublishingControlsRead:
    """Pause or resume all dispatch for the tenant at once (an upsert, so concurrent calls
    never fail on the key). Publications keep waiting while paused; nothing is cancelled."""
    await db.execute(
        pg_insert(TenantPublishingPause)
        .values(
            tenant_id=ctx.tenant_id,
            paused=paused,
            reason=reason,
            changed_by=ctx.principal.sub,
            changed_at=func.now(),
        )
        .on_conflict_do_update(
            index_elements=[TenantPublishingPause.tenant_id],
            set_={
                "paused": paused,
                "reason": reason,
                "changed_by": ctx.principal.sub,
                "changed_at": func.now(),
            },
        )
    )
    await db.commit()
    logger.warning(
        "publishing %s tenant=%s by=%s",
        "paused" if paused else "resumed",
        ctx.tenant_id,
        ctx.principal.sub,
    )
    return await publishing_controls(db, ctx, settings)


async def tenant_paused(db: AsyncSession, tenant_id: UUID) -> bool:
    paused = await db.scalar(
        select(TenantPublishingPause.paused).where(TenantPublishingPause.tenant_id == tenant_id)
    )
    return bool(paused)
