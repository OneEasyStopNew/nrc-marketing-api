"""Wire NRC-12's approval guard into publishing (NRC-49).

- marketing_worker runs the dispatch guard (app.services.approvals.assert_dispatch_allowed)
  before every send, so it gets exactly what the guard touches: SELECT on approvals, SELECT and
  INSERT on approval_invalidations (it reads recorded evidence and records new evidence), and
  UPDATE on creatives' updated_at column only, which PostgreSQL requires for the guard's
  SELECT ... FOR UPDATE row lock. The guard never updates a creative.
- publications.approval_id gets its foreign key to approvals. It is added NOT VALID: databases
  that ran NRC-14 before the guard was wired hold publications whose approval ids name nothing
  (all BLOCKED with APPROVAL_GUARD_UNAVAILABLE). New and changed rows are checked; those old rows
  stay as history. Run ``ALTER TABLE publications VALIDATE CONSTRAINT
  fk_publications_tenant_id_approvals`` once they are gone.
- publications.simulated and publication_attempts.simulated mark sends made by the labelled
  simulator (PUBLISHING_MODE=simulator, the demo fallback). Constant defaults: no table rewrite.

Revision ID: d8a41f6c2b37
Revises: 2f8f82d7391c
Create Date: 2026-12-02 12:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "d8a41f6c2b37"
down_revision: str | None = "2f8f82d7391c"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

WORKER_ROLE = "marketing_worker"
# Table -> privileges; names and privileges are constants, never user input.
WORKER_GRANTS = {
    "approvals": "SELECT",
    "approval_invalidations": "SELECT, INSERT",
    "creatives": "UPDATE (updated_at)",
}
APPROVAL_FK = "fk_publications_tenant_id_approvals"
SIMULATED_TABLES = ("publications", "publication_attempts")


def upgrade() -> None:
    for table, privileges in WORKER_GRANTS.items():
        op.execute(f"GRANT {privileges} ON {table} TO {WORKER_ROLE}")
    op.create_foreign_key(
        APPROVAL_FK,
        "publications",
        "approvals",
        ["tenant_id", "approval_id"],
        ["tenant_id", "id"],
        postgresql_not_valid=True,
    )
    for table in SIMULATED_TABLES:
        op.add_column(
            table,
            sa.Column("simulated", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        )


def downgrade() -> None:
    for table in SIMULATED_TABLES:
        op.drop_column(table, "simulated")
    op.drop_constraint(APPROVAL_FK, "publications", type_="foreignkey")
    for table, privileges in WORKER_GRANTS.items():
        op.execute(f"REVOKE {privileges} ON {table} FROM {WORKER_ROLE}")
