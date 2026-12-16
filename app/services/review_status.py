"""Check and review status of many creatives at once, in SQL, for the workspace list searches.

The approval gate (app.services.approval_gate) judges one version from loaded rows; a list of
thousands of drafts must filter, count and sort on these statuses in the database instead. The
statements here read the same tables the gate reads and follow its rules as closely as SQL can
(docs/workspace-search.md lists the differences). Nothing here writes.

Per creative version, "checks" are the newest succeeded run of each input kind with an outcome,
preferring one against the active policy, as the gate picks them. A version is ready for review
when no validation job of it is still open, its required kinds (brief; caption text when it has
a caption; image for an image format, video for a video format) each have a run against the
active policy, none FAILED, and its study is recruiting with the snapshot the version was written
against. A version with an image list (NRC-32) also needs, for every image in its current list, a
run that clears that image now (approval_gate.current_image_run) whose newest one did not FAIL.

A validation-only version (NRC-40, the client_* functions) has one check instead: the newest valid
validation report of the version, as approval_gate_client reads it. It is ready for review when
that report checked what the version holds, finished, passed with ready_for_approval, is against
the active policy, and the study recruits on the version's snapshot.
"""

from dataclasses import dataclass
from datetime import datetime
from typing import Final
from uuid import UUID

from sqlalchemy import (
    CTE,
    ColumnElement,
    Integer,
    Select,
    String,
    and_,
    case,
    cast,
    exists,
    false,
    func,
    literal_column,
    or_,
    select,
)
from sqlalchemy.dialects.postgresql import aggregate_order_by, distinct_on
from sqlalchemy.orm import InstrumentedAttribute, aliased

from app.auth.access import TenantContext
from app.models import (
    Approval,
    ApprovalInvalidation,
    Asset,
    ClientCreative,
    ClientCreativeMedia,
    ClientCreativeVersion,
    Creative,
    CreativeMediaItem,
    CreativeVersion,
    Job,
    StudySnapshot,
    ValidationReport,
    ValidationRun,
)
from app.models.enums import (
    TEXT_POST_FORMATS,
    VIDEO_POST_FORMATS,
    ApprovalDecision,
    ExecutionState,
    Outcome,
    RecruitmentStatus,
    ValidationInputKind,
)
from app.schemas.policies import PolicySummary
from app.schemas.workspace_search import ApprovalCheck, DraftValidation, ReviewStatus
from app.services.approval_gate import IMAGE_POST_FORMATS, current_image_run
from app.services.creatives import visible_to
from app.services.validation_only import versions as client_versions
from app.services.validations import IMAGE_JOB_KIND, INPUT_BY_JOB_KIND, VIDEO_JOB_KIND

# A validation job in one of these states has not stored its run yet.
OPEN_JOB_STATES: Final = (
    ExecutionState.QUEUED,
    ExecutionState.RUNNING,
    ExecutionState.WAITING_PROVIDER,
    ExecutionState.CANCEL_REQUESTED,
)
VALIDATION_JOB_KINDS: Final = (*INPUT_BY_JOB_KIND, IMAGE_JOB_KIND, VIDEO_JOB_KIND)
# Outcome strictness, so the strictest of a version's runs is a max().
_PASS, _NEEDS_REVIEW, _FAIL = 1, 2, 3

# A column of a model or of a subquery.
type Column[T] = ColumnElement[T] | InstrumentedAttribute[T]


@dataclass(frozen=True, slots=True)
class StatusScope:
    # Who asks and against what: the caller's visible creatives, the active policy, the time.

    ctx: TenantContext
    policy: PolicySummary | None
    now: datetime


def strictness(outcome: Column[Outcome | None]) -> ColumnElement[int]:
    return case(
        (outcome == Outcome.FAIL, _FAIL),
        (outcome == Outcome.NEEDS_REVIEW, _NEEDS_REVIEW),
        else_=_PASS,
    )


def outcome_of(level: ColumnElement[int]) -> ColumnElement[str]:
    return case(
        (level == _FAIL, Outcome.FAIL.value),
        (level == _NEEDS_REVIEW, Outcome.NEEDS_REVIEW.value),
        else_=Outcome.PASS.value,
    )


def _on_policy(
    bundle_id: Column[UUID] | Column[UUID | None],
    version: Column[int] | Column[int | None],
    policy: PolicySummary | None,
) -> ColumnElement[bool]:
    if policy is None:
        return false()
    return and_(bundle_id == policy.policy_bundle_id, version == policy.version)


def current_list(
    tenant_id: UUID,
    creative_id: Column[UUID] | Column[UUID | None],
    version: Column[int] | Column[int | None],
    name: str,
) -> tuple[type[CreativeMediaItem], ColumnElement[bool]]:
    # The rows of a version's current image list (NRC-32: its highest revision), as an alias
    # of creative_media_items named name, and the condition that selects them.
    item = aliased(CreativeMediaItem, name=name)
    newer = aliased(CreativeMediaItem, name=f"{name}_newer")
    return item, and_(
        item.tenant_id == tenant_id,
        item.creative_id == creative_id,
        item.creative_version == version,
        ~exists().where(
            newer.tenant_id == item.tenant_id,
            newer.creative_id == item.creative_id,
            newer.creative_version == item.creative_version,
            newer.revision > item.revision,
        ),
    )


def latest_runs(scope: StatusScope) -> CTE:
    # Per visible creative version and input kind, the run the gate would pick: the newest
    # succeeded one with an outcome, preferring one against the active policy. For a version
    # with an image list, only runs of the images in its current list count as its image run.
    on_policy = _on_policy(
        ValidationRun.policy_bundle_id, ValidationRun.policy_bundle_version, scope.policy
    )
    item, in_list = current_list(
        scope.ctx.tenant_id,
        ValidationRun.creative_id,
        ValidationRun.creative_version,
        "run_list_items",
    )
    # A removed image's run says nothing about the list now (the gate never reads it).
    listed_or_single = or_(
        ValidationRun.input_kind != ValidationInputKind.IMAGE,
        ~exists().where(in_list),
        exists().where(in_list, item.asset_id == ValidationRun.asset_id),
    )
    return (
        select(
            ValidationRun.creative_id,
            ValidationRun.creative_version,
            ValidationRun.input_kind,
            cast(ValidationRun.id, String).label("run_id"),
            strictness(ValidationRun.outcome).label("level"),
            on_policy.label("on_policy"),
            func.coalesce(func.jsonb_array_length(ValidationRun.result["findings"]), 0).label(
                "findings"
            ),
        )
        .join(
            Creative,
            and_(
                Creative.tenant_id == ValidationRun.tenant_id,
                Creative.id == ValidationRun.creative_id,
            ),
        )
        .where(
            *visible_to(scope.ctx),
            ValidationRun.state == ExecutionState.SUCCEEDED,
            ValidationRun.outcome.is_not(None),
            listed_or_single,
        )
        .ext(
            distinct_on(
                ValidationRun.creative_id, ValidationRun.creative_version, ValidationRun.input_kind
            )
        )
        .order_by(
            ValidationRun.creative_id,
            ValidationRun.creative_version,
            ValidationRun.input_kind,
            case((on_policy, 0), else_=1),
            ValidationRun.created_at.desc(),
            ValidationRun.id.desc(),
        )
        .cte("latest_runs")
    )


def version_checks(latest: CTE) -> CTE:
    # Per visible creative version with at least one finished run (latest: latest_runs): the
    # strictest outcome, whether every chosen run is against the active policy, which kinds have a
    # run, the findings and the run to show (the brief's, else any).
    kind = latest.c.input_kind
    return (
        select(
            latest.c.creative_id,
            latest.c.creative_version,
            func.max(latest.c.level).label("level"),
            func.bool_and(latest.c.on_policy).label("on_policy"),
            func.bool_or(kind == ValidationInputKind.BRIEF).label("has_brief"),
            func.bool_or(kind == ValidationInputKind.TEXT).label("has_text"),
            func.bool_or(kind == ValidationInputKind.IMAGE).label("has_image"),
            func.bool_or(kind == ValidationInputKind.VIDEO).label("has_video"),
            cast(func.sum(latest.c.findings), Integer).label("open_findings"),
            func.coalesce(
                func.min(latest.c.run_id).filter(kind == ValidationInputKind.BRIEF),
                func.min(latest.c.run_id),
            ).label("run_id"),
        )
        .group_by(latest.c.creative_id, latest.c.creative_version)
        .cte("version_checks")
    )


def study_now(scope: StatusScope) -> CTE:
    # The latest snapshot of each study the caller may use, and whether it recruits now (NRC-2's
    # recruitment_phase is ACTIVE: not closed, the start not ahead, the end not passed).
    now = scope.now
    recruiting = and_(
        StudySnapshot.recruitment_status == RecruitmentStatus.RECRUITING,
        or_(
            StudySnapshot.recruitment_starts_at.is_(None),
            StudySnapshot.recruitment_starts_at <= now,
        ),
        or_(StudySnapshot.recruitment_ends_at.is_(None), StudySnapshot.recruitment_ends_at > now),
    )
    return (
        select(
            StudySnapshot.study_id,
            StudySnapshot.id.label("snapshot_id"),
            recruiting.label("recruiting"),
        )
        .where(
            StudySnapshot.tenant_id == scope.ctx.tenant_id,
            StudySnapshot.study_id.in_(scope.ctx.study_ids),
        )
        .ext(distinct_on(StudySnapshot.study_id))
        .order_by(StudySnapshot.study_id, StudySnapshot.version.desc())
        .cte("study_now")
    )


def open_validation(
    creative_id: Column[UUID], version: Column[int], scope: StatusScope
) -> ColumnElement[bool]:
    # A validation job of this version has not stored its run yet.
    return exists().where(
        Job.tenant_id == scope.ctx.tenant_id,
        Job.creative_id == creative_id,
        Job.creative_version == version,
        Job.kind.in_(VALIDATION_JOB_KINDS),
        Job.state.in_(OPEN_JOB_STATES),
    )


def listed_image_not_cleared(
    creative_id: Column[UUID],
    version: Column[int],
    ctx: TenantContext,
    policy: PolicySummary,
) -> ColumnElement[bool]:
    """An image in the version's current list (its highest revision) has no run that clears it
    now, or the newest such run FAILED. Never true for a version without a list.

    The approval gate judges each listed image by its newest current run (_item_runs); this is
    the same rule in SQL, so a list with one unchecked image never waits for a reviewer.
    """
    # Own aliases: the caller's query may already select from these tables.
    item, in_list = current_list(ctx.tenant_id, creative_id, version, "listed_items")
    image = aliased(Asset, name="listed_assets")
    newest_outcome = (
        select(ValidationRun.outcome)
        .where(
            ValidationRun.tenant_id == item.tenant_id,
            ValidationRun.creative_id == item.creative_id,
            ValidationRun.creative_version == item.creative_version,
            ValidationRun.input_kind == ValidationInputKind.IMAGE,
            ValidationRun.state == ExecutionState.SUCCEEDED,
            current_image_run(
                policy,
                checksum=image.checksum_sha256,
                asset_id=image.id,
                s3_version_id=image.s3_version_id,
            ),
        )
        .order_by(ValidationRun.created_at.desc(), ValidationRun.id.desc())
        .limit(1)
        .correlate_except(ValidationRun)
        .scalar_subquery()
    )
    cleared = func.coalesce(newest_outcome.in_((Outcome.PASS, Outcome.NEEDS_REVIEW)), false())
    return exists().where(
        in_list,
        image.tenant_id == item.tenant_id,
        image.id == item.asset_id,
        ~cleared,
    )


def ready_for_review(
    checks: CTE, studies: CTE, scope: StatusScope, *, running: ColumnElement[bool]
) -> ColumnElement[bool]:
    # The current version (joined as CreativeVersion) waits for a reviewer by itself.
    if scope.policy is None:
        return false()
    return func.coalesce(
        and_(
            ~running,
            checks.c.on_policy,
            checks.c.level < _FAIL,
            checks.c.has_brief,
            or_(CreativeVersion.caption.is_(None), checks.c.has_text),
            or_(
                CreativeVersion.post_format.not_in(TEXT_POST_FORMATS),
                CreativeVersion.caption.is_not(None),
            ),
            or_(CreativeVersion.post_format.not_in(IMAGE_POST_FORMATS), checks.c.has_image),
            or_(CreativeVersion.post_format.not_in(VIDEO_POST_FORMATS), checks.c.has_video),
            ~listed_image_not_cleared(
                CreativeVersion.creative_id, CreativeVersion.version, scope.ctx, scope.policy
            ),
            studies.c.recruiting,
            studies.c.snapshot_id == CreativeVersion.study_snapshot_id,
        ),
        false(),
    )


def draft_validation(
    checks: CTE, *, running: ColumnElement[bool], older_run: ColumnElement[bool]
) -> ColumnElement[str]:
    return case(
        (running, DraftValidation.RUNNING.value),
        (
            checks.c.creative_id.is_(None),
            case((older_run, DraftValidation.STALE.value), else_=DraftValidation.NOT_RUN.value),
        ),
        (~checks.c.on_policy, DraftValidation.STALE.value),
        else_=outcome_of(checks.c.level),
    )


def approval_check(checks: CTE, is_current: ColumnElement[bool]) -> ColumnElement[str]:
    return case((is_current, outcome_of(checks.c.level)), else_=ApprovalCheck.STALE.value)


def version_decisions(scope: StatusScope, studies: CTE, latest: CTE) -> CTE:
    """The latest decision on each decided version, and its state now (latest: latest_runs).

    An approval is APPROVED while nothing in stale_findings would mark it: it is the creative's
    latest decision, of its current version, not expired, with no recorded invalidation, under the
    active policy, with the study still recruiting on the approved snapshot, the version's newest
    image the approved one (with an image list: the same list in order), and every run the gate
    would pick now, of a kind the approval recorded, one the approval recorded.
    """
    ranked = (
        select(
            Approval.id,
            Approval.creative_id,
            Approval.creative_version,
            Approval.sequence,
            Approval.decision,
            Approval.approver_sub,
            Approval.reason,
            Approval.post_for_ad,
            Approval.created_at,
            Approval.expires_at,
            Approval.manifest["policy"]["policy_bundle_id"].astext.label("policy_bundle_id"),
            Approval.manifest["policy"]["version"].astext.label("policy_version"),
            Approval.manifest["study"]["snapshot_id"].astext.label("snapshot_id"),
            Approval.manifest["asset"]["asset_id"].astext.label("asset_id"),
            # NRC-32: the approved image list's ids in order; NULL for a single image.
            func.jsonb_path_query_array(
                Approval.manifest["assets"], literal_column("'$[*].asset_id'")
            ).label("approved_list"),
            Approval.manifest["validation_runs"].label("approved_runs"),
            func.max(Approval.sequence)
            .over(partition_by=Approval.creative_id)
            .label("latest_sequence"),
        )
        .join(
            Creative,
            and_(Creative.tenant_id == Approval.tenant_id, Creative.id == Approval.creative_id),
        )
        .where(*visible_to(scope.ctx))
        .ext(distinct_on(Approval.creative_id, Approval.creative_version))
        .order_by(Approval.creative_id, Approval.creative_version, Approval.sequence.desc())
        .cte("ranked_decisions")
    )
    tenant_id = scope.ctx.tenant_id
    newest_image = (
        select(cast(Asset.id, String))
        .where(
            Asset.tenant_id == tenant_id,
            Asset.creative_id == ranked.c.creative_id,
            Asset.creative_version == ranked.c.creative_version,
        )
        .order_by(Asset.created_at.desc(), Asset.id.desc())
        .limit(1)
        .scalar_subquery()
    )
    # A video version's file is its chosen upload (NRC-9); it never has an image of its own.
    chosen_video = (
        select(cast(CreativeVersion.video_asset_id, String))
        .where(
            CreativeVersion.tenant_id == tenant_id,
            CreativeVersion.creative_id == ranked.c.creative_id,
            CreativeVersion.version == ranked.c.creative_version,
        )
        .scalar_subquery()
    )
    # The version's current image list as the same JSON array of ids; NULL without a list.
    item, in_list = current_list(
        tenant_id, ranked.c.creative_id, ranked.c.creative_version, "decided_list_items"
    )
    current_ids = (
        select(func.jsonb_agg(aggregate_order_by(cast(item.asset_id, String), item.position)))
        .where(in_list)
        .scalar_subquery()
    )
    fresh = func.coalesce(
        and_(
            ranked.c.decision == ApprovalDecision.APPROVE,
            ranked.c.sequence == ranked.c.latest_sequence,
            ranked.c.creative_version == Creative.current_version,
            ranked.c.expires_at > scope.now,
            _approved_still(ranked, studies, scope),
            # The gate's ASSET_CHANGED: the same list in the same order, or with no list the
            # version's chosen video or newest image.
            ranked.c.approved_list.is_not_distinct_from(current_ids),
            or_(
                current_ids.is_not(None),
                ranked.c.asset_id.is_not_distinct_from(func.coalesce(chosen_video, newest_image)),
            ),
            # Only the kinds the approval recorded: the gate leaves the others out of the
            # manifest (image_text), so a run of one of those says nothing about the approval.
            ~exists().where(
                latest.c.creative_id == ranked.c.creative_id,
                latest.c.creative_version == ranked.c.creative_version,
                ranked.c.approved_runs.contains(
                    func.jsonb_build_array(
                        func.jsonb_build_object("input_kind", cast(latest.c.input_kind, String))
                    )
                ),
                ~ranked.c.approved_runs.contains(
                    func.jsonb_build_array(
                        func.jsonb_build_object("validation_run_id", latest.c.run_id)
                    )
                ),
            ),
        ),
        false(),
    )
    return (
        _decision_columns(ranked, fresh)
        .join(
            Creative,
            and_(Creative.tenant_id == tenant_id, Creative.id == ranked.c.creative_id),
        )
        .outerjoin(studies, studies.c.study_id == Creative.study_id)
        .cte("version_decisions")
    )


def _approved_still(ranked: CTE, studies: CTE, scope: StatusScope) -> ColumnElement[bool]:
    # The gate's POLICY_CHANGED, STUDY_* and recorded invalidations, for a decision in ranked.
    policy = scope.policy
    if policy is None:
        return false()
    return and_(
        ranked.c.policy_bundle_id == str(policy.policy_bundle_id),
        ranked.c.policy_version == str(policy.version),
        studies.c.recruiting,
        ranked.c.snapshot_id == cast(studies.c.snapshot_id, String),
        ~exists().where(
            ApprovalInvalidation.tenant_id == scope.ctx.tenant_id,
            ApprovalInvalidation.approval_id == ranked.c.id,
        ),
    )


def _decision_columns(ranked: CTE, fresh: ColumnElement[bool]) -> Select[*tuple[object, ...]]:
    # What version_decisions and client_decisions give per decided version.
    state = case(
        (ranked.c.decision == ApprovalDecision.REJECT, ReviewStatus.REJECTED.value),
        (
            ranked.c.decision == ApprovalDecision.REQUEST_CHANGES,
            ReviewStatus.CHANGES_REQUESTED.value,
        ),
        (fresh, ReviewStatus.APPROVED.value),
        else_=ReviewStatus.STALE.value,
    )
    return select(
        cast(ranked.c.id, String).label("approval_id"),
        ranked.c.creative_id,
        ranked.c.creative_version,
        ranked.c.decision,
        (ranked.c.sequence == ranked.c.latest_sequence).label("is_latest"),
        state.label("state"),
        ranked.c.approver_sub,
        ranked.c.reason,
        ranked.c.post_for_ad,
        ranked.c.created_at,
    )


def draft_review(
    latest: CTE, *, ready: ColumnElement[bool], current_version: Column[int]
) -> ColumnElement[str]:
    # The drafts list's review state from the creative's latest decision (joined as `latest`)
    # and whether its current version waits for review.
    return case(
        (
            latest.c.approval_id.is_(None),
            case((ready, ReviewStatus.PENDING.value), else_=ReviewStatus.NOT_SUBMITTED.value),
        ),
        (latest.c.creative_version == current_version, latest.c.state),
        (ready, ReviewStatus.PENDING.value),
        (
            latest.c.decision == ApprovalDecision.REQUEST_CHANGES,
            ReviewStatus.CHANGES_REQUESTED.value,
        ),
        else_=ReviewStatus.STALE.value,
    )


def authored_by(
    sub: str, creative_id: Column[UUID], version: Column[int], scope: StatusScope
) -> ColumnElement[bool]:
    # sub wrote a version up to this one or generated an image of it: the approval gate's
    # authors, whom separation of duties keeps from approving it.
    # Its own alias: the caller's query already selects from creative_versions.
    written = aliased(CreativeVersion, name="authored_versions")
    wrote = exists().where(
        written.tenant_id == scope.ctx.tenant_id,
        written.creative_id == creative_id,
        written.version <= version,
        written.created_by == sub,
    )
    generated = exists().where(
        Asset.tenant_id == scope.ctx.tenant_id,
        Asset.creative_id == creative_id,
        Asset.creative_version == version,
        Asset.created_by == sub,
    )
    return or_(wrote, generated)


def client_reports(scope: StatusScope) -> CTE:
    # Per visible validation-only version, its newest valid report: the one the gate reads.
    # matches: it checked what the version holds (its content hash covers every media pin).
    findings = func.jsonb_array_length(
        func.jsonb_path_query_array(
            ValidationReport.components, literal_column("'$[*].findings[*]'")
        )
    ) + func.jsonb_array_length(
        func.jsonb_path_query_array(
            ValidationReport.components, literal_column("'$[*].media_checks[*].findings[*]'")
        )
    )
    return (
        select(
            ValidationReport.creative_id,
            ValidationReport.creative_version,
            cast(ValidationReport.id, String).label("run_id"),
            ValidationReport.state,
            ValidationReport.outcome,
            ValidationReport.ready_for_approval,
            (ValidationReport.content_sha256 == ClientCreativeVersion.content_sha256).label(
                "matches"
            ),
            _on_policy(
                ValidationReport.policy_bundle_id,
                ValidationReport.policy_bundle_version,
                scope.policy,
            ).label("on_policy"),
            findings.label("open_findings"),
        )
        .join(
            ClientCreative,
            and_(
                ClientCreative.tenant_id == ValidationReport.tenant_id,
                ClientCreative.id == ValidationReport.creative_id,
            ),
        )
        .join(
            ClientCreativeVersion,
            and_(
                ClientCreativeVersion.tenant_id == ValidationReport.tenant_id,
                ClientCreativeVersion.creative_id == ValidationReport.creative_id,
                ClientCreativeVersion.version == ValidationReport.creative_version,
            ),
        )
        .where(*client_versions.visible_to(scope.ctx), ValidationReport.invalidated_at.is_(None))
        .ext(distinct_on(ValidationReport.creative_id, ValidationReport.creative_version))
        .order_by(
            ValidationReport.creative_id,
            ValidationReport.creative_version,
            ValidationReport.created_at.desc(),
            ValidationReport.id.desc(),
        )
        .cte("client_reports")
    )


def client_checks(reports: CTE) -> CTE:
    """The columns of version_checks for validation-only versions (reports: client_reports).

    Only a finished report that checked the version counts. PASS without ready_for_approval
    (a check could not run) shows as NEEDS_REVIEW: the gate refuses it.
    """
    level = case(
        (
            and_(reports.c.outcome == Outcome.PASS, ~reports.c.ready_for_approval),
            _NEEDS_REVIEW,
        ),
        else_=strictness(reports.c.outcome),
    )
    return (
        select(
            reports.c.creative_id,
            reports.c.creative_version,
            level.label("level"),
            reports.c.on_policy,
            cast(reports.c.open_findings, Integer).label("open_findings"),
            reports.c.run_id,
        )
        .where(
            reports.c.matches,
            reports.c.state == ExecutionState.SUCCEEDED,
            reports.c.outcome.is_not(None),
        )
        .cte("client_checks")
    )


def client_running(
    reports: CTE, creative_id: Column[UUID], version: Column[int]
) -> ColumnElement[bool]:
    # The version's newest report is still collecting its components.
    return exists().where(
        reports.c.creative_id == creative_id,
        reports.c.creative_version == version,
        reports.c.state.in_(OPEN_JOB_STATES),
    )


def client_ready(
    checks: CTE, studies: CTE, scope: StatusScope, *, running: ColumnElement[bool]
) -> ColumnElement[bool]:
    # The current validation-only version (joined as ClientCreativeVersion) waits for a reviewer.
    if scope.policy is None:
        return false()
    return func.coalesce(
        and_(
            ~running,
            checks.c.on_policy,
            checks.c.level == _PASS,
            studies.c.recruiting,
            studies.c.snapshot_id == ClientCreativeVersion.study_snapshot_id,
        ),
        false(),
    )


def client_decisions(scope: StatusScope, studies: CTE, checks: CTE) -> CTE:
    """version_decisions for validation-only versions (checks: client_checks).

    Fresh as there, except that the evidence is the report: the approved manifest's report must
    still be the version's report now (the gate's VALIDATION_CHANGED).
    """
    ranked = (
        select(
            Approval.id,
            Approval.client_creative_id.label("creative_id"),
            Approval.client_creative_version.label("creative_version"),
            Approval.sequence,
            Approval.decision,
            Approval.approver_sub,
            Approval.reason,
            Approval.post_for_ad,
            Approval.created_at,
            Approval.expires_at,
            Approval.manifest["policy"]["policy_bundle_id"].astext.label("policy_bundle_id"),
            Approval.manifest["policy"]["version"].astext.label("policy_version"),
            Approval.manifest["study"]["snapshot_id"].astext.label("snapshot_id"),
            Approval.manifest["validation_report"]["report_id"].astext.label("report_id"),
            func.max(Approval.sequence)
            .over(partition_by=Approval.client_creative_id)
            .label("latest_sequence"),
        )
        .join(
            ClientCreative,
            and_(
                ClientCreative.tenant_id == Approval.tenant_id,
                ClientCreative.id == Approval.client_creative_id,
            ),
        )
        .where(*client_versions.visible_to(scope.ctx))
        .ext(distinct_on(Approval.client_creative_id, Approval.client_creative_version))
        .order_by(
            Approval.client_creative_id,
            Approval.client_creative_version,
            Approval.sequence.desc(),
        )
        .cte("ranked_client_decisions")
    )
    fresh = func.coalesce(
        and_(
            ranked.c.decision == ApprovalDecision.APPROVE,
            ranked.c.sequence == ranked.c.latest_sequence,
            ranked.c.creative_version == ClientCreative.current_version,
            ranked.c.expires_at > scope.now,
            _approved_still(ranked, studies, scope),
            ranked.c.report_id == checks.c.run_id,
        ),
        false(),
    )
    return (
        _decision_columns(ranked, fresh)
        .join(
            ClientCreative,
            and_(
                ClientCreative.tenant_id == scope.ctx.tenant_id,
                ClientCreative.id == ranked.c.creative_id,
            ),
        )
        .outerjoin(studies, studies.c.study_id == ClientCreative.study_id)
        .outerjoin(
            checks,
            and_(
                checks.c.creative_id == ranked.c.creative_id,
                checks.c.creative_version == ranked.c.creative_version,
            ),
        )
        .cte("client_decisions")
    )


def client_authored_by(
    sub: str, creative_id: Column[UUID], version: Column[int], scope: StatusScope
) -> ColumnElement[bool]:
    # approval_gate_client's authors: who wrote a version up to this one or stored its uploads.
    written = aliased(ClientCreativeVersion, name="client_authored_versions")
    this = aliased(ClientCreativeVersion, name="client_authored_this")
    tenant_id = scope.ctx.tenant_id
    wrote = exists().where(
        written.tenant_id == tenant_id,
        written.creative_id == creative_id,
        written.version <= version,
        written.created_by == sub,
    )
    stored = exists().where(
        this.tenant_id == tenant_id,
        this.creative_id == creative_id,
        this.version == version,
        ClientCreativeMedia.tenant_id == tenant_id,
        ClientCreativeMedia.version_id == this.id,
        Asset.tenant_id == tenant_id,
        Asset.id == ClientCreativeMedia.asset_id,
        Asset.created_by == sub,
    )
    return or_(wrote, stored)
