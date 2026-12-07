"""LinkedIn login sessions (NRC-36).

LinkedIn accounts themselves live in channel_accounts (NRC-13) with the channel value
"linkedin"; that column is a plain VARCHAR(32), so it needs no change here. Same tenant
pattern as the other tables (RLS on app.tenant_id); tokens are stored encrypted by the API.
The app role may not delete sessions; the worker never reads them.

Revision ID: 7a3d5e9c1b42
Revises: c4e8a2f61d37
Create Date: 2026-12-01 10:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "7a3d5e9c1b42"
down_revision: str | None = "c4e8a2f61d37"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

APP_ROLE = "marketing_app"
WORKER_ROLE = "marketing_worker"
# The pre-dispatch check (app.services.linkedin_publishing.publish_target) runs in the worker:
# it stores a refreshed token and the account state LinkedIn reports, and locks the row while it
# does. Only these columns; the worker already reads channel_accounts (NRC-31).
WORKER_ACCOUNT_COLUMNS = (
    "token_encrypted",
    "token_expires_at",
    "state",
    "state_reason",
    "missing_permissions",
    "last_checked_at",
    "updated_at",
)
CURRENT_TENANT = "NULLIF(current_setting('app.tenant_id', true), '')::uuid"
TABLE = "linkedin_connect_sessions"


def upgrade() -> None:
    op.create_table(
        TABLE,
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("state_hash", sa.String(length=64), nullable=False),
        sa.Column("initiated_by", sa.String(length=128), nullable=False),
        sa.Column("reconnect_account_id", sa.Uuid(), nullable=True),
        sa.Column("return_path", sa.String(length=200), nullable=False),
        sa.Column(
            "status",
            sa.Enum(
                "WAITING_FOR_LINKEDIN",
                "AWAITING_SELECTION",
                "COMPLETED",
                "FAILED",
                name="linkedinconnectstatus",
                native_enum=False,
                length=32,
            ),
            nullable=False,
        ),
        sa.Column("error_code", sa.String(length=64), nullable=True),
        sa.Column("member_id", sa.String(length=64), nullable=True),
        sa.Column("tokens_encrypted", sa.Text(), nullable=True),
        sa.Column("granted_scopes", postgresql.ARRAY(sa.String(length=64)), nullable=True),
        sa.Column("candidates", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("callback_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(
            ["tenant_id"],
            ["tenants.id"],
            name=op.f("fk_linkedin_connect_sessions_tenant_id_tenants"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_linkedin_connect_sessions")),
        sa.UniqueConstraint("state_hash", name=op.f("uq_linkedin_connect_sessions_state_hash")),
    )
    op.execute(f"ALTER TABLE {TABLE} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {TABLE} FORCE ROW LEVEL SECURITY")
    op.execute(
        f"CREATE POLICY tenant_isolation ON {TABLE} "
        f"USING (tenant_id = {CURRENT_TENANT}) WITH CHECK (tenant_id = {CURRENT_TENANT})"
    )
    op.execute(f"GRANT SELECT, INSERT, UPDATE ON {TABLE} TO {APP_ROLE}")
    columns = ", ".join(WORKER_ACCOUNT_COLUMNS)
    op.execute(f"GRANT UPDATE ({columns}) ON channel_accounts TO {WORKER_ROLE}")


def downgrade() -> None:
    # Unfinished LinkedIn logins are lost; connected accounts stay in channel_accounts. LinkedIn
    # rows there keep a channel value an older API does not know: disconnect them first if the
    # API is rolled back too.
    columns = ", ".join(WORKER_ACCOUNT_COLUMNS)
    op.execute(f"REVOKE UPDATE ({columns}) ON channel_accounts FROM {WORKER_ROLE}")
    op.drop_table(TABLE)
