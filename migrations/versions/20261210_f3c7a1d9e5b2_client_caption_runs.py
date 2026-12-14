"""Caption validation jobs of validation-only creatives (NRC-40 with NRC-7).

A validation-only report now hands the model check of a caption's semantic rules to the worker:
the same caption validation job (kind text_validation) and run (input kind text) a generated
creative's caption gets, owned by the client creative version. The one_creative CHECKs on jobs
and validation_runs (8d3a5c1e7f20) allowed a validation-only owner for image validation only;
they now allow it for caption validation too. Only the CHECKs change: each is dropped and added
again with the wider list, a short lock and a scan (no production data exists yet, as for
8d3a5c1e7f20). marketing_worker already reads client_creative_versions.

Downgrade deletes the validation-only caption jobs and runs (their outbox events, spend) before the
narrower CHECKs come back. A report keeps the job and run id of its caption check
(components[].job_id and validation_run_id), finished or still pending, so first every report
naming a deleted one is invalidated (invalidated_at, ROLLBACK_REASON) and those ids are cleared
from it. Request a new report for the version after upgrading again.

Revision ID: f3c7a1d9e5b2
Revises: 8d3a5c1e7f20
Create Date: 2026-12-10 16:00:00.000000
"""

import json
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "f3c7a1d9e5b2"
down_revision: str | None = "8d3a5c1e7f20"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Which rows may belong to a validation-only creative, per table, after and before this
# revision. Constants, never input.
CLIENT_ONLY: dict[str, str] = {
    "jobs": "kind IN ('image_validation', 'text_validation')",
    "validation_runs": "input_kind IN ('image', 'text')",
}
CLIENT_ONLY_BEFORE: dict[str, str] = {
    "jobs": "kind = 'image_validation'",
    "validation_runs": "input_kind = 'image'",
}
# Why a report was invalidated by the downgrade (validation_reports.invalidation_reason).
ROLLBACK_REASON = (
    "Caption checks removed by a rollback of caption validation jobs for validation-only "
    "content (f3c7a1d9e5b2). Request a new report for this version."
)
_REMOVED_IDS = sa.text(
    "SELECT id FROM validation_runs WHERE client_creative_id IS NOT NULL AND input_kind = 'text'"
    " UNION ALL SELECT id FROM jobs WHERE client_creative_id IS NOT NULL"
    " AND kind = 'text_validation'"
)
# Only reports of versions that had such a job or run can name one.
_REPORTS = sa.text(
    "SELECT r.id, r.components FROM validation_reports r WHERE EXISTS ("
    " SELECT 1 FROM validation_runs v WHERE v.client_creative_id = r.creative_id"
    " AND v.client_creative_version = r.creative_version AND v.input_kind = 'text'"
    " UNION ALL SELECT 1 FROM jobs j WHERE j.client_creative_id = r.creative_id"
    " AND j.client_creative_version = r.creative_version AND j.kind = 'text_validation')"
)
_INVALIDATE = sa.text(
    "UPDATE validation_reports SET components = CAST(:components AS jsonb),"
    " invalidated_at = coalesce(invalidated_at, now()),"
    " invalidation_reason = coalesce(invalidation_reason, :reason) WHERE id = :id"
)


def _owner_check(client_only: str) -> str:
    return (
        "(creative_id IS NOT NULL AND creative_version IS NOT NULL"
        " AND client_creative_id IS NULL AND client_creative_version IS NULL)"
        " OR (creative_id IS NULL AND creative_version IS NULL"
        " AND client_creative_id IS NOT NULL AND client_creative_version IS NOT NULL"
        f" AND {client_only})"
    )


def _replace_checks(client_only: dict[str, str]) -> None:
    for table, allowed in client_only.items():
        op.drop_constraint(op.f(f"ck_{table}_one_creative"), table, type_="check")
        op.create_check_constraint(op.f(f"ck_{table}_one_creative"), table, _owner_check(allowed))


def _without_removed(components: list[dict[str, object]], removed: set[str]) -> bool:
    # Clears the removed job and run ids from the components in place; True if any was there.
    changed = False
    for component in components:
        for key in ("job_id", "validation_run_id"):
            if isinstance(component, dict) and component.get(key) in removed:
                component[key] = None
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


def upgrade() -> None:
    _replace_checks(CLIENT_ONLY)


def downgrade() -> None:
    _invalidate_reports_of_removed_checks()
    op.execute(
        "DELETE FROM validation_runs WHERE client_creative_id IS NOT NULL AND input_kind = 'text'"
    )
    op.execute(
        "DELETE FROM outbox_events WHERE job_id IN (SELECT id FROM jobs"
        " WHERE client_creative_id IS NOT NULL AND kind = 'text_validation')"
    )
    # Their recorded validation cost (592a551820e3) references the jobs, so it goes with them.
    op.execute(
        "DELETE FROM validation_spend WHERE job_id IN (SELECT id FROM jobs"
        " WHERE client_creative_id IS NOT NULL AND kind = 'text_validation')"
    )
    op.execute("DELETE FROM jobs WHERE client_creative_id IS NOT NULL AND kind = 'text_validation'")
    _replace_checks(CLIENT_ONLY_BEFORE)
