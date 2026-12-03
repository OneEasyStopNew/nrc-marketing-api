"""Idempotent replays of validation-only commands (NRC-40): the response that was committed.

A command stores its response body in the same transaction as its effects. A retry with the
same key and the same request gets exactly that body back, never the current state: an edit
that made version 2 still answers version 2 after someone else made version 3. The same key
with a different request stays refused (IDEMPOTENCY_KEY_REUSED).
"""

from uuid import UUID

from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.access import TenantContext
from app.models import ClientCreativeReplay
from app.services import idempotency
from app.services.validation_only.errors import ReplayMissingError


async def claim[ResponseT: BaseModel](
    db: AsyncSession,
    ctx: TenantContext,
    route: str,
    key: str,
    fingerprint: str,
    model: type[ResponseT],
) -> ResponseT | None:
    """Claim the key in the caller's transaction.

    Returns None when the request is new (the caller does the work), or the response the first
    request with this key committed. A concurrent duplicate waits until that one commits.

    Raises:
        IdempotencyKeyReusedError: the key was used before with a different request.
        ConflictError: the first request with this key is still being processed.
        ReplayMissingError: the key completed but its response is not stored.
    """
    if await idempotency.claim(db, ctx.tenant_id, route, key, fingerprint) is None:
        return None
    body = await db.scalar(
        select(ClientCreativeReplay.response).where(
            ClientCreativeReplay.tenant_id == ctx.tenant_id,
            ClientCreativeReplay.route == route,
            ClientCreativeReplay.key == key,
        )
    )
    if body is None:
        raise ReplayMissingError()
    return model.model_validate(body)


async def complete(
    db: AsyncSession,
    ctx: TenantContext,
    route: str,
    key: str,
    resource_id: UUID,
    response: BaseModel,
) -> None:
    """Mark the key done and store the response, in the command's transaction (no commit)."""
    await idempotency.complete(db, ctx.tenant_id, route, key, resource_id)
    db.add(
        ClientCreativeReplay(
            tenant_id=ctx.tenant_id,
            route=route,
            key=key,
            response=response.model_dump(mode="json"),
        )
    )
    await db.flush()
