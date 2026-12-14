"""POST /approvals/search: the review queue, filtered, counted, sorted and cut into one page.

An entry is one creative version in review: each decided version (its latest decision), plus
the current version of each creative that is ready for review and has no decision yet (PENDING).
There is no submit step or request record in the backend, so a waiting entry has no stored id;
its approval_id is "<creative_id>:v<version>". A decided version with no stored run is left
out, since the web app's schema needs a check (run id and outcome) to show.

Two statements after the active policy lookup: the counts per state (which also give the total)
and the page.
"""

from collections.abc import Mapping
from datetime import datetime
from types import MappingProxyType
from typing import Final

from sqlalchemy import (
    ColumnElement,
    DateTime,
    Select,
    String,
    Subquery,
    Text,
    and_,
    cast,
    false,
    func,
    literal,
    null,
    select,
    union_all,
)
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.access import TenantContext
from app.models import Approval, Creative, CreativeVersion, Membership, Study
from app.models.enums import Channel, PostFormat
from app.schemas.workspace_search import (
    ApprovalPage,
    ApprovalQuery,
    ApprovalRequest,
    ApprovalRequestCheck,
    CheckOutcome,
    ReviewStatus,
)
from app.services import policies
from app.services.creatives import visible_to
from app.services.list_search import day_range, order, page_number, text_match, total_of
from app.services.review_status import (
    Column,
    StatusScope,
    approval_check,
    authored_by,
    latest_runs,
    open_validation,
    outcome_of,
    ready_for_review,
    study_now,
    version_checks,
    version_decisions,
)

# Separates the creative id and version in a waiting entry's approval_id.
PENDING_ID_SEPARATOR: Final = ":v"
# Format names that read wrong from the value alone ("Text" says nothing about the post).
_FORMAT_LABELS: Final[Mapping[PostFormat, str]] = MappingProxyType({PostFormat.TEXT: "Text post"})


def channel_label(channel: Channel, post_format: PostFormat) -> str:
    # "Facebook · Feed image" or "Facebook · Text post", as the web app writes it.
    name = _FORMAT_LABELS.get(post_format, post_format.value.replace("_", " ").capitalize())
    return f"{channel.value.capitalize()} · {name}"


async def search_approvals(
    db: AsyncSession, ctx: TenantContext, query: ApprovalQuery, now: datetime
) -> ApprovalPage:
    """One page of the review queue in the studies the caller may use, with counts per state.
    Read-only."""
    policy = await policies.get_active_policy_summary(db, ctx.tenant_id)
    queue = _queue(StatusScope(ctx, policy, now))
    common = _filters(queue, query)

    grouped = await db.execute(
        select(queue.c.state, func.count()).where(*common).group_by(queue.c.state)
    )
    counts = {ReviewStatus(state): int(count) for state, count in grouped}
    total = total_of(counts, query.state)
    page = page_number(query.page, total, query.page_size)

    shown = list(common)
    if query.state:
        shown.append(queue.c.state.in_([state.value for state in query.state]))
    # No entry has a due date yet, so sorting by it leaves the id order.
    sort = {
        "submitted_at": queue.c.submitted_at,
        "due_at": None,
        "creative_id": queue.c.creative_id,
    }[query.sort]
    rows = await db.execute(
        select(queue)
        .where(*shown)
        .order_by(*order(sort, query.direction, queue.c.approval_id))
        .offset((page - 1) * query.page_size)
        .limit(query.page_size)
    )
    items = [
        ApprovalRequest(
            approval_id=row.approval_id,
            creative_id=row.creative_id,
            creative_version=row.creative_version,
            study_title=row.study_title,
            caption=row.caption,
            prompt=row.prompt,
            channel_label=channel_label(row.channel, row.post_format),
            submitted_by=row.submitted_by,
            submitted_at=row.submitted_at,
            due_at=None,
            state=ReviewStatus(row.state),
            validation=ApprovalRequestCheck(
                outcome=CheckOutcome(row.outcome),
                is_current=row.is_current,
                run_id=row.run_id,
                open_findings=row.open_findings,
            ),
            decided_by=row.decided_by,
            decided_at=row.decided_at,
            reason=row.reason,
            post_for_ad=row.post_for_ad,
            is_own=row.is_own,
        )
        for row in rows
    ]
    return ApprovalPage(
        items=items, total=total, page=page, page_size=query.page_size, counts=counts
    )


def _queue(scope: StatusScope) -> Subquery:
    ctx = scope.ctx
    runs = latest_runs(scope)
    checks = version_checks(runs)
    studies = study_now(scope)
    decisions = version_decisions(scope, studies, runs)

    def entry(state: ColumnElement[str]) -> Select[*tuple[object, ...]]:
        # The columns every entry has; the decided and waiting entries differ in the rest.
        is_current = and_(CreativeVersion.version == Creative.current_version, checks.c.on_policy)
        return select(
            CreativeVersion.creative_id,
            CreativeVersion.version.label("creative_version"),
            Study.title.label("study_title"),
            func.coalesce(CreativeVersion.caption, "").label("caption"),
            CreativeVersion.prompt,
            CreativeVersion.channel,
            CreativeVersion.post_format,
            CreativeVersion.created_by.label("submitted_by"),
            Membership.display_name.label("submitted_by_name"),
            CreativeVersion.created_at.label("submitted_at"),
            state,
            outcome_of(checks.c.level).label("outcome"),
            is_current.label("is_current"),
            approval_check(checks, is_current).label("check"),
            checks.c.run_id,
            checks.c.open_findings,
            authored_by(
                ctx.principal.sub, CreativeVersion.creative_id, CreativeVersion.version, scope
            ).label("is_own"),
        )

    def joined[*Ts](query: Select[*Ts], version: Column[int]) -> Select[*Ts]:
        return (
            query.join(
                Creative,
                and_(
                    Creative.tenant_id == CreativeVersion.tenant_id,
                    Creative.id == CreativeVersion.creative_id,
                ),
            )
            .join(Study, and_(Study.tenant_id == Creative.tenant_id, Study.id == Creative.study_id))
            .join(
                checks,
                and_(
                    checks.c.creative_id == CreativeVersion.creative_id,
                    checks.c.creative_version == CreativeVersion.version,
                ),
            )
            .outerjoin(studies, studies.c.study_id == Creative.study_id)
            .outerjoin(
                Membership,
                and_(
                    Membership.tenant_id == CreativeVersion.tenant_id,
                    Membership.user_sub == CreativeVersion.created_by,
                ),
            )
            .where(*visible_to(ctx), CreativeVersion.version == version)
        )

    decided = joined(
        entry(decisions.c.state)
        .add_columns(
            decisions.c.approval_id,
            decisions.c.approver_sub.label("decided_by"),
            decisions.c.created_at.label("decided_at"),
            decisions.c.reason,
            decisions.c.post_for_ad,
        )
        .select_from(CreativeVersion)
        .join(decisions, decisions.c.creative_id == CreativeVersion.creative_id),
        decisions.c.creative_version,
    )
    running = open_validation(Creative.id, Creative.current_version, scope)
    undecided = ~(
        select(Approval.id)
        .where(
            Approval.tenant_id == ctx.tenant_id,
            Approval.creative_id == Creative.id,
            Approval.creative_version == Creative.current_version,
        )
        .exists()
    )
    waiting = joined(
        entry(literal(ReviewStatus.PENDING.value).label("state"))
        .add_columns(
            (
                cast(Creative.id, String)
                + PENDING_ID_SEPARATOR
                + cast(Creative.current_version, String)
            ).label("approval_id"),
            cast(null(), String).label("decided_by"),
            cast(null(), DateTime(timezone=True)).label("decided_at"),
            cast(null(), Text).label("reason"),
            false().label("post_for_ad"),
        )
        .select_from(CreativeVersion),
        Creative.current_version,
    ).where(undecided, ready_for_review(checks, studies, scope, running=running))
    return union_all(decided, waiting).subquery("queue")


def _filters(queue: Subquery, query: ApprovalQuery) -> list[ColumnElement[bool]]:
    # Every filter except state: the counts are per state.
    conditions: list[ColumnElement[bool]] = []
    if query.validation:
        conditions.append(queue.c.check.in_([value.value for value in query.validation]))
    conditions += day_range(queue.c.submitted_at, query.submitted_from, query.submitted_to)
    if query.exclude_own:
        conditions.append(~queue.c.is_own)
    if query.due_before is not None:
        # No entry has a due date, so none is due before any moment.
        conditions.append(false())
    if query.decided_from is not None:
        conditions += day_range(queue.c.decided_at, query.decided_from, None)
    if query.q is not None:
        conditions.append(
            text_match(
                query.q,
                (
                    cast(queue.c.creative_id, String),
                    queue.c.caption,
                    queue.c.study_title,
                    queue.c.submitted_by,
                    queue.c.submitted_by_name,
                ),
            )
        )
    return conditions
