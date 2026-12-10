"""Record whether a job's cost estimate is a quote or a reserve (NRC-43).

Adds jobs.provider_estimate_basis (QUOTE or RESERVE_CEILING), expand-only and nullable. Since
PR #73 a token-priced model that quotes no dollar price (Marketing Studio) is priced at
GENERATION_UNPRICED_RESERVE_USD_PER_IMAGE and saved in the same column as a real quote; the basis
says which it is, so a balance or forecast never reads the reserve as a price. NULL for jobs
priced before this revision are backfilled: the token-priced model (Marketing Studio) could only
be priced at the reserve (before PR #73 such a job failed ESTIMATE_NOT_PRICED), every other model
with an estimate was priced at its quote.

Revision ID: b7e41c9a5d38
Revises: 8985eefe38a6
Create Date: 2026-12-09 18:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "b7e41c9a5d38"
down_revision: str | None = "8985eefe38a6"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


# The token-priced model: the one app.services.providers.pinned_models marks price_is_fixed=False.
BACKFILL = """
UPDATE jobs SET provider_estimate_basis = CASE
    WHEN model = 'marketing-studio/image' THEN 'RESERVE_CEILING' ELSE 'QUOTE' END
WHERE provider_cost_estimate_usd_micros IS NOT NULL AND provider_estimate_basis IS NULL
"""


def upgrade() -> None:
    op.add_column("jobs", sa.Column("provider_estimate_basis", sa.String(length=32), nullable=True))
    op.execute(BACKFILL)


def downgrade() -> None:
    op.drop_column("jobs", "provider_estimate_basis")
