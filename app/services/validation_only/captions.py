"""The caption component of a validation-only report: NRC-7's caption check (NRC-40).

The code checks run in the request, through the same helpers a caption validation job uses: the
policy context (validations.gather_context, NRC-5) and the rules it selects (graph_rules and
rules.evaluate_graph_rules). Without context the legacy rules decide and the caption can't pass.

The model check of the semantic rules the code left open runs only on the worker, so it is
handed to the same caption validation job a generated creative's caption gets
(app.services.validation_jobs), queued with validations.queue_job on the "validation.run"
outbox event. The job and its run belong to the validation-only version (client_creative_id).

- While the job runs the component is PENDING (job_id set) and the report RUNNING; a refresh
  reads the job again, and its stored run becomes the component's result (validation_run_id).
- A finished run with an equal reuse key is copied to this version at once (no job, no second
  model call); a job already running for this creative with an equal key is joined.
- At the tenant's validation limit the component stays PENDING with no job; a refresh tries
  again. With VALIDATION_MODEL_MODE=off, or when the code checks already FAIL the caption, no
  job is queued and the code checks' result stands (open semantic rules need review).
- A job that stops without a run never turns into a pass: the code checks' result stands, with
  a coverage gap saying the model check did not finish.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Final
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.errors import ValidationLimitError
from app.models import Job, ValidationRun
from app.models.enums import ExecutionState, Outcome, PolicyContextReason, ValidationInputKind
from app.models.validation_only import ComponentKind, ComponentStatus
from app.schemas.tenancy import StudyFacts
from app.schemas.validations import CoverageGap, Gate
from app.services import rules, validations
from app.services.jobs import TERMINAL_STATES
from app.services.policy_context import PolicyContextProvider
from app.services.validation_only.ports import ComponentResult, ValidationSubject

TEXT: Final = ValidationInputKind.TEXT
CAPTION_PROVIDER: Final = "nrc7-rules+nrc5-context"
CAPTION_JOB_PROVIDER: Final = "nrc7-caption-job"
CAPTION_WAITS_ON: Final = "NRC-7 caption validation job (worker)"
CAPTION_JOB_KIND: Final = validations.JOB_KIND_BY_INPUT[TEXT]
STUDY_CONTEXT_GAP: Final = CoverageGap(
    reason="The study has no approved snapshot, so study-fact checks could not run."
)
WAITING_DETAIL: Final = (
    "The code checks ran; waiting for the worker's model check of the semantic rules they left "
    "open."
)
WAITING_FOR_SLOT_DETAIL: Final = (
    "The tenant's validation limit is reached; refresh the report later to start the model "
    "check of the caption's semantic rules."
)
JOB_STOPPED_GAP: Final = (
    "The model check of the caption's semantic rules did not finish ({reason}), so they stay "
    "unassessed; a person must review them."
)
RUN_DETAIL: Final = (
    "Checked by an NRC-7 caption validation job: the code checks and the model check of the "
    "semantic rules. Policy context manifest {manifest}."
)
# Stand-in facts when the study has none: only phrase checks run, never study-fact checks.
NO_FACTS: Final = StudyFacts(
    condition="",
    eligibility_summary="",
    sites=[],
    approved_claims=[],
    required_disclosures=[],
    approved_claim_records=[],
    required_disclosure_records=[],
)


@dataclass(frozen=True, slots=True)
class _Inline:
    # The code checks' result, and whether semantic rules were left for the model.
    result: ComponentResult
    needs_model: bool


# The caption checked as a caption validation job checks it (see the module docstring).
@dataclass(frozen=True, slots=True)
class CaptionRulesValidator:
    context_provider: PolicyContextProvider
    context_timeout_seconds: float
    settings: Settings
    component: ComponentKind = ComponentKind.CAPTION

    async def check(
        self,
        db: AsyncSession,
        subject: ValidationSubject,
        earlier: Mapping[ComponentKind, ComponentResult],
        previous: ComponentResult | None,
    ) -> ComponentResult:
        if previous is not None and previous.job_id is not None:
            return await self._from_job(db, subject, previous.job_id)
        inline = await self._inline(db, subject)
        if (
            not inline.needs_model
            or self.settings.validation_model_mode == "off"
            or inline.result.outcome is Outcome.FAIL
        ):
            return inline.result
        return await self._handed_off(db, subject, inline.result)

    async def _inline(self, db: AsyncSession, subject: ValidationSubject) -> _Inline:
        caption = subject.caption or ""
        policy = subject.policy
        if policy is None:
            return _Inline(_rules_missing("The tenant has no active policy."), needs_model=False)
        checked = rules.applicable_rules(policy, TEXT)
        if not checked:
            return _Inline(_rules_missing("No policy rule applies to captions."), needs_model=False)

        target = caption_target(subject)
        detail = "Checked against the active policy with NRC-7 phrase and study-fact rules."
        needs_model = False
        if target is None:
            # No approved snapshot: no context (it needs one) and phrase checks only; a
            # study-fact rule without facts stays UNABLE_TO_ASSESS.
            hits = {
                rule_id: rules.TEXT_CHECKS[rule_id](caption, NO_FACTS)
                for rule_id, rule in checked.items()
                if rule_id in rules.TEXT_CHECKS and rule.gate is not Gate.STUDY_FACTS
            }
            evaluation = rules.apply_missing_policy_context(
                rules.summarise(
                    checked, hits, extra_gaps=[rules.PHRASE_AND_FACT_GAP, STUDY_CONTEXT_GAP]
                ),
                checked,
                validations.CONTEXT_UNAVAILABLE_RULE,
            )
            gaps = [_context_gap(PolicyContextReason.SNAPSHOT_NOT_FOUND)]
        else:
            stored, gaps = await validations.gather_context(
                db,
                subject.tenant_id,
                subject.actor,
                self.context_provider,
                self.context_timeout_seconds,
                TEXT,
                caption,
                target,
                policy,
                datetime.now(tz=UTC),
            )
            if stored is None:
                evaluation = rules.apply_missing_policy_context(
                    rules.evaluate_text(TEXT, caption, policy, target.facts),
                    checked,
                    validations.CONTEXT_UNAVAILABLE_RULE,
                )
            else:
                selected = await validations.graph_rules(
                    db, subject.tenant_id, stored.manifest, policy
                )
                evaluation = rules.apply_policy_context(
                    rules.evaluate_graph_rules(caption, selected, target.facts),
                    {rule.rule_id: rule for rule in selected},
                    stored.manifest,
                )
                needs_model = bool(rules.rules_for_model(caption, selected, target.facts))
                detail = (
                    "Checked by NRC-7's code checks against the rules the policy context "
                    f"selected. Policy context manifest {stored.id}."
                )
        result = ComponentResult(
            component=self.component,
            status=ComponentStatus.COMPLETED,
            outcome=evaluation.outcome,
            detail=detail,
            rule_results=tuple(evaluation.rule_results),
            findings=tuple(evaluation.findings),
            coverage_gaps=(*evaluation.coverage_gaps, *gaps),
            extracted_text=caption,
            provider=CAPTION_PROVIDER,
        )
        return _Inline(result, needs_model=needs_model)

    async def _handed_off(
        self, db: AsyncSession, subject: ValidationSubject, inline: ComponentResult
    ) -> ComponentResult:
        # The model check on the worker: a reused run, a joined job, or a new one.
        caption = subject.caption or ""
        target = caption_target(subject)
        policy = subject.policy
        if target is None or policy is None:
            # Unreachable: only a caption with policy context gets here; never a pass without.
            return inline
        now = datetime.now(tz=UTC)
        key = validations.reuse_key(TEXT, caption, target, policy, self.settings, now.date())
        reused = await validations.reusable(db, subject.tenant_id, key)
        if reused is not None:
            run = await _copied(db, subject, reused)
            return _from_run(run, caption, job_id=None)
        # Admission is serialised per tenant (the lock is held until the report commits), so
        # two reports can't both miss an equal job and pay twice.
        await validations.admission_lock(db, subject.tenant_id)
        joined = await validations.joinable(
            db, subject.tenant_id, subject.creative_id, subject.version, key, client=True
        )
        if joined is not None:
            return _waiting(joined.id, provider=CAPTION_PROVIDER)
        try:
            await validations.check_active_limit(db, subject.tenant_id, self.settings)
        except ValidationLimitError:
            return _waiting(None, provider=CAPTION_PROVIDER)
        job_id = await validations.queue_job(
            db,
            subject.tenant_id,
            subject.actor,
            job_kind=CAPTION_JOB_KIND,
            creative_id=subject.creative_id,
            creative_version=subject.version,
            target=target,
            policy=policy,
            settings=self.settings,
            now=now,
            reuse_key=key,
            client=True,
        )
        return _waiting(job_id, provider=CAPTION_PROVIDER)

    async def _from_job(
        self, db: AsyncSession, subject: ValidationSubject, job_id: UUID
    ) -> ComponentResult:
        # The job's state now; its stored run once it succeeded. A run stored for another
        # version of this creative (a joined job) is copied to this one.
        caption = subject.caption or ""
        job = await db.scalar(
            select(Job).where(
                Job.tenant_id == subject.tenant_id,
                Job.id == job_id,
                Job.client_creative_id == subject.creative_id,
                Job.kind == CAPTION_JOB_KIND,
            )
        )
        if job is not None and job.state not in TERMINAL_STATES:
            return _waiting(job.id, provider=None)
        run = None
        if job is not None and job.state is ExecutionState.SUCCEEDED:
            run = await db.scalar(
                select(ValidationRun).where(
                    ValidationRun.tenant_id == subject.tenant_id, ValidationRun.id == job.id
                )
            )
        if (
            job is None
            or run is None
            or run.outcome is None
            or run.input_hash != validations.input_hash(TEXT, caption)
        ):
            reason = "the job is gone" if job is None else _stopped_reason(job)
            return await self._stopped(db, subject, job_id, reason)
        if run.client_creative_version != subject.version:
            run = await _copied(db, subject, run)
        return _from_run(run, caption, job_id=job.id)

    async def _stopped(
        self, db: AsyncSession, subject: ValidationSubject, job_id: UUID, reason: str
    ) -> ComponentResult:
        # The code checks' result again, held from passing, with a gap saying why.
        inline = (await self._inline(db, subject)).result
        if inline.outcome is None:
            return inline
        held = rules.strictest([inline.outcome, Outcome.NEEDS_REVIEW])
        return ComponentResult(
            component=self.component,
            status=ComponentStatus.COMPLETED,
            outcome=held,
            detail=inline.detail,
            rule_results=inline.rule_results,
            findings=inline.findings,
            coverage_gaps=(
                *inline.coverage_gaps,
                CoverageGap(reason=JOB_STOPPED_GAP.format(reason=reason)),
            ),
            extracted_text=inline.extracted_text,
            provider=CAPTION_PROVIDER,
            job_id=job_id,
        )


def caption_target(subject: ValidationSubject) -> validations.Target | None:
    # What validations.gather_context reads of the content and its study snapshot, and what the
    # worker reads back with validations.load_client_target. None without an approved snapshot.
    if (
        subject.study_snapshot_id is None
        or subject.study_snapshot_version is None
        or subject.study_facts is None
    ):
        return None
    return validations.Target(
        prompt="",
        caption=subject.caption or "",
        language=subject.language,
        channel=subject.channel,
        post_format=subject.post_format,
        facts=subject.study_facts,
        snapshot_id=subject.study_snapshot_id,
        snapshot_version=subject.study_snapshot_version,
    )


async def _copied(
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


def _from_run(run: ValidationRun, caption: str, *, job_id: UUID | None) -> ComponentResult:
    result = validations.StoredResult.model_validate(run.result)
    if run.outcome is None:
        raise ValueError(f"caption run {run.id} has no outcome")
    return ComponentResult(
        component=ComponentKind.CAPTION,
        status=ComponentStatus.COMPLETED,
        outcome=run.outcome,
        detail=RUN_DETAIL.format(manifest=run.context_manifest_id or "none"),
        rule_results=tuple(result.rule_results),
        findings=tuple(result.findings),
        coverage_gaps=tuple(result.coverage_gaps),
        extracted_text=caption,
        provider=CAPTION_JOB_PROVIDER,
        job_id=job_id,
        validation_run_id=run.id,
    )


def _waiting(job_id: UUID | None, *, provider: str | None) -> ComponentResult:
    # provider: the code checks ran in this request (usage), or None when only the job was read.
    return ComponentResult(
        component=ComponentKind.CAPTION,
        status=ComponentStatus.PENDING,
        detail=WAITING_DETAIL if job_id is not None else WAITING_FOR_SLOT_DETAIL,
        waits_on=CAPTION_WAITS_ON,
        provider=provider,
        job_id=job_id,
    )


def _stopped_reason(job: Job) -> str:
    return job.failure_message or job.failure_code or f"the job ended {job.state.value}"


def _context_gap(reason: str) -> CoverageGap:
    return CoverageGap(reason=validations.CONTEXT_UNAVAILABLE_GAP.format(reason=reason))


def _rules_missing(detail: str) -> ComponentResult:
    return ComponentResult(
        component=ComponentKind.CAPTION, status=ComponentStatus.RULES_MISSING, detail=detail
    )
