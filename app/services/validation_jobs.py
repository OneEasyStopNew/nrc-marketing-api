"""The worker's half of brief and caption validation (NRC-7): one validation job, start to end.

POST /validations queued the job with everything pinned (creative version, study snapshot,
policy bundle version); a validation-only report (NRC-40) queues the same caption job for each
client creative version with a caption and an approved study snapshot. Here the worker
gathers the policy context, runs the code checks, asks the model about the semantic rules the
code left open, and inserts the finished run under the job's id. Runs are insert-only, so a run
is written exactly once, with the job's move to SUCCEEDED, in one transaction.

Throttling and timeouts are retried with backoff until the job's attempts or deadline run out;
then the run is stored with those rules UNABLE_TO_ASSESS (NEEDS_REVIEW), never PASS. A model
answer that fails verification is retried inside judging.run_judge, then treated the same way.
Nothing here starts generation: the generation gate only reads stored brief runs.
"""

import logging
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Final

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.errors import AppError, ValidationJobError
from app.models import Job
from app.models.enums import ExecutionState, JobStage, ModelCheckFailure, ValidationInputKind
from app.schemas.tenancy import StudyFacts
from app.services import irb_judging, judging, policies, rules, validations
from app.services.jobs import transition
from app.services.policy_context import PolicyContextProvider, StoredManifest
from app.services.providers.base import ProviderError
from app.services.providers.text_judge import TextJudge
from app.services.providers.validation_cost import (
    ValidationBudgetReachedError,
    ValidationCostLimitError,
)

_ACTIVE: Final = frozenset({ExecutionState.QUEUED, ExecutionState.RUNNING})

logger = logging.getLogger(__name__)


async def run(
    db: AsyncSession,
    job: Job,
    *,
    judge: TextJudge | None,
    context_provider: PolicyContextProvider,
    settings: Settings,
    now: datetime,
    heartbeat: Callable[[AsyncSession], Awaitable[None]],
    retry_delay: Callable[[int], float],
) -> float | None:
    """Run one validation job. Returns None when done, or the seconds until it should run again.

    Raises:
        ValidationJobError: the pinned creative version or policy version is unreadable or gone.
    """
    if job.state not in _ACTIVE:
        return None
    started = time.monotonic()
    kind = validations.INPUT_BY_JOB_KIND[job.kind]
    version = validations.pinned_policy_version(job)
    if version is None:
        raise ValidationJobError("The job has no readable policy version.")
    if not await transition(
        db, job.id, allowed_from=_ACTIVE, to=ExecutionState.RUNNING, stage=None
    ):
        # Another path finished the job since it was read: nothing left to do.
        return None
    # A generated creative version, or the caption of a validation-only one (NRC-40).
    owner = validations.owner_of(job)
    try:
        target = await validations.load_owner_target(db, job.tenant_id, owner)
        policy = await policies.get_policy_version(db, job.tenant_id, version)
    except AppError:
        raise ValidationJobError(
            "The creative version or policy version to check is gone."
        ) from None
    text = target.text(kind)
    stored, context_gaps = await validations.gather_context(
        db,
        job.tenant_id,
        job.created_by,
        context_provider,
        settings.policy_context_timeout_seconds,
        kind,
        text,
        target,
        policy,
        now,
    )
    judged = validations.Judged()
    if stored is None:
        # No policy context at all: every mandatory rule is UNABLE_TO_ASSESS (FAIL stays FAIL), so
        # the saved run can't pass (policy bundle contract, "Retrieval gaps").
        evaluation = rules.apply_missing_policy_context(
            rules.evaluate_text(kind, text, policy, target.facts),
            rules.applicable_rules(policy, kind),
            validations.CONTEXT_UNAVAILABLE_RULE,
        )
    else:
        selected = await validations.graph_rules(db, job.tenant_id, stored.manifest, policy)
        open_rules = rules.rules_for_model(text, selected, target.facts)
        review = None
        if open_rules and judge is not None:
            outcome = await review_text(
                db,
                job,
                judge,
                kind,
                text,
                open_rules,
                stored,
                settings,
                now,
                heartbeat,
                retry_delay,
                facts=target.facts,
            )
            if outcome is None or isinstance(outcome, float):
                return outcome
            review, judged = outcome
        # What the context couldn't settle is part of the saved result: a mandatory rule with a
        # missing source, unresolved applicability or a cut-short walk can't pass, even when its
        # code check or the model passed it.
        evaluation = rules.apply_policy_context(
            rules.evaluate_graph_rules(
                text,
                selected,
                target.facts,
                review,
                post=rules.PostContext.of(target.language, settings.policy_supported_languages),
            ),
            {rule.rule_id: rule for rule in selected},
            stored.manifest,
        )
    # Before the move to SUCCEEDED: the model call renews the lease, which commits.
    irb_flag = await irb_judging.with_suggestions(
        await validations.irb_flag_of(db, job.tenant_id, policy, kind, text, target, now),
        judge,
        settings,
        kind,
        text,
        # `now` is fixed for the run: add the time that has passed since it began.
        in_time=now + timedelta(seconds=time.monotonic() - started) < job.deadline_at,
        before_call=lambda: heartbeat(db),
    )
    # Moved first, in the same transaction as the insert. The row is locked since the move to
    # RUNNING above, so this fails only if that stops holding; then no run is stored.
    if not await transition(
        db, job.id, allowed_from={ExecutionState.RUNNING}, to=ExecutionState.SUCCEEDED
    ):
        logger.warning("validation job no longer running, run not stored job=%s", job.id)
        return None
    db.add(
        validations.new_run(
            run_id=job.id,
            tenant_id=job.tenant_id,
            creative_id=owner.creative_id,
            creative_version=owner.version,
            client=owner.client,
            kind=kind,
            text=text,
            target=target,
            policy=policy,
            evaluation=evaluation,
            evaluated_at=now,
            context=stored,
            context_gaps=context_gaps,
            created_by=job.created_by,
            judged=judged,
            reuse_key=validations.reuse_key(
                kind, text, target, policy, settings, job.created_at.astimezone(UTC).date()
            ),
            irb_flag=irb_flag,
        )
    )
    logger.info(
        "validation stored job=%s tenant=%s outcome=%s",
        job.id,
        job.tenant_id,
        evaluation.outcome.value,
    )
    return None


async def review_text(
    db: AsyncSession,
    job: Job,
    judge: TextJudge,
    kind: ValidationInputKind,
    text: str,
    open_rules: list[rules.GraphRule],
    stored: StoredManifest,
    settings: Settings,
    now: datetime,
    heartbeat: Callable[[AsyncSession], Awaitable[None]],
    retry_delay: Callable[[int], float],
    *,
    facts: StudyFacts,
) -> tuple[rules.ModelReview, validations.Judged] | float | None:
    # The model's verified answers, a failed review to store, a delay before trying again, or
    # None when another path finished the job meanwhile.
    judged = validations.Judged(
        model_id=judge.model_id, prompt_version=judging.PROMPT_TEMPLATE_VERSION
    )
    if now >= job.deadline_at:
        return _failed(judge, ModelCheckFailure.DEADLINE_PASSED), judged
    context = judging.judge_context(
        validations.judged_rules(open_rules), stored.manifest.evidence, stored.manifest.exceptions
    )
    try:
        judgement = await judging.run_judge(
            judge,
            text,
            context,
            kind=kind,
            facts=facts,
            max_output_tokens=settings.validation_model_max_output_tokens,
            max_attempts=settings.validation_model_max_attempts,
            before_call=lambda: heartbeat(db),
        )
    except ProviderError as error:
        outcome = await retry_or_give_up(db, job, error, retry_delay)
        if outcome is None or isinstance(outcome, float):
            return outcome
        return _failed(judge, outcome), judged
    answers = judgement.answers or {}
    review = rules.ModelReview(
        answers=answers,
        failure=judgement.failure,
        is_simulated=judge.is_simulated,
    )
    return review, validations.Judged(
        model_id=judgement.model_id,
        prompt_version=judgement.prompt_version,
        attempts=judgement.attempts,
    )


async def retry_or_give_up(
    db: AsyncSession, job: Job, error: ProviderError, retry_delay: Callable[[int], float]
) -> float | ModelCheckFailure | None:
    """What a provider error (the judge, or OCR) means for the job: the seconds before it should
    run again (a retryable error with tries left), why to give up and store the run as needing
    review (VALIDATION_COST_LIMIT or VALIDATION_DAILY_BUDGET_REACHED for a call the spend caps
    refused), or None when another path finished the job meanwhile."""
    # Never called, and never retried: the cap prices the same request the same on every try,
    # and the budget frees up only as spend leaves the 24-hour window.
    if isinstance(error, ValidationCostLimitError):
        return ModelCheckFailure.VALIDATION_COST_LIMIT
    if isinstance(error, ValidationBudgetReachedError):
        return ModelCheckFailure.VALIDATION_DAILY_BUDGET_REACHED
    attempts = job.attempt_count + 1
    if error.retryable and attempts < job.max_attempts:
        if not await transition(
            db,
            job.id,
            allowed_from={ExecutionState.RUNNING},
            to=ExecutionState.RUNNING,
            stage=JobStage.RETRY_WAIT,
            attempt_count=attempts,
        ):
            return None
        logger.warning(
            "provider unavailable, retrying job=%s attempt=%d code=%s",
            job.id,
            attempts,
            error.code,
        )
        return max(error.retry_after_seconds or 0.0, retry_delay(attempts))
    logger.warning("provider failed job=%s code=%s", job.id, error.code)
    return (
        ModelCheckFailure.MODEL_UNAVAILABLE if error.retryable else ModelCheckFailure.MODEL_REJECTED
    )


def _failed(judge: TextJudge, failure: ModelCheckFailure) -> rules.ModelReview:
    return rules.ModelReview(answers={}, failure=failure, is_simulated=judge.is_simulated)
