"""Social sets, access groups, grants, social limits and the access history (NRC-31).

Same tenant pattern as the other tables (RLS on app.tenant_id, FORCE). Accounts stay in
channel_accounts (NRC-13); a set only binds them, so moving an account never touches its row or
token. A trigger on channel_accounts writes connect, reconnect, state and disconnect events to
social_access_events for every channel, with no code in the connectors.

Grants, least privilege:
- marketing_app: sets and groups SELECT/INSERT/UPDATE (no deletes: history names them); set
  bindings, members and grants also DELETE (removing access is a delete, recorded as an
  event); social_entitlements SELECT only (an operator script sets limits as the owner);
  social_access_events SELECT/INSERT (append-only).
- marketing_worker (the NRC-14 dispatcher runs app.services.dispatch_gate): SELECT on what the
  gate reads, INSERT on social_access_events.

Revision ID: b7d1e4a9c352
Revises: c4e81a7d93f2
Create Date: 2026-12-01 10:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "b7d1e4a9c352"
down_revision: str | None = "c4e81a7d93f2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

APP_ROLE = "marketing_app"
WORKER_ROLE = "marketing_worker"
CURRENT_TENANT = "NULLIF(current_setting('app.tenant_id', true), '')::uuid"
TABLES = (
    "social_sets",
    "social_set_accounts",
    "access_groups",
    "access_group_members",
    "access_group_grants",
    "social_entitlements",
    "social_access_events",
)
APP_GRANTS = {
    "social_sets": "SELECT, INSERT, UPDATE",
    "social_set_accounts": "SELECT, INSERT, UPDATE, DELETE",
    "access_groups": "SELECT, INSERT, UPDATE",
    "access_group_members": "SELECT, INSERT, DELETE",
    "access_group_grants": "SELECT, INSERT, UPDATE, DELETE",
    "social_entitlements": "SELECT",
    "social_access_events": "SELECT, INSERT",
}
# The dispatch gate reads these from the worker. channel_accounts, memberships and
# membership_studies already have RLS; the worker had no access to them before.
WORKER_GRANTS = {
    "channel_accounts": "SELECT",
    "memberships": "SELECT",
    "membership_studies": "SELECT",
    "social_set_accounts": "SELECT",
    "access_group_members": "SELECT",
    "access_group_grants": "SELECT",
    "social_access_events": "INSERT",
}
EVENT_ACTIONS = (
    "SET_CREATED",
    "SET_UPDATED",
    "ACCOUNT_ADDED",
    "ACCOUNT_MOVED",
    "ACCOUNT_REMOVED",
    "GROUP_CREATED",
    "GROUP_UPDATED",
    "MEMBER_ADDED",
    "MEMBER_REMOVED",
    "GRANT_SET",
    "GRANT_REMOVED",
    "ACCOUNT_CONNECTED",
    "ACCOUNT_RECONNECTED",
    "ACCOUNT_STATE_CHANGED",
    "ACCOUNT_DISCONNECTED",
    "DISPATCH_ALLOWED",
    "DISPATCH_BLOCKED",
)

# Runs as the caller (SECURITY INVOKER), so RLS and the caller's INSERT grant on
# social_access_events apply. The placeholder row NRC-13 inserts before binding (state
# DISCONNECTED, never connected) is skipped; its first real state is the CONNECTED event.
ACCOUNT_HISTORY_FUNCTION = """
CREATE FUNCTION record_channel_account_change() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    event_action text;
    event_actor text;
BEGIN
    IF TG_OP = 'INSERT' THEN
        IF NEW.state = 'DISCONNECTED' THEN
            RETURN NULL;
        END IF;
        event_action := 'ACCOUNT_CONNECTED';
        event_actor := NEW.connected_by;
    ELSIF OLD.state = 'DISCONNECTED' AND NEW.state <> 'DISCONNECTED' THEN
        IF OLD.disconnected_at IS NULL THEN
            event_action := 'ACCOUNT_CONNECTED';
        ELSE
            event_action := 'ACCOUNT_RECONNECTED';
        END IF;
        event_actor := NEW.connected_by;
    ELSIF NEW.state = 'DISCONNECTED' AND OLD.state <> 'DISCONNECTED' THEN
        event_action := 'ACCOUNT_DISCONNECTED';
        event_actor := NEW.disconnected_by;
    ELSIF NEW.connected_at IS DISTINCT FROM OLD.connected_at THEN
        event_action := 'ACCOUNT_RECONNECTED';
        event_actor := NEW.connected_by;
    ELSIF NEW.state IS DISTINCT FROM OLD.state
        OR NEW.missing_permissions IS DISTINCT FROM OLD.missing_permissions
        OR NEW.capability_version IS DISTINCT FROM OLD.capability_version THEN
        event_action := 'ACCOUNT_STATE_CHANGED';
        event_actor := NULL;
    ELSE
        RETURN NULL;
    END IF;
    INSERT INTO social_access_events (id, tenant_id, actor, action, account_id, details)
    VALUES (
        gen_random_uuid(),
        NEW.tenant_id,
        event_actor,
        event_action,
        NEW.id,
        jsonb_build_object(
            'channel', NEW.channel,
            'provider_account_id', NEW.provider_account_id,
            'from_state', CASE WHEN TG_OP = 'UPDATE' THEN OLD.state END,
            'to_state', NEW.state,
            'missing_permissions', to_jsonb(NEW.missing_permissions),
            'capability_version', NEW.capability_version
        )
    );
    RETURN NULL;
END;
$$
"""


def _timestamps() -> list[sa.Column[object]]:
    return [
        sa.Column("created_by", sa.String(length=128), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
    ]


def _named_table(name: str) -> None:
    op.create_table(
        name,
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("name", sa.String(length=120), nullable=False),
        sa.Column("name_key", sa.String(length=120), nullable=False),
        sa.Column("description", sa.String(length=500), nullable=True),
        *_timestamps(),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"], name=f"fk_{name}_tenant_id_tenants"),
        sa.PrimaryKeyConstraint("id", name=f"pk_{name}"),
        sa.UniqueConstraint("tenant_id", "id", name=f"uq_{name}_tenant_id_id"),
        sa.UniqueConstraint("tenant_id", "name_key", name=f"uq_{name}_tenant_id_name_key"),
    )


def upgrade() -> None:
    _named_table("social_sets")
    _named_table("access_groups")
    op.create_table(
        "social_set_accounts",
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("account_id", sa.Uuid(), nullable=False),
        sa.Column("social_set_id", sa.Uuid(), nullable=False),
        sa.Column("added_by", sa.String(length=128), nullable=False),
        sa.Column(
            "added_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "social_set_id"],
            ["social_sets.tenant_id", "social_sets.id"],
            name="fk_social_set_accounts_tenant_id_social_sets",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "account_id"],
            ["channel_accounts.tenant_id", "channel_accounts.id"],
            name="fk_social_set_accounts_tenant_id_channel_accounts",
        ),
        sa.PrimaryKeyConstraint("tenant_id", "account_id", name="pk_social_set_accounts"),
    )
    op.create_index(
        "ix_social_set_accounts_tenant_id_social_set_id",
        "social_set_accounts",
        ["tenant_id", "social_set_id"],
    )
    op.create_table(
        "access_group_members",
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("group_id", sa.Uuid(), nullable=False),
        sa.Column("user_sub", sa.String(length=128), nullable=False),
        sa.Column("added_by", sa.String(length=128), nullable=False),
        sa.Column(
            "added_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "group_id"],
            ["access_groups.tenant_id", "access_groups.id"],
            name="fk_access_group_members_tenant_id_access_groups",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "user_sub"],
            ["memberships.tenant_id", "memberships.user_sub"],
            name="fk_access_group_members_tenant_id_memberships",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint(
            "tenant_id", "group_id", "user_sub", name="pk_access_group_members"
        ),
    )
    op.create_index(
        "ix_access_group_members_tenant_id_user_sub",
        "access_group_members",
        ["tenant_id", "user_sub"],
    )
    op.create_table(
        "access_group_grants",
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("group_id", sa.Uuid(), nullable=False),
        sa.Column("social_set_id", sa.Uuid(), nullable=False),
        sa.Column(
            "permission",
            sa.Enum("view", "publish", name="setpermission", native_enum=False, length=32),
            nullable=False,
        ),
        sa.Column("granted_by", sa.String(length=128), nullable=False),
        sa.Column(
            "granted_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "group_id"],
            ["access_groups.tenant_id", "access_groups.id"],
            name="fk_access_group_grants_tenant_id_access_groups",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "social_set_id"],
            ["social_sets.tenant_id", "social_sets.id"],
            name="fk_access_group_grants_tenant_id_social_sets",
        ),
        sa.PrimaryKeyConstraint(
            "tenant_id", "group_id", "social_set_id", name="pk_access_group_grants"
        ),
    )
    op.create_index(
        "ix_access_group_grants_tenant_id_social_set_id",
        "access_group_grants",
        ["tenant_id", "social_set_id"],
    )
    op.create_table(
        "social_entitlements",
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("max_connected_accounts", sa.Integer(), nullable=True),
        sa.Column("max_social_sets", sa.Integer(), nullable=True),
        sa.Column("max_accounts_per_set", sa.Integer(), nullable=True),
        sa.Column("updated_by", sa.String(length=128), nullable=False),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "max_connected_accounts >= 0",
            name="ck_social_entitlements_max_connected_accounts_non_negative",
        ),
        sa.CheckConstraint(
            "max_social_sets >= 0", name="ck_social_entitlements_max_social_sets_non_negative"
        ),
        sa.CheckConstraint(
            "max_accounts_per_set >= 0",
            name="ck_social_entitlements_max_accounts_per_set_non_negative",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id"], ["tenants.id"], name="fk_social_entitlements_tenant_id_tenants"
        ),
        sa.PrimaryKeyConstraint("tenant_id", name="pk_social_entitlements"),
    )
    op.create_table(
        "social_access_events",
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column(
            "occurred_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("clock_timestamp()"),
            nullable=False,
        ),
        sa.Column("actor", sa.String(length=128), nullable=True),
        sa.Column(
            "action",
            sa.Enum(*EVENT_ACTIONS, name="accesseventaction", native_enum=False, length=32),
            nullable=False,
        ),
        sa.Column("account_id", sa.Uuid(), nullable=True),
        sa.Column("social_set_id", sa.Uuid(), nullable=True),
        sa.Column("group_id", sa.Uuid(), nullable=True),
        sa.Column("subject_sub", sa.String(length=128), nullable=True),
        sa.Column(
            "details",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id"], ["tenants.id"], name="fk_social_access_events_tenant_id_tenants"
        ),
        sa.PrimaryKeyConstraint("id", name="pk_social_access_events"),
    )
    op.create_index(
        "ix_social_access_events_tenant_id_account_id_occurred_at",
        "social_access_events",
        ["tenant_id", "account_id", "occurred_at"],
    )
    op.create_index(
        "ix_social_access_events_tenant_id_social_set_id_occurred_at",
        "social_access_events",
        ["tenant_id", "social_set_id", "occurred_at"],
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

    op.execute(ACCOUNT_HISTORY_FUNCTION)
    op.execute(
        "CREATE TRIGGER channel_account_history AFTER INSERT OR UPDATE ON channel_accounts "
        "FOR EACH ROW EXECUTE FUNCTION record_channel_account_change()"
    )


def downgrade() -> None:
    # Destroys sets, groups, grants, limits and the access history; accounts are kept.
    op.execute("DROP TRIGGER channel_account_history ON channel_accounts")
    op.execute("DROP FUNCTION record_channel_account_change()")
    for table in ("channel_accounts", "memberships", "membership_studies"):
        op.execute(f"REVOKE {WORKER_GRANTS[table]} ON {table} FROM {WORKER_ROLE}")
    op.drop_table("social_access_events")
    op.drop_table("social_entitlements")
    op.drop_table("access_group_grants")
    op.drop_table("access_group_members")
    op.drop_table("social_set_accounts")
    op.drop_table("access_groups")
    op.drop_table("social_sets")
