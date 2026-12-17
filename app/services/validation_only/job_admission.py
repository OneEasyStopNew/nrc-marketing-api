# Admission of a validation-only version's text job (NRC-40), shared by the caption and the
# cross-media components so both reuse, join, limit and queue the same way.

from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.errors import ValidationBudgetError, ValidationLimitError
from app.models import Job, ValidationRun
from app.models.enums import ExecutionState
from app.schemas.policies import PolicyBundleRead
from app.services import validations
from app.services.validation_only.ports import ValidationSubject


@dataclass(frozen=True, slots=True)
class Admitted:
    # run: a finished run copied to this version (no job). job_id: the job to wait for, queued
    # now or joined. Neither: the tenant's limit or daily budget is reached.
    run: ValidationRun | None = None
    job_id: UUID | None = None


async def admit(
    db: AsyncSession,
    subject: ValidationSubject,
    *,
    job_kind: str,
    key: str,
    target: validations.Target,
    policy: PolicyBundleRead,
    settings: Settings,
    now: datetime,
) -> Admitted:
    # Reuse, then join, then the early limit and budget checks, then queue: whatever the code
    # checks would find and whether the model is on.
    reused = await validations.reusable(db, subject.tenant_id, key)
    if reused is not None:
        return Admitted(run=await copied(db, subject, reused))
    # Admission is serialised per tenant (the lock is held until the report commits), so
    # two reports can't both miss an equal job and pay twice.
    await validations.admission_lock(db, subject.tenant_id)
    joined = await validations.joinable(
        db, subject.tenant_id, subject.creative_id, subject.version, key, client=True
    )
    if joined is not None:
        return Admitted(job_id=joined.id)
    try:
        await validations.check_active_limit(db, subject.tenant_id, settings)
        # The same early budget refusal as a generated caption's check (#115).
        await validations.check_daily_budget(
            db, subject.tenant_id, settings, live=settings.validation_model_mode == "live"
        )
    except ValidationLimitError, ValidationBudgetError:
        # The limit is only enforced here, at admission: the worker runs every queued job.
        return Admitted()
    job_id = await validations.queue_job(
        db,
        subject.tenant_id,
        subject.actor,
        job_kind=job_kind,
        creative_id=subject.creative_id,
        creative_version=subject.version,
        target=target,
        policy=policy,
        settings=settings,
        now=now,
        reuse_key=key,
        client=True,
    )
    return Admitted(job_id=job_id)


async def job_and_run(
    db: AsyncSession, subject: ValidationSubject, job_id: UUID, job_kind: str
) -> tuple[Job | None, ValidationRun | None]:
    # The job of this creative now, and its stored run once it succeeded (None before).
    job = await db.scalar(
        select(Job).where(
            Job.tenant_id == subject.tenant_id,
            Job.id == job_id,
            Job.client_creative_id == subject.creative_id,
            Job.kind == job_kind,
        )
    )
    if job is None or job.state is not ExecutionState.SUCCEEDED:
        return job, None
    run = await db.scalar(
        select(ValidationRun).where(
            ValidationRun.tenant_id == subject.tenant_id, ValidationRun.id == job.id
        )
    )
    return job, run


async def copied(
    db: AsyncSession, subject: ValidationSubject, source: ValidationRun
) -> ValidationRun:
    # The same result for this version (equal reuse key or a joined job): no model call again.
    run = validations.reuse_run(
        source,
        subject.tenant_id,
        subject.actor,
        subject.creative_id,
        subject.version,
        client=True,
    )
    db.add(run)
    await db.flush()
    return run


def stopped_reason(job: Job | None) -> str:
    if job is None:
        return "the job is gone"
    return job.failure_message or job.failure_code or f"the job ended {job.state.value}"
