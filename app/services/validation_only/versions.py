"""Immutable versions of validation-only creatives: media checks, hashing, loading, invalidation.

Every change is a new version row with its own media rows; nothing is updated in place. The
header's current_version moves only through a guarded UPDATE (optimistic concurrency).
"""

import hashlib
import json
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Final
from uuid import UUID, uuid4

from sqlalchemy import ColumnElement, and_, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.access import TenantContext
from app.core.errors import NotFoundError, VersionConflictError
from app.models import (
    Asset,
    ClientCreative,
    ClientCreativeMedia,
    ClientCreativeVersion,
    CorrectionProposal,
    PolicyBundle,
    StudySnapshot,
    ValidationReport,
)
from app.models.enums import BundleLifecycleState, Channel, Language, PostFormat
from app.models.validation_only import (
    CreativeOrigin,
    MediaKind,
    ProposalStatus,
    VersionChange,
    WorkflowMode,
)
from app.schemas.assets import AssetOrigin
from app.schemas.policies import PolicyBundleRead, PolicyRule
from app.schemas.tenancy import StudyFacts
from app.schemas.validation_only import (
    MAX_MEDIA_BY_FORMAT,
    ClientCreativeVersionRead,
    ClientMediaRead,
)
from app.services import policies
from app.services.validation_only.errors import ContentNotAcceptedError
from app.services.validation_only.ports import MediaInput, ValidationOnlyPorts, ValidationSubject

CONTENT_CHANGED: Final = "CONTENT_CHANGED: version {version} replaced it."


@dataclass(frozen=True, slots=True)
class VersionContent:
    """What a new version holds; the hash is computed from exactly this."""

    caption: str | None
    media: tuple[MediaInput, ...]
    language: Language
    channel: Channel
    post_format: PostFormat
    study_snapshot_id: UUID | None


def visible_to(ctx: TenantContext) -> tuple[ColumnElement[bool], ...]:
    # RLS already hides other tenants; the study filter hides studies the caller can't use.
    return (ClientCreative.tenant_id == ctx.tenant_id, ClientCreative.study_id.in_(ctx.study_ids))


def content_sha256(content: VersionContent) -> str:
    # Each media item counts by its whole pin, not its bytes alone: the same bytes in another
    # upload or another object version give another hash. A missing version is JSON null.
    canonical = json.dumps(
        {
            "caption": content.caption,
            "media": [
                [
                    item.position,
                    item.kind.value,
                    str(item.asset_id),
                    item.s3_version_id,
                    item.checksum_sha256,
                ]
                for item in content.media
            ],
            "language": content.language.value,
            "channel": content.channel.value,
            "post_format": content.post_format.value,
            "study_snapshot_id": None
            if content.study_snapshot_id is None
            else str(content.study_snapshot_id),
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )
    return hashlib.sha256(canonical.encode()).hexdigest()


def check_media_count(media: Sequence[MediaInput], post_format: PostFormat) -> None:
    """Raises ContentNotAcceptedError when the format takes fewer media items."""
    limit = MAX_MEDIA_BY_FORMAT[post_format]
    if len(media) > limit:
        raise ContentNotAcceptedError(
            f"post_format {post_format.value!r} takes at most {limit} media item.",
            details={"field": "media_asset_ids", "max_items": limit},
        )


def media_kind(mime_type: str) -> MediaKind:
    return MediaKind.VIDEO if mime_type.startswith("video/") else MediaKind.IMAGE


async def resolve_media(
    db: AsyncSession, ctx: TenantContext, study_id: UUID, asset_ids: Sequence[UUID]
) -> tuple[MediaInput, ...]:
    """The uploads, in the order given, each pinned to its stored object version and checksum.

    Only READY uploads of the same study qualify (an uploaded asset exists only once its upload
    passed inspection). The version and checksum come from the immutable asset row, which the
    media worker copied from the version it inspected.

    Raises:
        NotFoundError: an asset is unknown, not an upload, of another study or not visible.
    """
    if study_id not in ctx.study_ids:
        raise NotFoundError("Study not found.")
    if not asset_ids:
        return ()
    rows = (
        await db.execute(
            select(Asset.id, Asset.mime_type, Asset.checksum_sha256, Asset.s3_version_id).where(
                Asset.tenant_id == ctx.tenant_id,
                Asset.id.in_(asset_ids),
                Asset.origin == AssetOrigin.UPLOADED,
                Asset.study_id == study_id,
            )
        )
    ).all()
    found = {row.id: row for row in rows}
    media: list[MediaInput] = []
    for position, asset_id in enumerate(asset_ids):
        row = found.get(asset_id)
        if row is None:
            raise NotFoundError("Asset not found.", details={"asset_id": str(asset_id)})
        media.append(
            MediaInput(
                position=position,
                asset_id=asset_id,
                kind=media_kind(row.mime_type),
                mime_type=row.mime_type,
                checksum_sha256=row.checksum_sha256,
                s3_version_id=row.s3_version_id,
            )
        )
    return tuple(media)


async def latest_snapshot_id(db: AsyncSession, ctx: TenantContext, study_id: UUID) -> UUID | None:
    # None is allowed here (unlike generation): the report then needs review.
    snapshot_id: UUID | None = await db.scalar(
        select(StudySnapshot.id)
        .where(StudySnapshot.tenant_id == ctx.tenant_id, StudySnapshot.study_id == study_id)
        .order_by(StudySnapshot.version.desc())
        .limit(1)
    )
    return snapshot_id


async def insert_version(
    db: AsyncSession,
    ctx: TenantContext,
    creative_id: UUID,
    version: int,
    content: VersionContent,
    *,
    change: VersionChange,
    parent_version: int | None = None,
    correction_proposal_id: UUID | None = None,
) -> ClientCreativeVersion:
    row = ClientCreativeVersion(
        id=uuid4(),
        tenant_id=ctx.tenant_id,
        creative_id=creative_id,
        version=version,
        origin=CreativeOrigin.CLIENT_UPLOAD,
        workflow_mode=WorkflowMode.VALIDATION_ONLY,
        change=change,
        parent_version=parent_version,
        correction_proposal_id=correction_proposal_id,
        caption=content.caption,
        language=content.language,
        channel=content.channel,
        post_format=content.post_format,
        study_snapshot_id=content.study_snapshot_id,
        content_sha256=content_sha256(content),
        created_by=ctx.principal.sub,
    )
    db.add(row)
    # No ORM relationships: the version must exist before its media reference it.
    await db.flush()
    db.add_all(
        ClientCreativeMedia(
            tenant_id=ctx.tenant_id,
            version_id=row.id,
            position=item.position,
            asset_id=item.asset_id,
            kind=item.kind,
            s3_version_id=item.s3_version_id,
            checksum_sha256=item.checksum_sha256,
        )
        for item in content.media
    )
    await db.flush()
    return row


async def load_creative(
    db: AsyncSession, ctx: TenantContext, creative_id: UUID, *, lock: bool = False
) -> ClientCreative:
    """The header. lock=True takes FOR SHARE, so no version bump commits under the caller.

    Raises:
        NotFoundError: no such creative visible to the caller.
    """
    # populate_existing: current_version moves through Core UPDATEs, so never trust the
    # identity map's copy.
    query = (
        select(ClientCreative)
        .where(*visible_to(ctx), ClientCreative.id == creative_id)
        .execution_options(populate_existing=True)
    )
    if lock:
        query = query.with_for_update(read=True)
    creative = await db.scalar(query)
    if creative is None:
        raise NotFoundError("Creative not found.")
    return creative


async def bump_version(
    db: AsyncSession, ctx: TenantContext, creative_id: UUID, expected: int
) -> int:
    """Move current_version from expected to expected + 1; the row lock serialises changes.

    Raises:
        NotFoundError: no such creative visible to the caller.
        VersionConflictError: someone made a newer version first (details.current_version).
    """
    new_version = await db.scalar(
        update(ClientCreative)
        .where(
            *visible_to(ctx),
            ClientCreative.id == creative_id,
            ClientCreative.current_version == expected,
        )
        .values(current_version=ClientCreative.current_version + 1, updated_at=func.now())
        .returning(ClientCreative.current_version)
        .execution_options(synchronize_session=False)
    )
    if new_version is not None:
        return int(new_version)
    current = await db.scalar(
        select(ClientCreative.current_version).where(
            *visible_to(ctx), ClientCreative.id == creative_id
        )
    )
    if current is None:
        raise NotFoundError("Creative not found.")
    raise VersionConflictError(details={"current_version": current})


def media_reads(media: Sequence[MediaInput]) -> list[ClientMediaRead]:
    # The pins as the API shows them (and as a report stores what it checked).
    return [
        ClientMediaRead(
            position=item.position,
            asset_id=item.asset_id,
            kind=item.kind,
            storage_version_id=item.s3_version_id,
            checksum_sha256=item.checksum_sha256,
        )
        for item in media
    ]


@dataclass(frozen=True, slots=True)
class LoadedVersion:
    row: ClientCreativeVersion
    media: tuple[MediaInput, ...]
    snapshot_version: int | None
    facts: StudyFacts | None
    study_id: UUID

    @property
    def content(self) -> VersionContent:
        return VersionContent(
            caption=self.row.caption,
            media=self.media,
            language=self.row.language,
            channel=self.row.channel,
            post_format=self.row.post_format,
            study_snapshot_id=self.row.study_snapshot_id,
        )

    def read(self) -> ClientCreativeVersionRead:
        row = self.row
        return ClientCreativeVersionRead(
            creative_id=row.creative_id,
            version=row.version,
            origin=row.origin,
            workflow_mode=row.workflow_mode,
            change=row.change,
            parent_version=row.parent_version,
            correction_proposal_id=row.correction_proposal_id,
            caption=row.caption,
            media=media_reads(self.media),
            language=row.language,
            channel=row.channel,
            post_format=row.post_format,
            study_snapshot_version=self.snapshot_version,
            content_sha256=row.content_sha256,
            created_by=row.created_by,
            created_at=row.created_at,
        )


async def load_version(
    db: AsyncSession, ctx: TenantContext, creative_id: UUID, version: int
) -> LoadedVersion:
    """One version with its media (in order) and its study snapshot, in two queries.

    Raises:
        NotFoundError: no such version visible to the caller.
    """
    row = (
        await db.execute(
            select(
                ClientCreativeVersion,
                ClientCreative.study_id,
                StudySnapshot.version.label("snapshot_version"),
                StudySnapshot.facts,
            )
            .join(
                ClientCreative,
                and_(
                    ClientCreative.tenant_id == ClientCreativeVersion.tenant_id,
                    ClientCreative.id == ClientCreativeVersion.creative_id,
                ),
            )
            .outerjoin(
                StudySnapshot,
                and_(
                    StudySnapshot.tenant_id == ClientCreativeVersion.tenant_id,
                    StudySnapshot.id == ClientCreativeVersion.study_snapshot_id,
                ),
            )
            .where(
                *visible_to(ctx),
                ClientCreativeVersion.creative_id == creative_id,
                ClientCreativeVersion.version == version,
            )
        )
    ).one_or_none()
    if row is None:
        raise NotFoundError("Creative version not found.")
    media_rows = (
        await db.execute(
            select(ClientCreativeMedia, Asset.mime_type)
            .join(
                Asset,
                and_(
                    Asset.tenant_id == ClientCreativeMedia.tenant_id,
                    Asset.id == ClientCreativeMedia.asset_id,
                ),
            )
            .where(
                ClientCreativeMedia.tenant_id == ctx.tenant_id,
                ClientCreativeMedia.version_id == row.ClientCreativeVersion.id,
            )
            .order_by(ClientCreativeMedia.position)
        )
    ).all()
    media = tuple(
        MediaInput(
            position=item.position,
            asset_id=item.asset_id,
            kind=item.kind,
            mime_type=mime_type,
            checksum_sha256=item.checksum_sha256,
            s3_version_id=item.s3_version_id,
        )
        for item, mime_type in media_rows
    )
    return LoadedVersion(
        row=row.ClientCreativeVersion,
        media=media,
        snapshot_version=row.snapshot_version,
        facts=None if row.facts is None else StudyFacts.model_validate(row.facts),
        study_id=row.study_id,
    )


def same_inputs(
    loaded: LoadedVersion, content_hash: str, pinned: Sequence[ClientMediaRead]
) -> bool:
    """Whether a version still holds exactly what a report checked.

    The hash is recomputed from the stored rows (not read from the version row), and every
    media pin (position, kind, asset id, storage version, checksum) must be equal. A missing
    storage version never equals a present one.
    """
    if content_sha256(loaded.content) != content_hash:
        return False
    return media_reads(loaded.media) == list(pinned)


async def active_policy(db: AsyncSession, ctx: TenantContext) -> PolicyBundleRead | None:
    try:
        return await policies.get_active_policy(db, ctx)
    except NotFoundError:
        return None


async def pinned_policy(
    db: AsyncSession, ctx: TenantContext, bundle_id: UUID | None
) -> PolicyBundleRead | None:
    # The bundle a report started with, so a refresh judges by the same rules. None when it is
    # gone or no longer active: the components then report missing rules.
    if bundle_id is None:
        return None
    bundle = await db.scalar(
        select(PolicyBundle).where(
            PolicyBundle.tenant_id == ctx.tenant_id,
            PolicyBundle.id == bundle_id,
            PolicyBundle.lifecycle_state == BundleLifecycleState.ACTIVE,
        )
    )
    if bundle is None:
        return None
    return PolicyBundleRead(
        policy_bundle_id=bundle.id,
        version=bundle.version,
        name=bundle.name,
        source_ref=bundle.source_ref,
        is_synthetic=bundle.is_synthetic,
        approved_by=bundle.approved_by,
        approved_at=bundle.approved_at,
        rules=[PolicyRule.model_validate(rule) for rule in bundle.rules],
    )


def subject_of(
    ctx: TenantContext, loaded: LoadedVersion, policy: PolicyBundleRead | None
) -> ValidationSubject:
    row = loaded.row
    return ValidationSubject(
        tenant_id=ctx.tenant_id,
        creative_id=row.creative_id,
        version=row.version,
        content_sha256=row.content_sha256,
        actor=ctx.principal.sub,
        language=row.language,
        channel=row.channel,
        post_format=row.post_format,
        caption=row.caption,
        media=loaded.media,
        study_id=loaded.study_id,
        study_snapshot_id=row.study_snapshot_id,
        study_snapshot_version=loaded.snapshot_version,
        study_facts=loaded.facts,
        policy=policy,
    )


async def supersede_older(
    db: AsyncSession,
    ctx: TenantContext,
    creative_id: UUID,
    new_version: int,
    ports: ValidationOnlyPorts,
    *,
    keep_proposal_id: UUID | None = None,
) -> None:
    """In the change's transaction: older reports are invalidated, open proposals for older
    versions superseded, and the change hooks (NRC-12 approvals, once wired) told."""
    await db.execute(
        update(ValidationReport)
        .where(
            ValidationReport.tenant_id == ctx.tenant_id,
            ValidationReport.creative_id == creative_id,
            ValidationReport.creative_version < new_version,
            ValidationReport.invalidated_at.is_(None),
        )
        .values(
            invalidated_at=func.now(),
            invalidation_reason=CONTENT_CHANGED.format(version=new_version),
        )
        .execution_options(synchronize_session=False)
    )
    proposals = update(CorrectionProposal).where(
        CorrectionProposal.tenant_id == ctx.tenant_id,
        CorrectionProposal.creative_id == creative_id,
        CorrectionProposal.base_version < new_version,
        CorrectionProposal.status == ProposalStatus.PROPOSED,
    )
    if keep_proposal_id is not None:
        proposals = proposals.where(CorrectionProposal.id != keep_proposal_id)
    await db.execute(
        proposals.values(status=ProposalStatus.SUPERSEDED).execution_options(
            synchronize_session=False
        )
    )
    for hook in ports.change_hooks:
        await hook.content_changed(db, ctx.tenant_id, creative_id, new_version)
