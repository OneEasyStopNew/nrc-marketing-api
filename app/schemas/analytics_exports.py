# Analytics exports (NRC-45): request an aggregate file, poll it, then download it (NRC-46).

from datetime import date, datetime
from uuid import UUID

from pydantic import Field

from app.models.analytics_exports import ExportFormat, ExportState
from app.schemas.analytics import AnalyticsQuery
from app.schemas.common import ApiModel


class AnalyticsExportCreate(AnalyticsQuery):
    # The read endpoints' filters, plus the file format.
    format: ExportFormat = Field(
        default=ExportFormat.CSV,
        description="csv: one row per figure (report, section, item, metric, value). json: the "
        "three analytics responses as the read endpoints return them.",
    )


class AnalyticsExportFilters(ApiModel):
    from_date: date
    to_date: date
    time_zone: str
    study_id: UUID | None


class AnalyticsExportRead(ApiModel):
    export_id: UUID
    state: ExportState = Field(
        description="queued, running, ready (download it), failed (request a new one) or "
        "expired (past its retention; the file is deleted)."
    )
    format: ExportFormat
    filters: AnalyticsExportFilters
    study_count: int = Field(description="Studies the figures cover, fixed when requested.")
    includes_spend: bool = Field(
        description="Whether provider spend is in the file (the requester had spend:read)."
    )
    failure_code: str | None = Field(
        description="Why it failed, e.g. ATTEMPTS_EXHAUSTED or STORAGE_UNAVAILABLE."
    )
    size_bytes: int | None = Field(description="Set once ready.")
    checksum_sha256: str | None = Field(description="Hex SHA-256 of the file, once ready.")
    created_at: datetime
    started_at: datetime | None
    completed_at: datetime | None
    expires_at: datetime | None = Field(
        description="When the file is deleted (ANALYTICS_EXPORT_RETENTION_SECONDS after it was "
        "ready). Null until ready."
    )


class AnalyticsExportDownload(ApiModel):
    export_id: UUID
    format: ExportFormat
    file_name: str = Field(examples=["nrc-analytics-2026-11-01-to-2026-11-30.csv"])
    download_url: str = Field(description="Short-lived; do not store or log it.")
    download_url_expires_at: datetime
    size_bytes: int
    checksum_sha256: str
    expires_at: datetime = Field(description="When the export itself expires.")
