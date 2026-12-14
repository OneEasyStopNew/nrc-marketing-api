# Outbox events for study and draft changes (NRC-2). Each is added in the same transaction as the
# change, so consumers hear of it exactly when it commits. Delivery is at least once: consumers
# dedupe on the ids in the payload. No job owns these rows (CHECK job_id_unless_domain_event).

from enum import StrEnum
from typing import Final
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.models import OutboxEvent

STUDY_CHANGED_EVENT: Final = "study.changed"
DRAFT_CHANGED_EVENT: Final = "draft.changed"
EVENT_VERSION: Final = 1


class StudyChange(StrEnum):
    CREATED = "created"
    # A new approved snapshot version; approvals and drafts of older ones keep their pin.
    NEW_VERSION = "new_version"


class DraftChange(StrEnum):
    CREATED = "created"
    EDITED = "edited"


def add_study_changed(
    db: AsyncSession,
    *,
    tenant_id: UUID,
    study_id: UUID,
    study_snapshot_id: UUID,
    snapshot_version: int,
    change: StudyChange,
) -> None:
    db.add(
        OutboxEvent(
            tenant_id=tenant_id,
            job_id=None,
            event_type=STUDY_CHANGED_EVENT,
            payload={
                "event_version": EVENT_VERSION,
                "tenant_id": str(tenant_id),
                "study_id": str(study_id),
                "study_snapshot_id": str(study_snapshot_id),
                "snapshot_version": snapshot_version,
                "change": change.value,
            },
            attempts=0,
        )
    )


def add_draft_changed(
    db: AsyncSession,
    *,
    tenant_id: UUID,
    creative_id: UUID,
    study_id: UUID,
    version: int,
    change: DraftChange,
) -> None:
    db.add(
        OutboxEvent(
            tenant_id=tenant_id,
            job_id=None,
            event_type=DRAFT_CHANGED_EVENT,
            payload={
                "event_version": EVENT_VERSION,
                "tenant_id": str(tenant_id),
                "creative_id": str(creative_id),
                "study_id": str(study_id),
                "version": version,
                "change": change.value,
            },
            attempts=0,
        )
    )
