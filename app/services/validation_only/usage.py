# Usage log for validation-only work, by category. Insert-only; part of the caller's transaction.

from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.access import TenantContext
from app.models import UsageEvent
from app.models.validation_only import UsageCategory


def record(
    db: AsyncSession,
    ctx: TenantContext,
    category: UsageCategory,
    *,
    provider: str,
    operation: str,
    creative_id: UUID,
    reference_id: UUID | None = None,
    units: int = 1,
    cost_usd_micros: int = 0,
) -> UsageEvent:
    event = UsageEvent(
        tenant_id=ctx.tenant_id,
        category=category,
        provider=provider,
        operation=operation,
        units=units,
        cost_usd_micros=cost_usd_micros,
        creative_id=creative_id,
        reference_id=reference_id,
        created_by=ctx.principal.sub,
    )
    db.add(event)
    return event
