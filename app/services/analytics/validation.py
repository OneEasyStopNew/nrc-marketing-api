"""Validation analytics: outcomes, rule issues, coverage gaps and correction cycles.

Counts come from validation_runs (one immutable row per check, made once per Idempotency-Key).
Since NRC-7 the worker inserts a run only when the check is finished (or the API copies an equal
finished run), so a check still queued or running is a job and is counted once its run exists.
Rule results and coverage gaps are read from each run's stored result JSON with
jsonb_array_elements, so the database does the grouping. Image runs (NRC-8) are counted like the
others and also per checked asset: each asset once, by its latest finished run in the window, so a
copied (reused) run never makes a second asset.
"""

from typing import Final

from sqlalchemy import CTE, ColumnElement, and_, func, select, true
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql import column

from app.models import Creative, ValidationRun
from app.models.enums import ExecutionState, Outcome, ValidationInputKind
from app.schemas.analytics import (
    AnalyticsSource,
    CorrectionCycles,
    CoverageGapCount,
    CoverageSummary,
    ImageOutcomes,
    InputKindOutcomes,
    OutcomeCounts,
    RuleIssue,
    ValidationAnalytics,
    ValidationDay,
)
from app.schemas.validations import RuleResultValue
from app.services.analytics.common import Scope, every_day, live_source, rate

TOP_RULE_ISSUES: Final = 20
TOP_GAP_RULES: Final = 10
TEXT_KINDS: Final = (ValidationInputKind.BRIEF, ValidationInputKind.TEXT)
SETTLED_RUN_STATES: Final = (ExecutionState.SUCCEEDED, ExecutionState.FAILED)


def _runs_in_scope(scope: Scope) -> CTE:
    # One row per validation run of the caller's studies created inside the window.
    return (
        select(
            ValidationRun.id,
            ValidationRun.creative_id,
            ValidationRun.input_kind,
            ValidationRun.state,
            ValidationRun.outcome,
            ValidationRun.context_manifest_id,
            ValidationRun.asset_id,
            ValidationRun.source_run_id,
            ValidationRun.result,
            ValidationRun.created_at,
            scope.local_day(ValidationRun.created_at).label("day"),
        )
        .join(
            Creative,
            and_(
                Creative.tenant_id == ValidationRun.tenant_id,
                Creative.id == ValidationRun.creative_id,
            ),
        )
        .where(
            *scope.creative_filter(),
            ValidationRun.tenant_id == scope.ctx.tenant_id,
            scope.in_window(ValidationRun.created_at),
        )
        .cte("runs_in_scope")
    )


def _count(condition: ColumnElement[bool]) -> ColumnElement[int]:
    return func.count().filter(condition)


def _outcome_columns(runs: CTE) -> list[ColumnElement[int]]:
    return [
        func.count().label("runs"),
        _count(runs.c.outcome.is_not(None)).label("finished"),
        _count(runs.c.outcome == Outcome.PASS).label("passed"),
        _count(runs.c.outcome == Outcome.FAIL).label("failed"),
        _count(runs.c.outcome == Outcome.NEEDS_REVIEW).label("needs_review"),
    ]


def _outcomes(runs: int, finished: int, passed: int, failed: int, review: int) -> OutcomeCounts:
    return OutcomeCounts(
        runs=runs,
        finished=finished,
        passed=passed,
        failed=failed,
        needs_review=review,
        pass_rate=rate(passed, finished),
        fail_rate=rate(failed, finished),
        needs_review_rate=rate(review, finished),
    )


async def validation_analytics(db: AsyncSession, scope: Scope) -> ValidationAnalytics:
    runs = _runs_in_scope(scope)
    totals_row = (
        await db.execute(
            select(
                *_outcome_columns(runs),
                _count(runs.c.state.not_in(SETTLED_RUN_STATES)).label("unsettled"),
                func.max(runs.c.created_at).label("latest"),
            )
        )
    ).one()
    totals = _outcomes(
        totals_row.runs,
        totals_row.finished,
        totals_row.passed,
        totals_row.failed,
        totals_row.needs_review,
    )
    rule_issues, rules_with_issues = await _rule_issues(db, runs)
    by_kind = await _by_input_kind(db, runs)
    return ValidationAnalytics(
        window=scope.window,
        sources=[
            live_source(
                scope, AnalyticsSource.VALIDATION_RUNS, totals_row.latest, totals_row.unsettled
            )
        ],
        totals=totals,
        by_input_kind=[by_kind[kind] for kind in TEXT_KINDS],
        image=await _image(db, runs, by_kind[ValidationInputKind.IMAGE]),
        rule_issues=rule_issues,
        rules_with_issues=rules_with_issues,
        coverage=await _coverage(db, runs),
        corrections=await _corrections(db, runs),
        daily=await _daily(db, scope, runs),
    )


async def _image(db: AsyncSession, runs: CTE, counted: InputKindOutcomes) -> ImageOutcomes:
    # Run counts come from the by_input_kind query; here each checked asset counts once. Position
    # 1 is an asset's latest finished run (a run without an outcome sorts after every finished
    # one), so an asset checked again, or answered from a copied run, is still one asset.
    image = runs.c.input_kind == ValidationInputKind.IMAGE
    ranked = (
        select(
            runs.c.asset_id,
            runs.c.outcome,
            runs.c.source_run_id,
            func.row_number()
            .over(
                partition_by=runs.c.asset_id,
                order_by=(runs.c.outcome.is_(None), runs.c.created_at.desc(), runs.c.id.desc()),
            )
            .label("position"),
        )
        .where(image)
        .subquery("image_runs")
    )
    latest = (ranked.c.position == 1) & ranked.c.asset_id.is_not(None)
    row = (
        await db.execute(
            select(
                _count(latest).label("assets_checked"),
                _count(latest & (ranked.c.outcome == Outcome.PASS)).label("assets_passed"),
                _count(ranked.c.source_run_id.is_not(None)).label("reused_runs"),
            )
        )
    ).one()
    return ImageOutcomes(
        **counted.model_dump(),
        assets_checked=row.assets_checked,
        assets_passed=row.assets_passed,
        reused_runs=row.reused_runs,
    )


async def _by_input_kind(
    db: AsyncSession, runs: CTE
) -> dict[ValidationInputKind, InputKindOutcomes]:
    # Every input kind, zeros included (the runs were read, so 0 is a real count).
    rows = await db.execute(
        select(runs.c.input_kind, *_outcome_columns(runs)).group_by(runs.c.input_kind)
    )
    found = {row.input_kind: row for row in rows}
    result = {}
    for kind in ValidationInputKind:
        row = found.get(kind)
        counts = (
            _outcomes(0, 0, 0, 0, 0)
            if row is None
            else _outcomes(row.runs, row.finished, row.passed, row.failed, row.needs_review)
        )
        result[kind] = InputKindOutcomes(input_kind=kind, **counts.model_dump())
    return result


async def _rule_issues(db: AsyncSession, runs: CTE) -> tuple[list[RuleIssue], int]:
    rule = (
        func.jsonb_array_elements(runs.c.result["rule_results"])
        .table_valued(column("value", JSONB))
        .lateral("rule")
    )
    result = rule.c.value["result"].astext
    failed = _count(result == RuleResultValue.FAIL.value)
    review = _count(result == RuleResultValue.NEEDS_REVIEW.value)
    unable = _count(result == RuleResultValue.UNABLE_TO_ASSESS.value)
    rule_id = rule.c.value["rule_id"].astext
    rows = (
        await db.execute(
            select(
                rule_id.label("rule_id"),
                func.coalesce(func.bool_or(rule.c.value["mandatory"].as_boolean()), False).label(
                    "mandatory"
                ),
                failed.label("failed"),
                review.label("needs_review"),
                unable.label("unable_to_assess"),
                # Rules with an issue before LIMIT, so the UI can say "20 of N".
                func.count().over().label("rules_with_issues"),
            )
            .select_from(runs.join(rule, true()))
            .group_by(rule_id)
            .having((failed + review + unable) > 0)
            .order_by(failed.desc(), review.desc(), unable.desc(), rule_id)
            .limit(TOP_RULE_ISSUES)
        )
    ).all()
    issues = [
        RuleIssue(
            rule_id=row.rule_id,
            mandatory=row.mandatory,
            failed=row.failed,
            needs_review=row.needs_review,
            unable_to_assess=row.unable_to_assess,
        )
        for row in rows
    ]
    return issues, rows[0].rules_with_issues if rows else 0


async def _coverage(db: AsyncSession, runs: CTE) -> CoverageSummary:
    # NULL for a run without the key: not counted by the filter, skipped by SUM.
    gap_count = func.jsonb_array_length(runs.c.result["coverage_gaps"])
    row = (
        await db.execute(
            select(
                _count(gap_count > 0).label("runs_with_gaps"),
                func.coalesce(func.sum(gap_count), 0).label("gaps_total"),
                _count(runs.c.context_manifest_id.is_(None)).label("without_context"),
            )
        )
    ).one()
    gap = (
        func.jsonb_array_elements(runs.c.result["coverage_gaps"])
        .table_valued(column("value", JSONB))
        .lateral("gap")
    )
    gap_rule = gap.c.value["rule_id"].astext
    gaps = func.count().label("gaps")
    by_rule = await db.execute(
        select(gap_rule.label("rule_id"), gaps)
        .select_from(runs.join(gap, true()))
        .group_by(gap_rule)
        .order_by(gaps.desc(), gap_rule.nulls_first())
        .limit(TOP_GAP_RULES)
    )
    return CoverageSummary(
        runs_with_gaps=row.runs_with_gaps,
        gaps_total=row.gaps_total,
        runs_without_policy_context=row.without_context,
        by_rule=[CoverageGapCount(rule_id=rule_id, gaps=count) for rule_id, count in by_rule],
    )


async def _corrections(db: AsyncSession, runs: CTE) -> CorrectionCycles:
    # One item = one creative's brief, or its text. Ordered runs of each item: did the first
    # pass, did any pass?
    ordered = (
        select(
            runs.c.creative_id,
            runs.c.input_kind,
            runs.c.outcome,
            func.row_number()
            .over(
                partition_by=(runs.c.creative_id, runs.c.input_kind),
                order_by=(runs.c.created_at, runs.c.id),
            )
            .label("position"),
        )
        .where(runs.c.outcome.is_not(None), runs.c.input_kind.in_(TEXT_KINDS))
        .subquery("ordered")
    )
    items = (
        select(
            func.bool_or((ordered.c.position == 1) & (ordered.c.outcome == Outcome.PASS)).label(
                "first_passed"
            ),
            func.bool_or(ordered.c.outcome == Outcome.PASS).label("any_passed"),
            func.count().label("runs"),
        )
        .group_by(ordered.c.creative_id, ordered.c.input_kind)
        .subquery("items")
    )
    row = (
        await db.execute(
            select(
                func.count().label("items"),
                _count(items.c.first_passed).label("passed_first_run"),
                _count(~items.c.first_passed & items.c.any_passed).label("passed_after"),
                _count(~items.c.any_passed).label("not_passed"),
                func.coalesce(func.sum(items.c.runs - 1), 0).label("revalidations"),
            )
        )
    ).one()
    return CorrectionCycles(
        items_checked=row.items,
        passed_first_run=row.passed_first_run,
        passed_after_correction=row.passed_after,
        not_passed=row.not_passed,
        revalidation_runs=row.revalidations,
    )


async def _daily(db: AsyncSession, scope: Scope, runs: CTE) -> list[ValidationDay]:
    rows = await db.execute(
        select(
            runs.c.day,
            func.count().label("runs"),
            _count(runs.c.outcome == Outcome.PASS).label("passed"),
            _count(runs.c.outcome == Outcome.FAIL).label("failed"),
            _count(runs.c.outcome == Outcome.NEEDS_REVIEW).label("needs_review"),
        )
        .group_by(runs.c.day)
        .order_by(runs.c.day)
    )
    by_day = {row.day: row for row in rows}
    return [
        ValidationDay(
            day=day,
            runs=row.runs,
            passed=row.passed,
            failed=row.failed,
            needs_review=row.needs_review,
        )
        if (row := by_day.get(day)) is not None
        else ValidationDay(day=day, runs=0, passed=0, failed=0, needs_review=0)
        for day in every_day(scope.window)
    ]
