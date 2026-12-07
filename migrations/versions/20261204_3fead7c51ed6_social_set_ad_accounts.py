"""The Meta ad account of each social set, and the purpose of a Meta login (NRC-51).

Same tenant pattern as the other tables (RLS on app.tenant_id, FORCE). One ad account per social
set; its token is encrypted by the API. marketing_app may read, add and update rows, never
delete them: unbinding keeps the row with the token wiped. The worker gets nothing yet (nothing
in the worker reads ad accounts until campaigns are built).

meta_connect_sessions.purpose tells an organic login (NRC-13, Pages and Instagram) from an ads
login (ads_read, ads_management): both come back on the same registered callback URL.

Revision ID: 3fead7c51ed6
Revises: 292d90b00062
Create Date: 2026-12-04 10:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "3fead7c51ed6"
down_revision: str | None = "292d90b00062"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

APP_ROLE = "marketing_app"
CURRENT_TENANT = "NULLIF(current_setting('app.tenant_id', true), '')::uuid"
TABLE = "social_set_ad_accounts"


def upgrade() -> None:
    op.add_column(
        "meta_connect_sessions",
        sa.Column(
            "purpose",
            sa.Enum("organic", "ads", name="connectpurpose", native_enum=False, length=32),
            server_default="organic",
            nullable=False,
        ),
    )
    op.create_table(
        TABLE,
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("social_set_id", sa.Uuid(), nullable=False),
        sa.Column("ad_account_id", sa.String(length=64), nullable=False),
        sa.Column("name", sa.String(length=300), nullable=False),
        sa.Column("currency", sa.String(length=3), nullable=False),
        sa.Column("timezone_name", sa.String(length=64), nullable=False),
        sa.Column("account_status", sa.Integer(), nullable=False),
        sa.Column("disable_reason", sa.Integer(), nullable=False),
        sa.Column("spend_cap", sa.BigInteger(), nullable=True),
        sa.Column("amount_spent", sa.BigInteger(), nullable=False),
        sa.Column("business_id", sa.String(length=64), nullable=True),
        sa.Column("business_name", sa.String(length=300), nullable=True),
        sa.Column(
            "state",
            sa.Enum(
                "CONNECTED",
                "TEST_ONLY",
                "PENDING_APP_REVIEW",
                "PERMISSION_MISSING",
                "EXPIRED",
                "REVOKED",
                "DISCONNECTED",
                name="accountstate",
                native_enum=False,
                length=32,
            ),
            nullable=False,
        ),
        sa.Column("state_reason", sa.Text(), nullable=True),
        sa.Column(
            "granted_scopes",
            postgresql.ARRAY(sa.String(length=64)),
            server_default=sa.text("'{}'"),
            nullable=False,
        ),
        sa.Column(
            "missing_permissions",
            postgresql.ARRAY(sa.String(length=64)),
            server_default=sa.text("'{}'"),
            nullable=False,
        ),
        sa.Column("token_encrypted", sa.Text(), nullable=True),
        sa.Column("token_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("meta_user_id", sa.String(length=64), nullable=True),
        sa.Column("connected_by", sa.String(length=128), nullable=False),
        sa.Column("connected_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_checked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("disconnected_by", sa.String(length=128), nullable=True),
        sa.Column("disconnected_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id"], ["tenants.id"], name="fk_social_set_ad_accounts_tenant_id_tenants"
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "social_set_id"],
            ["social_sets.tenant_id", "social_sets.id"],
            name="fk_social_set_ad_accounts_tenant_id_social_sets",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_social_set_ad_accounts"),
        sa.UniqueConstraint("tenant_id", "id", name="uq_social_set_ad_accounts_tenant_id_id"),
        sa.UniqueConstraint(
            "tenant_id", "social_set_id", name="uq_social_set_ad_accounts_tenant_id_social_set_id"
        ),
    )
    # The table name and privileges are the constants above, never user input.
    op.execute(f"ALTER TABLE {TABLE} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {TABLE} FORCE ROW LEVEL SECURITY")
    op.execute(
        f"CREATE POLICY tenant_isolation ON {TABLE} "
        f"USING (tenant_id = {CURRENT_TENANT}) WITH CHECK (tenant_id = {CURRENT_TENANT})"
    )
    op.execute(f"GRANT SELECT, INSERT, UPDATE ON {TABLE} TO {APP_ROLE}")


def downgrade() -> None:
    # Destroys every bound ad account and its encrypted token; binding again is the only way
    # back. Unfinished ads logins are removed too, because the older code would read their ad
    # account candidates as Pages.
    op.drop_table(TABLE)
    # FORCE row level security would hide every tenant's rows from the owner; lift it only for
    # this delete, inside the migration's transaction.
    op.execute("ALTER TABLE meta_connect_sessions NO FORCE ROW LEVEL SECURITY")
    op.execute("DELETE FROM meta_connect_sessions WHERE purpose = 'ads'")
    op.execute("ALTER TABLE meta_connect_sessions FORCE ROW LEVEL SECURITY")
    op.drop_column("meta_connect_sessions", "purpose")
