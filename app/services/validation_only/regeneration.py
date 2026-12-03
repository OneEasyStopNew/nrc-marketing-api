"""Paid regeneration: an explicit, confirmed opt-in, never a side effect of validation (NRC-40).

The estimate is the configured per-image cost cap (GENERATION_MAX_COST_USD_PER_IMAGE): showing
it calls no provider. A request must confirm, echo the estimate it was shown and name the media
item and the prompt; only then is the generation handoff port called. Until a handoff is wired
the answer is REGENERATION_NOT_AVAILABLE and nothing is started or charged.
"""

from decimal import ROUND_CEILING, Decimal
from typing import Final
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.access import TenantContext
from app.core.config import Settings
from app.core.errors import NotFoundError, VersionConflictError
from app.models import UsageEvent
from app.models.validation_only import UsageCategory
from app.schemas.validation_only import (
    RegenerationAccepted,
    RegenerationEstimate,
    RegenerationRequestCreate,
)
from app.services import idempotency, spend
from app.services.validation_only import usage, versions
from app.services.validation_only.errors import (
    EstimateChangedError,
    RegenerationNotAvailableError,
)
from app.services.validation_only.ports import (
    RegenerationHandoffRequest,
    RegenerationUnavailable,
    ValidationOnlyPorts,
)

REQUEST_ROUTE: Final = "POST /client-creatives/{id}/regeneration-requests"
PROVIDER: Final = "higgsfield"
_CENTS: Final = Decimal("0.01")


def estimate_max_usd(settings: Settings) -> Decimal:
    # Rounded up to the cent, so the amount shown never understates the cap.
    return settings.generation_max_cost_usd_per_image.quantize(_CENTS, rounding=ROUND_CEILING)


def estimate(settings: Settings, ports: ValidationOnlyPorts) -> RegenerationEstimate:
    available = ports.regeneration.available
    return RegenerationEstimate(
        provider=PROVIDER,
        estimate_max_usd=estimate_max_usd(settings),
        requires_confirmation=True,
        available=available,
        unavailable_reason=None if available else RegenerationNotAvailableError.default_message,
    )


async def estimate_for(
    db: AsyncSession,
    ctx: TenantContext,
    creative_id: UUID,
    settings: Settings,
    ports: ValidationOnlyPorts,
) -> RegenerationEstimate:
    """Raises NotFoundError when no such creative is visible to the caller."""
    await versions.load_creative(db, ctx, creative_id)
    return estimate(settings, ports)


async def request(
    db: AsyncSession,
    ctx: TenantContext,
    creative_id: UUID,
    expected_version: int,
    body: RegenerationRequestCreate,
    idempotency_key: str,
    ports: ValidationOnlyPorts,
    settings: Settings,
) -> tuple[RegenerationAccepted, bool]:
    """Hand a confirmed paid regeneration to the generation flow.

    Raises:
        NotFoundError: no such creative or media item visible to the caller.
        VersionConflictError: expected_version is not current (details.current_version).
        EstimateChangedError: the confirmed estimate is not the current one.
        RegenerationNotAvailableError: no handoff is wired; nothing was started.
        IdempotencyKeyReusedError: the key was used before with a different request.
    """
    current_estimate = estimate_max_usd(settings)
    if body.accepted_estimate_max_usd != current_estimate:
        raise EstimateChangedError(details={"estimate_max_usd": str(current_estimate)})
    if not ports.regeneration.available:
        raise RegenerationNotAvailableError()
    fingerprint = idempotency.request_hash(
        f"{ctx.principal.sub}|{creative_id}|{expected_version}", body
    )
    existing = await idempotency.claim(
        db, ctx.tenant_id, REQUEST_ROUTE, idempotency_key, fingerprint
    )
    if existing is not None:
        return await _replayed(db, ctx, creative_id, existing, expected_version, body), True

    creative = await versions.load_creative(db, ctx, creative_id, lock=True)
    if creative.current_version != expected_version:
        raise VersionConflictError(details={"current_version": creative.current_version})
    loaded = await versions.load_version(db, ctx, creative_id, expected_version)
    item = next((item for item in loaded.media if item.position == body.media_position), None)
    if item is None:
        raise NotFoundError("Media item not found.")
    try:
        handoff_id = await ports.regeneration.start(
            db,
            RegenerationHandoffRequest(
                tenant_id=ctx.tenant_id,
                creative_id=creative_id,
                version=expected_version,
                media_position=body.media_position,
                media=item.pin,
                prompt=body.prompt,
                accepted_estimate_max_usd=current_estimate,
                actor=ctx.principal.sub,
            ),
        )
    except RegenerationUnavailable as error:
        raise RegenerationNotAvailableError(str(error)) from error
    event = usage.record(
        db,
        ctx,
        UsageCategory.GENERATION,
        provider=PROVIDER,
        operation="regeneration_opt_in",
        creative_id=creative_id,
        reference_id=handoff_id,
        cost_usd_micros=spend.usd_micros(current_estimate),
    )
    await db.flush()
    await idempotency.complete(db, ctx.tenant_id, REQUEST_ROUTE, idempotency_key, event.id)
    await db.commit()
    return (
        RegenerationAccepted(
            creative_id=creative_id,
            creative_version=expected_version,
            handoff_ref=str(handoff_id),
            accepted_estimate_max_usd=current_estimate,
        ),
        False,
    )


async def _replayed(
    db: AsyncSession,
    ctx: TenantContext,
    creative_id: UUID,
    event_id: UUID,
    version: int,
    body: RegenerationRequestCreate,
) -> RegenerationAccepted:
    reference = await db.scalar(
        select(UsageEvent.reference_id).where(
            UsageEvent.tenant_id == ctx.tenant_id, UsageEvent.id == event_id
        )
    )
    if reference is None:
        raise NotFoundError("Regeneration request not found.")
    return RegenerationAccepted(
        creative_id=creative_id,
        creative_version=version,
        handoff_ref=str(reference),
        accepted_estimate_max_usd=body.accepted_estimate_max_usd,
    )
