"""The worker's half of the cross-media check of a validation-only version (NRC-40).

The report queued one cross-media validation job (validations.CROSS_MEDIA_JOB_KIND) for a
version whose texts are all read. Here the worker reads those texts itself, from the version's
stored rows: the caption, and the text each image's NRC-8 run and each video's NRC-9 run kept
(result.ocr), each run pinned to the exact asset, storage version and checksum. Nothing the
request read is sent through the job, and no text is logged or returned.

It then gathers the policy context (NRC-5) for the texts together, runs the code checks across
them (a phrase or study fact split across two texts, age ranges that differ), asks the model
about the semantic rules they left open when VALIDATION_MODEL_MODE is on (CHV-01, FED-02 to
FED-09), and stores a text run under the job's id with the exact statement's input hash. The
disclosure rules are left out: the disclosures component judges them. Cost caps, the spend
ledger, retries and the deadline are the caption job's (the handler wraps the judge the same
way, and the model call is validation_jobs.review_text).
"""

import logging
from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, datetime
from typing import Final
from uuid import UUID

from sqlalchemy import and_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.errors import AppError, ValidationJobError
from app.models import ClientCreativeMedia, ClientCreativeVersion, Job, ValidationRun
from app.models.enums import ExecutionState, ValidationInputKind
from app.services import policies, rules, validation_jobs, validations
from app.services.jobs import transition
from app.services.policy_context import PolicyContextProvider
from app.services.policy_context.manifest import MAX_STATEMENT_CHARS
from app.services.providers.text_judge import TextJudge
from app.services.validation_only.cross_media_keys import (
    cross_media_reuse_key,
    cross_media_statement,
)
from app.services.validation_only.media_checks import IMAGE, VIDEO

TEXT: Final = ValidationInputKind.TEXT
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
    """Run one cross-media validation job. Returns None when done, or the seconds until it
    should run again.

    Raises:
        ValidationJobError: the version, its policy version or its texts are unreadable, gone or
            not final (a media item without a confident stored text). The job fails and stores
            no run, so the component can't pass on it.
    """
    if job.state not in _ACTIVE:
        return None
    version = validations.pinned_policy_version(job)
    if version is None:
        raise ValidationJobError("The job has no readable policy version.")
    owner = validations.owner_of(job)
    if not owner.client:
        raise ValidationJobError("A cross-media job belongs to a validation-only creative.")
    if not await transition(
        db, job.id, allowed_from=_ACTIVE, to=ExecutionState.RUNNING, stage=None
    ):
        # Another path finished the job since it was read: nothing left to do.
        return None
    try:
        target = await validations.load_client_target(
            db, job.tenant_id, owner.creative_id, owner.version
        )
        policy = await policies.get_policy_version(db, job.tenant_id, version)
    except AppError:
        raise ValidationJobError(
            "The creative version or policy version to check is gone."
        ) from None
    parts = await stored_texts(db, job.tenant_id, owner, target.caption)
    statement = cross_media_statement(parts)
    # The statement only adds evidence for the context (rules are selected by scope, not by it),
    # so long media text is cut to its limit rather than losing the policy context.
    stored, context_gaps = await validations.gather_context(
        db,
        job.tenant_id,
        job.created_by,
        context_provider,
        settings.policy_context_timeout_seconds,
        TEXT,
        rules.ACROSS_SEPARATOR.join(part.text for part in parts)[:MAX_STATEMENT_CHARS],
        target,
        policy,
        now,
    )
    judged = validations.Judged()
    if stored is None:
        # No policy context at all: every mandatory rule is UNABLE_TO_ASSESS (FAIL stays FAIL).
        legacy = {
            rule_id: rule
            for rule_id, rule in rules.applicable_rules(policy, TEXT).items()
            if rule_id not in rules.VIDEO_DISCLOSURE_RULE_IDS
        }
        across = rules.evaluate_text_across(parts, legacy, target.facts)
        evaluation = rules.apply_missing_policy_context(
            across, judged_only(legacy, across), validations.CONTEXT_UNAVAILABLE_RULE
        )
    else:
        selected = [
            rule
            for rule in await validations.graph_rules(db, job.tenant_id, stored.manifest, policy)
            if rule.rule_id not in rules.VIDEO_DISCLOSURE_RULE_IDS
        ]
        open_rules = rules.rules_for_model_across(parts, selected, target.facts)
        review = None
        if open_rules and judge is not None:
            outcome = await validation_jobs.review_text(
                db,
                job,
                judge,
                TEXT,
                statement,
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
        across = rules.evaluate_graph_rules_across(parts, selected, target.facts, review)
        evaluation = rules.apply_policy_context(
            across, judged_only({rule.rule_id: rule for rule in selected}, across), stored.manifest
        )
    # Moved first, in the same transaction as the insert (as in validation_jobs.run).
    if not await transition(
        db, job.id, allowed_from={ExecutionState.RUNNING}, to=ExecutionState.SUCCEEDED
    ):
        logger.warning("cross-media job no longer running, run not stored job=%s", job.id)
        return None
    db.add(
        validations.new_run(
            run_id=job.id,
            tenant_id=job.tenant_id,
            creative_id=owner.creative_id,
            creative_version=owner.version,
            client=True,
            kind=TEXT,
            text=statement,
            target=target,
            policy=policy,
            evaluation=evaluation,
            evaluated_at=now,
            context=stored,
            context_gaps=context_gaps,
            created_by=job.created_by,
            judged=judged,
            reuse_key=cross_media_reuse_key(
                parts, target, policy, settings, job.created_at.astimezone(UTC).date()
            ),
        )
    )
    logger.info(
        "cross-media validation stored job=%s tenant=%s outcome=%s",
        job.id,
        job.tenant_id,
        evaluation.outcome.value,
    )
    return None


async def stored_texts(
    db: AsyncSession, tenant_id: UUID, owner: validations.Owner, caption: str | None
) -> list[rules.TextPart]:
    """The version's texts, as its stored rows have them: the caption, then each image's and
    each video's text, in position order. The component's own read (labels, order, empty texts
    left out) must agree, or the run's input hash won't match and the job counts as stopped.

    Raises:
        ValidationJobError: a media item has no stored text, or one that may be wrong or
            incomplete (low confidence, simulated reader, part of a video not read), or fewer than
            two texts have words in them.
    """
    items = (
        await db.execute(
            select(
                ClientCreativeMedia.position,
                ClientCreativeMedia.asset_id,
                ClientCreativeMedia.kind,
                ClientCreativeMedia.s3_version_id,
                ClientCreativeMedia.checksum_sha256,
            )
            .join(
                ClientCreativeVersion,
                and_(
                    ClientCreativeVersion.tenant_id == ClientCreativeMedia.tenant_id,
                    ClientCreativeVersion.id == ClientCreativeMedia.version_id,
                ),
            )
            .where(
                ClientCreativeVersion.tenant_id == tenant_id,
                ClientCreativeVersion.creative_id == owner.creative_id,
                ClientCreativeVersion.version == owner.version,
            )
            .order_by(ClientCreativeMedia.position)
        )
    ).all()
    parts = [] if caption is None else [rules.TextPart("the caption", caption)]
    for spec in (IMAGE, VIDEO):
        mine = [item for item in items if item.kind is spec.media_kind]
        for item in mine:
            label = f"{spec.noun} {item.position}" if len(mine) > 1 else f"the {spec.noun}"
            ocr = await _stored_ocr(
                db,
                tenant_id,
                owner,
                spec.input_kind,
                (item.asset_id, item.checksum_sha256, item.s3_version_id),
            )
            if ocr is None:
                raise ValidationJobError(f"The stored text of {label} is gone or was not read.")
            if ocr.low_confidence_words or ocr.is_simulated or not ocr.complete:
                raise ValidationJobError(f"The stored text of {label} may be wrong or incomplete.")
            parts.append(rules.TextPart(label, ocr.text))
    texts = [part for part in parts if part.text.strip()]
    if len(texts) < 2:
        raise ValidationJobError("Fewer than two texts have words in them.")
    return texts


async def _stored_ocr(
    db: AsyncSession,
    tenant_id: UUID,
    owner: validations.Owner,
    kind: ValidationInputKind,
    pin: tuple[UUID, str, str | None],
) -> validations.StoredOcr | None:
    # The text of the newest finished run of this version for exactly this item's bytes and
    # storage version (asset, checksum, version); None when none kept a text.
    asset_id, checksum, s3_version_id = pin
    run = await db.scalar(
        select(ValidationRun)
        .where(
            ValidationRun.tenant_id == tenant_id,
            ValidationRun.client_creative_id == owner.creative_id,
            ValidationRun.client_creative_version == owner.version,
            ValidationRun.input_kind == kind,
            ValidationRun.asset_id == asset_id,
            ValidationRun.asset_checksum_sha256 == checksum,
            ValidationRun.asset_s3_version_id == s3_version_id,
            ValidationRun.state == ExecutionState.SUCCEEDED,
            ValidationRun.outcome.is_not(None),
        )
        .order_by(ValidationRun.created_at.desc(), ValidationRun.id.desc())
        .limit(1)
    )
    if run is None:
        return None
    return validations.StoredResult.model_validate(run.result).ocr


def judged_only[Rule](checked: Mapping[str, Rule], evaluation: rules.Evaluation) -> dict[str, Rule]:
    # The rules the evaluation has a result for: one with nothing to check across is left out.
    ids = {result.rule_id for result in evaluation.rule_results}
    return {rule_id: rule for rule_id, rule in checked.items() if rule_id in ids}
