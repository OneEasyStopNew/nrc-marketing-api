"""In-app billing alerts per tenant (NRC-43), opened and cleared by the usage reconciliation run.

At most one open alert per kind (the partial unique index uq_billing_alerts_open). Each run
evaluates every kind for the tenant: the condition holding opens the alert if none is open, the
condition gone clears the open one. An alert keeps the figure it opened with; the page reads the
live balance for current figures. Only the tenant's own jobs and recorded figures are read, never
the shared provider key's usage.
"""

import logging
from datetime import datetime, timedelta
from typing import Final
from uuid import UUID

from sqlalchemy import ColumnElement, func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.access import TenantContext
from app.core.config import Settings
from app.models import BillingAlert, Job, ProviderBalanceEntry
from app.models.enums import BillingAlertKind
from app.models.jobs import SpendState
from app.models.usage import BalanceEntryKind
from app.schemas.usage import BillingAlertList, BillingAlertRead
from app.services.analytics.common import usd_from_micros
from app.services.providers.base import INSUFFICIENT_BALANCE_CODE
from app.services.providers.pinned_models import PINNED_MODELS
from app.services.spend import usd_micros
from app.services.usage import BalanceFigures, is_stale, provider_name, snapshot_age_seconds

logger = logging.getLogger(__name__)

ALERTS_SHOWN: Final = 50
# The models the usage report can confirm image by image (app.services.usage_reconciliation).
FIXED_PRICE_MODELS: Final = tuple(m for m, p in PINNED_MODELS.items() if p.price_is_fixed)


def _billed_at() -> ColumnElement[datetime]:
    return func.coalesce(Job.completed_at, Job.updated_at)


async def _refused_since(
    db: AsyncSession, tenant_id: UUID, provider: str, since: datetime | None
) -> bool:
    # A generation the provider refused for lack of funds after the latest figure or top-up.
    conditions = [
        Job.tenant_id == tenant_id,
        Job.provider == provider,
        Job.failure_code == INSUFFICIENT_BALANCE_CODE,
    ]
    if since is not None:
        conditions.append(_billed_at() > since)
    return bool(await db.scalar(select(select(Job.id).where(*conditions).exists())))


async def _last_figure(db: AsyncSession, tenant_id: UUID, provider: str) -> datetime | None:
    # Recharging is recorded as a new console figure or a top-up: either clears the alert.
    return await db.scalar(
        select(func.max(ProviderBalanceEntry.as_of)).where(
            ProviderBalanceEntry.tenant_id == tenant_id,
            ProviderBalanceEntry.provider == provider,
            ProviderBalanceEntry.kind.in_((BalanceEntryKind.SNAPSHOT, BalanceEntryKind.TOP_UP)),
        )
    )


async def _unconfirmed(
    db: AsyncSession, tenant_id: UUID, provider: str, settings: Settings, now: datetime
) -> int:
    # A fixed-price model's job, old enough that the report should have confirmed it, and still
    # inside the window the reconciliation reads. Token-priced models (at the reserve or at a
    # quote) stay estimated whenever several images share an hour, which is normal, so they
    # never alert; the balance labels them instead.
    return int(
        await db.scalar(
            select(func.count()).where(
                Job.tenant_id == tenant_id,
                Job.provider == provider,
                Job.model.in_(FIXED_PRICE_MODELS),
                Job.provider_spend_state == SpendState.COMMITTED,
                Job.provider_cost_actual_usd_micros.is_(None),
                _billed_at() < now - timedelta(hours=settings.usage_unconfirmed_alert_hours),
                _billed_at() >= now - timedelta(hours=settings.usage_reconcile_lookback_hours),
            )
        )
        or 0
    )


async def _set(
    db: AsyncSession,
    tenant_id: UUID,
    provider: str,
    kind: BillingAlertKind,
    now: datetime,
    *,
    holds: bool,
    amount_usd_micros: int | None = None,
    count: int | None = None,
) -> None:
    if holds:
        await db.execute(
            insert(BillingAlert)
            .values(
                tenant_id=tenant_id,
                provider=provider,
                kind=kind,
                opened_at=now,
                amount_usd_micros=amount_usd_micros,
                count=count,
            )
            .on_conflict_do_nothing(
                index_elements=["tenant_id", "provider", "kind"],
                index_where=BillingAlert.cleared_at.is_(None),
            )
        )
        return
    await db.execute(
        update(BillingAlert)
        .where(
            BillingAlert.tenant_id == tenant_id,
            BillingAlert.provider == provider,
            BillingAlert.kind == kind,
            BillingAlert.cleared_at.is_(None),
        )
        .values(cleared_at=now)
        .execution_options(synchronize_session=False)
    )


async def evaluate(
    db: AsyncSession,
    tenant_id: UUID,
    provider: str,
    figures: BalanceFigures,
    settings: Settings,
    now: datetime,
) -> None:
    """Open or clear each alert kind for one tenant, in the caller's transaction."""
    snapshot = figures.snapshot
    spendable = None if figures.amount is None else max(0, figures.amount) - figures.reserved
    low = spendable is not None and spendable <= usd_micros(settings.usage_low_balance_usd)
    await _set(
        db,
        tenant_id,
        provider,
        BillingAlertKind.LOW_BALANCE,
        now,
        holds=low,
        amount_usd_micros=None if spendable is None else max(0, spendable),
    )
    stale = snapshot is not None and is_stale(
        snapshot_age_seconds(snapshot.as_of, now), settings.usage_snapshot_max_age_hours
    )
    await _set(db, tenant_id, provider, BillingAlertKind.STALE_SNAPSHOT, now, holds=stale)
    refused = await _refused_since(
        db, tenant_id, provider, await _last_figure(db, tenant_id, provider)
    )
    await _set(db, tenant_id, provider, BillingAlertKind.RECHARGE_NEEDED, now, holds=refused)
    # On a shared key nothing is ever confirmed (usage_reconciliation.match): an alert would
    # never clear, so it stays off there and any open one clears.
    unconfirmed = (
        await _unconfirmed(db, tenant_id, provider, settings, now)
        if settings.usage_reconcile_dedicated_key
        else 0
    )
    await _set(
        db,
        tenant_id,
        provider,
        BillingAlertKind.UNCONFIRMED_USAGE,
        now,
        holds=unconfirmed > 0,
        count=unconfirmed,
    )


def _read(alert: BillingAlert) -> BillingAlertRead:
    return BillingAlertRead(
        id=alert.id,
        kind=alert.kind,
        opened_at=alert.opened_at,
        cleared_at=alert.cleared_at,
        amount=None
        if alert.amount_usd_micros is None
        else usd_from_micros(alert.amount_usd_micros),
        count=alert.count,
    )


async def list_alerts(db: AsyncSession, ctx: TenantContext, settings: Settings) -> BillingAlertList:
    # Open alerts first, then the most recently cleared, newest first.
    rows = (
        await db.execute(
            select(BillingAlert)
            .where(
                BillingAlert.tenant_id == ctx.tenant_id,
                BillingAlert.provider == provider_name(settings),
            )
            .order_by(
                BillingAlert.cleared_at.desc().nulls_first(),
                BillingAlert.opened_at.desc(),
                BillingAlert.id.desc(),
            )
            .limit(ALERTS_SHOWN)
        )
    ).scalars()
    return BillingAlertList(items=[_read(row) for row in rows])
