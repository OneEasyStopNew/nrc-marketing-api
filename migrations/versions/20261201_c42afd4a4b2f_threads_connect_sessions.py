"""Threads login sessions (NRC-34).

Connected Threads accounts reuse channel_accounts (NRC-13, channel value "threads"; the column is
a plain VARCHAR, so no change there). This adds only the login sessions, with the same tenant
pattern as meta_connect_sessions: RLS on app.tenant_id, tokens stored encrypted by the API, and no
DELETE for the app role. A reconnect session references its account through (tenant_id, id), so
it can never point at another tenant's account.

Revision ID: c42afd4a4b2f
Revises: c52d8a7e9f14
Create Date: 2026-12-01 12:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "c42afd4a4b2f"
down_revision: str | None = "c52d8a7e9f14"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

APP_ROLE = "marketing_app"
CURRENT_TENANT = "NULLIF(current_setting('app.tenant_id', true), '')::uuid"
TABLE = "threads_connect_sessions"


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
                "WAITING_FOR_META",
                "AWAITING_SELECTION",
                "COMPLETED",
                "FAILED",
                name="connectstatus",
                native_enum=False,
                length=32,
            ),
            nullable=False,
        ),
        sa.Column("error_code", sa.String(length=64), nullable=True),
        sa.Column("threads_user_id", sa.String(length=64), nullable=True),
        sa.Column("username", sa.String(length=300), nullable=True),
        sa.Column("profile_name", sa.String(length=300), nullable=True),
        sa.Column("granted_scopes", postgresql.ARRAY(sa.String(length=64)), nullable=True),
        sa.Column("user_token_encrypted", sa.Text(), nullable=True),
        sa.Column("token_expires_at", sa.DateTime(timezone=True), nullable=True),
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
            name=op.f("fk_threads_connect_sessions_tenant_id_tenants"),
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "reconnect_account_id"],
            ["channel_accounts.tenant_id", "channel_accounts.id"],
            name=op.f("fk_threads_connect_sessions_tenant_id_channel_accounts"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_threads_connect_sessions")),
        sa.UniqueConstraint("state_hash", name=op.f("uq_threads_connect_sessions_state_hash")),
    )
    # Names are the constants above, never user input.
    op.execute(f"ALTER TABLE {TABLE} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {TABLE} FORCE ROW LEVEL SECURITY")
    op.execute(
        f"CREATE POLICY tenant_isolation ON {TABLE} "
        f"USING (tenant_id = {CURRENT_TENANT}) WITH CHECK (tenant_id = {CURRENT_TENANT})"
    )
    op.execute(f"GRANT SELECT, INSERT, UPDATE ON {TABLE} TO {APP_ROLE}")


def downgrade() -> None:
    # Drops unfinished Threads logins (and their encrypted tokens); connected accounts stay in
    # channel_accounts. Run only after no code writes "threads" sessions any more.
    op.drop_table(TABLE)
