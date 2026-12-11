"""In-app alerts about Meta's ad policies (NRC-70).

Two tables, both with the tenant pattern (RLS on app.tenant_id, FORCE):

- policy_alerts: one row per ad Meta disapproved. The hourly ad spend sync (marketing_worker)
  opens, refreshes and resolves them; the API only lists and dismisses them, so marketing_app
  gets SELECT, UPDATE on dismissed_at and dismissed_by only, and no INSERT.
- policy_review_reminders: when each login last dismissed the weekly "review Meta's ad rules"
  reminder, one row per (tenant, login).

Revision ID: 4c8e1a7d9b36
Revises: b5d2e8a4c6f1
Create Date: 2026-12-11 09:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "4c8e1a7d9b36"
down_revision: str | None = "b5d2e8a4c6f1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

APP_ROLE = "marketing_app"
WORKER_ROLE = "marketing_worker"
CURRENT_TENANT = "NULLIF(current_setting('app.tenant_id', true), '')::uuid"
TABLES = ("policy_alerts", "policy_review_reminders")
APP_GRANTS = {
    "policy_alerts": "SELECT",
    "policy_review_reminders": "SELECT, INSERT, UPDATE",
}
WORKER_GRANTS = {"policy_alerts": "SELECT, INSERT, UPDATE"}


def upgrade() -> None:
    op.create_table(
        "policy_alerts",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("social_set_id", sa.Uuid(), nullable=False),
        sa.Column("ad_account_id", sa.String(length=64), nullable=False),
        sa.Column(
            "kind",
            sa.Enum(
                "META_AD_DISAPPROVED",
                name="policyalertkind",
                native_enum=False,
                length=32,
            ),
            nullable=False,
        ),
        sa.Column("meta_ad_id", sa.String(length=64), nullable=False),
        sa.Column("ad_name", sa.String(length=400), nullable=False),
        sa.Column(
            "reasons",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "opened_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False
        ),
        sa.Column(
            "last_seen_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("dismissed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("dismissed_by", sa.String(length=128), nullable=True),
        sa.CheckConstraint(
            "(dismissed_at IS NULL) = (dismissed_by IS NULL)",
            name=op.f("ck_policy_alerts_dismissed_by_matches_at"),
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "social_set_id"],
            ["social_sets.tenant_id", "social_sets.id"],
            name=op.f("fk_policy_alerts_tenant_id_social_sets"),
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id"], ["tenants.id"], name=op.f("fk_policy_alerts_tenant_id_tenants")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_policy_alerts")),
        sa.UniqueConstraint("tenant_id", "id", name=op.f("uq_policy_alerts_tenant_id_id")),
        sa.UniqueConstraint("tenant_id", "kind", "meta_ad_id", name="uq_policy_alerts_ad"),
    )
    op.create_index(
        "ix_policy_alerts_tenant_id_opened_at",
        "policy_alerts",
        ["tenant_id", "opened_at"],
        unique=False,
    )
    op.create_table(
        "policy_review_reminders",
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.String(length=128), nullable=False),
        sa.Column("last_dismissed_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["tenant_id"],
            ["tenants.id"],
            name=op.f("fk_policy_review_reminders_tenant_id_tenants"),
        ),
        sa.PrimaryKeyConstraint("tenant_id", "user_id", name=op.f("pk_policy_review_reminders")),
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
    # The API only dismisses alerts, so it may change just these two columns.
    op.execute(f"GRANT UPDATE (dismissed_at, dismissed_by) ON policy_alerts TO {APP_ROLE}")
    for table, privileges in WORKER_GRANTS.items():
        op.execute(f"GRANT {privileges} ON {table} TO {WORKER_ROLE}")


def downgrade() -> None:
    # Forgets every open and dismissed alert and every reminder dismissal; the next sync opens
    # the alerts of ads Meta still disapproves again if the tables are recreated.
    op.drop_table("policy_review_reminders")
    op.drop_index("ix_policy_alerts_tenant_id_opened_at", table_name="policy_alerts")
    op.drop_table("policy_alerts")
