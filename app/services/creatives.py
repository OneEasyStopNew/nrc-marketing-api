# Creative drafts: explicit creation, immutable versions and optimistic concurrency.

from collections.abc import Mapping
from datetime import UTC, datetime
from types import MappingProxyType
from typing import Any, Final
from uuid import UUID, uuid4

from sqlalchemy import ColumnElement, ScalarSelect, and_, func, select, update
from sqlalchemy.dialects.postgresql import distinct_on
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.access import TenantContext
from app.core.errors import (
    AppError,
    FieldValidationError,
    NotFoundError,
    StudyClosedError,
    StudySnapshotMissingError,
    VersionConflictError,
)
from app.models import (
    Asset,
    Creative,
    CreativeVersion,
    Membership,
    StudySnapshot,
    ValidationRun,
)
from app.models.enums import BriefField, RecruitmentPhase, ValidationInputKind
from app.models.studies import RECRUITMENT_OVER
from app.schemas.creatives import (
    CreativeCreate,
    CreativeRead,
    CreativeUpdate,
    CreativeVersionPage,
    CreativeVersionRead,
)
from app.schemas.validations import ValidationRunSummary
from app.services import approval_invalidations, briefs, idempotency, policies, video_formats
from app.services.domain_events import DraftChange, add_draft_changed
from app.services.video_formats import VideoChoice

CREATE_ROUTE: Final = "POST /creatives"
# Columns of creative_versions that hold the brief fields, named like the API fields.
BRIEF_COLUMNS: Final = (
    CreativeVersion.headline,
    CreativeVersion.call_to_action,
    CreativeVersion.destination_url,
    CreativeVersion.site,
    CreativeVersion.audience,
    CreativeVersion.visual_instructions,
)


async def create_creative(
    db: AsyncSession, ctx: TenantContext, data: CreativeCreate, idempotency_key: str
) -> tuple[CreativeRead, bool]:
    """Create a draft at version 1. Returns the creative and whether this was a replay.

    Raises:
        NotFoundError: the study does not exist or the caller has no access to it.
        StudyClosedError / StudySnapshotMissingError: the study cannot start new creatives.
        IdempotencyKeyReusedError: the key was used before with a different payload.
    """
    fingerprint = idempotency.request_hash(ctx.principal.sub, data)
    existing_id = await idempotency.claim(
        db, ctx.tenant_id, CREATE_ROUTE, idempotency_key, fingerprint
    )
    if existing_id is not None:
        return await get_creative(db, ctx, existing_id), True

    snapshot = await _latest_open_snapshot(db, ctx, data.study_id)
    brief = _brief_values(data.model_dump(mode="json", include=set(_BRIEF_NAMES)))
    briefs.check_site(brief["site"], snapshot.facts)
    briefs.check_channel_fields(data.channel, data.post_format, brief)
    briefs.check_format_fields(
        data.channel, data.post_format, {name: getattr(data, name) for name in MEDIA_FIELDS}
    )
    if data.video_asset_id is not None:
        choice = VideoChoice(data.video_asset_id, data.study_id, data.channel, data.post_format)
        await video_formats.check_video_asset(db, ctx, choice)
    creative_id = uuid4()
    db.add(
        Creative(
            id=creative_id,
            tenant_id=ctx.tenant_id,
            study_id=data.study_id,
            original_prompt=data.prompt,
            current_version=1,
            created_by=ctx.principal.sub,
        )
    )
    # Flush the parent first: there is no ORM relationship to order the two inserts.
    await db.flush()
    db.add(
        CreativeVersion(
            id=uuid4(),
            tenant_id=ctx.tenant_id,
            creative_id=creative_id,
            version=1,
            prompt=data.prompt,
            caption=data.caption,
            image_text=data.image_text,
            video_script=data.video_script,
            video_asset_id=data.video_asset_id,
            **brief,
            study_snapshot_id=snapshot.id,
            language=data.language,
            channel=data.channel,
            post_format=data.post_format,
            created_by=ctx.principal.sub,
        )
    )
    add_draft_changed(
        db,
        tenant_id=ctx.tenant_id,
        creative_id=creative_id,
        study_id=data.study_id,
        version=1,
        change=DraftChange.CREATED,
    )
    await idempotency.complete(db, ctx.tenant_id, CREATE_ROUTE, idempotency_key, creative_id)
    await db.commit()
    return await get_creative(db, ctx, creative_id), False


async def get_creative(
    db: AsyncSession, ctx: TenantContext, creative_id: UUID, version: int | None = None
) -> CreativeRead:
    """A creative at its current version, or at an older one when version is given.

    The text, image, validation runs and brief issues are those of the version read; ETag and
    If-Match stay on current_version.

    Raises:
        NotFoundError: the creative is not visible, or it has no such version.
    """
    shown = Creative.current_version if version is None else version
    current_view = (
        select(
            Creative.id,
            Creative.study_id,
            CreativeVersion.version,
            Creative.current_version,
            Creative.original_prompt,
            CreativeVersion.prompt.label("current_prompt"),
            CreativeVersion.caption,
            CreativeVersion.image_text,
            CreativeVersion.video_script,
            CreativeVersion.video_asset_id,
            *BRIEF_COLUMNS,
            CreativeVersion.language,
            CreativeVersion.channel,
            CreativeVersion.post_format,
            CreativeVersion.study_snapshot_id,
            StudySnapshot.version.label("study_snapshot_version"),
            version_asset_id().label("asset_id"),
            Creative.created_by,
            Creative.created_at,
            Creative.updated_at,
        )
        .join(
            CreativeVersion,
            and_(
                CreativeVersion.creative_id == Creative.id,
                CreativeVersion.version == shown,
            ),
        )
        .join(StudySnapshot, StudySnapshot.id == CreativeVersion.study_snapshot_id)
        .where(*visible_to(ctx), Creative.id == creative_id)
    )
    row = (await db.execute(current_view)).one_or_none()
    if row is None:
        raise NotFoundError("Creative not found." if version is None else "Version not found.")
    creative = CreativeRead.model_validate(row)
    values = {field: getattr(creative, field.value) for field in BriefField}
    creative.brief_issues = briefs.brief_issues(creative.channel, creative.post_format, values)
    creative.validation_runs = await _latest_runs(db, ctx.tenant_id, creative_id, creative.version)
    return creative


async def update_creative(
    db: AsyncSession,
    ctx: TenantContext,
    creative_id: UUID,
    expected_version: int,
    changes: CreativeUpdate,
) -> CreativeRead:
    """Save the changes as a new immutable version on top of expected_version.

    Approvals of older versions are invalidated (CONTENT_CHANGED) in the same transaction.

    Raises:
        NotFoundError: no such creative visible to the caller.
        VersionConflictError: someone saved a newer version first (details has current_version).
    """
    bumped = (
        await db.execute(
            update(Creative)
            .where(
                *visible_to(ctx),
                Creative.id == creative_id,
                Creative.current_version == expected_version,
            )
            .values(current_version=Creative.current_version + 1, updated_at=func.now())
            .returning(Creative.current_version, Creative.study_id)
            .execution_options(synchronize_session=False)
        )
    ).one_or_none()
    if bumped is None:
        current = await db.scalar(
            select(Creative.current_version).where(*visible_to(ctx), Creative.id == creative_id)
        )
        if current is None:
            raise NotFoundError("Creative not found.")
        raise VersionConflictError(details={"current_version": current})
    new_version, study_id = bumped

    base = (
        await db.execute(
            select(CreativeVersion).where(
                CreativeVersion.creative_id == creative_id,
                CreativeVersion.version == expected_version,
            )
        )
    ).scalar_one()
    fields = changes.model_dump(mode="json", exclude_unset=True)
    brief = _brief_values({name: getattr(base, name) for name in _BRIEF_NAMES} | fields)
    if "site" in fields:
        # Against the snapshot this draft is pinned to, not the study's latest one.
        pinned = (
            await db.execute(
                select(StudySnapshot.facts).where(StudySnapshot.id == base.study_snapshot_id)
            )
        ).scalar_one()
        try:
            briefs.check_site(brief["site"], pinned)
        except FieldValidationError:
            await db.rollback()  # undo the version bump above
            raise
    # Read from the request model, not the JSON dump: video_asset_id stays a UUID.
    media_fields = {
        name: getattr(changes if name in changes.model_fields_set else base, name)
        for name in MEDIA_FIELDS
    }
    new_video = changes.video_asset_id if "video_asset_id" in fields else None
    try:
        briefs.check_channel_fields(base.channel, base.post_format, brief)
        briefs.check_format_fields(base.channel, base.post_format, media_fields)
        if new_video is not None:
            choice = VideoChoice(new_video, study_id, base.channel, base.post_format)
            await video_formats.check_video_asset(db, ctx, choice)
    except AppError:
        await db.rollback()  # undo the version bump above
        raise
    db.add(
        CreativeVersion(
            id=uuid4(),
            tenant_id=ctx.tenant_id,
            creative_id=creative_id,
            version=new_version,
            prompt=fields.get("current_prompt", base.prompt),
            caption=fields.get("caption", base.caption),
            **media_fields,
            **brief,
            study_snapshot_id=base.study_snapshot_id,
            language=base.language,
            channel=base.channel,
            post_format=base.post_format,
            created_by=ctx.principal.sub,
        )
    )
    # Approvals of older versions no longer cover the content (NRC-12); recorded in this commit.
    await approval_invalidations.record_content_change(db, ctx.tenant_id, creative_id, new_version)
    add_draft_changed(
        db,
        tenant_id=ctx.tenant_id,
        creative_id=creative_id,
        study_id=study_id,
        version=new_version,
        change=DraftChange.EDITED,
    )
    await db.commit()
    return await get_creative(db, ctx, creative_id)


async def list_versions(
    db: AsyncSession, ctx: TenantContext, creative_id: UUID, *, before: int | None, limit: int
) -> CreativeVersionPage:
    # Newest first. Pass the returned next_cursor as `before` to page back through history.
    exists = await db.scalar(
        select(Creative.id).where(*visible_to(ctx), Creative.id == creative_id)
    )
    if exists is None:
        raise NotFoundError("Creative not found.")

    query = (
        select(
            CreativeVersion.version,
            CreativeVersion.prompt.label("current_prompt"),
            CreativeVersion.caption,
            CreativeVersion.image_text,
            CreativeVersion.video_script,
            CreativeVersion.video_asset_id,
            *BRIEF_COLUMNS,
            CreativeVersion.study_snapshot_id,
            CreativeVersion.language,
            CreativeVersion.channel,
            CreativeVersion.post_format,
            version_asset_id().label("asset_id"),
            CreativeVersion.created_by,
            Membership.display_name.label("created_by_name"),
            CreativeVersion.created_at,
        )
        # Outer join: an author who has since left the tenant still has their versions listed.
        .outerjoin(
            Membership,
            and_(
                Membership.tenant_id == CreativeVersion.tenant_id,
                Membership.user_sub == CreativeVersion.created_by,
            ),
        )
        .where(CreativeVersion.creative_id == creative_id)
        .order_by(CreativeVersion.version.desc())
        .limit(limit + 1)
    )
    if before is not None:
        query = query.where(CreativeVersion.version < before)
    rows = (await db.execute(query)).all()
    items = [CreativeVersionRead.model_validate(row) for row in rows[:limit]]
    next_cursor = items[-1].version if len(rows) > limit else None
    return CreativeVersionPage(items=items, next_cursor=next_cursor)


def current_asset_id() -> ScalarSelect[UUID]:
    # Newest image generated for the creative's current version; an edit makes it NULL again.
    # Correlated per creative row, so a list built on the same select stays one query.
    return (
        select(Asset.id)
        .where(
            Asset.tenant_id == Creative.tenant_id,
            Asset.creative_id == Creative.id,
            Asset.creative_version == Creative.current_version,
        )
        .order_by(Asset.created_at.desc(), Asset.id.desc())
        .limit(1)
        .correlate(Creative)
        .scalar_subquery()
    )


def version_asset_id() -> ScalarSelect[UUID]:
    # The same rule as current_asset_id, per version row: the newest image generated for it.
    # Assets never change, so the id also pins the stored object version and checksum.
    return (
        select(Asset.id)
        .where(
            Asset.tenant_id == CreativeVersion.tenant_id,
            Asset.creative_id == CreativeVersion.creative_id,
            Asset.creative_version == CreativeVersion.version,
        )
        .order_by(Asset.created_at.desc(), Asset.id.desc())
        .limit(1)
        .correlate(CreativeVersion)
        .scalar_subquery()
    )


def visible_to(ctx: TenantContext) -> tuple[ColumnElement[bool], ...]:
    # RLS already hides other tenants; filtering here too keeps the query correct without it.
    return (Creative.tenant_id == ctx.tenant_id, Creative.study_id.in_(ctx.study_ids))


async def _latest_open_snapshot(
    db: AsyncSession, ctx: TenantContext, study_id: UUID
) -> StudySnapshot:
    if study_id not in ctx.study_ids:
        raise NotFoundError("Study not found.")
    snapshot = await db.scalar(
        select(StudySnapshot)
        .where(StudySnapshot.tenant_id == ctx.tenant_id, StudySnapshot.study_id == study_id)
        .order_by(StudySnapshot.version.desc())
        .limit(1)
    )
    if snapshot is None:
        raise StudySnapshotMissingError()
    phase = snapshot.recruitment_phase(datetime.now(UTC))
    if phase in RECRUITMENT_OVER:
        # details.recruitment tells an explicit close from an approved end date that passed.
        raise StudyClosedError(
            _RECRUITMENT_OVER_MESSAGES[phase], details={"recruitment": phase.value}
        )
    return snapshot


_RECRUITMENT_OVER_MESSAGES: Final = MappingProxyType(
    {
        RecruitmentPhase.CLOSED: StudyClosedError.default_message,
        RecruitmentPhase.PAST: "Recruitment for this study has ended, so new creatives cannot "
        "be started.",
    }
)


_BRIEF_NAMES: Final = frozenset(field.value for field in BriefField)
# Content fields of one kind of media (app.services.briefs refuses them on the other kind).
MEDIA_FIELDS: Final = ("image_text", "video_script", "video_asset_id")
_KIND_ORDER: Final = MappingProxyType(
    {kind: index for index, kind in enumerate(ValidationInputKind)}
)


async def _latest_runs(
    db: AsyncSession, tenant_id: UUID, creative_id: UUID, version: int | None = None
) -> list[ValidationRunSummary]:
    # The newest stored run of each check (one row per version and input kind, read through
    # ix_validation_runs_latest) of one version, or of every version when version is None.
    # Queued checks have no run yet. The caller has already checked that the creative is visible.
    conditions = [ValidationRun.tenant_id == tenant_id, ValidationRun.creative_id == creative_id]
    if version is not None:
        conditions.append(ValidationRun.creative_version == version)
    rows = (
        await db.execute(
            select(
                ValidationRun.id.label("validation_run_id"),
                ValidationRun.input_kind,
                ValidationRun.creative_version,
                ValidationRun.state,
                ValidationRun.outcome,
                ValidationRun.policy_bundle_version,
                ValidationRun.evaluated_at,
                ValidationRun.asset_id,
            )
            .where(*conditions)
            .ext(distinct_on(ValidationRun.creative_version, ValidationRun.input_kind))
            .order_by(
                ValidationRun.creative_version,
                ValidationRun.input_kind,
                ValidationRun.created_at.desc(),
                ValidationRun.id.desc(),
            )
        )
    ).all()
    if not rows:
        return []
    active = await policies.get_active_policy_summary(db, tenant_id)
    active_version = None if active is None else active.version
    runs = [
        ValidationRunSummary(
            validation_run_id=row.validation_run_id,
            input_kind=row.input_kind,
            creative_version=row.creative_version,
            state=row.state,
            outcome=row.outcome,
            # As GET /validations/{id} decides it: this version's run and the active policy.
            is_current=row.policy_bundle_version == active_version,
            evaluated_at=row.evaluated_at,
            asset_id=row.asset_id,
        )
        for row in rows
    ]
    return sorted(runs, key=lambda run: (-run.creative_version, _KIND_ORDER[run.input_kind]))


async def list_validation_runs(
    db: AsyncSession, ctx: TenantContext, creative_id: UUID
) -> list[ValidationRunSummary]:
    """The newest run of each check of every version of a creative, newest version first.

    Raises:
        NotFoundError: the creative is not visible.
    """
    visible = await db.scalar(
        select(Creative.id).where(*visible_to(ctx), Creative.id == creative_id)
    )
    if visible is None:
        raise NotFoundError("Creative not found.")
    return await _latest_runs(db, ctx.tenant_id, creative_id)


def _brief_values(values: Mapping[str, Any]) -> dict[str, Any]:
    # The brief fields of a new version, keyed by column name; missing ones are None.
    return {name: values.get(name) for name in sorted(_BRIEF_NAMES)}
