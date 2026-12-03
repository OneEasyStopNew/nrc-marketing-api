"""Validation jobs carry their reuse key (NRC-7, F74).

An equal validation request made while a job is still queued or running joins that job instead
of queueing a second paid one. jobs gets a nullable reuse_key and a partial index on in-flight
jobs that have one. Expand-only: a new nullable column; existing jobs keep NULL and are never
joined. Grants are table-level and unchanged.

Revision ID: 9b2e6d4f1a57
Revises: 7d3f1b9c2e40
Create Date: 2026-11-30 16:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "9b2e6d4f1a57"
down_revision: str | None = "7d3f1b9c2e40"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

ACTIVE_WITH_KEY = "reuse_key IS NOT NULL AND state IN ('QUEUED', 'RUNNING')"


def upgrade() -> None:
    op.add_column("jobs", sa.Column("reuse_key", sa.String(length=64), nullable=True))
    op.create_index(
        "ix_jobs_active_reuse_key",
        "jobs",
        ["tenant_id", "reuse_key"],
        postgresql_where=sa.text(ACTIVE_WITH_KEY),
    )


def downgrade() -> None:
    op.drop_index(
        "ix_jobs_active_reuse_key", table_name="jobs", postgresql_where=sa.text(ACTIVE_WITH_KEY)
    )
    op.drop_column("jobs", "reuse_key")
