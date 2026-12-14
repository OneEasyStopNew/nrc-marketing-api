# What changed in the tenant, for Home's recent activity.

from fastapi import APIRouter

from app.api.deps import CreativeReader, DbSession
from app.schemas.activity import ActivityPage, ActivityQuery
from app.services import activity

router = APIRouter(tags=["activity"])


@router.post(
    "/activity/search",
    summary="What changed in this organisation, a page at a time",
    description=(
        "Drafts started, review decisions and posts scheduled, on posts of studies the caller may "
        "see. Each entry names who did it (display name, else user id). Newest first by default; "
        "q matches the person, the action or the post; from and to are UTC days, both included."
    ),
)
async def search_activity(body: ActivityQuery, ctx: CreativeReader, db: DbSession) -> ActivityPage:
    return await activity.search(db, ctx, body)
