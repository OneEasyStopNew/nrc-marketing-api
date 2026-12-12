"""Approve and publish validation-only creatives (NRC-40 with NRC-12 and NRC-14).

Product decision (NRC-40, 10 Dec): a client's own post that passed its validation report goes
through the same version-bound approval as a generated post and then publishes like any other
approved post. approvals and publications may now belong to a validation-only creative version
instead of a generated one, as jobs and validation_runs may since 8d3a5c1e7f20:

- approvals and publications get client_creative_id and client_creative_version (nullable,
  composite foreign keys to client_creatives and client_creative_versions), creative_id and
  creative_version become nullable, and a CHECK (one_creative) keeps exactly one owner per row.
  Every existing row has a creative, so the CHECKs hold without a backfill.
- approvals: decisions are numbered per validation-only creative too (unique tenant, client
  creative, sequence), the same rule as per generated creative.
- publications: one live publication per validation-only version and account (a partial unique
  index, as uq_publications_active is for generated versions).
- jobs: a validation-only version may own a publication carrier job (kind publication).
- marketing_worker reads client_creatives, client_creative_media and validation_reports and may
  update client_creatives.updated_at: the dispatch guard locks the creative row (FOR UPDATE) and
  re-reads the version, its media and its report before every send, as it does for creatives.

Keys, CHECKs and indexes are added plainly (a short lock and a scan): no production data exists
yet, as for 8d3a5c1e7f20.

Downgrade deletes what belongs to validation-only creatives first: their publications (with
their items and attempts), the attempts' carrier jobs and outbox events, then the invalidations
and the approvals. A post already live on Facebook or Instagram stays there; only its record
here goes, as in 2f8f82d7391c's rollback. An ad run can't name such a publication (ad runs
need a generated creative), so none is deleted; if one did, its foreign key stops the downgrade.

Revision ID: c9e4b7a1d3f6
Revises: f3c7a1d9e5b2
Create Date: 2026-12-10 20:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "c9e4b7a1d3f6"
down_revision: str | None = "f3c7a1d9e5b2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

OWNED_TABLES = ("approvals", "publications")
WORKER_ROLE = "marketing_worker"
# Table -> privileges; names and privileges are constants, never input.
WORKER_GRANTS: dict[str, str] = {
    "client_creatives": "SELECT, UPDATE (updated_at)",
    "client_creative_media": "SELECT",
    "validation_reports": "SELECT",
}
# Job kinds a validation-only version may own, after and before this revision.
CLIENT_JOB_KINDS = "kind IN ('image_validation', 'text_validation', 'publication')"
CLIENT_JOB_KINDS_BEFORE = "kind IN ('image_validation', 'text_validation')"
ACTIVE_CLIENT_PUBLICATION = "uq_publications_active_client"


def _owner_check(client_only: str | None = None) -> str:
    client = (
        "creative_id IS NULL AND creative_version IS NULL"
        " AND client_creative_id IS NOT NULL AND client_creative_version IS NOT NULL"
    )
    if client_only is not None:
        client = f"{client} AND {client_only}"
    return (
        "(creative_id IS NOT NULL AND creative_version IS NOT NULL"
        " AND client_creative_id IS NULL AND client_creative_version IS NULL)"
        f" OR ({client})"
    )


def _replace_job_check(client_only: str) -> None:
    op.drop_constraint(op.f("ck_jobs_one_creative"), "jobs", type_="check")
    op.create_check_constraint(op.f("ck_jobs_one_creative"), "jobs", _owner_check(client_only))


def upgrade() -> None:
    for table in OWNED_TABLES:
        op.add_column(table, sa.Column("client_creative_id", sa.Uuid(), nullable=True))
        op.add_column(table, sa.Column("client_creative_version", sa.Integer(), nullable=True))
        op.alter_column(table, "creative_id", existing_type=sa.Uuid(), nullable=True)
        op.alter_column(table, "creative_version", existing_type=sa.Integer(), nullable=True)
        op.create_foreign_key(
            op.f(f"fk_{table}_tenant_id_client_creatives"),
            table,
            "client_creatives",
            ["tenant_id", "client_creative_id"],
            ["tenant_id", "id"],
        )
        op.create_foreign_key(
            op.f(f"fk_{table}_client_creative_id_client_creative_versions"),
            table,
            "client_creative_versions",
            ["client_creative_id", "client_creative_version"],
            ["creative_id", "version"],
        )
        op.create_check_constraint(op.f(f"ck_{table}_one_creative"), table, _owner_check())
    op.create_unique_constraint(
        op.f("uq_approvals_tenant_id_client_creative_id_sequence"),
        "approvals",
        ["tenant_id", "client_creative_id", "sequence"],
    )
    op.create_index(
        ACTIVE_CLIENT_PUBLICATION,
        "publications",
        ["tenant_id", "client_creative_id", "client_creative_version", "channel_account_id"],
        unique=True,
        postgresql_where=sa.text("client_creative_id IS NOT NULL AND state <> 'CANCELLED'"),
    )
    _replace_job_check(CLIENT_JOB_KINDS)
    for table, privileges in WORKER_GRANTS.items():
        op.execute(f"GRANT {privileges} ON {table} TO {WORKER_ROLE}")


def downgrade() -> None:
    for table, privileges in WORKER_GRANTS.items():
        op.execute(f"REVOKE {privileges} ON {table} FROM {WORKER_ROLE}")
    # Collected before the attempts go; the jobs go after them (attempts reference jobs).
    op.execute(
        "CREATE TEMPORARY TABLE client_publication_jobs AS SELECT job_id FROM"
        " publication_attempts WHERE publication_id IN"
        " (SELECT id FROM publications WHERE client_creative_id IS NOT NULL)"
    )
    op.execute(
        "DELETE FROM publication_items WHERE publication_id IN"
        " (SELECT id FROM publications WHERE client_creative_id IS NOT NULL)"
    )
    op.execute(
        "DELETE FROM publication_attempts WHERE publication_id IN"
        " (SELECT id FROM publications WHERE client_creative_id IS NOT NULL)"
    )
    op.execute("DELETE FROM publications WHERE client_creative_id IS NOT NULL")
    op.execute(
        "DELETE FROM outbox_events WHERE job_id IN (SELECT job_id FROM client_publication_jobs)"
    )
    op.execute("DELETE FROM jobs WHERE id IN (SELECT job_id FROM client_publication_jobs)")
    op.execute("DROP TABLE client_publication_jobs")
    op.execute(
        "DELETE FROM approval_invalidations WHERE approval_id IN"
        " (SELECT id FROM approvals WHERE client_creative_id IS NOT NULL)"
    )
    op.execute("DELETE FROM approvals WHERE client_creative_id IS NOT NULL")
    _replace_job_check(CLIENT_JOB_KINDS_BEFORE)
    op.drop_index(ACTIVE_CLIENT_PUBLICATION, table_name="publications")
    op.drop_constraint(
        op.f("uq_approvals_tenant_id_client_creative_id_sequence"), "approvals", type_="unique"
    )
    for table in reversed(OWNED_TABLES):
        op.drop_constraint(op.f(f"ck_{table}_one_creative"), table, type_="check")
        op.drop_constraint(
            op.f(f"fk_{table}_client_creative_id_client_creative_versions"),
            table,
            type_="foreignkey",
        )
        op.drop_constraint(
            op.f(f"fk_{table}_tenant_id_client_creatives"), table, type_="foreignkey"
        )
        op.alter_column(table, "creative_version", existing_type=sa.Integer(), nullable=False)
        op.alter_column(table, "creative_id", existing_type=sa.Uuid(), nullable=False)
        op.drop_column(table, "client_creative_version")
        op.drop_column(table, "client_creative_id")
