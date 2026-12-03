"""Analytics (NRC-45): indexes for one tenant's jobs and validation runs over a time range.

The analytics endpoints aggregate live from jobs, credit_reservations, assets and
validation_runs; they add no tables, so no new RLS policy or grant is needed (marketing_app
already reads all four). Every analytics query filters by tenant_id and a created_at range, so
these two indexes keep it off a scan of the tenant's whole history.

Locking: the indexes are built CONCURRENTLY, outside a transaction (autocommit block), so writes
to jobs and validation_runs never wait for the build. That is also why this migration does
nothing else. A build that fails leaves an INVALID index behind; IF NOT EXISTS would then skip
it, so drop it by hand (DROP INDEX CONCURRENTLY <name>) before running the upgrade again.

Revision ID: c4e8a2f61d37
Revises: a7c41e5b9d30
Create Date: 2026-12-01 10:00:00.000000
"""

from collections.abc import Sequence

from alembic import op

revision: str = "c4e8a2f61d37"
down_revision: str | None = "a7c41e5b9d30"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

INDEXES = (
    ("ix_jobs_tenant_id_created_at", "jobs"),
    ("ix_validation_runs_tenant_id_created_at", "validation_runs"),
)


def upgrade() -> None:
    with op.get_context().autocommit_block():
        for name, table in INDEXES:
            op.create_index(
                name,
                table,
                ["tenant_id", "created_at"],
                unique=False,
                if_not_exists=True,
                postgresql_concurrently=True,
            )


def downgrade() -> None:
    with op.get_context().autocommit_block():
        for name, table in reversed(INDEXES):
            op.drop_index(name, table_name=table, if_exists=True, postgresql_concurrently=True)
