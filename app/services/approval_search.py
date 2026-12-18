"""POST /approvals/search: the review queue, filtered, counted, sorted and cut into one page.

Generated creatives and, since NRC-40, the client's own checked posts (creative_kind
client_creative, evidence: the version's validation report) share one queue.

An entry is one creative version in review: each decided version (its latest decision), plus
the current version of each creative that is ready for review and has no decision yet (PENDING).
There is no submit step or request record in the backend, so a waiting entry has no stored id;
its approval_id is "<creative_id>:v<version>". A decided version with no stored run is left
out, since the web app's schema needs a check (run id and outcome) to show.

Two statements after the active policy lookup: the counts per state (which also give the total)
and the page.
"""

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from types import MappingProxyType
from typing import Final
from uuid import UUID

from sqlalchemy import (
    CTE,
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
from sqlalchemy.orm import InstrumentedAttribute

from app.auth.access import TenantContext
from app.models import (
    Approval,
    ClientCreative,
    ClientCreativeVersion,
    Creative,
    CreativeVersion,
    Membership,
    Study,
)
from app.models.enums import Channel, CreativeKind, PostFormat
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
    client_authored_by,
    client_checks,
    client_decisions,
    client_ready,
    client_reports,
    client_running,
    latest_runs,
    open_validation,
    outcome_of,
    ready_for_review,
    study_now,
    version_checks,
    version_decisions,
)
from app.services.validation_only import versions as client_versions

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
    # One page of the review queue in the studies the caller may use, with counts per state.
    # Read-only.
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
            creative_kind=CreativeKind(row.creative_kind),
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
    # One study_now for every branch: two CTEs of the same name can't share a statement.
    studies = study_now(scope)
    runs = latest_runs(scope)
    checks = version_checks(runs)
    reports = client_reports(scope)
    client = client_checks(reports)
    generated = _Source(
        kind=CreativeKind.CREATIVE,
        header=Creative,
        version=CreativeVersion,
        prompt=CreativeVersion.prompt,
        visible=visible_to(scope.ctx),
        checks=checks,
        decisions=version_decisions(scope, studies, runs),
        approval_of=Approval.creative_id,
        approval_version=Approval.creative_version,
        authored=authored_by,
        ready=ready_for_review(
            checks,
            studies,
            scope,
            running=open_validation(Creative.id, Creative.current_version, scope),
        ),
    )
    # NRC-40: the client's own checked posts; their newest report stands in for the runs.
    uploaded = _Source(
        kind=CreativeKind.CLIENT_CREATIVE,
        header=ClientCreative,
        version=ClientCreativeVersion,
        prompt=literal(""),
        visible=client_versions.visible_to(scope.ctx),
        checks=client,
        decisions=client_decisions(scope, studies, client),
        approval_of=Approval.client_creative_id,
        approval_version=Approval.client_creative_version,
        authored=client_authored_by,
        ready=client_ready(
            client,
            studies,
            scope,
            running=client_running(reports, ClientCreative.id, ClientCreative.current_version),
        ),
    )
    return union_all(
        *_branches(generated, scope, studies), *_branches(uploaded, scope, studies)
    ).subquery("queue")


@dataclass(frozen=True, slots=True)
class _Source:
    # One kind of creative: its tables and how its checks, decisions and authors are read.
    kind: CreativeKind
    header: type[Creative] | type[ClientCreative]
    version: type[CreativeVersion] | type[ClientCreativeVersion]
    prompt: ColumnElement[str] | InstrumentedAttribute[str]
    visible: tuple[ColumnElement[bool], ...]
    checks: CTE
    decisions: CTE
    approval_of: InstrumentedAttribute[UUID | None]
    approval_version: InstrumentedAttribute[int | None]
    authored: Callable[[str, Column[UUID], Column[int], StatusScope], ColumnElement[bool]]
    ready: ColumnElement[bool]


def _branches(
    source: _Source, scope: StatusScope, studies: CTE
) -> tuple[Select[*tuple[object, ...]], Select[*tuple[object, ...]]]:
    # The decided and the waiting entries of one kind of creative.
    ctx = scope.ctx
    header, version, checks, decisions = (
        source.header,
        source.version,
        source.checks,
        source.decisions,
    )

    def entry(state: ColumnElement[str]) -> Select[*tuple[object, ...]]:
        # The columns every entry has; the decided and waiting entries differ in the rest.
        is_current = and_(version.version == header.current_version, checks.c.on_policy)
        return select(
            literal(source.kind.value).label("creative_kind"),
            version.creative_id,
            version.version.label("creative_version"),
            Study.title.label("study_title"),
            func.coalesce(version.caption, "").label("caption"),
            source.prompt.label("prompt"),
            version.channel,
            version.post_format,
            version.created_by.label("submitted_by"),
            Membership.display_name.label("submitted_by_name"),
            version.created_at.label("submitted_at"),
            state,
            outcome_of(checks.c.level).label("outcome"),
            is_current.label("is_current"),
            approval_check(checks, is_current).label("check"),
            checks.c.run_id,
            checks.c.open_findings,
            source.authored(ctx.principal.sub, version.creative_id, version.version, scope).label(
                "is_own"
            ),
        )

    def joined[*Ts](query: Select[*Ts], at: Column[int]) -> Select[*Ts]:
        return (
            query.join(
                header,
                and_(header.tenant_id == version.tenant_id, header.id == version.creative_id),
            )
            .join(Study, and_(Study.tenant_id == header.tenant_id, Study.id == header.study_id))
            .join(
                checks,
                and_(
                    checks.c.creative_id == version.creative_id,
                    checks.c.creative_version == version.version,
                ),
            )
            .outerjoin(studies, studies.c.study_id == header.study_id)
            .outerjoin(
                Membership,
                and_(
                    Membership.tenant_id == version.tenant_id,
                    Membership.user_sub == version.created_by,
                ),
            )
            .where(*source.visible, version.version == at)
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
        .select_from(version)
        .join(decisions, decisions.c.creative_id == version.creative_id),
        decisions.c.creative_version,
    )
    undecided = ~(
        select(Approval.id)
        .where(
            Approval.tenant_id == ctx.tenant_id,
            source.approval_of == header.id,
            source.approval_version == header.current_version,
        )
        .exists()
    )
    waiting = joined(
        entry(literal(ReviewStatus.PENDING.value).label("state"))
        .add_columns(
            (
                cast(header.id, String)
                + PENDING_ID_SEPARATOR
                + cast(header.current_version, String)
            ).label("approval_id"),
            cast(null(), String).label("decided_by"),
            cast(null(), DateTime(timezone=True)).label("decided_at"),
            cast(null(), Text).label("reason"),
            false().label("post_for_ad"),
        )
        .select_from(version),
        header.current_version,
    ).where(undecided, source.ready)
    return decided, waiting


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
