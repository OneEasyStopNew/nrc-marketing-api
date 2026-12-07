"""Per-study transaction locks between study changes and the approval gates (NRC-12).

A study is closed or changed by inserting a new snapshot (owner scripts: seed, and NRC-2's study
import). An approval or a dispatch reads the latest snapshot and acts on it in one transaction;
without a lock, a closure committed in between would go unnoticed until the next check.

The API role may only read studies and snapshots, and row locks (FOR SHARE) need UPDATE rights,
so the lock is a transaction-scoped advisory lock on the study id instead:

- the approval decision and the dispatch guard take it shared (they don't block each other);
- whatever inserts a study snapshot must call lock_study_for_change first, in the same
  transaction. It then waits for approvals and dispatches in flight, and they wait for it.
"""

from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.functions import Function


def _key(study_id: UUID) -> Function[int]:
    return func.hashtextextended(f"study:{study_id}", 0)


async def share_study_lock(db: AsyncSession, study_id: UUID) -> None:
    # Held until the caller's transaction ends.
    await db.execute(select(func.pg_advisory_xact_lock_shared(_key(study_id))))


async def lock_study_for_change(db: AsyncSession, study_id: UUID) -> None:
    """Call before inserting a snapshot of this study (closure, new facts), in that transaction.

    Waits for approval decisions and dispatches that hold the shared lock, and holds them off
    until the snapshot is committed or rolled back.
    """
    await db.execute(select(func.pg_advisory_xact_lock(_key(study_id))))
