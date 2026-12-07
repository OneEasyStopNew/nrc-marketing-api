"""Converted assets: an upload re-encoded for one Instagram creative version (NRC-15).

Instagram takes baseline JPEG only (no PNG, no MPO from phones), 4:5 to 1.91:1, up to 1440 px
wide. An uploaded image attached to an Instagram creative version is re-encoded once, before
validation and approval, and stored as a new assets row with origin 'converted': its own
object, mime_type image/jpeg, the creative version set (so it is that version's image), and
upload_id naming the upload it came from (so its usage authorization still applies). The
uploaded asset is never changed.

No new column. Two constraint changes on assets:
- lineage_matches_origin gains the 'converted' case (upload_id <> id, creative version, study,
  no job, JPEG only);
- the unique constraint on upload_id becomes a partial unique index on uploaded rows, since
  several converted rows can come from one upload (one per version it is attached to).

No new table, policy or grant: RLS (tenant_isolation) covers the new rows and the existing
grants already let marketing_app insert and read assets (marketing_worker reads them). The CHECK
is validated against every row once; assets rows are small and few, so the lock is short.

Downgrade fails while converted rows exist (the unique constraint and the old CHECK both refuse
them). They are referenced by validation runs, approvals and publications, so they are never
deleted here: remove them by hand first.

Revision ID: 044192598ab8
Revises: 061e11e0fa9d
Create Date: 2026-12-07 18:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "044192598ab8"
down_revision: str | None = "061e11e0fa9d"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLE = "assets"
CHECK = "lineage_matches_origin"
UNIQUE_UPLOAD = "uq_assets_upload_id"
GENERATED_OR_UPLOADED = (
    "(origin = 'generated' AND creative_id IS NOT NULL AND creative_version IS NOT NULL"
    " AND job_id IS NOT NULL AND upload_id IS NULL AND study_id IS NULL)"
    " OR (origin = 'uploaded' AND upload_id IS NOT NULL AND upload_id = id"
    " AND study_id IS NOT NULL"
    " AND job_id IS NULL)"
)
CONVERTED = (
    " OR (origin = 'converted' AND upload_id IS NOT NULL AND upload_id <> id"
    " AND creative_id IS NOT NULL AND creative_version IS NOT NULL"
    " AND study_id IS NOT NULL AND job_id IS NULL AND mime_type = 'image/jpeg')"
)


def upgrade() -> None:
    op.drop_constraint(op.f(f"ck_{TABLE}_{CHECK}"), TABLE, type_="check")
    op.create_check_constraint(CHECK, TABLE, GENERATED_OR_UPLOADED + CONVERTED)
    op.drop_constraint(UNIQUE_UPLOAD, TABLE, type_="unique")
    op.create_index(
        UNIQUE_UPLOAD,
        TABLE,
        ["upload_id"],
        unique=True,
        postgresql_where=sa.text("origin = 'uploaded'"),
    )


def downgrade() -> None:
    op.drop_index(UNIQUE_UPLOAD, table_name=TABLE)
    op.create_unique_constraint(UNIQUE_UPLOAD, TABLE, ["upload_id"])
    op.drop_constraint(op.f(f"ck_{TABLE}_{CHECK}"), TABLE, type_="check")
    op.create_check_constraint(CHECK, TABLE, GENERATED_OR_UPLOADED)
