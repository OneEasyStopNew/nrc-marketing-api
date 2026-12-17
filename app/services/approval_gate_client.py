"""The approval gate's inputs for a validation-only creative version (NRC-40 with NRC-12).

Product decision (10 Dec): a client's own post that passed its validation report is approved
and published like a generated one. Its manifest (approval-manifest-client-v1) is built here
from authoritative reads; app.services.approval_gate judges it with the same rules and hashes it
the same way.

The evidence is the version's validation report, not one stored run per input kind: the
report combines the caption's NRC-7 checks, each image's NRC-8 run, the disclosure rule over
the whole content (a disclosure in the caption or the image is enough) and the cross-media
check, and some of these exist only in the report. The gate uses the newest valid report of the
version, and only while it checked exactly what the version holds (content hash and every media
pin), as the version's content_status does. A version has no prompt and no brief.
"""

from uuid import UUID

from sqlalchemy import and_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import (
    Asset,
    ClientCreative,
    ClientCreativeMedia,
    ClientCreativeVersion,
    MediaUpload,
    StudySnapshot,
    ValidationReport,
    ValidationRun,
)
from app.models.enums import ExecutionState
from app.models.validation_only import ComponentKind
from app.schemas.approvals import (
    CLIENT_MANIFEST_SCHEMA,
    ApprovalManifest,
    ManifestAsset,
    ManifestContent,
    ManifestCreative,
    ManifestPlacement,
    ManifestPolicy,
    ManifestStudy,
    ManifestValidationReport,
    ReviewIrbFlag,
)
from app.schemas.validations import IrbFlag
from app.services.approval_gate import StateLoader, VersionState, authorization_of
from app.services.validation_only import reports, versions
from app.services.validation_only.ports import MediaInput


async def client_version_state(
    db: AsyncSession, loader: StateLoader, tenant_id: UUID, creative_id: UUID, version: int
) -> VersionState | None:
    """The validation-only version's manifest and gate inputs, or None when there is no such
    version in the tenant. The caller has already checked that the creative is visible."""
    row = (
        await db.execute(
            select(
                ClientCreativeVersion,
                ClientCreative.current_version,
                ClientCreative.study_id,
                StudySnapshot.version.label("snapshot_version"),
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
                ClientCreativeVersion.tenant_id == tenant_id,
                ClientCreativeVersion.creative_id == creative_id,
                ClientCreativeVersion.version == version,
            )
        )
    ).one_or_none()
    if row is None:
        return None
    stored: ClientCreativeVersion = row.ClientCreativeVersion
    media = await _media(db, tenant_id, stored.id)
    loaded = versions.LoadedVersion(
        row=stored,
        media=tuple(item for item, _, _ in media),
        snapshot_version=row.snapshot_version,
        facts=None,
        study_id=row.study_id,
    )
    report = await _matching_report(db, tenant_id, loaded)
    policy = await loader.policy()
    authors = await _authors(db, tenant_id, creative_id, version)
    first = media[0] if media else None
    manifest = ApprovalManifest(
        manifest_schema=CLIENT_MANIFEST_SCHEMA,
        creative=ManifestCreative(
            creative_id=creative_id,
            version=version,
            # Who wrote a version up to this one and who stored each upload.
            authors=sorted(authors | {asset.created_by for _, asset, _ in media}),
        ),
        content=ManifestContent(
            prompt=None, caption=stored.caption, language=stored.language, script=None
        ),
        placement=ManifestPlacement(
            channel=stored.channel,
            post_format=stored.post_format,
            channel_account_id=None,
            # A client's post has no brief: no audience, site or link of its own.
            audience=None,
            site=None,
            destination_url=None,
        ),
        asset=None if first is None else _manifest_asset(first[1]),
        study=ManifestStudy(
            study_id=row.study_id,
            snapshot_id=stored.study_snapshot_id,
            snapshot_version=row.snapshot_version,
        ),
        policy=None
        if policy is None
        else ManifestPolicy(policy_bundle_id=policy.policy_bundle_id, version=policy.version),
        validation_runs=[],
        media_authorizations=[
            authorization_of(upload) for _, _, upload in media if upload is not None
        ],
        validation_report=None if report is None else _manifest_report(report),
    )
    return VersionState(
        current_version=row.current_version,
        manifest=manifest,
        runs={},
        latest_snapshot=await loader.latest_snapshot(row.study_id),
    )


async def _media(
    db: AsyncSession, tenant_id: UUID, version_id: UUID
) -> list[tuple[MediaInput, Asset, MediaUpload | None]]:
    # The version's media in order, each with its asset and the upload behind it.
    rows = await db.execute(
        select(ClientCreativeMedia, Asset, MediaUpload)
        .join(
            Asset,
            and_(
                Asset.tenant_id == ClientCreativeMedia.tenant_id,
                Asset.id == ClientCreativeMedia.asset_id,
            ),
        )
        .outerjoin(
            MediaUpload,
            and_(MediaUpload.tenant_id == Asset.tenant_id, MediaUpload.id == Asset.upload_id),
        )
        .where(
            ClientCreativeMedia.tenant_id == tenant_id,
            ClientCreativeMedia.version_id == version_id,
        )
        .order_by(ClientCreativeMedia.position)
    )
    return [
        (
            MediaInput(
                position=item.position,
                asset_id=item.asset_id,
                kind=item.kind,
                mime_type=asset.mime_type,
                checksum_sha256=item.checksum_sha256,
                s3_version_id=item.s3_version_id,
            ),
            asset,
            upload,
        )
        for item, asset, upload in rows
    ]


async def _matching_report(
    db: AsyncSession, tenant_id: UUID, loaded: versions.LoadedVersion
) -> ValidationReport | None:
    # The newest valid report, only if it checked exactly what the version holds now.
    report: ValidationReport | None = await db.scalar(
        select(ValidationReport)
        .where(
            ValidationReport.tenant_id == tenant_id,
            ValidationReport.creative_id == loaded.row.creative_id,
            ValidationReport.creative_version == loaded.row.version,
            ValidationReport.invalidated_at.is_(None),
        )
        .order_by(ValidationReport.created_at.desc(), ValidationReport.id.desc())
        .limit(1)
    )
    if report is None or not versions.same_inputs(
        loaded, report.content_sha256, reports.pinned_media(report)
    ):
        return None
    return report


async def _authors(db: AsyncSession, tenant_id: UUID, creative_id: UUID, version: int) -> set[str]:
    result = await db.scalars(
        select(ClientCreativeVersion.created_by)
        .where(
            ClientCreativeVersion.tenant_id == tenant_id,
            ClientCreativeVersion.creative_id == creative_id,
            ClientCreativeVersion.version <= version,
        )
        .distinct()
    )
    return set(result)


def _manifest_asset(asset: Asset) -> ManifestAsset:
    return ManifestAsset(
        asset_id=asset.id,
        checksum_sha256=asset.checksum_sha256,
        s3_version_id=asset.s3_version_id,
        mime_type=asset.mime_type,
        size_bytes=asset.size_bytes,
        width_px=asset.width_px,
        height_px=asset.height_px,
    )


def _manifest_report(report: ValidationReport) -> ManifestValidationReport:
    return ManifestValidationReport(
        report_id=report.id,
        content_sha256=report.content_sha256,
        state=report.state,
        outcome=report.outcome,
        ready_for_approval=report.ready_for_approval,
        policy_bundle_id=report.policy_bundle_id,
        policy_bundle_version=report.policy_bundle_version,
        study_snapshot_version=report.study_snapshot_version,
        validation_run_ids=sorted(_run_ids(report.components)),
    )


def _run_ids(components: list[dict[str, object]]) -> set[UUID]:
    # The stored runs a report names: the caption's run and each media check's run. The
    # cross-media run is left out: it carries no IRB flag of its own (its texts' runs do).
    found: set[UUID] = set()
    for component in components:
        checks = component.get("media_checks")
        own = [] if component.get("component") == ComponentKind.CROSS_MEDIA else [component]
        for entry in [*own, *(checks if isinstance(checks, list) else [])]:
            run_id = entry.get("validation_run_id") if isinstance(entry, dict) else None
            if isinstance(run_id, str):
                found.add(UUID(run_id))
    return found


async def report_irb_flags(
    db: AsyncSession, tenant_id: UUID, report: ManifestValidationReport | None
) -> list[ReviewIrbFlag]:
    """The NRC-67 "Needs IRB" flags of the runs the manifest's report used (the caption's NRC-7
    run, each image's NRC-8 run and each video's NRC-9 run): a validation-only version names no
    run per input kind."""
    if report is None or not report.validation_run_ids:
        return []
    rows = await db.execute(
        select(ValidationRun.id, ValidationRun.input_kind, ValidationRun.result["irb_flag"])
        .where(
            ValidationRun.tenant_id == tenant_id,
            ValidationRun.id.in_(report.validation_run_ids),
            ValidationRun.state == ExecutionState.SUCCEEDED,
        )
        .order_by(ValidationRun.input_kind, ValidationRun.id)
    )
    return [
        ReviewIrbFlag(
            input_kind=input_kind,
            validation_run_id=run_id,
            irb_flag=None if raw is None else IrbFlag.model_validate(raw),
        )
        for run_id, input_kind, raw in rows
    ]
