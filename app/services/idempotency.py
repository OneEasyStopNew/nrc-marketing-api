# Idempotency keys for mutating commands, scoped by tenant and route.

import hashlib
import json
from uuid import UUID

from pydantic import BaseModel
from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import ConflictError, IdempotencyKeyReusedError
from app.models import IdempotencyRecord


def request_hash(subject: str, body: BaseModel, *, exclude: set[str] | None = None) -> str:
    # Stable fingerprint of who sent which payload. `exclude` leaves out fields a request of this
    # kind cannot carry, so adding such a field to a shared body keeps the fingerprints of the
    # requests sent before it (a retry across a deploy is a replay, not a key reuse).
    canonical = json.dumps(
        {"sub": subject, "body": body.model_dump(mode="json", exclude=exclude)},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )
    return hashlib.sha256(canonical.encode()).hexdigest()


async def claim(
    db: AsyncSession, tenant_id: UUID, route: str, key: str, fingerprint: str
) -> UUID | None:
    """Claim the key inside the caller's transaction.

    Returns None when the key is new and the caller should do the work, or the resource ID
    created by the earlier identical request. A concurrent duplicate waits on the unique key
    until the first transaction commits.

    Raises:
        IdempotencyKeyReusedError: the key was used before with a different payload.
    """
    claimed = await db.scalar(
        insert(IdempotencyRecord)
        .values(tenant_id=tenant_id, route=route, key=key, request_hash=fingerprint)
        .on_conflict_do_nothing(index_elements=["tenant_id", "route", "key"])
        .returning(IdempotencyRecord.key)
    )
    if claimed is not None:
        return None

    found = await find(db, tenant_id, route, key, fingerprint)
    if found is None:
        raise LookupError("The claimed idempotency key is not visible in this transaction")
    return found


async def find(
    db: AsyncSession, tenant_id: UUID, route: str, key: str, fingerprint: str
) -> UUID | None:
    """The resource an earlier identical request created, or None when the key is unused.

    Claims nothing: for a command that checks for a replay before slow work it does outside a
    transaction, and claims the key afterwards.

    Raises:
        IdempotencyKeyReusedError: the key was used before with a different payload.
        ConflictError: an identical request is still being processed.
    """
    existing = (
        await db.execute(
            select(IdempotencyRecord).where(
                IdempotencyRecord.tenant_id == tenant_id,
                IdempotencyRecord.route == route,
                IdempotencyRecord.key == key,
            )
        )
    ).scalar_one_or_none()
    if existing is None:
        return None
    if existing.request_hash != fingerprint:
        raise IdempotencyKeyReusedError()
    if existing.resource_id is None:
        raise ConflictError("A request with this Idempotency-Key is still being processed.")
    return existing.resource_id


async def complete(
    db: AsyncSession, tenant_id: UUID, route: str, key: str, resource_id: UUID
) -> None:
    await db.execute(
        update(IdempotencyRecord)
        .where(
            IdempotencyRecord.tenant_id == tenant_id,
            IdempotencyRecord.route == route,
            IdempotencyRecord.key == key,
        )
        .values(resource_id=resource_id)
        .execution_options(synchronize_session=False)
    )
