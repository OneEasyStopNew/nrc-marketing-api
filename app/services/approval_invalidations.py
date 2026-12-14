"""Recording why approvals went stale (NRC-12). Idempotent: one row per approval and reason.

Kept apart from app.services.approvals so the creative edit can record its invalidation inside
its own transaction without importing the approval service (which imports creatives).
"""

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from itertools import batched
from typing import Final
from uuid import UUID

from sqlalchemy import func, literal, select
from sqlalchemy.dialects.postgresql import JSONB, insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Approval, ApprovalInvalidation
from app.models.enums import ApprovalDecision, CreativeKind, InvalidationSource, StaleReason


@dataclass(frozen=True, slots=True)
class StaleFinding:
    reason: StaleReason
    # JSON-safe evidence: what was approved and what is there now.
    details: Mapping[str, object] = field(default_factory=dict)


# Rows per INSERT: 5 bound parameters each stays far below asyncpg's 32767-parameter limit.
MAX_ROWS_PER_INSERT: Final = 1000


async def record(
    db: AsyncSession,
    tenant_id: UUID,
    approval_id: UUID,
    findings: Sequence[StaleFinding],
    source: InvalidationSource,
) -> int:
    """Insert one row per finding not recorded yet. Returns how many were new."""
    return await record_many(db, tenant_id, [(approval_id, findings)], source)


async def record_many(
    db: AsyncSession,
    tenant_id: UUID,
    found: Iterable[tuple[UUID, Sequence[StaleFinding]]],
    source: InvalidationSource,
) -> int:
    """Record the findings of many approvals with one INSERT per MAX_ROWS_PER_INSERT rows.

    Findings already recorded (same approval and reason) are skipped. Returns how many were new.
    """
    rows = [
        {
            "id": func.gen_random_uuid(),
            "tenant_id": tenant_id,
            "approval_id": approval_id,
            "reason": finding.reason,
            "details": dict(finding.details),
            "source": source,
        }
        for approval_id, findings in found
        for finding in findings
    ]
    inserted = 0
    for chunk in batched(rows, MAX_ROWS_PER_INSERT, strict=False):
        ids = await db.scalars(
            insert(ApprovalInvalidation)
            .values(list(chunk))
            .on_conflict_do_nothing(index_elements=["tenant_id", "approval_id", "reason"])
            .returning(ApprovalInvalidation.id)
        )
        inserted += len(ids.all())
    return inserted


async def record_content_change(
    db: AsyncSession,
    tenant_id: UUID,
    creative_id: UUID,
    new_version: int,
    *,
    kind: CreativeKind = CreativeKind.CREATIVE,
) -> None:
    """CONTENT_CHANGED for every approval of an older version, in the edit's own transaction.

    The edit's UPDATE of the creative row waits for an approval decision holding that row (FOR
    UPDATE), and this runs as a later statement, so it also sees an approval committed while the
    edit waited. kind says which creative creative_id names (validation-only: NRC-40).
    """
    client = kind is CreativeKind.CLIENT_CREATIVE
    owner = Approval.client_creative_id if client else Approval.creative_id
    version = Approval.client_creative_version if client else Approval.creative_version
    approvals = select(
        func.gen_random_uuid(),
        Approval.tenant_id,
        Approval.id,
        literal(StaleReason.CONTENT_CHANGED.value),
        func.jsonb_build_object("approved_version", version, "current_version", new_version).cast(
            JSONB
        ),
        literal(InvalidationSource.EDIT.value),
    ).where(
        Approval.tenant_id == tenant_id,
        owner == creative_id,
        Approval.decision == ApprovalDecision.APPROVE,
        version < new_version,
    )
    await db.execute(
        insert(ApprovalInvalidation)
        .from_select(["id", "tenant_id", "approval_id", "reason", "details", "source"], approvals)
        .on_conflict_do_nothing(index_elements=["tenant_id", "approval_id", "reason"])
    )


class ClientApprovalInvalidation:
    """The validation-only edit hook (NRC-40's ContentChangeHook): an edit's new version makes
    every approval of an older version stale (CONTENT_CHANGED), recorded in the edit's
    transaction as for generated creatives."""

    async def content_changed(
        self, db: AsyncSession, tenant_id: UUID, creative_id: UUID, new_version: int
    ) -> None:
        await record_content_change(
            db, tenant_id, creative_id, new_version, kind=CreativeKind.CLIENT_CREATIVE
        )
