"""Upload cleanup job (NRC-3): deletion intents and stray-scan cursors.

storage_cleanup_intents: the job commits one row per object version before asking storage to
delete it, then settles the row (outcome DELETED or NOT_DELETED) in the same transaction as the
audit row. A run that dies after storage deleted but before the settle leaves the row open, and
the next run checks storage and settles it, so a deletion can't happen without a durable record.

storage_cleanup_cursors: where the stray scan of each folder stopped, so a run continues where the
previous one ran out of pages instead of starting over (an orphan past the first pages would
otherwise never be reached).

Both mix tenants and objects nobody owns, like storage_cleanup_audit, so neither has RLS.
marketing_worker may read and insert both, may set only the outcome of an intent, and may move a
cursor; it may delete neither. marketing_app gets nothing.

Revision ID: fcb0f851d9f2
Revises: ea46d377f8cb
Create Date: 2026-12-02 12:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "fcb0f851d9f2"
down_revision: str | None = "ea46d377f8cb"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

WORKER_ROLE = "marketing_worker"
INTENTS = "storage_cleanup_intents"
CURSORS = "storage_cleanup_cursors"
OPEN_INTENTS_INDEX = "ix_storage_cleanup_intents_open"
OPEN_INTENTS = sa.text("settled_at IS NULL")
CLEANUP_REASONS = (
    "UPLOAD_EXPIRED",
    "MALWARE_REJECTED",
    "REJECTED_RETENTION",
    "STRAY_OBJECT",
    "STRAY_VERSION",
)
CLEANUP_OUTCOMES = ("DELETED", "NOT_DELETED")


def upgrade() -> None:
    op.create_table(
        INTENTS,
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("run_id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=True),
        sa.Column("upload_id", sa.Uuid(), nullable=True),
        sa.Column("bucket", sa.String(length=63), nullable=False),
        sa.Column("s3_key", sa.String(length=1024), nullable=False),
        sa.Column("s3_version_id", sa.String(length=1024), nullable=False),
        sa.Column("is_delete_marker", sa.Boolean(), nullable=False),
        sa.Column("size_bytes", sa.BigInteger(), nullable=True),
        sa.Column(
            "reason",
            sa.Enum(*CLEANUP_REASONS, name="cleanupreason", native_enum=False, length=32),
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("settled_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "outcome",
            sa.Enum(*CLEANUP_OUTCOMES, name="cleanupoutcome", native_enum=False, length=32),
            nullable=True,
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_storage_cleanup_intents")),
    )
    op.create_index(
        OPEN_INTENTS_INDEX,
        INTENTS,
        ["bucket", "created_at"],
        unique=False,
        postgresql_where=OPEN_INTENTS,
    )
    op.create_table(
        CURSORS,
        sa.Column("bucket", sa.String(length=63), nullable=False),
        sa.Column("prefix", sa.String(length=64), nullable=False),
        sa.Column("dry_run", sa.Boolean(), nullable=False),
        sa.Column("key_marker", sa.String(length=1024), nullable=True),
        sa.Column("version_marker", sa.String(length=1024), nullable=True),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint(
            "bucket", "prefix", "dry_run", name=op.f("pk_storage_cleanup_cursors")
        ),
    )
    # Table and role names are the constants above, never user input.
    op.execute(f"GRANT SELECT, INSERT ON {INTENTS} TO {WORKER_ROLE}")
    op.execute(f"GRANT UPDATE (settled_at, outcome) ON {INTENTS} TO {WORKER_ROLE}")
    op.execute(f"GRANT SELECT, INSERT, UPDATE ON {CURSORS} TO {WORKER_ROLE}")


def downgrade() -> None:
    op.drop_table(CURSORS)
    op.drop_index(OPEN_INTENTS_INDEX, table_name=INTENTS, postgresql_where=OPEN_INTENTS)
    op.drop_table(INTENTS)
