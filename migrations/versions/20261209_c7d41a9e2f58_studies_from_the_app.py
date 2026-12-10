"""Studies from the app (NRC-72): the API may create studies and add snapshots.

Until now only the import script (as the database owner) wrote studies; the API role could only
read them. The API now creates a study, adds its next snapshot and gives a new study to the
tenant's members, so marketing_app gets, under the same tenant RLS:

- INSERT on studies, and UPDATE of the title column only (the study shows its latest title);
- INSERT on study_snapshots (snapshots never change: no UPDATE or DELETE);
- INSERT on membership_studies (giving a new study to the tenant's members).

study_snapshots gains who saved each snapshot and how: recorded_via ('script', 'api' or
'import') and recorded_by (the caller's user id; none for the script). Both are null on
snapshots stored before this.

Revision ID: c7d41a9e2f58
Revises: b5d2e8a4c6f1
Create Date: 2026-12-09 21:30:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "c7d41a9e2f58"
down_revision: str | None = "b5d2e8a4c6f1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

APP_ROLE = "marketing_app"
TABLE = "study_snapshots"
CHECK = "recorded_via_known"
RECORDED_VIA = sa.Enum(
    "script", "api", "import", name="studyrecordedvia", native_enum=False, length=32
)
# Names and privileges are these constants, never user input.
GRANTS = (
    ("INSERT, UPDATE (title)", "studies"),
    ("INSERT", "study_snapshots"),
    ("INSERT", "membership_studies"),
)


def upgrade() -> None:
    op.add_column(TABLE, sa.Column("recorded_via", RECORDED_VIA, nullable=True))
    op.add_column(TABLE, sa.Column("recorded_by", sa.String(length=200), nullable=True))
    op.create_check_constraint(
        op.f(f"ck_{TABLE}_{CHECK}"), TABLE, "recorded_via IN ('script', 'api', 'import')"
    )
    for privileges, table in GRANTS:
        op.execute(f"GRANT {privileges} ON {table} TO {APP_ROLE}")


def downgrade() -> None:
    for privileges, table in reversed(GRANTS):
        op.execute(f"REVOKE {privileges} ON {table} FROM {APP_ROLE}")
    op.drop_constraint(op.f(f"ck_{TABLE}_{CHECK}"), TABLE, type_="check")
    op.drop_column(TABLE, "recorded_by")
    op.drop_column(TABLE, "recorded_via")
