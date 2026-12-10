"""Publication batches: one post to several accounts with one publish (NRC-68).

- publication_batches: one row per POST /publication-batches, written once with its publications
  in the same transaction and never changed. channel_account_ids keeps the request order.
  marketing_app SELECT, INSERT; the worker never reads it.
- publications.batch_id: the batch a publication was created in, null for one created on its
  own (every existing row). Composite foreign key on (tenant_id, batch_id), and a partial index
  for listing a batch's publications. The existing grants and RLS of publications cover it.

Same tenant pattern as the other tables: RLS ENABLE + FORCE with the tenant_isolation policy.
The new table is empty and the column is nullable without a default, so nothing is rewritten.

BEFORE MERGE: down_revision points at b5d2e8a4c6f1 (NRC-12 ad IRB), main's head when main was
merged into the NRC-26 branch, so there is a single head and the tests run. Re-point it to the
end of the release chain (after 578e64c25f2e and the NRC-43 migration) when rebasing onto it.

Revision ID: 3d8bbc19d42b
Revises: b5d2e8a4c6f1
Create Date: 2026-12-10 10:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "3d8bbc19d42b"
down_revision: str | None = "b5d2e8a4c6f1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

APP_ROLE = "marketing_app"
CURRENT_TENANT = "NULLIF(current_setting('app.tenant_id', true), '')::uuid"
TABLE = "publication_batches"
PUBLICATIONS = "publications"
MAX_ACCOUNTS = 10


def upgrade() -> None:
    op.create_table(
        TABLE,
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("creative_id", sa.Uuid(), nullable=False),
        sa.Column("creative_version", sa.Integer(), nullable=False),
        sa.Column("approval_id", sa.Uuid(), nullable=False),
        sa.Column("channel_account_ids", postgresql.ARRAY(sa.Uuid()), nullable=False),
        sa.Column("correlation_id", sa.String(length=128), nullable=False),
        sa.Column("created_by", sa.String(length=128), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            f"cardinality(channel_account_ids) BETWEEN 1 AND {MAX_ACCOUNTS}",
            name=op.f("ck_publication_batches_account_count"),
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "creative_id"],
            ["creatives.tenant_id", "creatives.id"],
            name=op.f("fk_publication_batches_tenant_id_creatives"),
        ),
        sa.ForeignKeyConstraint(
            ["creative_id", "creative_version"],
            ["creative_versions.creative_id", "creative_versions.version"],
            name=op.f("fk_publication_batches_creative_id_creative_versions"),
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "approval_id"],
            ["approvals.tenant_id", "approvals.id"],
            name=op.f("fk_publication_batches_tenant_id_approvals"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_publication_batches")),
        sa.UniqueConstraint("tenant_id", "id", name=op.f("uq_publication_batches_tenant_id_id")),
    )
    # Names are the constants above, never user input.
    op.execute(f"ALTER TABLE {TABLE} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {TABLE} FORCE ROW LEVEL SECURITY")
    op.execute(
        f"CREATE POLICY tenant_isolation ON {TABLE} "
        f"USING (tenant_id = {CURRENT_TENANT}) WITH CHECK (tenant_id = {CURRENT_TENANT})"
    )
    op.execute(f"GRANT SELECT, INSERT ON {TABLE} TO {APP_ROLE}")
    op.add_column(PUBLICATIONS, sa.Column("batch_id", sa.Uuid(), nullable=True))
    op.create_foreign_key(
        op.f("fk_publications_tenant_id_publication_batches"),
        PUBLICATIONS,
        TABLE,
        ["tenant_id", "batch_id"],
        ["tenant_id", "id"],
    )
    op.create_index(
        "ix_publications_tenant_id_batch_id",
        PUBLICATIONS,
        ["tenant_id", "batch_id"],
        unique=False,
        postgresql_where=sa.text("batch_id IS NOT NULL"),
    )


def downgrade() -> None:
    # Forgets which publications were created together; every publication, its attempts and any
    # post already live stay as they are.
    op.drop_index(
        "ix_publications_tenant_id_batch_id",
        table_name=PUBLICATIONS,
        postgresql_where=sa.text("batch_id IS NOT NULL"),
    )
    op.drop_constraint(
        op.f("fk_publications_tenant_id_publication_batches"), PUBLICATIONS, type_="foreignkey"
    )
    op.drop_column(PUBLICATIONS, "batch_id")
    op.drop_table(TABLE)
