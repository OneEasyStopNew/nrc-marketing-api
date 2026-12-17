"""Validation-only entry (NRC-40): create from pasted text and NRC-3 uploads, read, replace.

No prompt, generation job, social account or publish permission is involved. Creating stores
version 1 only; the client then asks for a report. A manual replacement makes a new version,
invalidates what was said about older ones and validates the new content in the same request.
"""

from typing import Final
from uuid import UUID, uuid4

from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.access import TenantContext
from app.core.errors import VersionConflictError
from app.models import ClientCreative
from app.models.validation_only import CreativeOrigin, VersionChange, WorkflowMode
from app.schemas.validation_only import (
    ApprovalStatus,
    ClientCreativeCreate,
    ClientCreativeRead,
    ClientCreativeVersionRead,
    ManualReplacement,
)
from app.services import idempotency
from app.services.validation_only import post_formats, replays, reports, versions
from app.services.validation_only.errors import ContentNotAcceptedError
from app.services.validation_only.ports import ValidationOnlyPorts

CREATE_ROUTE: Final = "POST /client-creatives"
REPLACE_ROUTE: Final = "POST /client-creatives/{id}/versions"


async def create(
    db: AsyncSession, ctx: TenantContext, body: ClientCreativeCreate, idempotency_key: str
) -> tuple[ClientCreativeRead, bool]:
    """Store version 1. Returns the creative and whether this was a replay.

    A replay returns the response the first request committed, not the creative's current state.

    A study without an approved snapshot is accepted: its reports need review (missing study
    context) instead of failing here.

    Raises:
        NotFoundError: the study or an asset is unknown or not visible to the caller.
        IdempotencyKeyReusedError: the key was used before with a different body.
    """
    fingerprint = idempotency.request_hash(ctx.principal.sub, body)
    replay = await replays.claim(
        db, ctx, CREATE_ROUTE, idempotency_key, fingerprint, ClientCreativeRead
    )
    if replay is not None:
        return replay, True

    media = await versions.resolve_media(db, ctx, body.study_id, body.media_asset_ids)
    post_format = await post_formats.post_format_for_media(
        db, ctx, body.channel, body.post_format, media
    )
    snapshot_id = await versions.latest_snapshot_id(db, ctx, body.study_id)
    creative_id = uuid4()
    db.add(
        ClientCreative(
            id=creative_id,
            tenant_id=ctx.tenant_id,
            study_id=body.study_id,
            origin=CreativeOrigin.CLIENT_UPLOAD,
            workflow_mode=WorkflowMode.VALIDATION_ONLY,
            current_version=1,
            created_by=ctx.principal.sub,
        )
    )
    await db.flush()
    await versions.insert_version(
        db,
        ctx,
        creative_id,
        1,
        versions.VersionContent(
            caption=body.caption,
            media=media,
            language=body.language,
            channel=body.channel,
            post_format=post_format,
            study_snapshot_id=snapshot_id,
        ),
        change=VersionChange.INITIAL,
    )
    created = await get(db, ctx, creative_id)
    await replays.complete(db, ctx, CREATE_ROUTE, idempotency_key, creative_id, created)
    await db.commit()
    return created, False


async def get(db: AsyncSession, ctx: TenantContext, creative_id: UUID) -> ClientCreativeRead:
    """The creative and its current version's status.

    Only a report that checked exactly the stored content (hash and every media pin) counts.

    Raises:
        NotFoundError: no such creative visible to the caller.
    """
    creative = await versions.load_creative(db, ctx, creative_id)
    loaded = await versions.load_version(db, ctx, creative_id, creative.current_version)
    latest = await reports.matching_report(db, ctx, loaded)
    return ClientCreativeRead(
        id=creative.id,
        study_id=creative.study_id,
        origin=creative.origin,
        workflow_mode=creative.workflow_mode,
        version=creative.current_version,
        current=loaded.read(),
        content_status=reports.content_status(latest),
        approval_status=ApprovalStatus.NOT_REQUESTED,
        latest_report=None
        if latest is None
        else reports.summary_of(latest, creative.current_version),
        created_by=creative.created_by,
        created_at=creative.created_at,
        updated_at=creative.updated_at,
    )


async def get_version(
    db: AsyncSession, ctx: TenantContext, creative_id: UUID, version: int
) -> ClientCreativeVersionRead:
    # Any version, including the original after corrections. Raises NotFoundError.
    return (await versions.load_version(db, ctx, creative_id, version)).read()


async def replace_manually(
    db: AsyncSession,
    ctx: TenantContext,
    creative_id: UUID,
    expected_version: int,
    body: ManualReplacement,
    idempotency_key: str,
    ports: ValidationOnlyPorts,
) -> tuple[ClientCreativeRead, bool]:
    """A new version from a new caption and/or replacement uploads, validated at once.

    The earlier version and its bytes stay as they were; its reports are invalidated. A replay
    (same key and request) returns the version this request made, even after newer ones exist.

    Raises:
        NotFoundError: no such creative, or an asset unknown or not visible.
        VersionConflictError: expected_version is stale (details.current_version).
        IdempotencyKeyReusedError: the key was used before with a different request.
    """
    fingerprint = idempotency.request_hash(
        f"{ctx.principal.sub}|{creative_id}|{expected_version}", body
    )
    replay = await replays.claim(
        db, ctx, REPLACE_ROUTE, idempotency_key, fingerprint, ClientCreativeRead
    )
    if replay is not None:
        return replay, True

    creative = await versions.load_creative(db, ctx, creative_id)
    if creative.current_version != expected_version:
        raise VersionConflictError(details={"current_version": creative.current_version})
    base = await versions.load_version(db, ctx, creative_id, expected_version)
    media = base.media
    if body.media_asset_ids is not None:
        media = await versions.resolve_media(db, ctx, creative.study_id, body.media_asset_ids)
    caption = body.caption if "caption" in body.model_fields_set else base.row.caption
    if caption is None and not media:
        raise ContentNotAcceptedError("Keep a caption or at least one asset to validate.")
    # A new media set may be a video of another shape; with the media unchanged the format stays.
    post_format = base.row.post_format
    if body.media_asset_ids is not None:
        post_format = await post_formats.post_format_for_media(
            db, ctx, base.content.channel, post_format, media
        )
    versions.check_media_count(media, post_format)

    new_version = await versions.bump_version(db, ctx, creative_id, expected_version)
    content = base.content
    await versions.insert_version(
        db,
        ctx,
        creative_id,
        new_version,
        versions.VersionContent(
            caption=caption,
            media=media,
            language=content.language,
            channel=content.channel,
            post_format=post_format,
            # The study context the version was checked against stays pinned.
            study_snapshot_id=content.study_snapshot_id,
        ),
        change=VersionChange.MANUAL_REPLACEMENT,
        parent_version=expected_version,
    )
    await versions.supersede_older(db, ctx, creative_id, new_version, ports)
    await reports.validate_version(db, ctx, creative_id, new_version, ports)
    replaced = await get(db, ctx, creative_id)
    await replays.complete(db, ctx, REPLACE_ROUTE, idempotency_key, creative_id, replaced)
    await db.commit()
    return replaced, False
