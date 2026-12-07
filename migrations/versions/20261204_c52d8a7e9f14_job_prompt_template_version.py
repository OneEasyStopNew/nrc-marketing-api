"""Record the style template a generation job was priced with (NRC-10).

jobs.prompt_template_version is set together with the provider estimate. It is NULL for every
existing job and for models without a template, which means the brief was sent as typed. A resend
with the same idempotency key reads it, so a later change of the template switch can't change the
body of a request that was already priced.

Expand-only: one nullable column on a table the roles already have table-level grants on, so no
grant changes.

Revision ID: c52d8a7e9f14
Revises: 3fead7c51ed6
Create Date: 2026-12-04 10:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "c52d8a7e9f14"
down_revision: str | None = "3fead7c51ed6"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("jobs", sa.Column("prompt_template_version", sa.String(length=32), nullable=True))


def downgrade() -> None:
    op.drop_column("jobs", "prompt_template_version")
