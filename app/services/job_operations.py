"""Operator replay and settlement of jobs that wait for an operator (NRC-6), with an audit row.

Two kinds of job end up here with their credits HELD, because the provider may have billed them:
- UNKNOWN jobs the worker gave up on (no unprocessed job.run event is left);
- CANCELLED jobs whose outcome was unknown when they were cancelled (failure_code
  CANCELLED_OUTCOME_UNKNOWN).
`replay` hands the first kind back to the worker. `settle` ends either kind once the operator has
checked the outcome with the provider. Both write one job_operator_actions row in the same
transaction as the change, and commit once. Callers are the operator endpoints (marketing_app,
job:operate), which pass the authenticated caller as the operator.
"""

import logging
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from types import MappingProxyType
from typing import Final
from uuid import UUID, uuid4

from sqlalchemy import exists, func, select, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.tokens import Principal
from app.core.config import Settings
from app.core.errors import (
    AuthenticationError,
    DependencyUnavailableError,
    JobOperationNotAllowedError,
    NotFoundError,
)
from app.db.session import bind_tenant
from app.models import CreditReservation, Job, JobOperatorAction, OutboxEvent
from app.models.enums import ExecutionState, JobOperationRefusal
from app.models.jobs import (
    FAILURE_MESSAGE_MAX_CHARS,
    OPERATOR_MAX_CHARS,
    OPERATOR_SUB_MAX_CHARS,
    OperatorAction,
    OperatorSource,
    ReservationState,
)
from app.schemas.jobs import MAX_ACTUAL_USD_MICROS, JobKind, JobOperatorActionRead
from app.services import spend
from app.services.jobs import RUN_EVENT, TERMINAL_STATES, settle_reservation, transition

logger = logging.getLogger(__name__)

# failure_code of a job an operator settled (a CANCELLED job keeps its own code).
OPERATOR_SETTLED_BILLED: Final = "OPERATOR_SETTLED_BILLED"
OPERATOR_SETTLED_NOT_BILLED: Final = "OPERATOR_SETTLED_NOT_BILLED"
_SETTLED_MESSAGES: Final = MappingProxyType(
    {
        True: "An operator checked the outcome with the provider: it billed this job.",
        False: "An operator checked the outcome with the provider: it did not bill this job.",
    }
)
# The kinds POST /creative-jobs creates: the only jobs with credits and "job.run" events.
_GENERATION_KINDS: Final = tuple(kind.value for kind in JobKind)
# SQLSTATE lock_not_available: lock_timeout expired.
_LOCK_NOT_AVAILABLE: Final = "55P03"


@dataclass(frozen=True, slots=True)
class OperatorIdentity:
    # The authenticated caller an audit row names. Built from the access token, never the body.

    sub: str
    username: str

    @classmethod
    def from_principal(cls, principal: Principal) -> OperatorIdentity:
        # The subject identifies the caller, so it is never cut: one that doesn't fit the audit
        # column is refused. The username is only a label and is shortened to its column.
        if len(principal.sub) > OPERATOR_SUB_MAX_CHARS:
            raise AuthenticationError("The access token's subject is not a valid user id.")
        return cls(sub=principal.sub, username=principal.username[:OPERATOR_MAX_CHARS])


def _refuse(job: Job | None, reason: JobOperationRefusal) -> JobOperationNotAllowedError:
    state = None if job is None else job.state.value
    return JobOperationNotAllowedError(
        "This operation is not allowed for the job in its current state.",
        details={"state": state, "reason": reason.value},
    )


def _audit_row(operator: OperatorIdentity, reason: str, **values: object) -> JobOperatorAction:
    return JobOperatorAction(
        operator=operator.username,
        operator_sub=operator.sub,
        operator_source=OperatorSource.API,
        reason=reason,
        **values,
    )


@asynccontextmanager
async def _bounded_lock_wait(
    db: AsyncSession, settings: Settings, action: str, tenant_id: UUID, job_id: UUID
) -> AsyncGenerator[None]:
    """Wait at most JOB_OPERATION_LOCK_TIMEOUT_SECONDS for the job's rows, then answer a
    retryable 503 instead of hanging the request (a worker step may hold the job row).

    The timeout is SET LOCAL, so it ends with the transaction. Replay adds a new run event but
    never locks an existing one, so it can't deadlock with a worker that holds its event.
    """
    timeout_ms = round(settings.job_operation_lock_timeout_seconds * 1000)
    await db.execute(select(func.set_config("lock_timeout", f"{timeout_ms}ms", True)))
    try:
        yield
    except DBAPIError as error:
        sqlstate = getattr(getattr(error, "orig", None), "sqlstate", None)
        if sqlstate != _LOCK_NOT_AVAILABLE:
            raise
        await db.rollback()
        logger.exception(
            "operator action lock timeout action=%s job=%s tenant=%s sqlstate=%s",
            action,
            job_id,
            tenant_id,
            sqlstate,
        )
        raise DependencyUnavailableError("The job is busy. Try again in a moment.") from None


async def _committed(db: AsyncSession, action: JobOperatorAction) -> JobOperatorActionRead:
    await db.commit()
    # Loads created_at (a server default) for the response; bind_tenant is re-applied on commit.
    await db.refresh(action)
    return JobOperatorActionRead.model_validate(action)


async def _locked_job(db: AsyncSession, tenant_id: UUID, job_id: UUID) -> Job:
    # The row lock makes two operators acting on one job take turns (the second sees the result).
    # Generation jobs only: validation jobs share the table but run on "validation.run" events
    # and hold no credits, so a replay's "job.run" event or a settle must never reach one.
    job = await db.scalar(
        select(Job)
        .where(Job.tenant_id == tenant_id, Job.id == job_id, Job.kind.in_(_GENERATION_KINDS))
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if job is None:
        raise NotFoundError("Job not found.")
    return job


async def _locked_reservation_state(db: AsyncSession, job_id: UUID) -> ReservationState:
    state = await db.scalar(
        select(CreditReservation.state).where(CreditReservation.job_id == job_id).with_for_update()
    )
    if state is None:
        # Every accepted job has one reservation; a job without one is not ours to settle.
        raise NotFoundError("Job not found.")
    return state


async def _run_event_pending(db: AsyncSession, tenant_id: UUID, job_id: UUID) -> bool:
    return bool(
        await db.scalar(
            select(
                exists().where(
                    OutboxEvent.tenant_id == tenant_id,
                    OutboxEvent.job_id == job_id,
                    OutboxEvent.event_type == RUN_EVENT,
                    OutboxEvent.processed_at.is_(None),
                )
            )
        )
    )


async def _require_stopped_unknown(db: AsyncSession, job: Job) -> None:
    # UNKNOWN and no unprocessed run event: the worker has stopped working on it.
    if job.state in TERMINAL_STATES:
        raise _refuse(job, JobOperationRefusal.JOB_FINISHED)
    if job.state is not ExecutionState.UNKNOWN:
        raise _refuse(job, JobOperationRefusal.NOT_UNKNOWN)
    if await _run_event_pending(db, job.tenant_id, job.id):
        raise _refuse(job, JobOperationRefusal.RUN_EVENT_PENDING)


async def _replay(
    db: AsyncSession,
    tenant_id: UUID,
    job_id: UUID,
    *,
    operator: OperatorIdentity,
    reason: str,
    settings: Settings,
) -> JobOperatorActionRead:
    """Give an UNKNOWN job the worker stopped on a new run event. Returns the audit row, whose
    outbox_event_id is that event.

    The worker then reconciles with the job's own provider idempotency key (never a new one), so
    the provider returns the original request instead of billing a second generation. The
    deadline restarts, or the worker would give up again at once. Credits stay HELD.

    Raises:
        NotFoundError: no such job under this tenant.
        JobOperationNotAllowedError: the job is finished, not UNKNOWN, or a run event is pending.
    """
    await bind_tenant(db, tenant_id)
    job = await _locked_job(db, tenant_id, job_id)
    await _require_stopped_unknown(db, job)
    reservation = await _locked_reservation_state(db, job_id)

    event_id = uuid4()
    deadline_at = datetime.now(UTC) + timedelta(seconds=settings.generation_deadline_seconds)
    moved = await transition(
        db,
        job_id,
        allowed_from={ExecutionState.UNKNOWN},
        to=ExecutionState.UNKNOWN,
        deadline_at=deadline_at,
    )
    if not moved:
        raise _refuse(job, JobOperationRefusal.STATE_CHANGED)
    db.add(
        OutboxEvent(
            id=event_id,
            tenant_id=tenant_id,
            job_id=job_id,
            event_type=RUN_EVENT,
            payload={"job_id": str(job_id)},
            attempts=0,
        )
    )
    # The event row must exist before the audit row names it.
    await db.flush()
    row = _audit_row(
        operator,
        reason,
        tenant_id=tenant_id,
        job_id=job_id,
        action=OperatorAction.REPLAY,
        job_state_before=ExecutionState.UNKNOWN,
        job_state_after=ExecutionState.UNKNOWN,
        reservation_state_before=reservation,
        reservation_state_after=reservation,
        outbox_event_id=event_id,
    )
    db.add(row)
    result = await _committed(db, row)
    logger.info(
        "operator action=%s job=%s tenant=%s event=%s by=%s",
        OperatorAction.REPLAY.value,
        job_id,
        tenant_id,
        event_id,
        operator.sub,
    )
    return result


async def _settle(
    db: AsyncSession,
    tenant_id: UUID,
    job_id: UUID,
    *,
    billed: bool,
    actual_usd_micros: int | None,
    operator: OperatorIdentity,
    reason: str,
) -> JobOperatorActionRead:
    """End a job whose credits are HELD, after the operator checked the outcome with the provider.
    Returns the audit row.

    Billed commits the credits and the provider spend (the actual cost when given, else the
    estimate); not billed releases both. An UNKNOWN job the worker stopped on becomes FAILED with
    failure_code OPERATOR_SETTLED_BILLED or OPERATOR_SETTLED_NOT_BILLED. A CANCELLED job with
    HELD credits stays CANCELLED (a terminal state never changes). Once settled nothing is HELD,
    so a second settle is refused.

    Raises:
        NotFoundError: no such job under this tenant.
        JobOperationNotAllowedError: the job is not one of the two kinds above, a run event is
            still pending, nothing is HELD, or actual_usd_micros is negative or given unbilled.
    """
    if actual_usd_micros is not None and (
        not billed or not 0 <= actual_usd_micros <= MAX_ACTUAL_USD_MICROS
    ):
        raise _refuse(None, JobOperationRefusal.INVALID_ACTUAL_COST)
    await bind_tenant(db, tenant_id)
    job = await _locked_job(db, tenant_id, job_id)
    reservation = await _locked_reservation_state(db, job_id)
    state_before = job.state
    if state_before is ExecutionState.UNKNOWN:
        await _require_stopped_unknown(db, job)
    elif state_before is ExecutionState.CANCELLED:
        pass
    elif state_before in TERMINAL_STATES:
        raise _refuse(job, JobOperationRefusal.JOB_FINISHED)
    else:
        raise _refuse(job, JobOperationRefusal.NOT_AWAITING_OPERATOR)
    if reservation is not ReservationState.HELD:
        raise _refuse(job, JobOperationRefusal.NOTHING_HELD)

    # First, while the job is still UNKNOWN or CANCELLED with HELD credits: the database
    # function settles provider spend only in that state (the API role can't update it directly).
    await spend.settle_for_operator(db, job_id, billed=billed, actual_usd_micros=actual_usd_micros)
    if state_before is ExecutionState.UNKNOWN:
        code = OPERATOR_SETTLED_BILLED if billed else OPERATOR_SETTLED_NOT_BILLED
        values: dict[str, object] = {
            "failure_code": code,
            "failure_message": _SETTLED_MESSAGES[billed][:FAILURE_MESSAGE_MAX_CHARS],
        }
        if actual_usd_micros is not None:
            values["provider_cost_actual_usd_micros"] = actual_usd_micros
        moved = await transition(
            db,
            job_id,
            allowed_from={ExecutionState.UNKNOWN},
            to=ExecutionState.FAILED,
            **values,
        )
        if not moved:
            raise _refuse(job, JobOperationRefusal.STATE_CHANGED)
        state_after = ExecutionState.FAILED
    else:
        # transition() never leaves a terminal state, so the cost is recorded directly.
        if actual_usd_micros is not None:
            await db.execute(
                update(Job)
                .where(Job.id == job_id, Job.state == ExecutionState.CANCELLED)
                .values(provider_cost_actual_usd_micros=actual_usd_micros, updated_at=func.now())
                .execution_options(synchronize_session=False)
            )
        state_after = ExecutionState.CANCELLED

    reservation_after = ReservationState.COMMITTED if billed else ReservationState.RELEASED
    await settle_reservation(db, job_id, reservation_after)
    kind = OperatorAction.SETTLE_BILLED if billed else OperatorAction.SETTLE_NOT_BILLED
    row = _audit_row(
        operator,
        reason,
        tenant_id=tenant_id,
        job_id=job_id,
        action=kind,
        job_state_before=state_before,
        job_state_after=state_after,
        reservation_state_before=reservation,
        reservation_state_after=reservation_after,
    )
    db.add(row)
    result = await _committed(db, row)
    logger.info(
        "operator action=%s job=%s tenant=%s event=%s by=%s",
        kind.value,
        job_id,
        tenant_id,
        None,
        operator.sub,
    )
    return result


async def replay(
    db: AsyncSession,
    tenant_id: UUID,
    job_id: UUID,
    *,
    operator: OperatorIdentity,
    reason: str,
    settings: Settings,
) -> JobOperatorActionRead:
    # _replay, with the row waits bounded (DependencyUnavailableError, 503, past the timeout).
    async with _bounded_lock_wait(db, settings, OperatorAction.REPLAY.value, tenant_id, job_id):
        return await _replay(
            db, tenant_id, job_id, operator=operator, reason=reason, settings=settings
        )


async def settle(
    db: AsyncSession,
    tenant_id: UUID,
    job_id: UUID,
    *,
    billed: bool,
    actual_usd_micros: int | None,
    operator: OperatorIdentity,
    reason: str,
    settings: Settings,
) -> JobOperatorActionRead:
    # _settle, with the row waits bounded (DependencyUnavailableError, 503, past the timeout).
    action = OperatorAction.SETTLE_BILLED if billed else OperatorAction.SETTLE_NOT_BILLED
    async with _bounded_lock_wait(db, settings, action.value, tenant_id, job_id):
        return await _settle(
            db,
            tenant_id,
            job_id,
            billed=billed,
            actual_usd_micros=actual_usd_micros,
            operator=operator,
            reason=reason,
        )
