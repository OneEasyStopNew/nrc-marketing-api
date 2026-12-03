"""YouTube channel connections (NRC-37).

Connected channels are rows in channel_accounts (channel = 'youtube', a VARCHAR value, so no
change there). New here:
- youtube_connect_sessions: Google sign-ins in progress, tenant pattern (RLS on app.tenant_id).
  The API creates and updates them; nobody deletes them.
- uq_channel_accounts_youtube_active: a YouTube channel may be connected (not DISCONNECTED) in one
  tenant only. A unique index applies across RLS, so a second tenant's bind fails without either
  tenant seeing the other's row. channel_accounts is small (one row per connected account), so a
  plain CREATE INDEX is enough.
- Column-level UPDATE on channel_accounts for marketing_worker (it already has SELECT, NRC-31):
  right before an upload the worker refreshes the Google access token and records lost access
  (REVOKED / EXPIRED), a removed permission, or a refresh token Google rotated. The same columns
  as NRC-36 (LinkedIn) grants, so the two migrations agree.

Revision ID: abf5b951f8f1
Revises: b7d1e4a9c352
Create Date: 2026-12-01 12:55:36.143153
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "abf5b951f8f1"
down_revision: str | None = "b7d1e4a9c352"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

APP_ROLE = "marketing_app"
WORKER_ROLE = "marketing_worker"
TABLE = "youtube_connect_sessions"
CURRENT_TENANT = "NULLIF(current_setting('app.tenant_id', true), '')::uuid"
ACTIVE_YOUTUBE = "channel = 'youtube' AND state <> 'DISCONNECTED'"
# What app.services.youtube_accounts.load_publish_target changes (and locks the row for). Only
# these columns; the worker already reads channel_accounts (NRC-31).
WORKER_ACCOUNT_COLUMNS = (
    "token_encrypted",
    "token_expires_at",
    "state",
    "state_reason",
    "missing_permissions",
    "last_checked_at",
    "updated_at",
)


def upgrade() -> None:
    op.create_table(
        TABLE,
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("state_hash", sa.String(length=64), nullable=False),
        sa.Column("code_verifier_encrypted", sa.Text(), nullable=False),
        sa.Column("initiated_by", sa.String(length=128), nullable=False),
        sa.Column("reconnect_account_id", sa.Uuid(), nullable=True),
        sa.Column("return_path", sa.String(length=200), nullable=False),
        sa.Column(
            "status",
            sa.Enum(
                "WAITING_FOR_GOOGLE",
                "AWAITING_SELECTION",
                "COMPLETED",
                "FAILED",
                name="youtubeconnectstatus",
                native_enum=False,
                length=32,
            ),
            nullable=False,
        ),
        sa.Column("error_code", sa.String(length=64), nullable=True),
        sa.Column("refresh_token_encrypted", sa.Text(), nullable=True),
        sa.Column("granted_scopes", postgresql.ARRAY(sa.String(length=128)), nullable=True),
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
            name=op.f("fk_youtube_connect_sessions_tenant_id_tenants"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_youtube_connect_sessions")),
        sa.UniqueConstraint("state_hash", name=op.f("uq_youtube_connect_sessions_state_hash")),
    )
    op.execute(f"ALTER TABLE {TABLE} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {TABLE} FORCE ROW LEVEL SECURITY")
    op.execute(
        f"CREATE POLICY tenant_isolation ON {TABLE} "
        f"USING (tenant_id = {CURRENT_TENANT}) WITH CHECK (tenant_id = {CURRENT_TENANT})"
    )
    op.execute(f"GRANT SELECT, INSERT, UPDATE ON {TABLE} TO {APP_ROLE}")
    op.create_index(
        "uq_channel_accounts_youtube_active",
        "channel_accounts",
        ["provider_account_id"],
        unique=True,
        postgresql_where=sa.text(ACTIVE_YOUTUBE),
    )
    columns = ", ".join(WORKER_ACCOUNT_COLUMNS)
    op.execute(f"GRANT UPDATE ({columns}) ON channel_accounts TO {WORKER_ROLE}")


def downgrade() -> None:
    # Destroys unfinished Google sign-ins and every connected YouTube channel with its encrypted
    # token (their history rows stay); reconnecting is the only way back. The YouTube rows go
    # because the previous code cannot read the 'youtube' channel value.
    columns = ", ".join(WORKER_ACCOUNT_COLUMNS)
    op.execute(f"REVOKE UPDATE ({columns}) ON channel_accounts FROM {WORKER_ROLE}")
    op.drop_index(
        "uq_channel_accounts_youtube_active",
        table_name="channel_accounts",
        postgresql_where=sa.text(ACTIVE_YOUTUBE),
    )
    op.drop_table(TABLE)
    # FORCE ROW LEVEL SECURITY applies to the owner too; lift it for these two deletes only.
    for table in ("social_set_accounts", "channel_accounts"):
        op.execute(f"ALTER TABLE {table} NO FORCE ROW LEVEL SECURITY")
    op.execute(
        "DELETE FROM social_set_accounts WHERE account_id IN "
        "(SELECT id FROM channel_accounts WHERE channel = 'youtube')"
    )
    op.execute("DELETE FROM channel_accounts WHERE channel = 'youtube'")
    for table in ("social_set_accounts", "channel_accounts"):
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
