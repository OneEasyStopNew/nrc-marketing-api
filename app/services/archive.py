"""Removing a file from the media library (archive, a soft delete) and restoring it (NRC-3).

Archiving hides a file from GET /media; new uses will refuse it (ASSET_ARCHIVED, see
require_usable, wired in by the first path that takes a library file); it never
deletes the bytes or the asset row, so records that point at the file (validations, finished
jobs, published posts) keep working. Each archive or restore adds an asset_archive_events row;
the latest row is the current state. Repeating either changes nothing.
"""

import logging
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.access import Role, TenantContext
from app.core.errors import (
    AssetArchivedError,
    AssetInUseError,
    NotFoundError,
    PermissionDeniedError,
)
from app.models import Asset, AssetArchiveEvent, Creative
from app.models.enums import ArchiveAction
from app.schemas.assets import ArchiveState
from app.services.assets import archived_states, visible_assets
from app.services.creatives import current_asset_id

logger = logging.getLogger(__name__)


async def _load_for_change(db: AsyncSession, ctx: TenantContext, asset_id: UUID) -> Asset:
    """The asset, if the caller may archive or restore it, locked against parallel changes.

    Raises:
        NotFoundError: another tenant's asset, one in a study the caller can't see, or none.
        PermissionDeniedError: a creator acting on someone else's file. Admins may act on any
            file in the studies they can access.
    """
    row = (await db.execute(visible_assets(ctx).where(Asset.id == asset_id))).one_or_none()
    if row is None:
        raise NotFoundError("Asset not found.")
    asset: Asset = row[0]
    # Capability media:archive is checked by the route; ownership is per file.
    if asset.created_by != ctx.principal.sub and Role.ADMIN not in ctx.roles:
        raise PermissionDeniedError("Only the person who added this file or an admin can do this.")
    # Serialises archive and restore of one asset until commit, so the state read below is the
    # one the new event follows.
    await db.execute(
        select(func.pg_advisory_xact_lock(func.hashtextextended(f"asset-archive:{asset.id}", 0)))
    )
    return asset


async def _current(db: AsyncSession, ctx: TenantContext, asset_id: UUID) -> ArchiveState:
    archived = (await archived_states(db, ctx.tenant_id, [asset_id])).get(asset_id)
    return ArchiveState(asset_id=asset_id, archived=archived)


async def blocking_uses(db: AsyncSession, asset: Asset) -> dict[str, list[str]]:
    """What stops archiving this file now, by kind; empty when nothing does.

    Today: drafts showing it as the current image of their current version (an older version's
    image is history). Approvals (NRC-12) and unsent dispatches (NRC-14) add their checks here
    when they exist. Historical records (past validations, finished jobs) never block.
    """
    if asset.creative_id is None:
        return {}
    creatives = (
        await db.scalars(
            select(Creative.id).where(
                Creative.tenant_id == asset.tenant_id,
                Creative.id == asset.creative_id,
                current_asset_id() == asset.id,
            )
        )
    ).all()
    return {"creatives": [str(creative_id) for creative_id in creatives]} if creatives else {}


async def archive_asset(
    db: AsyncSession, ctx: TenantContext, asset_id: UUID, reason: str | None
) -> ArchiveState:
    """Remove a file from the library. Commits.

    Raises:
        NotFoundError, PermissionDeniedError: see _load_for_change.
        AssetInUseError: a draft shows it as its current image (details.creatives).
    """
    asset = await _load_for_change(db, ctx, asset_id)
    current = await _current(db, ctx, asset.id)
    if current.archived is not None:
        await db.commit()
        return current
    uses = await blocking_uses(db, asset)
    if uses:
        raise AssetInUseError(details=uses)
    await _record(db, ctx, asset, ArchiveAction.ARCHIVED, reason)
    return await _current(db, ctx, asset.id)


async def restore_asset(db: AsyncSession, ctx: TenantContext, asset_id: UUID) -> ArchiveState:
    """Put an archived file back in the library. Commits.

    Raises:
        NotFoundError, PermissionDeniedError: see _load_for_change.
    """
    asset = await _load_for_change(db, ctx, asset_id)
    current = await _current(db, ctx, asset.id)
    if current.archived is None:
        await db.commit()
        return current
    await _record(db, ctx, asset, ArchiveAction.RESTORED, None)
    return await _current(db, ctx, asset.id)


async def _record(
    db: AsyncSession,
    ctx: TenantContext,
    asset: Asset,
    action: ArchiveAction,
    reason: str | None,
) -> None:
    db.add(
        AssetArchiveEvent(
            tenant_id=asset.tenant_id,
            asset_id=asset.id,
            action=action,
            actor=ctx.principal.sub,
            reason=reason,
        )
    )
    await db.commit()
    # Ids only: the reason is user text.
    logger.info("asset %s asset=%s tenant=%s", action.value, asset.id, asset.tenant_id)


async def require_usable(db: AsyncSession, tenant_id: UUID, asset_id: UUID) -> None:
    """Refuse an archived file for a new use: image validation, a draft attachment, approval,
    dispatch. Callers check visibility themselves; this only checks the archive.

    Raises:
        AssetArchivedError: the file was removed from the library.
    """
    if asset_id in await archived_states(db, tenant_id, [asset_id]):
        raise AssetArchivedError()
