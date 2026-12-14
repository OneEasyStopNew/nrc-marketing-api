"""Image validation of validation-only uploads (NRC-40 with NRC-8).

An image validation job and its run may now belong to a validation-only creative version
(client_creatives / client_creative_versions) instead of a generated creative version. jobs and
validation_runs get client_creative_id and client_creative_version (nullable, composite foreign
keys to client_creatives and client_creative_versions), creative_id and creative_version become
nullable, and a CHECK keeps exactly one owner per row: a generated creative version, or a
validation-only one for image validation only (job kind image_validation, run input kind image).
Every existing row has a creative, so the CHECK holds without a backfill. The keys, CHECK and
indexes are added plainly (a short lock and a scan): no production data exists yet, as for
NRC-8's pins (c5a8e3f7b1d2).

marketing_worker gets SELECT on client_creative_versions: the image validation worker reads the
version's language, channel, post format and study snapshot, as it reads creative_versions for a
generated creative. Table-level, read only; RLS (tenant_isolation) applies as on every table.

Downgrade deletes the validation-only image jobs and runs (and their outbox events and spend) before
creative_id is made NOT NULL again: those rows can't exist without a creative. A validation
report keeps the job and run ids of its image checks (components[].media_checks[]), finished or
still pending, so first every report naming a deleted job or run is invalidated
(invalidated_at, ROLLBACK_REASON) and those ids are cleared from it. Its media pins (asset,
storage version, checksum) stay, so the version can be checked again after the upgrade: a new
report is requested for it, the invalidated one is never refreshed.

Re-pointed: down_revision is main's head at the last merge of main (e9b4d2a68c15). Before merge it
is re-pointed to the end of the release chain if another migration lands first.

Revision ID: 8d3a5c1e7f20
Revises: 172336b6f2b3
Create Date: 2026-12-10 10:00:00.000000
"""

import json
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "8d3a5c1e7f20"
down_revision: str | None = "172336b6f2b3"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Which rows may belong to a validation-only creative, per table. Constants, never input.
CLIENT_ONLY: dict[str, str] = {
    "jobs": "kind = 'image_validation'",
    "validation_runs": "input_kind = 'image'",
}


# Why a report was invalidated by the downgrade (validation_reports.invalidation_reason).
ROLLBACK_REASON = (
    "Image checks removed by a rollback of image validation for uploads (8d3a5c1e7f20). Request "
    "a new report for this version."
)
_REMOVED_IDS = sa.text(
    "SELECT id FROM validation_runs WHERE client_creative_id IS NOT NULL"
    " UNION ALL SELECT id FROM jobs WHERE client_creative_id IS NOT NULL"
)
# Only reports of versions that had such a job or run can name one.
_REPORTS = sa.text(
    "SELECT r.id, r.components FROM validation_reports r WHERE EXISTS ("
    " SELECT 1 FROM validation_runs v WHERE v.client_creative_id = r.creative_id"
    " AND v.client_creative_version = r.creative_version"
    " UNION ALL SELECT 1 FROM jobs j WHERE j.client_creative_id = r.creative_id"
    " AND j.client_creative_version = r.creative_version)"
)
_INVALIDATE = sa.text(
    "UPDATE validation_reports SET components = CAST(:components AS jsonb),"
    " invalidated_at = coalesce(invalidated_at, now()),"
    " invalidation_reason = coalesce(invalidation_reason, :reason) WHERE id = :id"
)


def _without_removed(components: list[dict[str, object]], removed: set[str]) -> bool:
    # Clears the removed job and run ids from the media checks in place; True if any was there.
    changed = False
    for component in components:
        checks = component.get("media_checks")
        for check in checks if isinstance(checks, list) else []:
            for key in ("job_id", "validation_run_id"):
                if isinstance(check, dict) and check.get(key) in removed:
                    check[key] = None
                    changed = True
    return changed


def _invalidate_reports_of_removed_checks() -> None:
    bind = op.get_bind()
    removed = {str(row_id) for row_id in bind.execute(_REMOVED_IDS).scalars()}
    if not removed:
        return
    for report_id, components in bind.execute(_REPORTS).all():
        if _without_removed(components, removed):
            bind.execute(
                _INVALIDATE,
                {"id": report_id, "components": json.dumps(components), "reason": ROLLBACK_REASON},
            )


def _owner_check(table: str) -> str:
    return (
        "(creative_id IS NOT NULL AND creative_version IS NOT NULL"
        " AND client_creative_id IS NULL AND client_creative_version IS NULL)"
        " OR (creative_id IS NULL AND creative_version IS NULL"
        " AND client_creative_id IS NOT NULL AND client_creative_version IS NOT NULL"
        f" AND {CLIENT_ONLY[table]})"
    )


def upgrade() -> None:
    for table in CLIENT_ONLY:
        op.add_column(table, sa.Column("client_creative_id", sa.Uuid(), nullable=True))
        op.add_column(table, sa.Column("client_creative_version", sa.Integer(), nullable=True))
        op.alter_column(table, "creative_id", existing_type=sa.Uuid(), nullable=True)
        op.alter_column(table, "creative_version", existing_type=sa.Integer(), nullable=True)
        op.create_foreign_key(
            op.f(f"fk_{table}_tenant_id_client_creatives"),
            table,
            "client_creatives",
            ["tenant_id", "client_creative_id"],
            ["tenant_id", "id"],
        )
        op.create_foreign_key(
            op.f(f"fk_{table}_client_creative_id_client_creative_versions"),
            table,
            "client_creative_versions",
            ["client_creative_id", "client_creative_version"],
            ["creative_id", "version"],
        )
        op.create_check_constraint(op.f(f"ck_{table}_one_creative"), table, _owner_check(table))
        op.create_index(
            op.f(f"ix_{table}_tenant_id_client_creative"),
            table,
            ["tenant_id", "client_creative_id", "client_creative_version"],
        )
    op.execute("GRANT SELECT ON client_creative_versions TO marketing_worker")


def downgrade() -> None:
    op.execute("REVOKE SELECT ON client_creative_versions FROM marketing_worker")
    _invalidate_reports_of_removed_checks()
    op.execute("DELETE FROM validation_runs WHERE client_creative_id IS NOT NULL")
    op.execute(
        "DELETE FROM outbox_events WHERE job_id IN"
        " (SELECT id FROM jobs WHERE client_creative_id IS NOT NULL)"
    )
    # Their recorded validation cost (592a551820e3) references the jobs, so it goes with them.
    op.execute(
        "DELETE FROM validation_spend WHERE job_id IN"
        " (SELECT id FROM jobs WHERE client_creative_id IS NOT NULL)"
    )
    op.execute("DELETE FROM jobs WHERE client_creative_id IS NOT NULL")
    for table in reversed(tuple(CLIENT_ONLY)):
        op.drop_index(op.f(f"ix_{table}_tenant_id_client_creative"), table_name=table)
        op.drop_constraint(op.f(f"ck_{table}_one_creative"), table, type_="check")
        op.drop_constraint(
            op.f(f"fk_{table}_client_creative_id_client_creative_versions"),
            table,
            type_="foreignkey",
        )
        op.drop_constraint(
            op.f(f"fk_{table}_tenant_id_client_creatives"), table, type_="foreignkey"
        )
        op.alter_column(table, "creative_version", existing_type=sa.Integer(), nullable=False)
        op.alter_column(table, "creative_id", existing_type=sa.Uuid(), nullable=False)
        op.drop_column(table, "client_creative_version")
        op.drop_column(table, "client_creative_id")
