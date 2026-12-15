"""The review draft of one creative version (GET /creatives/{id}/export, NRC-11).

Reads stored data only: no model call, no provider call, no job. The image link is signed for the
caller by assets.get_asset and is never stored or logged. Every stored check is exported with
its outcome and coverage gaps as it ended: export never implies approval.
"""

from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.access import TenantContext
from app.core.config import Settings
from app.core.errors import ExportNotReadyError
from app.models import ValidationRun
from app.models.enums import ValidationInputKind
from app.schemas.assets import ExportCheck, ExportManifest
from app.schemas.validations import CoverageGap, ValidationRunSummary
from app.services import assets, creatives, policies, validations
from app.services.storage import ObjectStorage
from app.services.validations import StoredResult


async def export_creative(
    db: AsyncSession,
    ctx: TenantContext,
    creative_id: UUID,
    version: int | None,
    storage: ObjectStorage,
    settings: Settings,
) -> ExportManifest:
    """Bundle a version (default: the current one), its image and its stored checks.

    Raises:
        NotFoundError: no such creative or version visible to the caller.
        ExportNotReadyError: the version has no image (generated or attached) yet.
        DependencyUnavailableError: image storage could not sign the download link.
    """
    creative = await creatives.get_creative(db, ctx, creative_id, version)
    if creative.asset_id is None:
        raise ExportNotReadyError()
    checks = await _checks(db, ctx, creative.validation_runs, creative.asset_id)
    # The bundle the checks ran under, not the one active today: a policy switch since then
    # must not relabel stored evidence.
    used = {check.policy_bundle_version for check in checks}
    latest = await validations.latest_summary(db, ctx, creative_id, creative.version)
    if latest is not None and creative.version != creative.current_version:
        # latest_summary treats the version it is given as the current one.
        latest = latest.model_copy(update={"is_current": False})
    policy = await policies.get_active_policy_summary(db, ctx.tenant_id)
    image = await assets.get_asset(db, ctx, creative.asset_id, storage, settings)
    return ExportManifest(
        status="DRAFT",
        creative_id=creative_id,
        creative_version=creative.version,
        caption=creative.caption,
        image=image,
        study_snapshot_version=creative.study_snapshot_version,
        policy_bundle_version=used.pop() if len(used) == 1 else None,
        active_policy_bundle_version=None if policy is None else policy.version,
        latest_validation=latest,
        exported_at=datetime.now(tz=UTC),
        image_text=creative.image_text,
        language=creative.language,
        channel=creative.channel,
        post_format=creative.post_format,
        checks=checks,
    )


async def _checks(
    db: AsyncSession, ctx: TenantContext, runs: list[ValidationRunSummary], image_id: UUID
) -> list[ExportCheck]:
    if not runs:
        return []
    # One query for the stored results of all runs (at most one per input kind).
    rows = await db.execute(
        select(ValidationRun.id, ValidationRun.result, ValidationRun.policy_bundle_version).where(
            ValidationRun.tenant_id == ctx.tenant_id,
            ValidationRun.id.in_([run.validation_run_id for run in runs]),
        )
    )
    stored = {run_id: (result, bundle) for run_id, result, bundle in rows.all()}
    return [
        ExportCheck(
            **run.model_dump(),
            coverage_gaps=_gaps(stored[run.validation_run_id][0]),
            policy_bundle_version=stored[run.validation_run_id][1],
            checked_exported_image=(
                run.asset_id == image_id if run.input_kind is ValidationInputKind.IMAGE else None
            ),
        )
        for run in runs
    ]


def _gaps(result: object) -> list[CoverageGap]:
    return StoredResult.model_validate(result).coverage_gaps
