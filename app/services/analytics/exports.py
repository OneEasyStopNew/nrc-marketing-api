# Analytics exports (NRC-45): queue a file of the same aggregates the read endpoints return,
# build it on the connector worker, and hand out a short-lived link until it expires.
# The file holds aggregates and filters only: no personal data, no per-person rows.

import csv
import io
import json
import logging
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Final
from uuid import UUID, uuid4

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.access import Capability, TenantContext
from app.auth.tokens import Principal
from app.core.config import Settings
from app.core.errors import (
    AnalyticsExportExpiredError,
    AnalyticsExportLimitError,
    AnalyticsExportNotReadyError,
    DependencyUnavailableError,
    NotFoundError,
)
from app.models import AnalyticsExport, OutboxEvent
from app.models.analytics_exports import ExportFormat, ExportState
from app.schemas.analytics import (
    AnalyticsQuery,
    GenerationAnalytics,
    SocialAnalytics,
    ValidationAnalytics,
)
from app.schemas.analytics_exports import (
    AnalyticsExportCreate,
    AnalyticsExportDownload,
    AnalyticsExportFilters,
    AnalyticsExportRead,
)
from app.services import idempotency
from app.services.analytics import common, generation, social, validation
from app.services.storage import ObjectStorage, StorageError

logger = logging.getLogger(__name__)

CREATE_ROUTE: Final = "POST /analytics/exports"
# Outbox event type; payload: export_id only.
EXPORT_EVENT: Final = "analytics_export.run"
UNFINISHED: Final = frozenset({ExportState.QUEUED, ExportState.RUNNING})
CONTENT_TYPES: Final[Mapping[ExportFormat, str]] = {
    ExportFormat.CSV: "text/csv; charset=utf-8",
    ExportFormat.JSON: "application/json",
}
CSV_HEADER: Final = ("report", "section", "item", "metric", "value")
# Fields that name a list entry (a day, a model, a rule) rather than measure it. In the CSV they
# become the row's item; every other field is a metric of that item.
_ITEM_FIELDS: Final = (
    "day",
    "state",
    "failure_code",
    "provider",
    "model",
    "input_kind",
    "rule_id",
    "network",
    "metric",
    "source",
)
# Spreadsheet formula prefixes (OWASP CSV injection); text cells starting with one get a quote.
_FORMULA_PREFIXES: Final = ("=", "+", "-", "@", "\t", "\r")


@dataclass(frozen=True, slots=True)
class ExportReports:
    generation: GenerationAnalytics
    validation: ValidationAnalytics
    social: SocialAnalytics


def _visible(export: AnalyticsExport, ctx: TenantContext) -> bool:
    # The requester only, and only while their access still covers what the file holds.
    return (
        export.created_by == ctx.principal.sub
        and set(export.study_ids) <= ctx.study_ids
        and (not export.include_spend or Capability.SPEND_READ in ctx.capabilities)
    )


def _state(export: AnalyticsExport, now: datetime) -> ExportState:
    # Expired on access: a ready file past its expiry is never handed out, sweep or not.
    if (
        export.state is ExportState.READY
        and export.expires_at is not None
        and export.expires_at <= now
    ):
        return ExportState.EXPIRED
    return export.state


def to_read(export: AnalyticsExport, now: datetime) -> AnalyticsExportRead:
    return AnalyticsExportRead(
        export_id=export.id,
        state=_state(export, now),
        format=export.format,
        filters=AnalyticsExportFilters(
            from_date=export.from_date,
            to_date=export.to_date,
            time_zone=export.time_zone,
            study_id=export.study_id,
        ),
        study_count=len(export.study_ids),
        includes_spend=export.include_spend,
        failure_code=export.failure_code,
        size_bytes=export.size_bytes,
        checksum_sha256=export.checksum_sha256,
        created_at=export.created_at,
        started_at=export.started_at,
        completed_at=export.completed_at,
        # A failed export never had a file to keep; its row expiry only drives the sweep.
        expires_at=None if export.state is ExportState.FAILED else export.expires_at,
    )


async def request_export(
    db: AsyncSession,
    ctx: TenantContext,
    data: AnalyticsExportCreate,
    idempotency_key: str,
    settings: Settings,
) -> tuple[AnalyticsExportRead, bool]:
    """Queue one export and its worker event in a single transaction.

    Returns the export and whether this was a replay of an earlier identical request.

    Raises:
        IdempotencyKeyReusedError: the key was used before with a different body.
        NotFoundError: study_id is not one of the caller's studies.
        UnknownTimeZoneError: time_zone is not a zone the database knows.
        AnalyticsExportLimitError: the tenant has too many exports queued or running.
    """
    fingerprint = idempotency.request_hash(ctx.principal.sub, data)
    existing_id = await idempotency.claim(
        db, ctx.tenant_id, CREATE_ROUTE, idempotency_key, fingerprint
    )
    if existing_id is not None:
        export = await _load(db, ctx.tenant_id, existing_id)
        if export is None:
            raise LookupError("The replayed export is not visible in this transaction")
        return to_read(export, datetime.now(UTC)), True

    # The same checks as the read endpoints, so a bad filter fails now, not on the worker.
    scope = await common.resolve_scope(db, ctx, data)
    # Serialise admission per tenant, so two requests cannot both take the last place.
    await db.execute(
        select(
            func.pg_advisory_xact_lock(
                func.hashtextextended(f"analytics-export:{ctx.tenant_id}", 0)
            )
        )
    )
    active = await db.scalar(
        select(func.count())
        .select_from(AnalyticsExport)
        .where(
            AnalyticsExport.tenant_id == ctx.tenant_id,
            AnalyticsExport.state.in_(UNFINISHED),
        )
    )
    if (active or 0) >= settings.analytics_export_max_active_per_tenant:
        raise AnalyticsExportLimitError(
            details={"limit": settings.analytics_export_max_active_per_tenant}
        )

    export = AnalyticsExport(
        id=uuid4(),
        tenant_id=ctx.tenant_id,
        state=ExportState.QUEUED,
        format=data.format,
        from_date=data.from_date,
        to_date=data.to_date,
        time_zone=data.time_zone,
        study_id=data.study_id,
        study_ids=sorted(scope.study_ids),
        include_spend=Capability.SPEND_READ in ctx.capabilities,
        created_by=ctx.principal.sub,
    )
    db.add(export)
    # Flush the parent first: there is no ORM relationship to order the inserts. The refresh
    # reads created_at, which the database sets.
    await db.flush()
    await db.refresh(export)
    db.add(
        OutboxEvent(
            tenant_id=ctx.tenant_id,
            job_id=None,
            event_type=EXPORT_EVENT,
            payload={"export_id": str(export.id)},
            attempts=0,
        )
    )
    await idempotency.complete(db, ctx.tenant_id, CREATE_ROUTE, idempotency_key, export.id)
    await db.commit()
    logger.info("analytics export queued export=%s tenant=%s", export.id, ctx.tenant_id)
    return to_read(export, datetime.now(UTC)), False


async def _load(db: AsyncSession, tenant_id: UUID, export_id: UUID) -> AnalyticsExport | None:
    # RLS already hides other tenants; the explicit filter keeps the query correct without it.
    return await db.scalar(
        select(AnalyticsExport).where(
            AnalyticsExport.tenant_id == tenant_id, AnalyticsExport.id == export_id
        )
    )


async def _visible_export(db: AsyncSession, ctx: TenantContext, export_id: UUID) -> AnalyticsExport:
    export = await _load(db, ctx.tenant_id, export_id)
    if export is None or not _visible(export, ctx):
        raise NotFoundError("Export not found.")
    return export


async def get_export(db: AsyncSession, ctx: TenantContext, export_id: UUID) -> AnalyticsExportRead:
    """The export's state.

    Raises:
        NotFoundError: no such export in the tenant, or not the caller's.
    """
    return to_read(await _visible_export(db, ctx, export_id), datetime.now(UTC))


def file_name(export: AnalyticsExport) -> str:
    return f"nrc-analytics-{export.from_date}-to-{export.to_date}.{export.format.value}"


async def download(
    db: AsyncSession,
    ctx: TenantContext,
    export_id: UUID,
    storage: ObjectStorage,
    settings: Settings,
) -> AnalyticsExportDownload:
    """A short-lived link to a ready export's file.

    Raises:
        NotFoundError: no such export in the tenant, or not the caller's.
        AnalyticsExportExpiredError: past its retention.
        AnalyticsExportNotReadyError: queued, running or failed (details.state).
        DependencyUnavailableError: storage could not sign the link.
    """
    export = await _visible_export(db, ctx, export_id)
    now = datetime.now(UTC)
    state = _state(export, now)
    if state is ExportState.EXPIRED:
        raise AnalyticsExportExpiredError()
    if (
        state is not ExportState.READY
        or export.s3_key is None
        or export.size_bytes is None
        or export.checksum_sha256 is None
        or export.expires_at is None
    ):
        raise AnalyticsExportNotReadyError(details={"state": state.value})
    # The link never outlives the export.
    remaining = int((export.expires_at - now).total_seconds())
    ttl = max(1, min(settings.analytics_export_url_ttl_seconds, remaining))
    name = file_name(export)
    try:
        url = await storage.presigned_get(
            export.s3_key, version_id=export.s3_version_id, expires_in=ttl, download_name=name
        )
    except StorageError:
        raise DependencyUnavailableError("Export storage is temporarily unavailable.") from None
    return AnalyticsExportDownload(
        export_id=export.id,
        format=export.format,
        file_name=name,
        download_url=url,
        download_url_expires_at=now + timedelta(seconds=ttl),
        size_bytes=export.size_bytes,
        checksum_sha256=export.checksum_sha256,
        expires_at=export.expires_at,
    )


# ---- Building the file (connector worker, session bound to the export's tenant)


def requester_context(export: AnalyticsExport) -> TenantContext:
    # The scope fixed at request time: its studies, and spend only if the requester could see
    # it. No role: the analytics services read only the tenant, studies and spend:read.
    capabilities = {Capability.ANALYTICS_READ}
    if export.include_spend:
        capabilities.add(Capability.SPEND_READ)
    return TenantContext(
        tenant_id=export.tenant_id,
        principal=Principal(sub=export.created_by, username=export.created_by, scopes=frozenset()),
        roles=frozenset(),
        capabilities=frozenset(capabilities),
        study_ids=frozenset(export.study_ids),
    )


async def build_reports(db: AsyncSession, export: AnalyticsExport) -> ExportReports:
    """The three analytics responses, computed exactly as the read endpoints compute them.

    Raises:
        NotFoundError, UnknownTimeZoneError: as resolve_scope (the filters no longer resolve).
    """
    query = AnalyticsQuery(
        from_date=export.from_date,
        to_date=export.to_date,
        time_zone=export.time_zone,
        study_id=export.study_id,
    )
    scope = await common.resolve_scope(db, requester_context(export), query)
    return ExportReports(
        generation=await generation.generation_analytics(db, scope),
        validation=await validation.validation_analytics(db, scope),
        social=await social.social_analytics(db, scope),
    )


def _meta(export: AnalyticsExport, reports: ExportReports) -> dict[str, object]:
    return {
        "export_id": str(export.id),
        "from_date": export.from_date.isoformat(),
        "to_date": export.to_date.isoformat(),
        "time_zone": export.time_zone,
        "study_id": None if export.study_id is None else str(export.study_id),
        "study_count": len(export.study_ids),
        "includes_spend": export.include_spend,
        "as_of": reports.generation.window.as_of.isoformat(),
    }


def _sections(reports: ExportReports) -> tuple[tuple[str, dict[str, object]], ...]:
    # mode="json": Decimal money stays an exact string ("0.094000"), null stays null.
    return (
        ("generation", reports.generation.model_dump(mode="json")),
        ("validation", reports.validation.model_dump(mode="json")),
        ("social", reports.social.model_dump(mode="json")),
    )


def render_json(export: AnalyticsExport, reports: ExportReports) -> bytes:
    document: dict[str, object] = {"export": _meta(export, reports)}
    document.update(_sections(reports))
    return json.dumps(document, ensure_ascii=False, allow_nan=False, indent=2).encode("utf-8")


def render_csv(export: AnalyticsExport, reports: ExportReports) -> bytes:
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\r\n")
    writer.writerow(CSV_HEADER)
    for metric, value in _meta(export, reports).items():
        writer.writerow(("export", "export", "", metric, _cell(value)))
    for report, data in _sections(reports):
        for section, item, metric, value in _flatten(data, (), ()):
            writer.writerow((report, section, item, metric, _cell(value)))
    return buffer.getvalue().encode("utf-8")


def render(export: AnalyticsExport, reports: ExportReports) -> bytes:
    if export.format is ExportFormat.JSON:
        return render_json(export, reports)
    return render_csv(export, reports)


def _cell(value: object) -> str:
    # Null is an empty cell, never 0: a figure the API cannot give must not read as zero.
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    text = str(value)
    if isinstance(value, str) and text.startswith(_FORMULA_PREFIXES):
        return "'" + text
    return text


def _item_label(entry: Mapping[str, object], index: int) -> str:
    parts = [
        "(none)" if entry[field] is None else str(entry[field])
        for field in _ITEM_FIELDS
        if field in entry
    ]
    return "/".join(parts) if parts else str(index)


def _flatten(
    node: Mapping[str, object], section: Sequence[str], item: Sequence[str]
) -> Iterator[tuple[str, str, str, object]]:
    # One (section, item, metric, value) per scalar figure. Nested objects extend the section;
    # list entries extend the item with their naming fields; lists of text are joined with "|".
    naming = bool(item)
    for key, value in node.items():
        if naming and key in _ITEM_FIELDS:
            continue
        if isinstance(value, Mapping):
            yield from _flatten(value, (*section, key), item)
        elif isinstance(value, list):
            yield from _flatten_list(key, value, section, item)
        else:
            yield ".".join(section) or "summary", "/".join(item), key, value


def _flatten_list(
    key: str, values: list[object], section: Sequence[str], item: Sequence[str]
) -> Iterator[tuple[str, str, str, object]]:
    if not values:
        # An empty list (no failure codes, no rules with issues) has no figure to write.
        return
    if all(not isinstance(value, Mapping) for value in values):
        yield ".".join(section) or "summary", "/".join(item), key, "|".join(map(str, values))
        return
    for index, entry in enumerate(values):
        if isinstance(entry, Mapping):
            yield from _flatten(entry, (*section, key), (*item, _item_label(entry, index)))
