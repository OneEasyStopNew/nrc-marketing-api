"""Upload cleanup job (NRC-3): media_uploads cleanup columns, deletion audit, two functions.

media_uploads (expand only, nothing backfilled):
- rejected_at: when an upload was rejected. Rows rejected before this column existed keep it
  NULL; the cleanup counts their retention from updated_at instead.
- bytes_deleted_at: set once the job confirmed no version of the object is left.
- cleanup_attempts: failed cleanups, for the error log; the job keeps retrying.
- retention_hold: set by an operator only (no API); the job never touches a held upload.

storage_cleanup_audit records every object version the job deleted. It mixes tenants and holds
objects no upload or asset knows (strays), so it has no RLS. marketing_worker may only insert;
marketing_app gets nothing; operators read it as the owner.

The worker runs as marketing_worker, which sees one tenant at a time. Two SECURITY DEFINER
functions give it exactly what it needs across tenants, ids and keys only, like
lease_media_uploads(): upload_cleanup_candidates() (uploads due for cleanup) and
storage_keys_referenced() (which keys and pinned versions any upload or asset still uses). The
cleanup_reference policy on assets lets the function owner read every tenant's assets for the
second; media_uploads already has media_upload_lease for the owner.

Revision ID: ea46d377f8cb
Revises: f2eca7d3fca2
Create Date: 2026-12-01 16:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "ea46d377f8cb"
down_revision: str | None = "f2eca7d3fca2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

WORKER_ROLE = "marketing_worker"
UPLOADS = "media_uploads"
AUDIT = "storage_cleanup_audit"
CANDIDATES_FUNCTION = "upload_cleanup_candidates(integer, integer, integer, integer)"
REFERENCED_FUNCTION = "storage_keys_referenced(text, text[])"
CLEANUP_INDEX = "ix_media_uploads_cleanup"
CLEANUP_DUE = sa.text(
    "state IN ('PENDING_UPLOAD', 'EXPIRED', 'REJECTED') AND bytes_deleted_at IS NULL"
)
CLEANUP_REASONS = (
    "UPLOAD_EXPIRED",
    "MALWARE_REJECTED",
    "REJECTED_RETENTION",
    "STRAY_OBJECT",
    "STRAY_VERSION",
)

# Creative-media uploads only: policy-source files (NRC-4) are kept. batch is clamped to 1..1000
# and each retention to 0 or more, whatever the caller passes. Ordered so uploads that failed
# before go last, and older ones first. Ids only.
CREATE_CANDIDATES_FUNCTION = """
CREATE FUNCTION upload_cleanup_candidates(
    batch integer,
    pending_retention_seconds integer,
    malware_retention_seconds integer,
    rejected_retention_seconds integer
)
RETURNS TABLE (upload_id uuid, tenant_id uuid)
LANGUAGE sql VOLATILE SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
    SELECT u.id, u.tenant_id
    FROM public.media_uploads AS u
    WHERE u.purpose = 'creative_media'
      AND NOT u.retention_hold
      AND u.bytes_deleted_at IS NULL
      AND (
        (u.state = 'PENDING_UPLOAD'
         AND u.upload_url_expires_at
             + make_interval(secs => GREATEST(pending_retention_seconds, 0))
             <= clock_timestamp())
        OR u.state = 'EXPIRED'
        OR (u.state = 'REJECTED' AND u.reason_code = 'MALWARE_DETECTED'
            AND COALESCE(u.rejected_at, u.updated_at)
                + make_interval(secs => GREATEST(malware_retention_seconds, 0))
                <= clock_timestamp())
        OR (u.state = 'REJECTED' AND u.reason_code IS DISTINCT FROM 'MALWARE_DETECTED'
            AND COALESCE(u.rejected_at, u.updated_at)
                + make_interval(secs => GREATEST(rejected_retention_seconds, 0))
                <= clock_timestamp())
      )
    ORDER BY u.cleanup_attempts, u.upload_url_expires_at, u.id
    LIMIT LEAST(GREATEST(batch, 1), 1000)
$$
"""

# Every key in the bucket that an upload or asset of any tenant uses, with its pinned version.
# keep_all means no version of the key may go as a stray: no version is pinned, the upload is
# held, or it is not READY (pending, in inspection, or left to the per-upload cleanup, which
# deletes or keeps all of its versions itself).
CREATE_REFERENCED_FUNCTION = """
CREATE FUNCTION storage_keys_referenced(bucket text, keys text[])
RETURNS TABLE (s3_key text, s3_version_id text, keep_all boolean)
LANGUAGE sql STABLE SECURITY DEFINER
SET search_path = pg_catalog, public, pg_temp
AS $$
    SELECT u.s3_key::text, u.s3_version_id::text,
           (u.s3_version_id IS NULL OR u.retention_hold OR u.state <> 'READY')
    FROM public.media_uploads AS u
    WHERE u.bucket = storage_keys_referenced.bucket AND u.s3_key = ANY (keys)
    UNION
    SELECT a.s3_key::text, a.s3_version_id::text, a.s3_version_id IS NULL
    FROM public.assets AS a
    WHERE a.bucket = storage_keys_referenced.bucket AND a.s3_key = ANY (keys)
$$
"""


def upgrade() -> None:
    op.add_column(UPLOADS, sa.Column("rejected_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column(UPLOADS, sa.Column("bytes_deleted_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column(
        UPLOADS,
        sa.Column("cleanup_attempts", sa.Integer(), server_default=sa.text("0"), nullable=False),
    )
    op.add_column(
        UPLOADS,
        sa.Column("retention_hold", sa.Boolean(), server_default=sa.text("false"), nullable=False),
    )
    op.create_index(
        CLEANUP_INDEX,
        UPLOADS,
        ["upload_url_expires_at"],
        unique=False,
        postgresql_where=CLEANUP_DUE,
    )

    op.create_table(
        AUDIT,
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
        sa.PrimaryKeyConstraint("id", name=op.f("pk_storage_cleanup_audit")),
    )
    op.create_index("ix_storage_cleanup_audit_created_at", AUDIT, ["created_at"], unique=False)
    # Table, role and function names are the constants above, never user input.
    op.execute(f"GRANT INSERT ON {AUDIT} TO {WORKER_ROLE}")

    op.execute("CREATE POLICY cleanup_reference ON assets FOR SELECT TO CURRENT_USER USING (true)")
    for create, signature in (
        (CREATE_CANDIDATES_FUNCTION, CANDIDATES_FUNCTION),
        (CREATE_REFERENCED_FUNCTION, REFERENCED_FUNCTION),
    ):
        op.execute(create)
        op.execute(f"REVOKE ALL ON FUNCTION {signature} FROM PUBLIC")
        op.execute(f"GRANT EXECUTE ON FUNCTION {signature} TO {WORKER_ROLE}")


def downgrade() -> None:
    op.execute(f"DROP FUNCTION {REFERENCED_FUNCTION}")
    op.execute(f"DROP FUNCTION {CANDIDATES_FUNCTION}")
    op.execute("DROP POLICY cleanup_reference ON assets")
    op.drop_index("ix_storage_cleanup_audit_created_at", table_name=AUDIT)
    op.drop_table(AUDIT)
    op.drop_index(CLEANUP_INDEX, table_name=UPLOADS, postgresql_where=CLEANUP_DUE)
    for column in ("retention_hold", "cleanup_attempts", "bytes_deleted_at", "rejected_at"):
        op.drop_column(UPLOADS, column)
