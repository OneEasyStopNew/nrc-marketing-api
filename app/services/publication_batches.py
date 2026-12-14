"""One post to several channel accounts with one approval and one publish (NRC-68).

A batch is checked account by account exactly as POST /publications checks one account
(app.services.publications), plus whether the approval covers the account. Any failure creates
nothing and lists every failing account; otherwise one normal publication per account is
recorded in one transaction, each with its own state, attempts and retry. The worker never
reads the batch: it dispatches the publications as it does any other.
"""

import logging
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Final
from uuid import UUID, uuid4

from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.access import TenantContext
from app.core.config import Settings
from app.core.errors import (
    AppError,
    NotFoundError,
    PublicationBatchNotAllowedError,
    PublicationExistsError,
    PublicationNotAllowedError,
)
from app.models import Approval, ChannelAccount, Creative, Publication, PublicationBatch
from app.models.publications import PublicationState
from app.schemas.approvals import ManifestPlacement
from app.schemas.channel_capabilities import ContentType
from app.schemas.publication_batches import (
    BatchRefusalReason,
    PublicationBatchCreate,
    PublicationBatchRead,
    PublicationBatchRefusal,
)
from app.schemas.publications import PublicationCreate
from app.services import creatives, idempotency
from app.services.publication_approval import ApprovalGuard
from app.services.publication_checks import BlockReason, PublicationBlockedError
from app.services.publications import (
    NewPublication,
    check_target,
    clear_approval,
    find_replay,
    media_by_publication,
    publishable_account,
    record_publication,
    resolve_dispatch_at,
    to_summary,
    visible_filters,
)

logger = logging.getLogger(__name__)

CREATE_ROUTE: Final = "POST /publication-batches"
# Guard refusals about the approval itself, not the account: once one is seen, every other
# account fails the same way and the guard is not asked again.
_APPROVAL_WIDE: Final = frozenset(
    {
        BlockReason.APPROVAL_NOT_FOUND.value,
        BlockReason.APPROVAL_NOT_FRESH.value,
        BlockReason.APPROVAL_MISMATCH.value,
    }
)
_MESSAGES: Final = {
    BatchRefusalReason.ACCOUNT_NOT_AVAILABLE: "This account was not found, or you can't "
    "publish to it.",
    BatchRefusalReason.ACCOUNT_NOT_COVERED: "The approval does not cover this account. Drop it "
    "or get an approval that covers it.",
}


def _for_account(data: PublicationBatchCreate, account_id: UUID) -> PublicationCreate:
    # The batch body with one account: what POST /publications would have been sent for it.
    fields = data.model_dump(exclude={"channel_account_ids"})
    return PublicationCreate.model_validate({**fields, "channel_account_id": account_id})


def _refusal(account_id: UUID, error: AppError) -> PublicationBatchRefusal:
    details = error.details or {}
    if isinstance(error, NotFoundError):
        reason = BatchRefusalReason.ACCOUNT_NOT_AVAILABLE
        return PublicationBatchRefusal(
            channel_account_id=account_id, reason=reason, message=_MESSAGES[reason]
        )
    if isinstance(error, PublicationExistsError):
        existing = details.get("publication_id")
        return PublicationBatchRefusal(
            channel_account_id=account_id,
            reason=BatchRefusalReason.PUBLICATION_EXISTS,
            message=error.message,
            publication_id=None if existing is None else UUID(str(existing)),
        )
    return PublicationBatchRefusal(
        channel_account_id=account_id,
        reason=str(details.get("reason") or error.code),
        message=error.message,
    )


def _not_covered(account_id: UUID) -> PublicationBatchRefusal:
    reason = BatchRefusalReason.ACCOUNT_NOT_COVERED
    return PublicationBatchRefusal(
        channel_account_id=account_id, reason=reason, message=_MESSAGES[reason]
    )


async def _covered_accounts(
    db: AsyncSession, tenant_id: UUID, approval_id: UUID
) -> frozenset[UUID] | None:
    # The accounts the approval's manifest lists (one for v1, several for v2). None when there
    # is no such approval or its manifest has no placement: the guard then refuses it itself.
    manifest = await db.scalar(
        select(Approval.manifest).where(Approval.tenant_id == tenant_id, Approval.id == approval_id)
    )
    if not isinstance(manifest, dict) or "placement" not in manifest:
        return None
    try:
        placement = ManifestPlacement.model_validate(manifest["placement"])
    except ValidationError:
        return None
    return frozenset(placement.account_ids)


def _batch_refused(
    order: Sequence[UUID], refusals: dict[UUID, PublicationBatchRefusal]
) -> PublicationBatchNotAllowedError:
    accounts = [refusals[a].model_dump(mode="json") for a in order if a in refusals]
    return PublicationBatchNotAllowedError(details={"accounts": accounts})


async def _replay_after_wait(
    db: AsyncSession, ctx: TenantContext, idempotency_key: str, fingerprint: str
) -> PublicationBatchRead | None:
    # A same-key request can commit while this one waits on the approval locks; its publications
    # then read as duplicates here. Answer with its batch instead of refusing (read committed).
    replayed = await find_replay(db, ctx.tenant_id, CREATE_ROUTE, idempotency_key, fingerprint)
    if replayed is None:
        return None
    await db.rollback()
    return await get_batch(db, ctx, replayed)


async def create_batch(
    db: AsyncSession,
    ctx: TenantContext,
    data: PublicationBatchCreate,
    idempotency_key: str,
    *,
    guard: ApprovalGuard | None,
    settings: Settings,
    correlation_id: str,
    now: datetime | None = None,
) -> tuple[PublicationBatchRead, bool]:
    """Check every account, then record the batch and one publication per account; commit.

    Raises:
        NotFoundError: the creative is not visible to the caller.
        ScheduleTimeInvalidError: the scheduled time cannot be used (422).
        PublicationBatchNotAllowedError: one or more accounts failed (details.accounts lists
            every one); nothing was created.
        IdempotencyKeyReusedError: the key was used with another payload.
    """
    now = datetime.now(UTC) if now is None else now
    fingerprint = idempotency.request_hash(ctx.principal.sub, data)
    replayed = await find_replay(db, ctx.tenant_id, CREATE_ROUTE, idempotency_key, fingerprint)
    if replayed is not None:
        return await get_batch(db, ctx, replayed), True

    order = data.channel_account_ids
    targets = {account_id: _for_account(data, account_id) for account_id in order}
    covered = await _covered_accounts(db, ctx.tenant_id, data.approval_id)
    refusals: dict[UUID, PublicationBatchRefusal] = {}
    cleared: dict[UUID, tuple[ChannelAccount, PublicationBlockedError | None, ContentType]] = {}
    approval_refused: PublicationNotAllowedError | None = None
    # Reads and the guard only until every account passed: a stale approval commits evidence.
    for account_id, target in targets.items():
        try:
            account = await publishable_account(db, ctx, account_id)
            if covered is not None and account_id not in covered:
                refusals[account_id] = _not_covered(account_id)
                continue
            if approval_refused is not None:
                raise approval_refused
            blocked_by, content_type = await clear_approval(
                db, ctx, target, account, guard=guard, now=now
            )
        except (NotFoundError, PublicationNotAllowedError) as error:
            refusals[account_id] = _refusal(account_id, error)
            reason = (error.details or {}).get("reason")
            if isinstance(error, PublicationNotAllowedError) and reason in _APPROVAL_WIDE:
                approval_refused = error
            continue
        cleared[account_id] = (account, blocked_by, content_type)
    if not cleared:
        if replay := await _replay_after_wait(db, ctx, idempotency_key, fingerprint):
            return replay, True
        await db.rollback()
        raise _batch_refused(order, refusals)
    creative = await creatives.get_creative(db, ctx, data.creative_id)
    snapshot = (creative.study_snapshot_id, creative.study_snapshot_version)
    dispatch_at = resolve_dispatch_at(data, settings, now)
    planned: list[NewPublication] = []
    batch_id = uuid4()
    for account_id, (account, blocked_by, content_type) in cleared.items():
        try:
            authorization = await check_target(
                db, ctx, targets[account_id], account, content_type, now
            )
        except (PublicationNotAllowedError, PublicationExistsError) as error:
            refusals[account_id] = _refusal(account_id, error)
            continue
        planned.append(
            NewPublication(
                targets[account_id],
                account,
                content_type,
                authorization,
                blocked_by,
                dispatch_at,
                correlation_id,
                batch_id,
            )
        )
    if refusals:
        if replay := await _replay_after_wait(db, ctx, idempotency_key, fingerprint):
            return replay, True
        await db.rollback()
        raise _batch_refused(order, refusals)

    existing = await idempotency.claim(
        db, ctx.tenant_id, CREATE_ROUTE, idempotency_key, fingerprint
    )
    if existing is not None:
        return await get_batch(db, ctx, existing), True
    db.add(
        PublicationBatch(
            id=batch_id,
            tenant_id=ctx.tenant_id,
            creative_id=data.creative_id,
            creative_version=data.creative_version,
            approval_id=data.approval_id,
            channel_account_ids=list(order),
            correlation_id=correlation_id,
            created_by=ctx.principal.sub,
        )
    )
    await db.flush()
    for new in planned:
        try:
            await record_publication(db, ctx, new, snapshot, settings)
        except PublicationExistsError as error:
            # A concurrent POST /publications won the race for this account; nothing is kept.
            raise _batch_refused(order, {new.account.id: _refusal(new.account.id, error)}) from None
    await idempotency.complete(db, ctx.tenant_id, CREATE_ROUTE, idempotency_key, batch_id)
    await db.commit()
    logger.info(
        "publication batch accepted batch=%s tenant=%s accounts=%s correlation_id=%s",
        batch_id,
        ctx.tenant_id,
        len(order),
        correlation_id,
    )
    return await get_batch(db, ctx, batch_id), False


async def get_batch(db: AsyncSession, ctx: TenantContext, batch_id: UUID) -> PublicationBatchRead:
    """The batch with each publication the caller can see, in request order, and the count
    per state (every state, zeros included).

    Raises:
        NotFoundError: no such batch in the tenant, its creative is outside the caller's
            studies, or none of its publications is visible to the caller.
    """
    batch = await db.scalar(
        select(PublicationBatch)
        .join(
            Creative,
            (Creative.tenant_id == PublicationBatch.tenant_id)
            & (Creative.id == PublicationBatch.creative_id),
        )
        .where(
            PublicationBatch.tenant_id == ctx.tenant_id,
            PublicationBatch.id == batch_id,
            Creative.study_id.in_(ctx.study_ids),
        )
        .execution_options(populate_existing=True)
    )
    found = (
        list(
            await db.scalars(
                select(Publication)
                .where(*visible_filters(ctx), Publication.batch_id == batch_id)
                .execution_options(populate_existing=True)
            )
        )
        if batch is not None
        else []
    )
    if batch is None or not found:
        raise NotFoundError("Publication batch not found.")
    position = {account_id: index for index, account_id in enumerate(batch.channel_account_ids)}
    found.sort(key=lambda publication: position.get(publication.channel_account_id, len(position)))
    media = await media_by_publication(db, ctx.tenant_id, found)
    counts = dict.fromkeys(PublicationState, 0)
    for publication in found:
        counts[publication.state] += 1
    return PublicationBatchRead(
        batch_id=batch.id,
        creative_id=batch.creative_id,
        creative_version=batch.creative_version,
        approval_id=batch.approval_id,
        created_by=batch.created_by,
        created_at=batch.created_at,
        items=[to_summary(publication, media[publication.id]) for publication in found],
        counts=counts,
    )
