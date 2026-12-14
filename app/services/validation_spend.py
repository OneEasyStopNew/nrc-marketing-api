"""The validation spend ledger: every paid call of a live validation job reserved, then settled.

Before a call, JobSpendLedger.reserve inserts a validation_spend row at the call's worst case in
its own short transaction, holding a transaction-scoped advisory lock per tenant while it sums
the tenant's last 24 hours and the job's earlier calls. Concurrent jobs of one tenant therefore
reserve one at a time, each seeing the others' committed reservations, and the sum of what the
rows count can't pass VALIDATION_DAILY_BUDGET_USD_PER_TENANT. A row counts its worst case until
the call is settled at what it was billed, or released to zero when nothing was.

Writes run in their own transaction, not the job's, so a reservation and a billed call stay
recorded when the job's step rolls back (a lost lease).
"""

import logging
from datetime import timedelta
from typing import Final
from uuid import UUID, uuid4

from sqlalchemy import func, or_, select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.session import bind_tenant
from app.models import ValidationSpend
from app.models.enums import ValidationSpendPurpose, ValidationSpendState
from app.services.providers.validation_cost import (
    Reservation,
    SpendEntry,
    ValidationBudgetReachedError,
    ValidationCostLimitError,
)

logger = logging.getLogger(__name__)

# The window of VALIDATION_DAILY_BUDGET_USD_PER_TENANT: rolling, like the generation credit
# ceiling's (GENERATION_DAILY_CREDIT_CEILING_PER_TENANT).
BUDGET_WINDOW: Final = timedelta(hours=24)
# Its own lock key, not the API's admission lock: a reservation never waits on a request.
_LOCK_PREFIX: Final = "validation-spend:"


class JobSpendLedger:
    """The SpendLedger of one live validation job (app.services.providers.validation_cost).

    cap_usd_micros: VALIDATION_MAX_COST_USD_PER_CHECK, for all of the job's calls together
    (earlier attempts included). budget_usd_micros: VALIDATION_DAILY_BUDGET_USD_PER_TENANT.
    """

    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        tenant_id: UUID,
        job_id: UUID,
        *,
        cap_usd_micros: int,
        budget_usd_micros: int,
    ) -> None:
        self._sessions = sessions
        self.tenant_id = tenant_id
        self.job_id = job_id
        self._cap = cap_usd_micros
        self._budget = budget_usd_micros

    def __repr__(self) -> str:
        return f"JobSpendLedger(tenant_id={self.tenant_id}, job_id={self.job_id})"

    async def reserve(
        self, purpose: ValidationSpendPurpose, model_id: str, estimate_usd_micros: int
    ) -> Reservation:
        """Reserve one call's worst case, or refuse it.

        Raises:
            ValidationCostLimitError: the job's calls with this one would pass the per-check cap.
            ValidationBudgetReachedError: the tenant's last 24 hours with this call would pass
                the daily budget.
            SQLAlchemyError: the reservation couldn't be written; the call isn't made.
        """
        async with self._sessions() as db:
            await bind_tenant(db, self.tenant_id)
            await db.execute(
                select(
                    func.pg_advisory_xact_lock(
                        func.hashtextextended(f"{_LOCK_PREFIX}{self.tenant_id}", 0)
                    )
                )
            )
            window, job = await _totals(db, self.tenant_id, self.job_id)
            if job + estimate_usd_micros > self._cap:
                self._refused("cap", purpose, model_id, estimate_usd_micros, job)
                raise ValidationCostLimitError(
                    f"The {purpose} call to {model_id} would take this check past the per-check "
                    "cost cap"
                )
            if window + estimate_usd_micros > self._budget:
                self._refused("budget", purpose, model_id, estimate_usd_micros, window)
                raise ValidationBudgetReachedError(
                    f"The {purpose} call to {model_id} would pass the daily validation budget"
                )
            reservation_id = uuid4()
            db.add(
                ValidationSpend(
                    id=reservation_id,
                    tenant_id=self.tenant_id,
                    job_id=self.job_id,
                    purpose=purpose,
                    model_id=model_id,
                    estimate_usd_micros=estimate_usd_micros,
                    cost_usd_micros=estimate_usd_micros,
                    usage_reported=False,
                    state=ValidationSpendState.RESERVED,
                )
            )
            await db.commit()
        logger.info(
            "validation spend reserved job=%s tenant=%s purpose=%s model=%s estimate_usd_micros=%s",
            self.job_id,
            self.tenant_id,
            purpose.value,
            model_id,
            estimate_usd_micros,
        )
        return Reservation(reservation_id, purpose, model_id, estimate_usd_micros)

    async def settle(self, reservation: Reservation, entry: SpendEntry) -> None:
        await self._finish(
            reservation,
            ValidationSpendState.SETTLED,
            model_id=entry.model_id,
            cost_usd_micros=entry.cost_usd_micros,
            usage_reported=entry.usage_reported,
            input_tokens=entry.input_tokens,
            output_tokens=entry.output_tokens,
            pages=entry.pages,
        )

    async def release(self, reservation: Reservation) -> None:
        await self._finish(reservation, ValidationSpendState.RELEASED, cost_usd_micros=0)

    async def _finish(
        self, reservation: Reservation, state: ValidationSpendState, **values: object
    ) -> None:
        # Once per reservation. A failed write is logged, not raised: the row stays reserved
        # at its worst case, which over-counts, and retrying the job would pay again.
        try:
            async with self._sessions() as db:
                await bind_tenant(db, self.tenant_id)
                await db.execute(
                    update(ValidationSpend)
                    .where(
                        ValidationSpend.tenant_id == self.tenant_id,
                        ValidationSpend.id == reservation.id,
                        ValidationSpend.state == ValidationSpendState.RESERVED,
                    )
                    .values(state=state, settled_at=func.now(), **values)
                    .execution_options(synchronize_session=False)
                )
                await db.commit()
        except SQLAlchemyError:
            logger.exception(
                "validation spend not %s job=%s tenant=%s reservation=%s",
                state.value,
                self.job_id,
                self.tenant_id,
                reservation.id,
            )
            return
        logger.info(
            "validation spend %s job=%s tenant=%s purpose=%s model=%s cost_usd_micros=%s",
            state.value,
            self.job_id,
            self.tenant_id,
            reservation.purpose.value,
            values.get("model_id", reservation.model_id),
            values["cost_usd_micros"],
        )

    def _refused(
        self,
        limit: str,
        purpose: ValidationSpendPurpose,
        model_id: str,
        estimate_usd_micros: int,
        counted_usd_micros: int,
    ) -> None:
        # Ids and amounts only: never the prompt.
        logger.warning(
            "validation call refused (%s) job=%s tenant=%s purpose=%s model=%s "
            "estimate_usd_micros=%s counted_usd_micros=%s",
            limit,
            self.job_id,
            self.tenant_id,
            purpose.value,
            model_id,
            estimate_usd_micros,
            counted_usd_micros,
        )


async def _totals(db: AsyncSession, tenant_id: UUID, job_id: UUID) -> tuple[int, int]:
    # What the tenant's rows of the last 24 hours count, and what the job's rows count (every
    # attempt, however old). Reserved rows count their worst case, released ones zero.
    cutoff = func.now() - BUDGET_WINDOW
    in_window = ValidationSpend.created_at >= cutoff
    of_job = ValidationSpend.job_id == job_id
    row = (
        await db.execute(
            select(
                func.coalesce(func.sum(ValidationSpend.cost_usd_micros).filter(in_window), 0).label(
                    "window"
                ),
                func.coalesce(func.sum(ValidationSpend.cost_usd_micros).filter(of_job), 0).label(
                    "job"
                ),
            ).where(ValidationSpend.tenant_id == tenant_id, or_(in_window, of_job))
        )
    ).one()
    return int(row.window), int(row.job)
