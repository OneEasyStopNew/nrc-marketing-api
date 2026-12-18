"""Emails for Meta ad policy alerts and ad pacing (NRC-100).

- alert_recipients: the addresses that get a tenant's alert emails, one row per (tenant, address).
  Same tenant pattern as the other tables (RLS on app.tenant_id, ENABLE + FORCE). The addresses
  are personal data and no route reads or writes them: an owner ops script keeps them, so
  marketing_app gets no grant at all; marketing_worker, which sends the email, gets SELECT only.
  The CHECK keeps every address in lower case, so one address cannot be stored twice.
- policy_alerts.email_queued_at: when the alert's email was queued; NULL means not queued yet.
  Rows that exist now are filled with the migration time, so switching email on sends no backlog.
  policy_alerts has FORCE row level security, so an UPDATE by the migration role could silently
  see no rows; instead the column is added with a server default of now(), which PostgreSQL
  applies to every existing row without reading them through the policy, and the default is
  dropped in the same migration so new alerts start with NULL. marketing_app keeps its table-wide
  SELECT and its UPDATE on the two dismissal columns only: it cannot write the new column;
  marketing_worker has table-wide UPDATE already.
- ad_campaigns.pacing_email_queued_at: when an "ahead of budget" email was last queued for the
  campaign; NULL means never. No fill and no default. The worker already has UPDATE on the table
  and the API only SELECT, so no grant changes.
- ad_campaigns.pacing_email_owed: an email about the campaign's current pacing state is still to be
  queued. The sync writes it together with the state. False for every existing row, so campaigns
  that are over budget now send no backlog.
- The "alert_email.send" outbox event has no job (its alert rows are its own record, as for
  "analytics_export.run" in 301954e06776), so the job_id_unless_domain_event CHECK on
  outbox_events gains that prefix. The new CHECK is looser than the old one, so every existing
  row passes it, but it is still added NOT VALID and validated in its own transaction so the scan
  does not run under the lock that the swap holds.

Order and recovery. The CHECK swap runs first, then VALIDATE in an autocommit block (which commits
everything before it, as the other migrations that use one do), then the rest in a transaction
that also stamps the revision. Nothing in the first two steps depends on the later ones, and the
swap drops the CHECK by name before adding it, so if the validation is interrupted, or the later
steps fail, running `alembic upgrade head` again starts over cleanly: no manual repair is needed.

Revision ID: 6793b6588dec
Revises: a4c9e2f17b30
Create Date: 2026-12-17 14:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "6793b6588dec"
down_revision: str | None = "a4c9e2f17b30"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

WORKER_ROLE = "marketing_worker"
TABLE = "alert_recipients"
CURRENT_TENANT = "NULLIF(current_setting('app.tenant_id', true), '')::uuid"
OUTBOX_CHECK = "job_id_unless_domain_event"
OUTBOX_CHECK_NAME = f"ck_outbox_events_{OUTBOX_CHECK}"
OLD_JOB_ID_CHECK = (
    "job_id IS NOT NULL OR event_type ~ '^(policy_bundle|study|draft|analytics_export)\\.'"
)
NEW_JOB_ID_CHECK = (
    "job_id IS NOT NULL"
    " OR event_type ~ '^(policy_bundle|study|draft|analytics_export|alert_email)\\.'"
)
ALERT_EMAIL_EVENT = "alert_email.send"


def _swap_outbox_check(check: str, *, delete_event: bool) -> None:
    # Constraint, table and event names are the constants above, never user input.
    op.execute(f"ALTER TABLE outbox_events DROP CONSTRAINT IF EXISTS {OUTBOX_CHECK_NAME}")
    if delete_event:
        # The stricter CHECK refuses these rows. The migration role is subject to FORCE row level
        # security, which would hide the rows from the DELETE, so it is off for this statement.
        op.execute("ALTER TABLE outbox_events NO FORCE ROW LEVEL SECURITY")
        try:
            op.get_bind().execute(
                sa.text("DELETE FROM outbox_events WHERE event_type = :event_type"),
                {"event_type": ALERT_EMAIL_EVENT},
            )
        finally:
            op.execute("ALTER TABLE outbox_events FORCE ROW LEVEL SECURITY")
    op.execute(
        f"ALTER TABLE outbox_events ADD CONSTRAINT {OUTBOX_CHECK_NAME} CHECK ({check}) NOT VALID"
    )
    with op.get_context().autocommit_block():
        op.execute(f"ALTER TABLE outbox_events VALIDATE CONSTRAINT {OUTBOX_CHECK_NAME}")


def upgrade() -> None:
    _swap_outbox_check(NEW_JOB_ID_CHECK, delete_event=False)

    op.create_table(
        TABLE,
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("email", sa.String(length=254), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("created_by", sa.String(length=128), nullable=False),
        sa.CheckConstraint(
            "email = lower(email)", name=op.f("ck_alert_recipients_email_lowercase")
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id"], ["tenants.id"], name=op.f("fk_alert_recipients_tenant_id_tenants")
        ),
        sa.PrimaryKeyConstraint("tenant_id", "email", name=op.f("pk_alert_recipients")),
    )
    op.execute(f"ALTER TABLE {TABLE} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {TABLE} FORCE ROW LEVEL SECURITY")
    op.execute(
        f"CREATE POLICY tenant_isolation ON {TABLE} "
        f"USING (tenant_id = {CURRENT_TENANT}) WITH CHECK (tenant_id = {CURRENT_TENANT})"
    )
    # No grant to marketing_app on purpose: addresses are personal data and no route reads them.
    op.execute(f"GRANT SELECT ON {TABLE} TO {WORKER_ROLE}")

    # Existing alerts count as already emailed (the default stamps them with this migration's
    # time); the default goes again so a new alert starts as not queued.
    op.add_column(
        "policy_alerts",
        sa.Column(
            "email_queued_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=True,
        ),
    )
    op.alter_column("policy_alerts", "email_queued_at", server_default=None)

    op.add_column(
        "ad_campaigns",
        sa.Column("pacing_email_queued_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "ad_campaigns",
        sa.Column(
            "pacing_email_owed", sa.Boolean(), server_default=sa.text("false"), nullable=False
        ),
    )


def downgrade() -> None:
    # The addresses were entered by people, so they are never dropped silently. The count has to
    # see every tenant's rows, and the migration role is subject to FORCE row level security.
    op.execute(f"ALTER TABLE {TABLE} NO FORCE ROW LEVEL SECURITY")
    try:
        recipients = op.get_bind().scalar(sa.text(f"SELECT count(*) FROM {TABLE}"))  # noqa: S608
    finally:
        op.execute(f"ALTER TABLE {TABLE} FORCE ROW LEVEL SECURITY")
    if recipients:
        raise RuntimeError(
            f"Refusing to downgrade {revision}: {recipients} alert recipient address(es) are"
            " stored, and dropping the table would lose them. Export them with the alert"
            " recipients ops script, then delete the rows as the table owner, first."
        )

    # Forgets when each alert's email and each campaign's pacing email was queued, and any alert
    # email still waiting in the outbox. Running the upgrade again stamps every alert as already
    # emailed. The CHECK goes back first, so a failure leaves a state this can be re-run from.
    _swap_outbox_check(OLD_JOB_ID_CHECK, delete_event=True)

    op.drop_column("ad_campaigns", "pacing_email_owed")
    op.drop_column("ad_campaigns", "pacing_email_queued_at")
    op.drop_column("policy_alerts", "email_queued_at")
    op.drop_table(TABLE)
