"""Publications, their dispatch attempts, tenant publishing pauses and per-account backoff (NRC-14).

Same tenant pattern as the other tables (RLS on app.tenant_id, ENABLE + FORCE). Grants:
- marketing_app (the API) creates publications and attempts (with their carrier job and outbox
  event, already granted) and records the tenant pause. It never deletes them.
- marketing_worker dispatches: it moves publications and attempts on, keeps the per-account
  backoff, and reads what the dispatch checks need from the source tables: creatives (current
  version), study snapshots (closure) and validation runs (rule changes). Policy bundles (NRC-4's
  policy worker, 8e41b6d0a7c3), channel accounts (NRC-31), media uploads and assets it can already
  read, so this revision neither grants nor revokes them.

publications_needing_dispatch() is the schedule reconciler's only cross-tenant read: a SECURITY
DEFINER function returning ids of due publications that have no pending dispatch event for their
current schedule version (a lost or never-written event). Same deployment requirements as
lease_outbox_events() (20261109_ffd6ebe6b868): the function owner (the role running this
migration) owns the tables, neither login role is a member of it, and only marketing_worker gets
EXECUTE. The owner-only SELECT policies below let the function see every tenant's rows.

No index is added to an existing table, so nothing here blocks writes on a large table.

Revision ID: 2f8f82d7391c
Revises: b7d1e4a9c352
Create Date: 2026-12-01 12:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "2f8f82d7391c"
down_revision: str | None = "b7d1e4a9c352"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

APP_ROLE = "marketing_app"
WORKER_ROLE = "marketing_worker"
CURRENT_TENANT = "NULLIF(current_setting('app.tenant_id', true), '')::uuid"
NEW_TABLES = (
    "publications",
    "publication_attempts",
    "tenant_publishing_pauses",
    "publication_account_backoff",
)
APP_GRANTS = {
    "publications": "SELECT, INSERT, UPDATE",
    "publication_attempts": "SELECT, INSERT, UPDATE",
    "tenant_publishing_pauses": "SELECT, INSERT, UPDATE",
}
WORKER_GRANTS = {
    "publications": "SELECT, UPDATE",
    "publication_attempts": "SELECT, UPDATE",
    "tenant_publishing_pauses": "SELECT",
    "publication_account_backoff": "SELECT, INSERT, UPDATE",
}
# Existing tables the dispatch checks read; the worker had no grant on them before. Not
# policy_bundles: 8e41b6d0a7c3 grants its SELECT for the policy worker, and revoking it on
# downgrade would take it from that worker too.
READ = "SELECT"
WORKER_READS = ("creatives", "study_snapshots", "validation_runs")
OWNER_POLICY = "publication_schedule"
FUNCTION = "publications_needing_dispatch(integer)"
STATES = (
    "QUEUED",
    "SCHEDULED",
    "VALIDATING",
    "SUBMITTING",
    "PROCESSING",
    "PUBLISHED",
    "FAILED",
    "CANCELLED",
    "BLOCKED",
    "UNKNOWN",
)
# app.schemas.channel_capabilities.ContentType, as NRC-31 stores it.
CONTENT_TYPES = ("text", "image", "multi_image", "video", "short_video", "story", "link")
IN_FLIGHT = "state IN ('QUEUED', 'SCHEDULED', 'VALIDATING', 'SUBMITTING', 'PROCESSING')"

# batch is clamped to 1..100 whatever the caller passes. Event type and payload keys are the
# contract of app.workers.publications (PUBLICATION_EVENT, schedule_version).
CREATE_FUNCTION = """
CREATE FUNCTION publications_needing_dispatch(batch integer)
RETURNS TABLE (publication_id uuid, tenant_id uuid)
LANGUAGE sql STABLE SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
    SELECT p.id, p.tenant_id
    FROM public.publications AS p
    JOIN public.publication_attempts AS a
      ON a.tenant_id = p.tenant_id AND a.id = p.current_attempt_id
    WHERE p.state IN ('QUEUED', 'SCHEDULED', 'VALIDATING', 'SUBMITTING', 'PROCESSING')
      AND p.dispatch_at <= clock_timestamp()
      AND NOT EXISTS (
        SELECT 1 FROM public.outbox_events AS o
        WHERE o.event_type = 'publication.dispatch'
          AND o.processed_at IS NULL
          AND o.tenant_id = p.tenant_id
          AND o.job_id = a.job_id
          AND o.payload->>'schedule_version' = p.schedule_version::text
      )
    ORDER BY p.dispatch_at
    LIMIT LEAST(GREATEST(batch, 1), 100)
$$
"""


def _enum(name: str, *values: str) -> sa.Enum:
    return sa.Enum(*values, name=name, native_enum=False, length=32)


def _now() -> sa.TextClause:
    return sa.text("now()")


def upgrade() -> None:
    op.create_table(
        "publications",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("creative_id", sa.Uuid(), nullable=False),
        sa.Column("creative_version", sa.Integer(), nullable=False),
        sa.Column("approval_id", sa.Uuid(), nullable=False),
        sa.Column("approval_manifest_hash", sa.String(length=64), nullable=False),
        sa.Column("channel_account_id", sa.Uuid(), nullable=False),
        sa.Column("channel", _enum("accountchannel", "facebook", "instagram"), nullable=False),
        sa.Column("content_type", _enum("contenttype", *CONTENT_TYPES), nullable=False),
        sa.Column("asset_id", sa.Uuid(), nullable=True),
        sa.Column("state", _enum("publicationstate", *STATES), nullable=False),
        sa.Column("state_code", sa.String(length=64), nullable=True),
        sa.Column("state_message", sa.String(length=500), nullable=True),
        sa.Column("version", sa.Integer(), server_default=sa.text("1"), nullable=False),
        sa.Column("schedule_version", sa.Integer(), server_default=sa.text("1"), nullable=False),
        sa.Column("publish_now", sa.Boolean(), nullable=False),
        sa.Column("scheduled_local_time", sa.DateTime(timezone=False), nullable=True),
        sa.Column("timezone", sa.String(length=64), nullable=True),
        sa.Column("dispatch_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("capability_version", sa.String(length=64), nullable=False),
        sa.Column(
            "dispatch_authorization",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
        ),
        sa.Column("current_attempt_id", sa.Uuid(), nullable=True),
        sa.Column("attempt_count", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("provider_post_id", sa.String(length=128), nullable=True),
        sa.Column("provider_media_id", sa.String(length=128), nullable=True),
        sa.Column("permalink_url", sa.String(length=2048), nullable=True),
        sa.Column("published_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("unknown_since", sa.DateTime(timezone=True), nullable=True),
        sa.Column("correlation_id", sa.String(length=128), nullable=False),
        sa.Column("created_by", sa.String(length=128), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=_now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=_now(), nullable=False),
        sa.Column("cancelled_by", sa.String(length=128), nullable=True),
        sa.Column("cancelled_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "(publish_now AND scheduled_local_time IS NULL AND timezone IS NULL)"
            " OR (NOT publish_now AND scheduled_local_time IS NOT NULL AND timezone IS NOT NULL)",
            name=op.f("ck_publications_schedule_matches_mode"),
        ),
        sa.CheckConstraint(
            "(content_type = 'text' AND asset_id IS NULL) OR (content_type <> 'text'"
            " AND asset_id IS NOT NULL)",
            name=op.f("ck_publications_media_matches_content_type"),
        ),
        sa.CheckConstraint(
            "permalink_url IS NULL OR state = 'PUBLISHED'",
            name=op.f("ck_publications_permalink_only_when_published"),
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "creative_id"],
            ["creatives.tenant_id", "creatives.id"],
            name=op.f("fk_publications_tenant_id_creatives"),
        ),
        sa.ForeignKeyConstraint(
            ["creative_id", "creative_version"],
            ["creative_versions.creative_id", "creative_versions.version"],
            name=op.f("fk_publications_creative_id_creative_versions"),
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "channel_account_id"],
            ["channel_accounts.tenant_id", "channel_accounts.id"],
            name=op.f("fk_publications_tenant_id_channel_accounts"),
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "asset_id"],
            ["assets.tenant_id", "assets.id"],
            name=op.f("fk_publications_tenant_id_assets"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_publications")),
        sa.UniqueConstraint("tenant_id", "id", name=op.f("uq_publications_tenant_id_id")),
    )
    op.create_index(
        "uq_publications_active",
        "publications",
        ["tenant_id", "creative_id", "creative_version", "channel_account_id"],
        unique=True,
        postgresql_where=sa.text("state <> 'CANCELLED'"),
    )
    op.create_index(
        "ix_publications_tenant_id_created_at", "publications", ["tenant_id", "created_at"]
    )
    op.create_index(
        "ix_publications_due", "publications", ["dispatch_at"], postgresql_where=sa.text(IN_FLIGHT)
    )
    op.create_table(
        "publication_attempts",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("publication_id", sa.Uuid(), nullable=False),
        sa.Column("number", sa.Integer(), nullable=False),
        sa.Column("job_id", sa.Uuid(), nullable=False),
        sa.Column("state", _enum("publicationstate", *STATES), nullable=False),
        sa.Column("trigger", sa.String(length=16), nullable=False),
        sa.Column("due_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("validating_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("submitted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("due_to_submit_ms", sa.Integer(), nullable=True),
        sa.Column("submit_tries", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("provider_post_id", sa.String(length=128), nullable=True),
        sa.Column("provider_media_id", sa.String(length=128), nullable=True),
        sa.Column("provider_trace_id", sa.String(length=128), nullable=True),
        sa.Column("failure_code", sa.String(length=64), nullable=True),
        sa.Column("failure_message", sa.String(length=500), nullable=True),
        sa.Column("outcome_source", sa.String(length=16), nullable=True),
        sa.Column("resolved_by", sa.String(length=128), nullable=True),
        sa.Column("resolution_note", sa.String(length=500), nullable=True),
        sa.Column("created_by", sa.String(length=128), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=_now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=_now(), nullable=False),
        sa.ForeignKeyConstraint(
            ["tenant_id", "publication_id"],
            ["publications.tenant_id", "publications.id"],
            name=op.f("fk_publication_attempts_tenant_id_publications"),
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "job_id"],
            ["jobs.tenant_id", "jobs.id"],
            name=op.f("fk_publication_attempts_tenant_id_jobs"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_publication_attempts")),
        sa.UniqueConstraint("job_id", name=op.f("uq_publication_attempts_job_id")),
        sa.UniqueConstraint(
            "publication_id", "number", name=op.f("uq_publication_attempts_publication_id_number")
        ),
        sa.UniqueConstraint("tenant_id", "id", name=op.f("uq_publication_attempts_tenant_id_id")),
    )
    op.create_table(
        "tenant_publishing_pauses",
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("paused", sa.Boolean(), nullable=False),
        sa.Column("reason", sa.String(length=500), nullable=True),
        sa.Column("changed_by", sa.String(length=128), nullable=False),
        sa.Column("changed_at", sa.DateTime(timezone=True), server_default=_now(), nullable=False),
        sa.ForeignKeyConstraint(
            ["tenant_id"],
            ["tenants.id"],
            name=op.f("fk_tenant_publishing_pauses_tenant_id_tenants"),
        ),
        sa.PrimaryKeyConstraint("tenant_id", name=op.f("pk_tenant_publishing_pauses")),
    )
    op.create_table(
        "publication_account_backoff",
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("channel_account_id", sa.Uuid(), nullable=False),
        sa.Column("blocked_until", sa.DateTime(timezone=True), nullable=False),
        sa.Column("consecutive_failures", sa.Integer(), nullable=False),
        sa.Column("last_error_code", sa.String(length=64), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=_now(), nullable=False),
        sa.ForeignKeyConstraint(
            ["tenant_id", "channel_account_id"],
            ["channel_accounts.tenant_id", "channel_accounts.id"],
            name=op.f("fk_publication_account_backoff_tenant_id_channel_accounts"),
        ),
        sa.PrimaryKeyConstraint(
            "tenant_id", "channel_account_id", name=op.f("pk_publication_account_backoff")
        ),
    )
    # Names and privileges are the constants above, never user input.
    for table in NEW_TABLES:
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        op.execute(
            f"CREATE POLICY tenant_isolation ON {table} "
            f"USING (tenant_id = {CURRENT_TENANT}) WITH CHECK (tenant_id = {CURRENT_TENANT})"
        )
    for table, privileges in APP_GRANTS.items():
        op.execute(f"GRANT {privileges} ON {table} TO {APP_ROLE}")
    for table, privileges in WORKER_GRANTS.items():
        op.execute(f"GRANT {privileges} ON {table} TO {WORKER_ROLE}")
    for table in WORKER_READS:
        op.execute(f"GRANT {READ} ON {table} TO {WORKER_ROLE}")
    # Read-only and only for the migration owner, which owns the function.
    for table in ("publications", "publication_attempts"):
        op.execute(
            f"CREATE POLICY {OWNER_POLICY} ON {table} FOR SELECT TO CURRENT_USER USING (true)"
        )
    op.execute(CREATE_FUNCTION)
    op.execute(f"REVOKE ALL ON FUNCTION {FUNCTION} FROM PUBLIC")
    op.execute(f"GRANT EXECUTE ON FUNCTION {FUNCTION} TO {WORKER_ROLE}")


def downgrade() -> None:
    # Destroys every publication record and its delivery history; posts already live on Facebook
    # stay live.
    op.execute(f"DROP FUNCTION {FUNCTION}")
    for table in WORKER_READS:
        op.execute(f"REVOKE {READ} ON {table} FROM {WORKER_ROLE}")
    op.drop_table("publication_account_backoff")
    op.drop_table("tenant_publishing_pauses")
    op.drop_table("publication_attempts")
    op.drop_index("ix_publications_due", table_name="publications")
    op.drop_index("ix_publications_tenant_id_created_at", table_name="publications")
    op.drop_index("uq_publications_active", table_name="publications")
    op.drop_table("publications")
