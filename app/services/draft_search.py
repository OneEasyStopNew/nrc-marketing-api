"""POST /creatives/search: the drafts list, filtered, counted, sorted and cut into one page.

It lists generated creatives and, since NRC-40, the client's own checked posts (validation-only
creatives, creative_kind client_creative) in one set. Two statements after the active policy
lookup: the counts per check result (which also give the total) and the page. Both run the same
set-based query, so the work does not grow with the page.
"""

from datetime import datetime
from typing import Final

from sqlalchemy import (
    CTE,
    ColumnElement,
    Select,
    Subquery,
    and_,
    exists,
    func,
    literal,
    select,
    union_all,
)
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.access import TenantContext
from app.models import (
    ClientCreative,
    ClientCreativeMedia,
    ClientCreativeVersion,
    Creative,
    CreativeVersion,
    Membership,
    Study,
    ValidationReport,
    ValidationRun,
)
from app.models.enums import CreativeKind
from app.models.validation_only import MediaKind
from app.schemas.workspace_search import DraftPage, DraftQuery, DraftSummary, DraftValidation
from app.services import policies
from app.services.creatives import current_asset_id, visible_to
from app.services.list_search import day_range, order, page_number, text_match, total_of
from app.services.review_status import (
    StatusScope,
    client_checks,
    client_decisions,
    client_ready,
    client_reports,
    client_running,
    draft_review,
    draft_validation,
    latest_runs,
    open_validation,
    ready_for_review,
    study_now,
    version_checks,
    version_decisions,
)
from app.services.validation_only import versions as client_versions

# The web app's DraftSummary shows this much of the prompt (code points, as Postgres left()).
PROMPT_PREVIEW_CHARS: Final = 80
# The web app's row title: the caption's first characters (code points, as Postgres left()).
CAPTION_PREVIEW_CHARS: Final = 80


async def search_drafts(
    db: AsyncSession, ctx: TenantContext, query: DraftQuery, now: datetime
) -> DraftPage:
    # One page of the caller's drafts, with the counts per check result. Read-only.
    policy = await policies.get_active_policy_summary(db, ctx.tenant_id)
    drafts = _draft_rows(StatusScope(ctx, policy, now))
    common = _filters(drafts, query)

    grouped = await db.execute(
        select(drafts.c.validation, func.count()).where(*common).group_by(drafts.c.validation)
    )
    counts = {DraftValidation(value): int(count) for value, count in grouped}
    total = total_of(counts, query.validation)
    page = page_number(query.page, total, query.page_size)

    shown = list(common)
    if query.validation:
        shown.append(drafts.c.validation.in_([value.value for value in query.validation]))
    sort = {
        "updated_at": drafts.c.updated_at,
        "created_at": drafts.c.created_at,
        "prompt_preview": drafts.c.prompt_preview,
    }[query.sort]
    rows = await db.execute(
        select(*(drafts.c[name] for name in DraftSummary.model_fields))
        .where(*shown)
        .order_by(*order(sort, query.direction, drafts.c.id))
        .offset((page - 1) * query.page_size)
        .limit(query.page_size)
    )
    return DraftPage(
        items=[DraftSummary.model_validate(row) for row in rows],
        total=total,
        page=page,
        page_size=query.page_size,
        counts=counts,
    )


def _draft_rows(scope: StatusScope) -> Subquery:
    # One study_now for both: two CTEs of the same name can't share a statement.
    studies = study_now(scope)
    return union_all(_generated(scope, studies), _client(scope, studies)).subquery("drafts")


def _generated(scope: StatusScope, studies: CTE) -> Select[*tuple[object, ...]]:
    ctx = scope.ctx
    runs = latest_runs(scope)
    checks = version_checks(runs)
    decisions = version_decisions(scope, studies, runs)
    running = open_validation(Creative.id, Creative.current_version, scope)
    older_run = exists().where(
        ValidationRun.tenant_id == ctx.tenant_id,
        ValidationRun.creative_id == Creative.id,
        ValidationRun.creative_version < Creative.current_version,
    )
    ready = ready_for_review(checks, studies, scope, running=running)
    return (
        select(
            Creative.id,
            literal(CreativeKind.CREATIVE.value).label("creative_kind"),
            Creative.study_id,
            Study.title.label("study_title"),
            Creative.current_version.label("version"),
            func.left(CreativeVersion.prompt, PROMPT_PREVIEW_CHARS).label("prompt_preview"),
            func.left(func.nullif(CreativeVersion.caption, ""), CAPTION_PREVIEW_CHARS).label(
                "caption_preview"
            ),
            Creative.updated_at,
            Creative.created_at,
            Creative.created_by,
            draft_validation(checks, running=running, older_run=older_run).label("validation"),
            draft_review(decisions, ready=ready, current_version=Creative.current_version).label(
                "review"
            ),
            current_asset_id().is_not(None).label("has_image"),
            # Searched, not returned.
            CreativeVersion.prompt,
            func.coalesce(CreativeVersion.caption, "").label("caption"),
            Membership.display_name.label("created_by_name"),
        )
        .join(
            CreativeVersion,
            and_(
                CreativeVersion.tenant_id == Creative.tenant_id,
                CreativeVersion.creative_id == Creative.id,
                CreativeVersion.version == Creative.current_version,
            ),
        )
        .join(Study, and_(Study.tenant_id == Creative.tenant_id, Study.id == Creative.study_id))
        .outerjoin(
            checks,
            and_(
                checks.c.creative_id == Creative.id,
                checks.c.creative_version == Creative.current_version,
            ),
        )
        .outerjoin(studies, studies.c.study_id == Creative.study_id)
        .outerjoin(decisions, and_(decisions.c.creative_id == Creative.id, decisions.c.is_latest))
        # Outer: a creator who has since left the tenant still has their drafts listed.
        .outerjoin(
            Membership,
            and_(
                Membership.tenant_id == Creative.tenant_id,
                Membership.user_sub == Creative.created_by,
            ),
        )
        .where(*visible_to(ctx))
    )


def _client(scope: StatusScope, studies: CTE) -> Select[*tuple[object, ...]]:
    # The client's own posts (NRC-40), in the same columns: the caption stands in for the prompt
    # and the version's newest report for its runs.
    ctx = scope.ctx
    reports = client_reports(scope)
    checks = client_checks(reports)
    decisions = client_decisions(scope, studies, checks)
    running = client_running(reports, ClientCreative.id, ClientCreative.current_version)
    older_report = exists().where(
        ValidationReport.tenant_id == ctx.tenant_id,
        ValidationReport.creative_id == ClientCreative.id,
        ValidationReport.creative_version < ClientCreative.current_version,
    )
    has_image = exists().where(
        ClientCreativeMedia.tenant_id == ClientCreativeVersion.tenant_id,
        ClientCreativeMedia.version_id == ClientCreativeVersion.id,
        ClientCreativeMedia.kind == MediaKind.IMAGE,
    )
    ready = client_ready(checks, studies, scope, running=running)
    caption = func.coalesce(ClientCreativeVersion.caption, "")
    return (
        select(
            ClientCreative.id,
            literal(CreativeKind.CLIENT_CREATIVE.value).label("creative_kind"),
            ClientCreative.study_id,
            Study.title.label("study_title"),
            ClientCreative.current_version.label("version"),
            func.left(caption, PROMPT_PREVIEW_CHARS).label("prompt_preview"),
            func.left(func.nullif(caption, ""), CAPTION_PREVIEW_CHARS).label("caption_preview"),
            ClientCreative.updated_at,
            ClientCreative.created_at,
            ClientCreative.created_by,
            draft_validation(checks, running=running, older_run=older_report).label("validation"),
            draft_review(
                decisions, ready=ready, current_version=ClientCreative.current_version
            ).label("review"),
            has_image.label("has_image"),
            caption.label("prompt"),
            caption.label("caption"),
            Membership.display_name.label("created_by_name"),
        )
        .join(
            ClientCreativeVersion,
            and_(
                ClientCreativeVersion.tenant_id == ClientCreative.tenant_id,
                ClientCreativeVersion.creative_id == ClientCreative.id,
                ClientCreativeVersion.version == ClientCreative.current_version,
            ),
        )
        .join(
            Study,
            and_(Study.tenant_id == ClientCreative.tenant_id, Study.id == ClientCreative.study_id),
        )
        .outerjoin(
            checks,
            and_(
                checks.c.creative_id == ClientCreative.id,
                checks.c.creative_version == ClientCreative.current_version,
            ),
        )
        .outerjoin(studies, studies.c.study_id == ClientCreative.study_id)
        .outerjoin(
            decisions, and_(decisions.c.creative_id == ClientCreative.id, decisions.c.is_latest)
        )
        .outerjoin(
            Membership,
            and_(
                Membership.tenant_id == ClientCreative.tenant_id,
                Membership.user_sub == ClientCreative.created_by,
            ),
        )
        .where(*client_versions.visible_to(ctx))
    )


def _filters(drafts: Subquery, query: DraftQuery) -> list[ColumnElement[bool]]:
    # Every filter except validation: the counts are per check result.
    conditions: list[ColumnElement[bool]] = []
    if query.review:
        conditions.append(drafts.c.review.in_([value.value for value in query.review]))
    if query.study_id is not None:
        conditions.append(drafts.c.study_id == query.study_id)
    if query.created_by is not None:
        conditions.append(drafts.c.created_by == query.created_by)
    conditions += day_range(drafts.c.updated_at, query.updated_from, query.updated_to)
    conditions += day_range(drafts.c.created_at, query.created_from, query.created_to)
    if query.q is not None:
        conditions.append(
            text_match(
                query.q,
                (
                    drafts.c.prompt,
                    drafts.c.caption,
                    drafts.c.study_title,
                    drafts.c.created_by,
                    drafts.c.created_by_name,
                ),
            )
        )
    return conditions
