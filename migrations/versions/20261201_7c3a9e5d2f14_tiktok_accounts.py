"""TikTok login sessions and creator settings for connected TikTok accounts (NRC-35).

TikTok accounts themselves are channel_accounts rows with channel "tiktok": that column is a
VARCHAR without a CHECK constraint, so it needs no change here (docs/social-accounts.md). Same
tenant pattern as the other tables (RLS on app.tenant_id). Tokens are stored encrypted by the
API. The app role may not delete either table. marketing_worker gets nothing yet: the
publication dispatcher (NRC-14) grants what it uses when it starts calling the TikTok publisher.

Revision ID: 7c3a9e5d2f14
Revises: c52d8a7e9f14
Create Date: 2026-12-01 12:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "7c3a9e5d2f14"
down_revision: str | None = "c52d8a7e9f14"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

APP_ROLE = "marketing_app"
CURRENT_TENANT = "NULLIF(current_setting('app.tenant_id', true), '')::uuid"
TABLES = ("tiktok_connect_sessions", "tiktok_account_profiles")


def upgrade() -> None:
    op.create_table(
        "tiktok_connect_sessions",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("state_hash", sa.String(length=64), nullable=False),
        sa.Column("initiated_by", sa.String(length=128), nullable=False),
        sa.Column("reconnect_account_id", sa.Uuid(), nullable=True),
        sa.Column("return_path", sa.String(length=200), nullable=False),
        sa.Column(
            "status",
            sa.Enum(
                "WAITING_FOR_TIKTOK",
                "AWAITING_CONFIRMATION",
                "COMPLETED",
                "FAILED",
                name="tiktokconnectstatus",
                native_enum=False,
                length=32,
            ),
            nullable=False,
        ),
        sa.Column("error_code", sa.String(length=64), nullable=True),
        sa.Column("open_id", sa.String(length=64), nullable=True),
        sa.Column("granted_scopes", postgresql.ARRAY(sa.String(length=64)), nullable=True),
        sa.Column("token_encrypted", sa.Text(), nullable=True),
        sa.Column("token_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("refresh_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("creator", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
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
            ["tenant_id"], ["tenants.id"], name=op.f("fk_tiktok_connect_sessions_tenant_id_tenants")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_tiktok_connect_sessions")),
        sa.UniqueConstraint("state_hash", name=op.f("uq_tiktok_connect_sessions_state_hash")),
    )
    op.create_table(
        "tiktok_account_profiles",
        sa.Column("account_id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("nickname", sa.String(length=300), nullable=True),
        sa.Column("username", sa.String(length=300), nullable=True),
        sa.Column(
            "privacy_level_options",
            postgresql.ARRAY(sa.String(length=32)),
            server_default=sa.text("'{}'"),
            nullable=False,
        ),
        sa.Column("comment_disabled", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column("duet_disabled", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column("stitch_disabled", sa.Boolean(), server_default=sa.text("true"), nullable=False),
        sa.Column("max_video_post_duration_sec", sa.Integer(), nullable=True),
        sa.Column("posting_blocked_reason", sa.String(length=64), nullable=True),
        sa.Column("refresh_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("checked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "account_id"],
            ["channel_accounts.tenant_id", "channel_accounts.id"],
            name=op.f("fk_tiktok_account_profiles_tenant_id_channel_accounts"),
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id"], ["tenants.id"], name=op.f("fk_tiktok_account_profiles_tenant_id_tenants")
        ),
        sa.PrimaryKeyConstraint("account_id", name=op.f("pk_tiktok_account_profiles")),
    )
    for table in TABLES:
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        op.execute(
            f"CREATE POLICY tenant_isolation ON {table} "
            f"USING (tenant_id = {CURRENT_TENANT}) WITH CHECK (tenant_id = {CURRENT_TENANT})"
        )
        op.execute(f"GRANT SELECT, INSERT, UPDATE ON {table} TO {APP_ROLE}")


def downgrade() -> None:
    # Drops pending TikTok logins, the creator settings and the TikTok accounts with their
    # encrypted tokens: code before this revision cannot read a "tiktok" channel value. Connecting
    # again is the only way back. FORCE is lifted for the delete only, so the owner sees every
    # tenant's rows (RLS would otherwise hide them all: no tenant is bound here).
    op.drop_table("tiktok_account_profiles")
    op.drop_table("tiktok_connect_sessions")
    for table in ("social_set_accounts", "channel_accounts"):
        op.execute(f"ALTER TABLE {table} NO FORCE ROW LEVEL SECURITY")
    # Set bindings (NRC-31) first: they reference the accounts.
    op.execute(
        "DELETE FROM social_set_accounts WHERE account_id IN "
        "(SELECT id FROM channel_accounts WHERE channel = 'tiktok')"
    )
    op.execute("DELETE FROM channel_accounts WHERE channel = 'tiktok'")
    for table in ("social_set_accounts", "channel_accounts"):
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
