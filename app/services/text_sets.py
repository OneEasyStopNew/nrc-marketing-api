"""One-click validation of all the text on a creative version (NRC-7).

A text set is one click. It gives each field that has text (the brief, the words in the image
and the caption) an ordinary validation run, queued or reused exactly as POST /validations
does, so the generation gate, GET /validations/{id} and its context stay per field. It also
queues one text_suggestion job (app.services.text_suggestions) that waits for the fields and then
proposes rewrites for the ones that failed. Everything is admitted, under one Idempotency-Key and
the tenant's validation limit, in one transaction: 202 only after it all commits.

The set's outcome is the strictest of its fields' outcomes. A field job that failed without a
run counts as NEEDS_REVIEW, so the set never passes on a field nobody checked.
"""

import logging
from datetime import UTC, datetime
from typing import Final
from uuid import UUID

from pydantic import RootModel
from sqlalchemy import and_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.access import TenantContext
from app.core.config import Settings
from app.core.errors import NotFoundError
from app.models import Creative, Job, TextSuggestion, TextValidationSet
from app.models.enums import (
    ExecutionState,
    Gate,
    Outcome,
    SuggestionFailure,
    ValidationInputKind,
)
from app.schemas.common import ApiModel
from app.schemas.validations import (
    GateResult,
    TextSetAccepted,
    TextSetCreate,
    TextSetFieldAccepted,
    TextSetRead,
    TextSuggestionItem,
    TextSuggestions,
    ValidationRunRead,
)
from app.services import idempotency, irb_flag, rules, validations
from app.services.creatives import visible_to

TEXT_SET_ROUTE: Final = "POST /validations/text-sets"
# The text fields a set validates, in display order: brief, the words in the image (F64), caption.
TEXT_FIELDS: Final = (
    ValidationInputKind.BRIEF,
    ValidationInputKind.IMAGE_TEXT,
    ValidationInputKind.TEXT,
)
_ACTIVE: Final = frozenset({ExecutionState.QUEUED, ExecutionState.RUNNING})

logger = logging.getLogger(__name__)


class FieldRuns(RootModel[dict[ValidationInputKind, UUID]]):
    # The text_validation_sets.field_runs JSONB, validated on the way in and out.
    pass


class StoredSuggestions(ApiModel):
    # The text_suggestions.result JSONB, validated on the way in and out.
    items: list[TextSuggestionItem]
    failure: SuggestionFailure | None = None
    is_simulated: bool = False


async def create_text_set(
    db: AsyncSession,
    ctx: TenantContext,
    body: TextSetCreate,
    idempotency_key: str,
    settings: Settings,
) -> tuple[TextSetAccepted, bool]:
    """Queue (or reuse) a run per text field and the suggestion job. Returns the set and whether
    this was a replay.

    Raises:
        NotFoundError: no such creative or version visible to the caller.
        NoActivePolicyError: the tenant has no policy to validate against.
        ValidationLimitError: the tenant hasn't room for every job this set queues.
        ValidationBudgetError: the tenant's daily validation budget would be passed.
        IdempotencyKeyReusedError: the key was used before with a different body.
    """
    fingerprint = idempotency.request_hash(ctx.principal.sub, body)
    existing = await idempotency.claim(
        db, ctx.tenant_id, TEXT_SET_ROUTE, idempotency_key, fingerprint
    )
    if existing is not None:
        return _accepted(await get_text_set(db, ctx, existing)), True

    target = await validations.load_target(
        db, visible_to(ctx), body.creative_id, body.creative_version
    )
    policy = await validations.active_policy(db, ctx)
    now = datetime.now(tz=UTC)
    provided = [kind for kind in TEXT_FIELDS if target.text(kind)]
    keys = {
        kind: validations.reuse_key(kind, target.text(kind), target, policy, settings, now.date())
        for kind in provided
    }
    # One lookup per field (at most len(TEXT_FIELDS)), not per request item.
    reused = {kind: await validations.reusable(db, ctx.tenant_id, keys[kind]) for kind in provided}
    # Under the admission lock, a field already queued or running for this version is joined
    # (F74), as POST /validations does.
    await validations.admission_lock(db, ctx.tenant_id)
    in_flight = {
        kind: await validations.joinable(
            db, ctx.tenant_id, body.creative_id, body.creative_version, keys[kind]
        )
        for kind in provided
        if reused[kind] is None
    }
    # Every queued field and the suggestion job need a slot; all are admitted or none.
    needed = 1 + sum(reused[kind] is None and in_flight[kind] is None for kind in provided)
    await validations.check_active_limit(db, ctx.tenant_id, settings, needed)
    await validations.check_daily_budget(
        db, ctx.tenant_id, settings, needed, live=settings.validation_model_mode == "live"
    )

    fields: list[TextSetFieldAccepted] = []
    for kind in provided:
        source = reused[kind]
        joined = in_flight.get(kind)
        if joined is not None:
            run_id, state = joined.id, joined.state
        elif source is None:
            run_id = await validations.queue(
                db,
                ctx,
                job_kind=validations.JOB_KIND_BY_INPUT[kind],
                creative_id=body.creative_id,
                creative_version=body.creative_version,
                target=target,
                policy=policy,
                settings=settings,
                now=now,
                reuse_key=keys[kind],
            )
            state = ExecutionState.QUEUED
        else:
            run = validations.copy_run(source, ctx, body.creative_id, body.creative_version)
            db.add(run)
            run_id, state = run.id, ExecutionState.SUCCEEDED
        fields.append(TextSetFieldAccepted(input_kind=kind, validation_run_id=run_id, state=state))
    set_id = await validations.queue(
        db,
        ctx,
        job_kind=validations.TEXT_SUGGESTION_JOB_KIND,
        creative_id=body.creative_id,
        creative_version=body.creative_version,
        target=target,
        policy=policy,
        settings=settings,
        now=now,
    )
    db.add(
        TextValidationSet(
            id=set_id,
            tenant_id=ctx.tenant_id,
            creative_id=body.creative_id,
            creative_version=body.creative_version,
            field_runs=FieldRuns({f.input_kind: f.validation_run_id for f in fields}).model_dump(
                mode="json"
            ),
            created_by=ctx.principal.sub,
        )
    )
    await idempotency.complete(db, ctx.tenant_id, TEXT_SET_ROUTE, idempotency_key, set_id)
    await db.commit()
    logger.info("text set queued set=%s tenant=%s fields=%d", set_id, ctx.tenant_id, len(fields))
    return TextSetAccepted(
        text_set_id=set_id,
        state=ExecutionState.QUEUED,
        fields=fields,
        not_provided=[kind for kind in TEXT_FIELDS if kind not in provided],
    ), False


async def get_text_set(db: AsyncSession, ctx: TenantContext, text_set_id: UUID) -> TextSetRead:
    """The set's fields as they stand, the rolled-up outcome and gates, and its suggestions.

    Raises:
        NotFoundError: no such set visible to the caller.
    """
    text_set = await db.scalar(
        select(TextValidationSet)
        .join(
            Creative,
            and_(
                Creative.tenant_id == TextValidationSet.tenant_id,
                Creative.id == TextValidationSet.creative_id,
            ),
        )
        .where(*visible_to(ctx), TextValidationSet.id == text_set_id)
    )
    if text_set is None:
        raise NotFoundError("Text set not found.")
    runs = FieldRuns.model_validate(text_set.field_runs).root
    # At most len(TEXT_FIELDS) reads, each the same as GET /validations/{id}. In TEXT_FIELDS
    # order: JSONB doesn't keep key order.
    fields = [
        await validations.get_validation(db, ctx, runs[kind])
        for kind in TEXT_FIELDS
        if kind in runs
    ]
    stored = await db.scalar(
        select(TextSuggestion).where(
            TextSuggestion.tenant_id == ctx.tenant_id, TextSuggestion.id == text_set_id
        )
    )
    job_state = await db.scalar(
        select(Job.state).where(Job.tenant_id == ctx.tenant_id, Job.id == text_set_id)
    )
    state = job_state or ExecutionState.QUEUED
    # Derived from what this exact version holds, not from TEXT_FIELDS: a set made before a field
    # existed must not read "not provided" for text that was never checked (api#56).
    target = await validations.load_target(
        db, visible_to(ctx), text_set.creative_id, text_set.creative_version
    )
    empty = [kind for kind in TEXT_FIELDS if kind not in runs and not target.text(kind)]
    unchecked = any(kind not in runs and kind not in empty for kind in TEXT_FIELDS)
    if stored is not None:
        # Suggestions stored past the deadline while a field still runs: not finished yet.
        pending = any(field.state in _ACTIVE for field in fields)
        state = ExecutionState.RUNNING if pending else ExecutionState.SUCCEEDED
    return TextSetRead(
        text_set_id=text_set.id,
        creative_id=text_set.creative_id,
        creative_version=text_set.creative_version,
        state=state,
        outcome=_with_unchecked(roll_up(fields), unchecked),
        is_current=all(field.is_current for field in fields) and not unchecked,
        gates=_gates(fields),
        fields=fields,
        not_provided=empty,
        suggestions=_suggestions(stored, state),
        irb_needed=irb_flag.any_needed(field.irb_flag for field in fields),
        irb_suspected=irb_flag.any_suspected(field.irb_flag for field in fields),
    )


def _with_unchecked(outcome: Outcome | None, unchecked: bool) -> Outcome | None:
    # Text the version holds but this set never ran: a PASS on the rest can't stand for it.
    if outcome is None or not unchecked:
        return outcome
    return rules.strictest([outcome, Outcome.NEEDS_REVIEW])


def roll_up(fields: list[ValidationRunRead]) -> Outcome | None:
    """The strictest field outcome, or None while a field is still queued or running.

    A field that finished without a run (its job failed) is NEEDS_REVIEW: never a PASS.
    """
    if any(field.state in _ACTIVE for field in fields):
        return None
    return rules.strictest(
        field.outcome
        if field.state is ExecutionState.SUCCEEDED and field.outcome is not None
        else Outcome.NEEDS_REVIEW
        for field in fields
    )


def _gates(fields: list[ValidationRunRead]) -> list[GateResult]:
    by_gate: dict[Gate, list[Outcome]] = {}
    for field in fields:
        for gate in field.gates:
            by_gate.setdefault(gate.gate, []).append(gate.outcome)
    return [
        GateResult(gate=gate, outcome=rules.strictest(by_gate[gate]))
        for gate in Gate
        if gate in by_gate
    ]


def _suggestions(stored: TextSuggestion | None, state: ExecutionState) -> TextSuggestions:
    if stored is None:
        # The suggestion job's own state (it also covers the wait for the fields).
        return TextSuggestions(state=state, result=None, items=[])
    result = StoredSuggestions.model_validate(stored.result)
    return TextSuggestions(
        state=ExecutionState.SUCCEEDED,
        result=stored.state,
        failure=result.failure,
        is_simulated=result.is_simulated,
        model_id=stored.model_id,
        prompt_version=stored.prompt_version,
        items=result.items,
    )


def _accepted(read: TextSetRead) -> TextSetAccepted:
    return TextSetAccepted(
        text_set_id=read.text_set_id,
        state=read.state,
        fields=[
            TextSetFieldAccepted(
                input_kind=field.input_kind,
                validation_run_id=field.validation_run_id,
                state=field.state,
            )
            for field in read.fields
        ],
        not_provided=read.not_provided,
    )
