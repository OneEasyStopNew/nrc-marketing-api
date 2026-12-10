"""Engagement of published Facebook and Instagram posts (NRC-45).

Two tenant tables with the usual RLS (ENABLE + FORCE, tenant_isolation on app.tenant_id):
post_insight_collections (schedule, last error, backoff and status per published post) and
post_insight_metrics (one snapshot per post, metric, period and UTC day; collecting the same day
again overwrites it).

Grants: marketing_app reads both. marketing_worker (the collector) may read, add and update both;
nothing deletes them, so a deleted post or an expired Story keeps its figures.

post_insights_due(batch, backfill_days) is a SECURITY DEFINER function, like
ad_spend_sync_due(): the worker sees one tenant at a time, so the function lists the posts due for
a collection across tenants, ids only. Two owner-only SELECT policies (post_insights_due) let the
function owner read every tenant's publications and collection rows for it.

ix_publications_published serves that function and the analytics reads. A plain CREATE INDEX:
publications is small and new; build it CONCURRENTLY if it is applied to a large table.

down_revision is main's head when this was written. It gets re-pointed to the end of the release
chain before merge.

Revision ID: 3819b71681c7
Revises: 46b9077ad6c3
Create Date: 2026-12-10 10:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "3819b71681c7"
down_revision: str | None = "46b9077ad6c3"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

APP_ROLE = "marketing_app"
WORKER_ROLE = "marketing_worker"
CURRENT_TENANT = "NULLIF(current_setting('app.tenant_id', true), '')::uuid"
COLLECTIONS = "post_insight_collections"
METRICS = "post_insight_metrics"
PUBLICATIONS = "publications"
TABLES = (COLLECTIONS, METRICS)
DUE_FUNCTION = "post_insights_due(integer, integer)"
# Confirmed, non-simulated Facebook and Instagram posts with a provider id, published within
# backfill_days (clamped to 1..90), never collected or due again and still ACTIVE. Never collected
# first, then the longest waiting. batch is clamped to 1..1000. Ids only.
CREATE_DUE_FUNCTION = """
CREATE FUNCTION post_insights_due(batch integer, backfill_days integer)
RETURNS TABLE (tenant_id uuid, publication_id uuid)
LANGUAGE sql STABLE SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
    SELECT p.tenant_id, p.id
    FROM public.publications AS p
    LEFT JOIN public.post_insight_collections AS c
        ON c.tenant_id = p.tenant_id AND c.publication_id = p.id
    WHERE p.state = 'PUBLISHED'
      AND NOT p.simulated
      AND p.provider_post_id IS NOT NULL
      AND p.channel IN ('facebook', 'instagram')
      AND p.published_at >= clock_timestamp()
          - make_interval(days => LEAST(GREATEST(backfill_days, 1), 90))
      AND (c.publication_id IS NULL
           OR (c.post_status = 'ACTIVE'
               AND (c.next_attempt_at IS NULL OR c.next_attempt_at <= clock_timestamp())))
    ORDER BY c.publication_id IS NOT NULL, c.last_attempt_at NULLS FIRST, p.published_at DESC, p.id
    LIMIT LEAST(GREATEST(batch, 1), 1000)
$$
"""
POST_STATUSES = ("ACTIVE", "DELETED", "STORY_EXPIRED", "UNSUPPORTED")
ERROR_CODES = (
    "PERMISSION_MISSING",
    "TOKEN_INVALID",
    "TOKEN_UNREADABLE",
    "ACCOUNT_NOT_CONNECTED",
    "THROTTLED",
    "META_ERROR",
)
CHANNELS = ("facebook", "instagram", "threads", "tiktok", "linkedin", "youtube")
METRIC_NAMES = (
    "views",
    "impressions",
    "reach",
    "reactions",
    "comments",
    "shares",
    "saves",
    "clicks",
    "watch_time",
)
METRIC_STATUSES = ("AVAILABLE", "UNAVAILABLE")
REASONS = (
    "UNSUPPORTED_METRIC",
    "DATA_DELAYED",
    "NOT_COLLECTED_YET",
    "PERMISSION_MISSING",
    "TOKEN_INVALID",
    "TOKEN_UNREADABLE",
    "ACCOUNT_NOT_CONNECTED",
    "THROTTLED",
    "META_ERROR",
    "POST_DELETED",
    "STORY_EXPIRED",
    "UNSUPPORTED_FORMAT",
)


def _enum(name: str, values: tuple[str, ...]) -> sa.Enum:
    return sa.Enum(*values, name=name, native_enum=False, length=32)


def upgrade() -> None:
    op.create_table(
        COLLECTIONS,
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("publication_id", sa.Uuid(), nullable=False),
        sa.Column("channel_account_id", sa.Uuid(), nullable=False),
        sa.Column("channel", _enum("accountchannel", CHANNELS), nullable=False),
        sa.Column("post_status", _enum("poststatus", POST_STATUSES), nullable=False),
        sa.Column("last_attempt_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_collected_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_complete", sa.Boolean(), nullable=False),
        sa.Column("last_error_code", _enum("collectionerror", ERROR_CODES), nullable=True),
        sa.Column("last_error_message", sa.String(length=300), nullable=True),
        sa.Column("consecutive_failures", sa.Integer(), nullable=False),
        sa.Column("next_attempt_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("api_version", sa.String(length=16), nullable=False),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "publication_id"],
            ["publications.tenant_id", "publications.id"],
            name="fk_post_insight_collections_tenant_id_publications",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "channel_account_id"],
            ["channel_accounts.tenant_id", "channel_accounts.id"],
            name="fk_post_insight_collections_tenant_id_channel_accounts",
        ),
        sa.PrimaryKeyConstraint("tenant_id", "publication_id", name="pk_post_insight_collections"),
    )
    op.create_table(
        METRICS,
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("publication_id", sa.Uuid(), nullable=False),
        sa.Column("metric", _enum("canonicalmetric", METRIC_NAMES), nullable=False),
        sa.Column("provider_metric", sa.String(length=64), nullable=False),
        sa.Column("period", sa.String(length=16), nullable=False),
        sa.Column("snapshot_date", sa.Date(), nullable=False),
        sa.Column("status", _enum("metricstatus", METRIC_STATUSES), nullable=False),
        sa.Column("value", sa.BigInteger(), nullable=True),
        sa.Column("unavailable_reason", _enum("metricunavailablereason", REASONS), nullable=True),
        sa.Column("collected_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("api_version", sa.String(length=16), nullable=False),
        sa.ForeignKeyConstraint(
            ["tenant_id", "publication_id"],
            ["publications.tenant_id", "publications.id"],
            name="fk_post_insight_metrics_tenant_id_publications",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_post_insight_metrics"),
        sa.UniqueConstraint("tenant_id", "id", name="uq_post_insight_metrics_tenant_id_id"),
        sa.UniqueConstraint(
            "tenant_id",
            "publication_id",
            "metric",
            "period",
            "snapshot_date",
            name="uq_post_insight_metrics_snapshot",
        ),
        # A value is stored only for an available metric, and an unavailable one says why.
        sa.CheckConstraint(
            "(status = 'AVAILABLE' AND value IS NOT NULL AND value >= 0"
            " AND unavailable_reason IS NULL)"
            " OR (status = 'UNAVAILABLE' AND value IS NULL AND unavailable_reason IS NOT NULL)",
            name="ck_post_insight_metrics_value_matches_status",
        ),
    )
    op.create_index(
        "ix_post_insight_metrics_latest",
        METRICS,
        ["tenant_id", "publication_id", "metric", "collected_at"],
    )
    op.create_index(
        "ix_publications_published",
        PUBLICATIONS,
        ["tenant_id", "published_at"],
        postgresql_where=sa.text("state = 'PUBLISHED'"),
    )
    # Table names and roles are the constants above, never user input.
    for table in TABLES:
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        op.execute(
            f"CREATE POLICY tenant_isolation ON {table} "
            f"USING (tenant_id = {CURRENT_TENANT}) WITH CHECK (tenant_id = {CURRENT_TENANT})"
        )
        op.execute(f"GRANT SELECT ON {table} TO {APP_ROLE}")
        op.execute(f"GRANT SELECT, INSERT, UPDATE ON {table} TO {WORKER_ROLE}")
    # FORCE RLS applies to the owner too; these let the function owner list due posts.
    for table in (PUBLICATIONS, COLLECTIONS):
        op.execute(
            f"CREATE POLICY post_insights_due ON {table} FOR SELECT TO CURRENT_USER USING (true)"
        )
    op.execute(CREATE_DUE_FUNCTION)
    op.execute(f"REVOKE ALL ON FUNCTION {DUE_FUNCTION} FROM PUBLIC")
    op.execute(f"GRANT EXECUTE ON FUNCTION {DUE_FUNCTION} TO {WORKER_ROLE}")


def downgrade() -> None:
    # Destroys every collected figure; the next collection reads lifetime values again for posts
    # inside POST_INSIGHTS_BACKFILL_DAYS.
    op.execute(f"DROP FUNCTION {DUE_FUNCTION}")
    op.execute(f"DROP POLICY post_insights_due ON {PUBLICATIONS}")
    op.drop_index("ix_publications_published", table_name=PUBLICATIONS)
    op.drop_index("ix_post_insight_metrics_latest", table_name=METRICS)
    op.drop_table(METRICS)
    op.drop_table(COLLECTIONS)
