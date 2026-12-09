"""A study's IRB number is optional for ads (NRC-65).

NRC decided on 7 Dec that most posts need no IRB number: their regulatory team handles IRB by
email and the module only flags it, never blocks. study_ad_settings.irb_number becomes nullable;
the monthly spend cap stays required. Dropping NOT NULL is a catalog-only change: no rewrite,
no backfill, and the existing grants and RLS policy cover the column as before.

Downgrade (local and test databases only) fills NULLs with a placeholder before restoring
NOT NULL. FORCE row level security is lifted around that UPDATE so the owner sees every
tenant's rows, as in 8e41b6d0a7c3.

Revision ID: 057e0b4c6512
Revises: b5d2e8a4c6f1
Create Date: 2026-12-09 10:00:00.000000
"""

from collections.abc import Iterator, Sequence
from contextlib import contextmanager

import sqlalchemy as sa
from alembic import op

revision: str = "057e0b4c6512"
down_revision: str | None = "b5d2e8a4c6f1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLE = "study_ad_settings"
IRB_NUMBER_MAX_CHARS = 64
# Written only by a downgrade, so a row saved without an IRB number is easy to find afterwards.
DOWNGRADE_PLACEHOLDER = "IRB-NOT-SET"


@contextmanager
def _owner_sees_all_rows(*tables: str) -> Iterator[None]:
    # Table names are this file's constants, never input.
    for table in tables:
        op.execute(f"ALTER TABLE {table} NO FORCE ROW LEVEL SECURITY")
    try:
        yield
    finally:
        for table in tables:
            op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")


def upgrade() -> None:
    op.alter_column(
        TABLE,
        "irb_number",
        existing_type=sa.String(length=IRB_NUMBER_MAX_CHARS),
        nullable=True,
    )


def downgrade() -> None:
    settings = sa.table(TABLE, sa.column("irb_number", sa.String()))
    with _owner_sees_all_rows(TABLE):
        op.execute(
            settings.update()
            .where(settings.c.irb_number.is_(None))
            .values(irb_number=DOWNGRADE_PLACEHOLDER)
        )
    op.alter_column(
        TABLE,
        "irb_number",
        existing_type=sa.String(length=IRB_NUMBER_MAX_CHARS),
        nullable=False,
    )
