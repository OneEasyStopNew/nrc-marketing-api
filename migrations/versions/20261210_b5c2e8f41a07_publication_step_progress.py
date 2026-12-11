"""Step progress on publication attempts (NRC-34 Threads, NRC-36 LinkedIn, NRC-71 X).

The Threads, LinkedIn and X publishers are step machines: each call makes at most one provider
write and returns a progress (provider ids, the "post requested" mark, deadlines) that must be
stored before the next call. It is kept as JSONB in publication_attempts.provider_progress, one
per attempt; a retry starts a new attempt with none.

The worker's pre-dispatch account check for Threads (threads_accounts.load_publish_target) may
refresh a token and so also writes capability_version: marketing_worker gets column-level UPDATE
on that one column too (the others it writes were granted by the LinkedIn and YouTube revisions).

No new table or policy: RLS and the table grants cover the new column. A nullable column without
a default is a catalog-only change.

down_revision is this branch's head for development. It gets re-pointed to the end of the
release chain before merge (docs/merge-order.md).

Revision ID: b5c2e8f41a07
Revises: 7d3e5a91c2b4
Create Date: 2026-12-10 16:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "b5c2e8f41a07"
down_revision: str | None = "7d3e5a91c2b4"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLE = "publication_attempts"
WORKER_ROLE = "marketing_worker"


def upgrade() -> None:
    op.add_column(
        TABLE,
        sa.Column("provider_progress", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    )
    op.execute(f"GRANT UPDATE (capability_version) ON channel_accounts TO {WORKER_ROLE}")


def downgrade() -> None:
    # Drops the step progress of Threads, LinkedIn and X attempts; posts already live stay live.
    op.execute(f"REVOKE UPDATE (capability_version) ON channel_accounts FROM {WORKER_ROLE}")
    op.drop_column(TABLE, "provider_progress")
