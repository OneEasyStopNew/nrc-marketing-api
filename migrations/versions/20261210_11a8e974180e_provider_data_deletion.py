"""Meta and Threads deauthorize and data deletion callbacks (NRC-13).

Meta calls these with only the app-scoped user id of the person who removed the app or asked
for their data to be deleted; it names no tenant. So:

- channel_accounts.provider_user_id: the Meta (Facebook Login) or Threads user whose login
  connected the account. Before this, only the login session kept it (meta_user_id,
  threads_user_id), and nothing tied a bound account back to that session. Backfill: Threads
  accounts are the Threads user themselves (provider_account_id); a Facebook or Instagram account
  takes meta_user_id from the completed login of the same admin that listed it and finished
  closest to its connected_at (within an hour). Accounts with no such login stay NULL until they
  are reconnected.
- data_deletion_requests: one row per data deletion callback, with the confirmation code Meta
  shows the person. Global, no tenant_id: one request can cover accounts in several tenants. It
  holds no personal data: user_ref is an HMAC of the user id keyed with the app secret.
  marketing_app has no privilege on the table; it uses only the three functions below.
- provider_user_tenants(): the tenants holding anything for one provider user (SECURITY DEFINER,
  tenant ids only). The API then acts per tenant under RLS with its existing grants. The new
  owner-only SELECT policies (provider_user_lookup) let the function owner see every tenant.
- scrub_account_event_details(): replaces provider_account_id in one account's history rows
  (social_access_events is otherwise append-only), within the tenant bound by the caller.

down_revision is this branch's head for development. It gets re-pointed to the end of the
release chain before merge (docs/merge-order.md).

Revision ID: 11a8e974180e
Revises: b5d2e8a4c6f1
Create Date: 2026-12-10 10:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "11a8e974180e"
down_revision: str | None = "b5d2e8a4c6f1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

APP_ROLE = "marketing_app"
TABLE = "data_deletion_requests"
LOOKUP_POLICY = "provider_user_lookup"
LOOKUP_TABLES = (
    "channel_accounts",
    "meta_connect_sessions",
    "threads_connect_sessions",
    "social_set_ad_accounts",
)
FUNCTIONS = (
    "provider_user_tenants(text, text)",
    "open_data_deletion_request(text, text, text)",
    "complete_data_deletion_request(uuid, integer)",
    "data_deletion_status(text, text)",
    "scrub_account_event_details(uuid, text)",
)

BACKFILL_THREADS = """
UPDATE channel_accounts SET provider_user_id = provider_account_id
WHERE channel = 'threads' AND provider_user_id IS NULL
"""
BACKFILL_META = """
UPDATE channel_accounts AS a SET provider_user_id = (
    SELECT s.meta_user_id FROM meta_connect_sessions AS s
    WHERE s.tenant_id = a.tenant_id
      AND s.status = 'COMPLETED'
      AND s.meta_user_id IS NOT NULL
      AND s.initiated_by = a.connected_by
      AND (
        s.reconnect_account_id = a.id
        OR s.candidates @> jsonb_build_array(jsonb_build_object(
            'channel', a.channel, 'provider_account_id', a.provider_account_id))
      )
      AND abs(extract(epoch FROM s.completed_at - a.connected_at)) < 3600
    ORDER BY abs(extract(epoch FROM s.completed_at - a.connected_at))
    LIMIT 1
)
WHERE a.channel IN ('facebook', 'instagram') AND a.provider_user_id IS NULL
"""

# provider is 'meta' or 'threads'; anything else finds nothing.
CREATE_TENANTS_FUNCTION = """
CREATE FUNCTION provider_user_tenants(p_provider text, p_user_id text)
RETURNS SETOF uuid
LANGUAGE sql STABLE SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
    SELECT a.tenant_id FROM public.channel_accounts AS a
    WHERE p_provider = 'meta' AND a.channel IN ('facebook', 'instagram')
      AND a.provider_user_id = p_user_id
    UNION
    SELECT s.tenant_id FROM public.meta_connect_sessions AS s
    WHERE p_provider = 'meta' AND s.meta_user_id = p_user_id
    UNION
    SELECT d.tenant_id FROM public.social_set_ad_accounts AS d
    WHERE p_provider = 'meta' AND d.meta_user_id = p_user_id
    UNION
    SELECT a.tenant_id FROM public.channel_accounts AS a
    WHERE p_provider = 'threads' AND a.channel = 'threads'
      AND (a.provider_user_id = p_user_id OR a.provider_account_id = p_user_id)
    UNION
    SELECT s.tenant_id FROM public.threads_connect_sessions AS s
    WHERE p_provider = 'threads' AND s.threads_user_id = p_user_id
$$
"""
# A repeated callback for a request still in progress gets the same row and code back; the
# partial unique index makes that hold under concurrent callbacks too.
CREATE_OPEN_FUNCTION = """
CREATE FUNCTION open_data_deletion_request(p_provider text, p_user_ref text, p_code text)
RETURNS TABLE (request_id uuid, code text)
LANGUAGE plpgsql VOLATILE SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
BEGIN
    INSERT INTO public.data_deletion_requests AS r (id, provider, user_ref, confirmation_code)
    VALUES (gen_random_uuid(), p_provider, p_user_ref, p_code)
    ON CONFLICT (provider, user_ref) WHERE status = 'received' DO NOTHING;
    RETURN QUERY
        SELECT r.id, r.confirmation_code::text FROM public.data_deletion_requests AS r
        WHERE r.provider = p_provider AND r.user_ref = p_user_ref AND r.status = 'received';
END
$$
"""
CREATE_COMPLETE_FUNCTION = """
CREATE FUNCTION complete_data_deletion_request(p_request_id uuid, p_accounts integer)
RETURNS void
LANGUAGE sql VOLATILE SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
    UPDATE public.data_deletion_requests
    SET status = 'completed', accounts_affected = p_accounts, completed_at = clock_timestamp()
    WHERE id = p_request_id AND status = 'received'
$$
"""
CREATE_STATUS_FUNCTION = """
CREATE FUNCTION data_deletion_status(p_provider text, p_code text)
RETURNS text
LANGUAGE sql STABLE SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
    SELECT r.status::text FROM public.data_deletion_requests AS r
    WHERE r.provider = p_provider AND r.confirmation_code = p_code
$$
"""
# SECURITY DEFINER for the UPDATE privilege only: tenant_isolation still applies to the owner,
# so it changes rows of the tenant the caller bound and no other.
CREATE_SCRUB_FUNCTION = """
CREATE FUNCTION scrub_account_event_details(p_account uuid, p_replacement text)
RETURNS integer
LANGUAGE sql VOLATILE SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
    WITH changed AS (
        UPDATE public.social_access_events AS e
        SET details = jsonb_set(e.details, '{provider_account_id}', to_jsonb(p_replacement))
        WHERE e.account_id = p_account AND e.details ? 'provider_account_id'
        RETURNING 1
    )
    SELECT count(*)::integer FROM changed
$$
"""


def upgrade() -> None:
    op.add_column(
        "channel_accounts", sa.Column("provider_user_id", sa.String(length=64), nullable=True)
    )
    # channel_accounts holds a few rows per tenant, so a plain build takes no noticeable lock.
    op.create_index(
        "ix_channel_accounts_provider_user_id",
        "channel_accounts",
        ["provider_user_id"],
        unique=False,
        postgresql_where=sa.text("provider_user_id IS NOT NULL"),
    )
    # FORCE row level security would hide every tenant's rows from the owner; lift it only for
    # the backfill, inside the migration's transaction.
    op.execute("ALTER TABLE channel_accounts NO FORCE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE meta_connect_sessions NO FORCE ROW LEVEL SECURITY")
    op.execute(BACKFILL_THREADS)
    op.execute(BACKFILL_META)
    op.execute("ALTER TABLE meta_connect_sessions FORCE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE channel_accounts FORCE ROW LEVEL SECURITY")

    op.create_table(
        TABLE,
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("provider", sa.String(length=16), nullable=False),
        sa.Column("user_ref", sa.String(length=64), nullable=False),
        sa.Column("confirmation_code", sa.String(length=64), nullable=False),
        sa.Column("status", sa.String(length=16), server_default="received", nullable=False),
        sa.Column("accounts_affected", sa.Integer(), nullable=True),
        sa.Column(
            "received_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "provider IN ('meta', 'threads')", name=op.f("ck_data_deletion_requests_provider")
        ),
        sa.CheckConstraint(
            "status IN ('received', 'completed')", name=op.f("ck_data_deletion_requests_status")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_data_deletion_requests")),
        sa.UniqueConstraint(
            "confirmation_code", name=op.f("uq_data_deletion_requests_confirmation_code")
        ),
    )
    op.create_index(
        "ux_data_deletion_requests_open",
        TABLE,
        ["provider", "user_ref"],
        unique=True,
        postgresql_where=sa.text("status = 'received'"),
    )
    # Read-only and only for the migration owner, which owns provider_user_tenants().
    for table in LOOKUP_TABLES:
        op.execute(
            f"CREATE POLICY {LOOKUP_POLICY} ON {table} FOR SELECT TO CURRENT_USER USING (true)"
        )
    for statement in (
        CREATE_TENANTS_FUNCTION,
        CREATE_OPEN_FUNCTION,
        CREATE_COMPLETE_FUNCTION,
        CREATE_STATUS_FUNCTION,
        CREATE_SCRUB_FUNCTION,
    ):
        op.execute(statement)
    for function in FUNCTIONS:
        op.execute(f"REVOKE ALL ON FUNCTION {function} FROM PUBLIC")
        op.execute(f"GRANT EXECUTE ON FUNCTION {function} TO {APP_ROLE}")


def downgrade() -> None:
    # Forgets every deletion request and its confirmation code; the deletions themselves stay.
    for function in FUNCTIONS:
        op.execute(f"DROP FUNCTION {function}")
    for table in LOOKUP_TABLES:
        op.execute(f"DROP POLICY {LOOKUP_POLICY} ON {table}")
    op.drop_index("ux_data_deletion_requests_open", table_name=TABLE)
    op.drop_table(TABLE)
    op.drop_index("ix_channel_accounts_provider_user_id", table_name="channel_accounts")
    op.drop_column("channel_accounts", "provider_user_id")
