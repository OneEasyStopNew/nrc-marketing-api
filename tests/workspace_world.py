"""Rows for the workspace search tests, written straight to the tables as the owner.

Creatives, versions, validation runs, open validation jobs, generated images and decisions are
inserted as the API and the workers store them, so each test sets up exactly the states it reads
without running the workers. Everything is synthetic.
"""

import hashlib
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import (
    Approval,
    Asset,
    Creative,
    CreativeVersion,
    Job,
    StudySnapshot,
    ValidationRun,
)
from app.models.enums import (
    ApprovalDecision,
    Channel,
    ExecutionState,
    Language,
    Outcome,
    PostFormat,
    ValidationInputKind,
)
from app.services.validations import IMAGE_JOB_KIND, JOB_KIND_BY_INPUT
from tests.conftest import SeededTenant

API = "/v1/marketing"
BASE_TIME = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)


async def snapshot_of(db: AsyncSession, study_id: UUID) -> tuple[UUID, int]:
    row = (
        await db.execute(
            select(StudySnapshot.id, StudySnapshot.version)
            .where(StudySnapshot.study_id == study_id)
            .order_by(StudySnapshot.version.desc())
            .limit(1)
        )
    ).one()
    return row.id, row.version


async def add_draft(
    db: AsyncSession,
    tenant: SeededTenant,
    *,
    prompt: str = "Invite adults with high blood pressure to learn about a research study.",
    caption: str | None = None,
    created_by: str = "creator-a",
    study_id: UUID | None = None,
    post_format: PostFormat = PostFormat.STORY_IMAGE,
    versions: int = 1,
    created_at: datetime = BASE_TIME,
    updated_at: datetime | None = None,
    version_authors: Sequence[str] = (),
) -> UUID:
    """A draft at `versions` versions; version n is written by version_authors[n-2] (default the
    creator) and saved n hours after created_at."""
    study = tenant.study_id if study_id is None else study_id
    snapshot_id, _ = await snapshot_of(db, study)
    creative_id = uuid4()
    db.add(
        Creative(
            id=creative_id,
            tenant_id=tenant.tenant_id,
            study_id=study,
            original_prompt=prompt,
            current_version=versions,
            created_by=created_by,
            created_at=created_at,
            updated_at=updated_at or created_at + timedelta(hours=versions - 1),
        )
    )
    await db.flush()
    for version in range(1, versions + 1):
        later = version - 2
        author = version_authors[later] if 0 <= later < len(version_authors) else created_by
        db.add(
            CreativeVersion(
                tenant_id=tenant.tenant_id,
                creative_id=creative_id,
                version=version,
                prompt=prompt if version == 1 else f"{prompt} (edit {version})",
                caption=caption,
                study_snapshot_id=snapshot_id,
                language=Language.EN,
                channel=Channel.FACEBOOK,
                post_format=post_format,
                created_by=author,
                created_at=created_at + timedelta(hours=version - 1),
            )
        )
    await db.flush()
    return creative_id


async def add_run(
    db: AsyncSession,
    tenant: SeededTenant,
    creative_id: UUID,
    *,
    version: int = 1,
    kind: ValidationInputKind = ValidationInputKind.BRIEF,
    outcome: Outcome = Outcome.PASS,
    policy_bundle_id: UUID | None = None,
    policy_version: int = 1,
    findings: int = 0,
    created_at: datetime | None = None,
) -> UUID:
    bundle_id = policy_bundle_id or tenant.policy_bundle_id
    assert bundle_id is not None, "runs need a policy bundle"
    run_id = uuid4()
    finding = {
        "rule_id": "REC-02",
        "rule_version": 1,
        "severity": "major",
        "explanation": "[SYNTHETIC] Overstated benefit.",
        "needs_human_decision": True,
    }
    db.add(
        ValidationRun(
            id=run_id,
            tenant_id=tenant.tenant_id,
            creative_id=creative_id,
            creative_version=version,
            input_kind=kind,
            state=ExecutionState.SUCCEEDED,
            outcome=outcome,
            input_hash=hashlib.sha256(run_id.bytes).hexdigest(),
            policy_bundle_id=bundle_id,
            policy_bundle_version=policy_version,
            study_snapshot_version=1,
            result={"gates": [], "rule_results": [], "findings": [finding] * findings},
            created_by="creator-a",
            evaluated_at=created_at or BASE_TIME,
            created_at=created_at or BASE_TIME + timedelta(minutes=5),
        )
    )
    await db.flush()
    return run_id


async def add_open_job(
    db: AsyncSession,
    tenant: SeededTenant,
    creative_id: UUID,
    *,
    version: int = 1,
    kind: ValidationInputKind = ValidationInputKind.BRIEF,
) -> None:
    db.add(
        Job(
            tenant_id=tenant.tenant_id,
            kind=IMAGE_JOB_KIND if kind is ValidationInputKind.IMAGE else JOB_KIND_BY_INPUT[kind],
            creative_id=creative_id,
            creative_version=version,
            study_snapshot_id=tenant.snapshot_id,
            study_snapshot_version=1,
            state=ExecutionState.QUEUED,
            max_attempts=3,
            deadline_at=BASE_TIME + timedelta(days=30),
            created_by="creator-a",
        )
    )
    await db.flush()


async def add_image(
    db: AsyncSession,
    tenant: SeededTenant,
    creative_id: UUID,
    *,
    version: int = 1,
    generated_by: str = "creator-a",
    created_at: datetime = BASE_TIME,
) -> UUID:
    job = Job(
        tenant_id=tenant.tenant_id,
        kind="image_generation",
        creative_id=creative_id,
        creative_version=version,
        study_snapshot_id=tenant.snapshot_id,
        study_snapshot_version=1,
        state=ExecutionState.SUCCEEDED,
        max_attempts=1,
        deadline_at=created_at + timedelta(minutes=10),
        created_by=generated_by,
    )
    db.add(job)
    await db.flush()
    asset = Asset(
        tenant_id=tenant.tenant_id,
        creative_id=creative_id,
        creative_version=version,
        job_id=job.id,
        origin="generated",
        bucket="synthetic-test",
        s3_key=f"synthetic/{uuid4()}.png",
        s3_version_id=uuid4().hex,
        mime_type="image/png",
        width_px=1080,
        height_px=1920,
        size_bytes=2048,
        checksum_sha256=hashlib.sha256(uuid4().bytes).hexdigest(),
        created_by=generated_by,
        created_at=created_at,
    )
    db.add(asset)
    await db.flush()
    return asset.id


def manifest(
    tenant: SeededTenant,
    creative_id: UUID,
    version: int,
    *,
    policy_bundle_id: UUID | None = None,
    policy_version: int = 1,
    runs: Sequence[tuple[UUID, ValidationInputKind]] = (),
    asset_id: UUID | None = None,
) -> dict[str, Any]:
    # The parts of approval-manifest-v1 the search reads (policy, study, image, runs) as the gate
    # records them; the rest is filler.
    bundle_id = policy_bundle_id or tenant.policy_bundle_id
    return {
        "manifest_schema": "approval-manifest-v1",
        "creative": {"creative_id": str(creative_id), "version": version, "authors": []},
        "content": {"prompt": "synthetic", "caption": None, "language": "en", "script": None},
        "placement": {
            "channel": "facebook",
            "post_format": "story_image",
            "channel_account_id": None,
            "audience": None,
            "site": None,
            "destination_url": None,
        },
        "asset": None if asset_id is None else {"asset_id": str(asset_id)},
        "study": {
            "study_id": str(tenant.study_id),
            "snapshot_id": str(tenant.snapshot_id),
            "snapshot_version": 1,
        },
        "policy": {"policy_bundle_id": str(bundle_id), "version": policy_version},
        "validation_runs": [
            {"input_kind": kind.value, "validation_run_id": str(run_id)} for run_id, kind in runs
        ],
        "media_authorizations": [],
    }


async def add_decision(
    db: AsyncSession,
    tenant: SeededTenant,
    creative_id: UUID,
    *,
    version: int = 1,
    sequence: int = 1,
    decision: ApprovalDecision = ApprovalDecision.APPROVE,
    approver: str = "reviewer-a",
    reason: str | None = None,
    created_at: datetime | None = None,
    expires_at: datetime | None = None,
    policy_version: int = 1,
) -> UUID:
    """A decision on what the version holds now: its stored runs and newest image, as the
    approval manifest records them."""
    decided_at = created_at or datetime.now(UTC) - timedelta(hours=1)
    # The gate records only the kinds an approval needs, never image_text.
    runs = [
        (run_id, kind)
        for run_id, kind in await db.execute(
            select(ValidationRun.id, ValidationRun.input_kind).where(
                ValidationRun.creative_id == creative_id,
                ValidationRun.creative_version == version,
                ValidationRun.state == ExecutionState.SUCCEEDED,
                ValidationRun.input_kind != ValidationInputKind.IMAGE_TEXT,
            )
        )
    ]
    asset_id = await db.scalar(
        select(Asset.id)
        .where(Asset.creative_id == creative_id, Asset.creative_version == version)
        .order_by(Asset.created_at.desc(), Asset.id.desc())
        .limit(1)
    )
    approving = decision is ApprovalDecision.APPROVE
    approval_id = uuid4()
    db.add(
        Approval(
            id=approval_id,
            tenant_id=tenant.tenant_id,
            creative_id=creative_id,
            creative_version=version,
            sequence=sequence,
            decision=decision,
            manifest=manifest(
                tenant,
                creative_id,
                version,
                policy_version=policy_version,
                runs=runs,
                asset_id=asset_id,
            ),
            manifest_schema="approval-manifest-v1",
            manifest_sha256="0" * 64,
            approver_sub=approver,
            approver_roles=["reviewer"],
            reason=reason,
            adjudications=[],
            permission_policy={},
            expires_at=(expires_at or decided_at + timedelta(days=30)) if approving else None,
            created_at=decided_at,
        )
    )
    await db.flush()
    return approval_id
