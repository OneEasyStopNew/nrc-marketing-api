"""What changed in the tenant (Home's recent activity).

Three kinds of entry, all on posts of studies the caller may see: a draft started, a review
decision, a post scheduled. Each names who did it (their display name, else their user id) and
the post by its study and first words, newest first, a page at a time with a search over the
person, the action and the item.
"""

from typing import Final

from sqlalchemy import (
    ColumnElement,
    String,
    Subquery,
    and_,
    case,
    cast,
    func,
    literal,
    select,
    union_all,
)
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.access import TenantContext
from app.models import Approval, Creative, Membership, Publication, Study
from app.models.enums import ApprovalDecision
from app.schemas.activity import ActivityItem, ActivityPage, ActivityQuery
from app.services.list_search import day_range, page_number, text_match

POST_WORDS: Final = 60

_DECISION_WORDS: Final = {
    ApprovalDecision.APPROVE: "approved",
    ApprovalDecision.REJECT: "rejected",
    ApprovalDecision.REQUEST_CHANGES: "asked for changes to",
}


def _entries(ctx: TenantContext) -> Subquery:
    # Each source as (id, at, actor_sub, action, creative_id): one row per thing that happened.
    drafts = select(
        func.concat("draft:", Creative.id.cast(String)).label("id"),
        Creative.created_at.label("at"),
        Creative.created_by.label("actor_sub"),
        literal("started a draft for", String).label("action"),
        Creative.id.label("creative_id"),
    ).where(Creative.tenant_id == ctx.tenant_id)
    decisions = select(
        func.concat("approval:", Approval.id.cast(String)).label("id"),
        Approval.created_at.label("at"),
        Approval.approver_sub.label("actor_sub"),
        case(
            *(
                (Approval.decision == decision, words)
                for decision, words in _DECISION_WORDS.items()
            ),
            else_="decided on",
        ).label("action"),
        Approval.creative_id.label("creative_id"),
    ).where(Approval.tenant_id == ctx.tenant_id, Approval.creative_id.is_not(None))
    scheduled = select(
        func.concat("publication:", Publication.id.cast(String)).label("id"),
        Publication.created_at.label("at"),
        Publication.created_by.label("actor_sub"),
        literal("scheduled", String).label("action"),
        Publication.creative_id.label("creative_id"),
    ).where(Publication.tenant_id == ctx.tenant_id, Publication.creative_id.is_not(None))
    return union_all(drafts, decisions, scheduled).subquery("entries")


async def search(db: AsyncSession, ctx: TenantContext, query: ActivityQuery) -> ActivityPage:
    entries = _entries(ctx)
    actor: ColumnElement[str | None] = func.coalesce(Membership.display_name, entries.c.actor_sub)
    target: ColumnElement[str] = (
        Study.title + ": " + func.left(Creative.original_prompt, POST_WORDS)
    )
    base = (
        select(
            entries.c.id,
            entries.c.at,
            actor.label("actor"),
            entries.c.action,
            target.label("target"),
            entries.c.creative_id,
        )
        .join(
            Creative,
            and_(Creative.tenant_id == ctx.tenant_id, Creative.id == entries.c.creative_id),
        )
        .join(Study, and_(Study.tenant_id == Creative.tenant_id, Study.id == Creative.study_id))
        .outerjoin(
            Membership,
            and_(
                Membership.tenant_id == ctx.tenant_id,
                Membership.user_sub == entries.c.actor_sub,
            ),
        )
        # Only posts of studies this member may see.
        .where(
            Creative.study_id.in_(ctx.study_ids), *day_range(entries.c.at, query.from_, query.to)
        )
    )
    words = (query.q or "").strip()
    if words:
        searched: list[ColumnElement[str | None]] = [actor, entries.c.action, cast(target, String)]
        base = base.where(text_match(words, searched))
    rows = base.subquery("activity")
    total = await db.scalar(select(func.count()).select_from(rows)) or 0
    page = page_number(query.page, total, query.page_size)
    ordered = rows.c.at.asc() if query.direction == "asc" else rows.c.at.desc()
    found = await db.execute(
        select(rows)
        .order_by(ordered, rows.c.id.asc())
        .offset((page - 1) * query.page_size)
        .limit(query.page_size)
    )
    return ActivityPage(
        items=[
            ActivityItem(
                id=row.id,
                at=row.at,
                actor=row.actor,
                action=row.action,
                target=" ".join(row.target.split()),
                href=f"/marketing/create/{row.creative_id}",
            )
            for row in found
        ],
        total=total,
        page=page,
        page_size=query.page_size,
    )
