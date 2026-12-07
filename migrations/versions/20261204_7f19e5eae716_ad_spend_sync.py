"""Ad spend and results synced from Meta per social set (NRC-54).

Four tenant tables with the usual RLS (ENABLE + FORCE, tenant_isolation on app.tenant_id):
ad_spend_syncs (freshness, last error, backoff and lease per set), ad_campaigns (status, budget,
lifetime spend and pacing), ad_campaign_ads (status) and ad_daily_metrics (spend, impressions,
clicks and results per day, per campaign and per ad). Campaigns and ads are keyed by Meta's ids,
so NRC-52's campaigns can link to them later by meta_campaign_id.

Grants: marketing_app reads the four tables and may add and update ad_spend_syncs rows (asking
for a sync); it writes no figures. marketing_worker (the sync) may read, add and update the sync,
campaign and ad rows; ad_daily_metrics rows are never updated (a sync deletes the days it read
and inserts them again), so it gets SELECT, INSERT and DELETE there. The worker may now read
social_set_ad_accounts (the stored token, which it decrypts with TOKEN_ENCRYPTION_KEY).

ad_spend_sync_due(batch) is a SECURITY DEFINER function, like upload_cleanup_candidates(): the
worker sees one tenant at a time, so the function lists the sets due for a sync across tenants,
ids only. Two owner-only SELECT policies (ad_spend_due) let the function owner read every
tenant's ad accounts and sync rows for it.

Revision ID: 7f19e5eae716
Revises: 044192598ab8
Create Date: 2026-12-04 18:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "7f19e5eae716"
down_revision: str | None = "044192598ab8"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

APP_ROLE = "marketing_app"
WORKER_ROLE = "marketing_worker"
CURRENT_TENANT = "NULLIF(current_setting('app.tenant_id', true), '')::uuid"
SYNCS = "ad_spend_syncs"
CAMPAIGNS = "ad_campaigns"
ADS = "ad_campaign_ads"
METRICS = "ad_daily_metrics"
AD_ACCOUNTS = "social_set_ad_accounts"
# What each role does: the API reads the figures and asks for syncs (an upsert of the sync row);
# the worker syncs.
APP_GRANTS = {
    SYNCS: "SELECT, INSERT, UPDATE",
    CAMPAIGNS: "SELECT",
    ADS: "SELECT",
    METRICS: "SELECT",
}
WORKER_GRANTS = {
    SYNCS: "SELECT, INSERT, UPDATE",
    CAMPAIGNS: "SELECT, INSERT, UPDATE",
    ADS: "SELECT, INSERT, UPDATE",
    METRICS: "SELECT, INSERT, DELETE",
}
DUE_FUNCTION = "ad_spend_sync_due(integer)"
# Sets whose ad account can be read (usable state, token kept, ads_read granted), whose next sync
# is due (or that were bound to another ad account since) and that are not leased. Never synced
# first, then the ones an admin asked for, then the longest waiting. batch is clamped to 1..500.
# Ids only.
CREATE_DUE_FUNCTION = """
CREATE FUNCTION ad_spend_sync_due(batch integer)
RETURNS TABLE (tenant_id uuid, social_set_id uuid)
LANGUAGE sql STABLE SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
    SELECT a.tenant_id, a.social_set_id
    FROM public.social_set_ad_accounts AS a
    LEFT JOIN public.ad_spend_syncs AS s
        ON s.tenant_id = a.tenant_id AND s.social_set_id = a.social_set_id
    WHERE a.state IN ('CONNECTED', 'TEST_ONLY')
      AND a.token_encrypted IS NOT NULL
      AND 'ads_read' = ANY (a.granted_scopes)
      AND (s.id IS NULL
           OR ((s.next_attempt_at IS NULL
                OR s.next_attempt_at <= clock_timestamp()
                OR s.ad_account_id <> a.ad_account_id)
               AND (s.lease_until IS NULL OR s.lease_until <= clock_timestamp())))
    ORDER BY s.id IS NOT NULL, s.manual_requested_at IS NULL, s.last_attempt_at NULLS FIRST, a.id
    LIMIT LEAST(GREATEST(batch, 1), 500)
$$
"""
OUTCOMES = ("SUCCEEDED", "FAILED", "THROTTLED")
TRIGGERS = ("SCHEDULED", "MANUAL")
ERROR_CODES = (
    "META_ERROR",
    "THROTTLED",
    "TOKEN_INVALID",
    "REPORT_TOO_LARGE",
    "TOKEN_UNREADABLE",
    "INTERNAL_ERROR",
    "CANCELLED",
)
BUDGET_TYPES = ("DAILY", "LIFETIME", "NONE")
BUDGET_LEVELS = ("CAMPAIGN", "AD_SET", "NONE")
PACING_STATES = ("ON_TRACK", "AHEAD", "OVER_BUDGET", "NO_BUDGET", "NOT_RUNNING")
LEVELS = ("CAMPAIGN", "AD")


def _enum(name: str, values: tuple[str, ...]) -> sa.Enum:
    return sa.Enum(*values, name=name, native_enum=False, length=32)


def _tenant_columns(table: str) -> list[sa.Column[object] | sa.Constraint]:
    return [
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("social_set_id", sa.Uuid(), nullable=False),
        sa.Column("ad_account_id", sa.String(length=64), nullable=False),
        sa.ForeignKeyConstraint(
            ["tenant_id"], ["tenants.id"], name=f"fk_{table}_tenant_id_tenants"
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "social_set_id"],
            ["social_sets.tenant_id", "social_sets.id"],
            name=f"fk_{table}_tenant_id_social_sets",
        ),
        sa.PrimaryKeyConstraint("id", name=f"pk_{table}"),
        sa.UniqueConstraint("tenant_id", "id", name=f"uq_{table}_tenant_id_id"),
    ]


def _updated_at() -> sa.Column[object]:
    return sa.Column(
        "updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False
    )


def upgrade() -> None:
    op.create_table(
        SYNCS,
        *_tenant_columns(SYNCS),
        sa.Column("lease_until", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_attempt_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_synced_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_outcome", _enum("syncoutcome", OUTCOMES), nullable=True),
        sa.Column("last_trigger", _enum("synctrigger", TRIGGERS), nullable=True),
        sa.Column("last_error_code", _enum("syncerrorcode", ERROR_CODES), nullable=True),
        sa.Column("last_error_message", sa.Text(), nullable=True),
        sa.Column("consecutive_failures", sa.Integer(), nullable=False),
        sa.Column("next_attempt_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("manual_requested_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("synced_from_date", sa.Date(), nullable=True),
        sa.Column("synced_to_date", sa.Date(), nullable=True),
        sa.Column("peak_usage_pct", sa.Integer(), nullable=True),
        _updated_at(),
        sa.UniqueConstraint(
            "tenant_id", "social_set_id", name="uq_ad_spend_syncs_tenant_id_social_set_id"
        ),
    )
    op.create_table(
        CAMPAIGNS,
        *_tenant_columns(CAMPAIGNS),
        sa.Column("meta_campaign_id", sa.String(length=64), nullable=False),
        sa.Column("name", sa.String(length=400), nullable=False),
        sa.Column("objective", sa.String(length=64), nullable=True),
        sa.Column("configured_status", sa.String(length=32), nullable=False),
        sa.Column("effective_status", sa.String(length=32), nullable=False),
        sa.Column("currency", sa.String(length=3), nullable=False),
        sa.Column("budget_type", _enum("budgettype", BUDGET_TYPES), nullable=False),
        sa.Column("budget_level", _enum("budgetlevel", BUDGET_LEVELS), nullable=False),
        sa.Column("budget_amount", sa.Numeric(18, 4), nullable=True),
        sa.Column("start_time", sa.DateTime(timezone=True), nullable=True),
        sa.Column("stop_time", sa.DateTime(timezone=True), nullable=True),
        sa.Column("lifetime_spend", sa.Numeric(18, 4), nullable=False),
        sa.Column("pacing_state", _enum("pacingstate", PACING_STATES), nullable=False),
        sa.Column("pacing_ratio", sa.Numeric(12, 4), nullable=True),
        sa.Column("pacing_expected_spend", sa.Numeric(18, 4), nullable=True),
        sa.Column("pacing_actual_spend", sa.Numeric(18, 4), nullable=True),
        sa.Column("pacing_evaluated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("first_seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=False),
        _updated_at(),
        sa.UniqueConstraint(
            "tenant_id",
            "social_set_id",
            "ad_account_id",
            "meta_campaign_id",
            name="uq_ad_campaigns_meta_campaign",
        ),
    )
    op.create_table(
        ADS,
        *_tenant_columns(ADS),
        sa.Column("meta_ad_id", sa.String(length=64), nullable=False),
        sa.Column("meta_campaign_id", sa.String(length=64), nullable=False),
        sa.Column("meta_adset_id", sa.String(length=64), nullable=True),
        sa.Column("name", sa.String(length=400), nullable=False),
        sa.Column("configured_status", sa.String(length=32), nullable=False),
        sa.Column("effective_status", sa.String(length=32), nullable=False),
        sa.Column("first_seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=False),
        _updated_at(),
        sa.UniqueConstraint(
            "tenant_id",
            "social_set_id",
            "ad_account_id",
            "meta_ad_id",
            name="uq_ad_campaign_ads_meta_ad",
        ),
    )
    op.create_index(
        "ix_ad_campaign_ads_campaign",
        ADS,
        ["tenant_id", "social_set_id", "ad_account_id", "meta_campaign_id"],
    )
    op.create_table(
        METRICS,
        *_tenant_columns(METRICS),
        sa.Column("level", _enum("metriclevel", LEVELS), nullable=False),
        sa.Column("meta_object_id", sa.String(length=64), nullable=False),
        sa.Column("meta_campaign_id", sa.String(length=64), nullable=False),
        sa.Column("metric_date", sa.Date(), nullable=False),
        sa.Column("currency", sa.String(length=3), nullable=False),
        sa.Column("spend", sa.Numeric(18, 4), nullable=False),
        sa.Column("impressions", sa.BigInteger(), nullable=False),
        sa.Column("clicks", sa.BigInteger(), nullable=False),
        sa.Column("results", sa.BigInteger(), nullable=True),
        sa.Column("result_indicator", sa.String(length=200), nullable=True),
        sa.Column("synced_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint(
            "tenant_id",
            "social_set_id",
            "ad_account_id",
            "level",
            "meta_object_id",
            "metric_date",
            name="uq_ad_daily_metrics_day",
        ),
    )
    op.create_index(
        "ix_ad_daily_metrics_window",
        METRICS,
        ["tenant_id", "social_set_id", "ad_account_id", "level", "metric_date"],
    )
    # Table names, roles and privileges are the constants above, never user input.
    for table in WORKER_GRANTS:
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        op.execute(
            f"CREATE POLICY tenant_isolation ON {table} "
            f"USING (tenant_id = {CURRENT_TENANT}) WITH CHECK (tenant_id = {CURRENT_TENANT})"
        )
        op.execute(f"GRANT {APP_GRANTS[table]} ON {table} TO {APP_ROLE}")
        op.execute(f"GRANT {WORKER_GRANTS[table]} ON {table} TO {WORKER_ROLE}")
    op.execute(f"GRANT SELECT ON {AD_ACCOUNTS} TO {WORKER_ROLE}")
    # FORCE RLS applies to the owner too; these let the function owner list due sets.
    for table in (AD_ACCOUNTS, SYNCS):
        op.execute(f"CREATE POLICY ad_spend_due ON {table} FOR SELECT TO CURRENT_USER USING (true)")
    op.execute(CREATE_DUE_FUNCTION)
    op.execute(f"REVOKE ALL ON FUNCTION {DUE_FUNCTION} FROM PUBLIC")
    op.execute(f"GRANT EXECUTE ON FUNCTION {DUE_FUNCTION} TO {WORKER_ROLE}")


def downgrade() -> None:
    # Destroys every synced figure and sync state; the next sync after an upgrade reads them
    # again from Meta (as far back as AD_SPEND_SYNC_BACKFILL_DAYS).
    op.execute(f"DROP FUNCTION {DUE_FUNCTION}")
    op.execute(f"DROP POLICY ad_spend_due ON {AD_ACCOUNTS}")
    op.execute("REVOKE SELECT ON social_set_ad_accounts FROM marketing_worker")
    op.drop_index("ix_ad_daily_metrics_window", table_name=METRICS)
    op.drop_table(METRICS)
    op.drop_index("ix_ad_campaign_ads_campaign", table_name=ADS)
    op.drop_table(ADS)
    op.drop_table(CAMPAIGNS)
    op.drop_table(SYNCS)
