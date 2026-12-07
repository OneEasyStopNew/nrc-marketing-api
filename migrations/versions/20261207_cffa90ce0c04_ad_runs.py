"""Run a published Page post as a Meta ad (NRC-52).

Four tables, all with the tenant pattern (RLS on app.tenant_id, FORCE):

- study_ad_settings: a study's IRB number and monthly ad spend cap (studies are imported and
  carry no IRB number).
- ad_runs: one ad (campaign, ad set, creative, ad) per publication, with the Meta ids and the
  step in flight, so a retry or a crash never creates a second campaign.
- tenant_ad_controls: the tenant's emergency stop for ads.
- ad_run_events: the append-only audit (the API may only read and insert).

The connector worker pauses ads of studies that stopped recruiting and ads still running in a
stopped tenant. It finds them across tenants with ad_runs_to_pause() (SECURITY DEFINER, ids
only), then acts per tenant under RLS with: SELECT, UPDATE on ad_runs, INSERT on
ad_run_events, SELECT on tenant_ad_controls and on social_set_ad_accounts (the encrypted token).

Revision ID: cffa90ce0c04
Revises: c52d8a7e9f14
Create Date: 2026-12-07 12:27:30.171551
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "cffa90ce0c04"
down_revision: str | None = "c52d8a7e9f14"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

APP_ROLE = "marketing_app"
WORKER_ROLE = "marketing_worker"
CURRENT_TENANT = "NULLIF(current_setting('app.tenant_id', true), '')::uuid"
TABLES = ("study_ad_settings", "ad_runs", "tenant_ad_controls", "ad_run_events")
APP_GRANTS = {
    "study_ad_settings": "SELECT, INSERT, UPDATE",
    "ad_runs": "SELECT, INSERT, UPDATE",
    "tenant_ad_controls": "SELECT, INSERT, UPDATE",
    "ad_run_events": "SELECT, INSERT",
}
WORKER_GRANTS = {
    "ad_runs": "SELECT, UPDATE",
    "ad_run_events": "INSERT",
    "tenant_ad_controls": "SELECT",
    "social_set_ad_accounts": "SELECT",
}
FUNCTION = "ad_runs_to_pause(integer)"
# Runs that may be delivering (ACTIVE, or UNKNOWN with a campaign on Meta) and must be paused:
# the tenant pressed the emergency stop, or the study's latest approved snapshot says
# recruitment is over (closed, or its end date has passed). Same reading as
# app.models.studies.recruitment_phase (PAST/CLOSED). Ids only; batch clamped to 1..100.
CREATE_FUNCTION = """
CREATE FUNCTION ad_runs_to_pause(batch integer)
RETURNS TABLE (ad_run_id uuid, tenant_id uuid, reason text)
LANGUAGE sql STABLE SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
    SELECT r.id, r.tenant_id,
           CASE WHEN c.stopped THEN 'EMERGENCY_STOP' ELSE 'RECRUITMENT_ENDED' END
    FROM public.ad_runs AS r
    LEFT JOIN public.tenant_ad_controls AS c ON c.tenant_id = r.tenant_id
    LEFT JOIN LATERAL (
        SELECT s.recruitment_status, s.recruitment_ends_at
        FROM public.study_snapshots AS s
        WHERE s.tenant_id = r.tenant_id AND s.study_id = r.study_id
        ORDER BY s.version DESC
        LIMIT 1
    ) AS latest ON true
    WHERE (r.state = 'ACTIVE' OR (r.state = 'UNKNOWN' AND r.meta_campaign_id IS NOT NULL))
      AND (
        coalesce(c.stopped, false)
        OR latest.recruitment_status IS NULL
        OR latest.recruitment_status = 'closed'
        OR latest.recruitment_ends_at <= clock_timestamp()
      )
    ORDER BY r.updated_at
    LIMIT LEAST(GREATEST(batch, 1), 100)
$$
"""


def upgrade() -> None:
    op.create_table(
        "tenant_ad_controls",
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("stopped", sa.Boolean(), nullable=False),
        sa.Column("reason", sa.String(length=500), nullable=True),
        sa.Column("changed_by", sa.String(length=128), nullable=False),
        sa.Column(
            "changed_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id"], ["tenants.id"], name=op.f("fk_tenant_ad_controls_tenant_id_tenants")
        ),
        sa.PrimaryKeyConstraint("tenant_id", name=op.f("pk_tenant_ad_controls")),
    )
    op.create_table(
        "study_ad_settings",
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("study_id", sa.Uuid(), nullable=False),
        sa.Column("irb_number", sa.String(length=64), nullable=False),
        sa.Column("monthly_spend_cap", sa.BigInteger(), nullable=False),
        sa.Column("currency", sa.String(length=3), nullable=False),
        sa.Column("version", sa.Integer(), server_default=sa.text("1"), nullable=False),
        sa.Column("updated_by", sa.String(length=128), nullable=False),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint("monthly_spend_cap > 0", name=op.f("ck_study_ad_settings_cap_positive")),
        sa.ForeignKeyConstraint(
            ["tenant_id", "study_id"],
            ["studies.tenant_id", "studies.id"],
            name=op.f("fk_study_ad_settings_tenant_id_studies"),
        ),
        sa.PrimaryKeyConstraint("tenant_id", "study_id", name=op.f("pk_study_ad_settings")),
    )
    op.create_table(
        "ad_runs",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("study_id", sa.Uuid(), nullable=False),
        sa.Column("publication_id", sa.Uuid(), nullable=False),
        sa.Column("approval_id", sa.Uuid(), nullable=False),
        sa.Column("channel_account_id", sa.Uuid(), nullable=False),
        sa.Column("social_set_id", sa.Uuid(), nullable=False),
        sa.Column("ad_account_ref", sa.Uuid(), nullable=False),
        sa.Column("meta_ad_account_id", sa.String(length=64), nullable=False),
        sa.Column("currency", sa.String(length=3), nullable=False),
        sa.Column("object_story_id", sa.String(length=130), nullable=False),
        sa.Column("name", sa.String(length=64), nullable=False),
        sa.Column("objective", sa.String(length=32), nullable=False),
        sa.Column("optimization_goal", sa.String(length=32), nullable=False),
        sa.Column("site_key", sa.String(length=64), nullable=False),
        sa.Column("site_label", sa.String(length=120), nullable=False),
        sa.Column("latitude", sa.Numeric(precision=9, scale=6), nullable=False),
        sa.Column("longitude", sa.Numeric(precision=10, scale=6), nullable=False),
        sa.Column("radius_miles", sa.SmallInteger(), nullable=False),
        sa.Column("age_min", sa.SmallInteger(), nullable=False),
        sa.Column("age_max", sa.SmallInteger(), nullable=False),
        sa.Column(
            "budget_type",
            sa.Enum("DAILY", "LIFETIME", name="budgettype", native_enum=False, length=32),
            nullable=False,
        ),
        sa.Column("budget_amount", sa.BigInteger(), nullable=False),
        sa.Column("start_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("end_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("apply_url", sa.Text(), nullable=True),
        sa.Column("campaign_code", sa.String(length=64), nullable=True),
        sa.Column(
            "state",
            sa.Enum(
                "CREATING",
                "UNKNOWN",
                "FAILED",
                "PAUSED",
                "ACTIVE",
                name="adrunstate",
                native_enum=False,
                length=32,
            ),
            nullable=False,
        ),
        sa.Column("state_code", sa.String(length=64), nullable=True),
        sa.Column("state_message", sa.String(length=500), nullable=True),
        sa.Column(
            "pause_reason",
            sa.Enum(
                "MANUAL",
                "EMERGENCY_STOP",
                "RECRUITMENT_ENDED",
                name="pausereason",
                native_enum=False,
                length=32,
            ),
            nullable=True,
        ),
        sa.Column("version", sa.Integer(), server_default=sa.text("1"), nullable=False),
        sa.Column(
            "pending_operation",
            sa.Enum(
                "CREATE",
                "ACTIVATE",
                "PAUSE",
                "BUDGET",
                name="adoperation",
                native_enum=False,
                length=32,
            ),
            nullable=True,
        ),
        sa.Column(
            "pending_step",
            sa.Enum(
                "CAMPAIGN", "AD_SET", "CREATIVE", "AD", name="adstep", native_enum=False, length=32
            ),
            nullable=True,
        ),
        sa.Column("pending_since", sa.DateTime(timezone=True), nullable=True),
        sa.Column("pending_claim", sa.Uuid(), nullable=True),
        sa.Column("pending_by", sa.String(length=128), nullable=True),
        sa.Column("meta_campaign_id", sa.String(length=64), nullable=True),
        sa.Column("meta_ad_set_id", sa.String(length=64), nullable=True),
        sa.Column("meta_creative_id", sa.String(length=64), nullable=True),
        sa.Column("meta_ad_id", sa.String(length=64), nullable=True),
        sa.Column("pending_budget_amount", sa.BigInteger(), nullable=True),
        sa.Column("budget_requested_by", sa.String(length=128), nullable=True),
        sa.Column("budget_requested_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("simulated", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("created_by", sa.String(length=128), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("activated_by", sa.String(length=128), nullable=True),
        sa.Column("activated_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("paused_by", sa.String(length=128), nullable=True),
        sa.Column("paused_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "age_min >= 18 AND age_max <= 65 AND age_min <= age_max", name=op.f("ck_ad_runs_ages")
        ),
        sa.CheckConstraint("budget_amount > 0", name=op.f("ck_ad_runs_budget_positive")),
        sa.CheckConstraint("end_at > start_at", name=op.f("ck_ad_runs_dates_in_order")),
        sa.CheckConstraint(
            "pending_budget_amount IS NULL OR pending_budget_amount > 0",
            name=op.f("ck_ad_runs_pending_budget_positive"),
        ),
        sa.CheckConstraint("radius_miles BETWEEN 1 AND 50", name=op.f("ck_ad_runs_radius")),
        sa.ForeignKeyConstraint(
            ["tenant_id", "ad_account_ref"],
            ["social_set_ad_accounts.tenant_id", "social_set_ad_accounts.id"],
            name=op.f("fk_ad_runs_tenant_id_social_set_ad_accounts"),
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "publication_id"],
            ["publications.tenant_id", "publications.id"],
            name=op.f("fk_ad_runs_tenant_id_publications"),
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "study_id"],
            ["studies.tenant_id", "studies.id"],
            name=op.f("fk_ad_runs_tenant_id_studies"),
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id"], ["tenants.id"], name=op.f("fk_ad_runs_tenant_id_tenants")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_ad_runs")),
        sa.UniqueConstraint("tenant_id", "id", name=op.f("uq_ad_runs_tenant_id_id")),
        sa.UniqueConstraint(
            "tenant_id", "publication_id", name=op.f("uq_ad_runs_tenant_id_publication_id")
        ),
    )
    op.create_index(
        "ix_ad_runs_tenant_id_created_at", "ad_runs", ["tenant_id", "created_at"], unique=False
    )
    op.create_index(
        "ix_ad_runs_tenant_id_study_id_live",
        "ad_runs",
        ["tenant_id", "study_id"],
        unique=False,
        postgresql_where=sa.text("state <> 'FAILED' OR meta_campaign_id IS NOT NULL"),
    )
    op.create_table(
        "ad_run_events",
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("ad_run_id", sa.Uuid(), nullable=True),
        sa.Column("study_id", sa.Uuid(), nullable=True),
        sa.Column(
            "action",
            sa.Enum(
                "CREATE_REQUESTED",
                "META_OBJECT_CREATED",
                "CREATED_PAUSED",
                "META_REFUSED",
                "OUTCOME_UNKNOWN",
                "RECONCILED",
                "ACTIVATED",
                "PAUSED",
                "BUDGET_CHANGE_REQUESTED",
                "BUDGET_CHANGE_REJECTED",
                "BUDGET_CHANGED",
                "EMERGENCY_STOP",
                "EMERGENCY_STOP_LIFTED",
                "STUDY_AD_SETTINGS_CHANGED",
                name="adrunaction",
                native_enum=False,
                length=32,
            ),
            nullable=False,
        ),
        sa.Column("actor", sa.String(length=128), nullable=True),
        sa.Column(
            "occurred_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "details",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "ad_run_id"],
            ["ad_runs.tenant_id", "ad_runs.id"],
            name=op.f("fk_ad_run_events_tenant_id_ad_runs"),
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id"], ["tenants.id"], name=op.f("fk_ad_run_events_tenant_id_tenants")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_ad_run_events")),
    )
    op.create_index(
        "ix_ad_run_events_tenant_id_ad_run_id",
        "ad_run_events",
        ["tenant_id", "ad_run_id", "occurred_at"],
        unique=False,
    )
    # Table names and privileges are the constants above, never user input.
    for table in TABLES:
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
    op.execute(CREATE_FUNCTION)
    op.execute(f"REVOKE ALL ON FUNCTION {FUNCTION} FROM PUBLIC")
    op.execute(f"GRANT EXECUTE ON FUNCTION {FUNCTION} TO {WORKER_ROLE}")


def downgrade() -> None:
    # Forgets every ad run, its Meta ids and its audit. Campaigns already on Meta stay there
    # (paused or not): pause them in Ads Manager first (docs/ads.md, rollback).
    op.execute(f"DROP FUNCTION {FUNCTION}")
    op.execute("REVOKE SELECT ON social_set_ad_accounts FROM marketing_worker")
    op.drop_index("ix_ad_run_events_tenant_id_ad_run_id", table_name="ad_run_events")
    op.drop_table("ad_run_events")
    op.drop_index(
        "ix_ad_runs_tenant_id_study_id_live",
        table_name="ad_runs",
        postgresql_where=sa.text("state <> 'FAILED' OR meta_campaign_id IS NOT NULL"),
    )
    op.drop_index("ix_ad_runs_tenant_id_created_at", table_name="ad_runs")
    op.drop_table("ad_runs")
    op.drop_table("study_ad_settings")
    op.drop_table("tenant_ad_controls")
