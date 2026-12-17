# Studies a member may use, their approved snapshots, and the formats and limits drafts follow.

from datetime import UTC, datetime
from types import MappingProxyType
from typing import Final
from uuid import UUID

from sqlalchemy import (
    ColumnElement,
    Subquery,
    UnaryExpression,
    and_,
    case,
    func,
    select,
    tuple_,
)
from sqlalchemy.dialects.postgresql import distinct_on
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.auth.access import TenantContext
from app.core.errors import NotFoundError
from app.models import Study, StudySnapshot
from app.models.enums import (
    FORMAT_SPECS,
    TEXT_FORMAT_SPECS,
    BriefField,
    CallToAction,
    FormatSpec,
    Language,
    MediaKind,
    PostFormat,
    RecruitmentPhase,
    RecruitmentStatus,
    StudyWording,
)
from app.schemas.common import (
    MAX_AUDIENCE_CHARS,
    MAX_CAPTION_CHARS,
    MAX_DESTINATION_URL_CHARS,
    MAX_GENERATION_TEXT_CHARS,
    MAX_HEADLINE_CHARS,
    MAX_IMAGE_TEXT_CHARS,
    MAX_IMAGE_TEXT_LINES,
    MAX_PROMPT_CHARS,
    MAX_VIDEO_SCRIPT_CHARS,
    MAX_VISUAL_INSTRUCTIONS_CHARS,
)
from app.schemas.studies import (
    PlatformCapabilities,
    StudyAvailability,
    StudyPage,
    StudyRead,
    StudySearchPage,
    StudySearchQuery,
    StudySnapshotPage,
    TextLimits,
)
from app.schemas.tenancy import PostFormatOption, StudyFacts, StudySnapshotRead
from app.services.list_search import day_range, order, page_number, text_match
from app.services.video_formats import video_rule

STUDY_NOT_FOUND = "Study not found."

_AVAILABILITY: Final = MappingProxyType(
    {
        RecruitmentPhase.FUTURE: StudyAvailability.NOT_YET_RECRUITING,
        RecruitmentPhase.ACTIVE: StudyAvailability.RECRUITING,
        RecruitmentPhase.PAST: StudyAvailability.RECRUITMENT_ENDED,
        RecruitmentPhase.CLOSED: StudyAvailability.CLOSED,
    }
)


async def list_studies(
    db: AsyncSession, ctx: TenantContext, *, after: UUID | None, limit: int
) -> StudyPage:
    # Permitted studies by title, each with its latest approved snapshot (or none yet).
    latest = (
        select(StudySnapshot)
        .where(StudySnapshot.tenant_id == ctx.tenant_id)
        .ext(distinct_on(StudySnapshot.study_id))
        .order_by(StudySnapshot.study_id, StudySnapshot.version.desc())
        .subquery()
    )
    snapshot = aliased(StudySnapshot, latest)
    query = (
        select(Study, snapshot)
        .outerjoin(snapshot, snapshot.study_id == Study.id)
        .where(Study.tenant_id == ctx.tenant_id, Study.id.in_(ctx.study_ids))
        .order_by(Study.title, Study.id)
        .limit(limit + 1)
    )
    if after is not None:
        # Keyset on (title, id). A cursor the caller cannot see gives an empty page.
        if after not in ctx.study_ids:
            return StudyPage(items=[], next_cursor=None)
        cursor_title = await db.scalar(
            select(Study.title).where(Study.tenant_id == ctx.tenant_id, Study.id == after)
        )
        if cursor_title is None:
            return StudyPage(items=[], next_cursor=None)
        query = query.where(tuple_(Study.title, Study.id) > tuple_(cursor_title, after))
    rows = (await db.execute(query)).all()
    now = datetime.now(UTC)
    items = [_study_read(study, latest, now) for study, latest in rows[:limit]]
    next_cursor = items[-1].study_id if len(rows) > limit else None
    return StudyPage(items=items, next_cursor=next_cursor)


async def search_studies(
    db: AsyncSession, ctx: TenantContext, query: StudySearchQuery, now: datetime
) -> StudySearchPage:
    """One numbered page of the studies the caller may use, filtered and sorted. Read-only.

    Two statements: the total, then the page. Availability is read at `now` in SQL, with the
    same rules as recruitment_phase, so the filter and each item's availability agree.
    """
    snapshot = _latest_snapshot(ctx)
    listing = (
        select(
            Study.id.label("study_id"),
            Study.title,
            Study.external_ref,
            snapshot.approved_at,
            _availability_at(snapshot, now).label("availability"),
        )
        .outerjoin(snapshot, snapshot.study_id == Study.id)
        .where(Study.tenant_id == ctx.tenant_id, Study.id.in_(ctx.study_ids))
        .subquery("study_listing")
    )
    conditions: list[ColumnElement[bool]] = []
    if query.availability:
        values = [value.value for value in query.availability]
        conditions.append(listing.c.availability.in_(values))
    conditions += day_range(listing.c.approved_at, query.approved_from, query.approved_to)
    if query.q is not None:
        conditions.append(text_match(query.q, (listing.c.title, listing.c.external_ref)))

    total = int(await db.scalar(select(func.count()).select_from(listing).where(*conditions)) or 0)
    page = page_number(query.page, total, query.page_size)
    # The page's studies with their latest snapshot, in the listing's order.
    rows = (
        await db.execute(
            select(Study, snapshot)
            .join(listing, listing.c.study_id == Study.id)
            .outerjoin(snapshot, snapshot.study_id == Study.id)
            .where(Study.tenant_id == ctx.tenant_id, *conditions)
            .order_by(*_study_order(query, listing))
            .offset((page - 1) * query.page_size)
            .limit(query.page_size)
        )
    ).all()
    return StudySearchPage(
        items=[_study_read(study, latest, now) for study, latest in rows],
        total=total,
        page=page,
        page_size=query.page_size,
    )


async def get_study(db: AsyncSession, ctx: TenantContext, study_id: UUID) -> StudyRead:
    study = await _visible_study(db, ctx, study_id)
    latest = await db.scalar(
        select(StudySnapshot)
        .where(StudySnapshot.tenant_id == ctx.tenant_id, StudySnapshot.study_id == study_id)
        .order_by(StudySnapshot.version.desc())
        .limit(1)
    )
    return _study_read(study, latest, datetime.now(UTC))


async def list_snapshots(
    db: AsyncSession, ctx: TenantContext, study_id: UUID, *, before: int | None, limit: int
) -> StudySnapshotPage:
    # Newest first. Snapshots are immutable, so older pages never change.
    study = await _visible_study(db, ctx, study_id)
    query = (
        select(StudySnapshot)
        .where(StudySnapshot.tenant_id == ctx.tenant_id, StudySnapshot.study_id == study_id)
        .order_by(StudySnapshot.version.desc())
        .limit(limit + 1)
    )
    if before is not None:
        query = query.where(StudySnapshot.version < before)
    snapshots = (await db.scalars(query)).all()
    # Each snapshot reports the title it was approved with, not the study's current one.
    items = [snapshot_read(s, study.external_ref) for s in snapshots[:limit]]
    next_cursor = items[-1].version if len(snapshots) > limit else None
    return StudySnapshotPage(items=items, next_cursor=next_cursor)


def platform_capabilities() -> PlatformCapabilities:
    return PlatformCapabilities(
        languages=list(Language),
        post_formats=post_format_options(),
        call_to_actions=list(CallToAction),
        text_limits=TextLimits(
            prompt_max_chars=MAX_PROMPT_CHARS,
            caption_max_chars=MAX_CAPTION_CHARS,
            image_text_max_chars=MAX_IMAGE_TEXT_CHARS,
            image_text_max_lines=MAX_IMAGE_TEXT_LINES,
            video_script_max_chars=MAX_VIDEO_SCRIPT_CHARS,
            headline_max_chars=MAX_HEADLINE_CHARS,
            audience_max_chars=MAX_AUDIENCE_CHARS,
            visual_instructions_max_chars=MAX_VISUAL_INSTRUCTIONS_CHARS,
            destination_url_max_chars=MAX_DESTINATION_URL_CHARS,
            generation_text_max_chars=MAX_GENERATION_TEXT_CHARS,
        ),
    )


def post_format_options() -> list[PostFormatOption]:
    # Image and video formats first, then text ones (NRC-14), each in its spec order.
    media = [_format_option(post_format, spec) for (_, post_format), spec in FORMAT_SPECS.items()]
    texts = [
        PostFormatOption(
            channel=spec.channel,
            post_format=post_format,
            has_image=False,
            aspect_ratio=None,
            width_px=None,
            height_px=None,
            link_fields=[field for field in BriefField if field in spec.link_fields],
            refused_fields=[field for field in BriefField if field in spec.refused_fields],
            mime_type=None,
            media_kind=None,
            accepted_aspect_ratios=[],
            min_duration_seconds=None,
            max_duration_seconds=None,
        )
        for (_, post_format), spec in TEXT_FORMAT_SPECS.items()
    ]
    return media + texts


def _format_option(post_format: PostFormat, spec: FormatSpec) -> PostFormatOption:
    # A video format also shows its channel's duration limits (None for an image format).
    rule = video_rule(spec.channel, post_format)
    return PostFormatOption(
        channel=spec.channel,
        post_format=post_format,
        has_image=spec.media_kind is MediaKind.IMAGE,
        aspect_ratio=spec.aspect_ratio,
        width_px=spec.width_px,
        height_px=spec.height_px,
        link_fields=[field for field in BriefField if field in spec.link_fields],
        refused_fields=[field for field in BriefField if field in spec.refused_fields],
        mime_type=spec.mime_type,
        media_kind=spec.media_kind,
        accepted_aspect_ratios=list(spec.accepted_aspect_ratios),
        min_duration_seconds=None if rule is None else rule.min_duration_seconds,
        max_duration_seconds=None if rule is None else rule.max_duration_seconds,
    )


def snapshot_read(snapshot: StudySnapshot, ref: str | None) -> StudySnapshotRead:
    return StudySnapshotRead(
        study_id=snapshot.study_id,
        study_title=snapshot.title,
        study_title_source=snapshot.title_source,
        study_external_ref=ref,
        snapshot_id=snapshot.id,
        version=snapshot.version,
        recruitment_status=snapshot.recruitment_status,
        recruitment_starts_at=snapshot.recruitment_starts_at,
        recruitment_ends_at=snapshot.recruitment_ends_at,
        language=snapshot.language,
        facts=StudyFacts.model_validate(snapshot.facts),
        source_ref=snapshot.source_ref,
        approved_by=snapshot.approved_by,
        approved_at=snapshot.approved_at,
        is_synthetic=snapshot.is_synthetic,
    )


def _latest_snapshot(ctx: TenantContext) -> type[StudySnapshot]:
    # Each study's latest approved snapshot in this tenant, as an aliased entity.
    latest = (
        select(StudySnapshot)
        .where(StudySnapshot.tenant_id == ctx.tenant_id)
        .ext(distinct_on(StudySnapshot.study_id))
        .order_by(StudySnapshot.study_id, StudySnapshot.version.desc())
        .subquery("latest_snapshot")
    )
    return aliased(StudySnapshot, latest)


def _availability_at(snapshot: type[StudySnapshot], at: datetime) -> ColumnElement[str]:
    # recruitment_phase in SQL: an explicit close wins, then the half-open approved window; a
    # missing bound does not limit it. Mapped through _AVAILABILITY to the API values.
    return case(
        (snapshot.id.is_(None), StudyAvailability.NO_APPROVED_SNAPSHOT.value),
        (
            snapshot.recruitment_status == RecruitmentStatus.CLOSED,
            _AVAILABILITY[RecruitmentPhase.CLOSED].value,
        ),
        (
            and_(snapshot.recruitment_starts_at.is_not(None), snapshot.recruitment_starts_at > at),
            _AVAILABILITY[RecruitmentPhase.FUTURE].value,
        ),
        (
            and_(snapshot.recruitment_ends_at.is_not(None), snapshot.recruitment_ends_at <= at),
            _AVAILABILITY[RecruitmentPhase.PAST].value,
        ),
        else_=_AVAILABILITY[RecruitmentPhase.ACTIVE].value,
    )


def _study_order(query: StudySearchQuery, listing: Subquery) -> list[UnaryExpression[object]]:
    # Ties by id, so a study never shows on two pages. No approved date sorts last either way.
    if query.sort == "title":
        return order(listing.c.title, query.direction, listing.c.study_id)
    approved = listing.c.approved_at
    key = approved.asc() if query.direction == "asc" else approved.desc()
    return [key.nulls_last(), listing.c.study_id.asc()]


async def _visible_study(db: AsyncSession, ctx: TenantContext, study_id: UUID) -> Study:
    # Another tenant's study and one the member has no grant for look the same: not found.
    if study_id not in ctx.study_ids:
        raise NotFoundError(STUDY_NOT_FOUND)
    study = await db.scalar(
        select(Study).where(Study.tenant_id == ctx.tenant_id, Study.id == study_id)
    )
    if study is None:
        raise NotFoundError(STUDY_NOT_FOUND)
    return study


def _study_read(study: Study, latest: StudySnapshot | None, at: datetime) -> StudyRead:
    if latest is None:
        return StudyRead(
            study_id=study.id,
            title=study.title,
            external_ref=study.external_ref,
            availability=StudyAvailability.NO_APPROVED_SNAPSHOT,
            latest_snapshot=None,
            internal_draft=True,
            missing_wording=list(StudyWording),
        )
    missing = latest.missing_wording()
    return StudyRead(
        study_id=study.id,
        title=study.title,
        external_ref=study.external_ref,
        availability=_AVAILABILITY[latest.recruitment_phase(at)],
        latest_snapshot=snapshot_read(latest, study.external_ref),
        internal_draft=bool(missing),
        missing_wording=missing,
    )
