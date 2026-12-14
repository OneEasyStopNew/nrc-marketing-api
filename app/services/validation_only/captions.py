"""The caption component of a validation-only report: NRC-7's caption check (NRC-40).

Every caption is checked by the same caption validation job a generated creative's caption gets
(app.services.validation_jobs), queued with validations.queue_job on the "validation.run"
outbox event. The job and its run belong to the validation-only version (client_creative_id).
The worker gathers the policy context (NRC-5), runs the code checks, asks the model about the
semantic rules they left open when VALIDATION_MODEL_MODE is on, and stores the run. So each
version gets a stored run, also when the code checks FAIL the caption or the model is off (then
those rules stay UNABLE_TO_ASSESS and the run needs review). The request never calls the model.

- While the job runs the component is PENDING (job_id set) and the report RUNNING; a refresh
  reads the job again, and its stored run becomes the component's result (validation_run_id).
- A finished run with an equal reuse key is copied to this version at once (no job, no second
  model call); a job already running for this creative with an equal key is joined.
- At the tenant's validation limit the component stays PENDING with no job and a refresh tries
  again. POST /validations answers 429 there, and the worker does not hold queued jobs back,
  so queueing past the limit would bypass it.
- No job without an approved study snapshot (a job pins the snapshot it checks against): the
  phrase checks run in the request and the caption can't pass. No policy or no caption rule:
  RULES_MISSING.
- A job that stops without a run never turns into a pass: the request runs the code checks
  and holds their result at NEEDS_REVIEW at best, with a coverage gap saying the job did not
  finish.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Final
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.errors import ValidationBudgetError, ValidationLimitError
from app.models import Job, ValidationRun
from app.models.enums import ExecutionState, Outcome, PolicyContextReason, ValidationInputKind
from app.models.validation_only import ComponentKind, ComponentStatus
from app.schemas.policies import PolicyBundleRead
from app.schemas.tenancy import StudyFacts
from app.schemas.validations import CoverageGap, CoverageGapCode, Gate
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
WAITING_DETAIL: Final = "Waiting for the worker's NRC-7 caption validation job."
WAITING_FOR_SLOT_DETAIL: Final = (
    "The tenant's validation limit or daily budget is reached; refresh the report later to queue "
    "the caption's validation job."
)
JOB_STOPPED_GAP: Final = (
    "The caption validation job did not finish ({reason}), so only the code checks ran here and "
    "the semantic rules stay unassessed; a person must review them."
)
RUN_DETAIL: Final = (
    "Checked by an NRC-7 caption validation job on the worker: the code checks, then the model "
    "check of the semantic rules they left open when it is on. Policy context manifest "
    "{manifest}."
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


# The caption checked by a caption validation job (see the module docstring).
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
        policy = subject.policy
        target = caption_target(subject)
        if policy is None or target is None or not rules.applicable_rules(policy, TEXT):
            # No job can check it: RULES_MISSING, or the phrase checks without a snapshot.
            return await self._code_checks(db, subject)
        return await self._queued(db, subject, target, policy)

    async def _code_checks(self, db: AsyncSession, subject: ValidationSubject) -> ComponentResult:
        # The code checks in the request, never the model: only where no job can run, and to
        # hold a stopped job's caption at review (_stopped).
        caption = subject.caption or ""
        policy = subject.policy
        if policy is None:
            return _rules_missing("The tenant has no active policy.")
        checked = rules.applicable_rules(policy, TEXT)
        if not checked:
            return _rules_missing("No policy rule applies to captions.")

        target = caption_target(subject)
        detail = "Checked against the active policy with NRC-7 phrase and study-fact rules."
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
                    rules.evaluate_graph_rules(
                        caption,
                        selected,
                        target.facts,
                        post=rules.PostContext.of(
                            target.language, self.settings.policy_supported_languages
                        ),
                    ),
                    {rule.rule_id: rule for rule in selected},
                    stored.manifest,
                )
                detail = (
                    "Checked by NRC-7's code checks against the rules the policy context "
                    f"selected. Policy context manifest {stored.id}."
                )
        return ComponentResult(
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

    async def _queued(
        self,
        db: AsyncSession,
        subject: ValidationSubject,
        target: validations.Target,
        policy: PolicyBundleRead,
    ) -> ComponentResult:
        # This version's run from the caption validation job: a reused run, a joined job, or a
        # new one, whatever the code checks would find and whether the model is on.
        caption = subject.caption or ""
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
            return _waiting(joined.id)
        try:
            await validations.check_active_limit(db, subject.tenant_id, self.settings)
            # The same early budget refusal as a generated caption's check (#115).
            await validations.check_daily_budget(
                db,
                subject.tenant_id,
                self.settings,
                live=self.settings.validation_model_mode == "live",
            )
        except ValidationLimitError, ValidationBudgetError:
            # The limit is only enforced here, at admission: the worker runs every queued job.
            return _waiting(None)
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
        return _waiting(job_id)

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
            return _waiting(job.id)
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
        # The code checks' result, held from passing, with a gap saying why.
        inline = await self._code_checks(db, subject)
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
        study_id=subject.study_id,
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


def _waiting(job_id: UUID | None) -> ComponentResult:
    # No provider: nothing was checked in this request, so no usage row (the job's run logs one
    # when a refresh reads it).
    return ComponentResult(
        component=ComponentKind.CAPTION,
        status=ComponentStatus.PENDING,
        detail=WAITING_DETAIL if job_id is not None else WAITING_FOR_SLOT_DETAIL,
        waits_on=CAPTION_WAITS_ON,
        job_id=job_id,
    )


def _stopped_reason(job: Job) -> str:
    return job.failure_message or job.failure_code or f"the job ended {job.state.value}"


def _context_gap(reason: str) -> CoverageGap:
    return CoverageGap(
        reason=validations.CONTEXT_UNAVAILABLE_GAP.format(reason=reason),
        code=CoverageGapCode.CONTEXT_UNAVAILABLE,
    )


def _rules_missing(detail: str) -> ComponentResult:
    return ComponentResult(
        component=ComponentKind.CAPTION, status=ComponentStatus.RULES_MISSING, detail=detail
    )
