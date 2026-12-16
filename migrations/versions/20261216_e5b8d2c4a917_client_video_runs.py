"""Video validation of validation-only uploads (NRC-40 with NRC-9).

A validation-only report now checks an uploaded video with the same video validation job (kind
video_validation) and run (input kind video) a generated creative's video gets, owned by the
client creative version. The one_creative CHECKs on jobs and validation_runs allowed a
validation-only owner for image and caption checks (and publications, for jobs); they now allow
video checks too. Only the CHECKs change: each is dropped and added again with the wider list, a
short lock and a scan (no production data exists yet, as for f3c7a1d9e5b2). marketing_worker
already reads client_creative_versions (8d3a5c1e7f20).

Downgrade deletes the validation-only video jobs and runs (their outbox events, spend and operator
actions) before the narrower CHECKs come back. A report keeps the job and run ids of its video
checks (components[].media_checks[]), finished or still pending, so first every report naming a
deleted one is invalidated (invalidated_at, ROLLBACK_REASON) and those ids are cleared from it.
Request a new report for the version after upgrading again. The video stage checkpoints are keyed
by the file, not the job, so they stay.

Revision ID: e5b8d2c4a917
Revises: fd50f2bfa90e
Create Date: 2026-12-16 12:00:00.000000
"""

import json
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "e5b8d2c4a917"
down_revision: str | None = "fd50f2bfa90e"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Which rows may belong to a validation-only creative, per table, after and before this
# revision. Constants, never input.
CLIENT_ONLY: dict[str, str] = {
    "jobs": "kind IN ('image_validation', 'text_validation', 'video_validation', 'publication')",
    "validation_runs": "input_kind IN ('image', 'text', 'video')",
}
CLIENT_ONLY_BEFORE: dict[str, str] = {
    "jobs": "kind IN ('image_validation', 'text_validation', 'publication')",
    "validation_runs": "input_kind IN ('image', 'text')",
}
# Why a report was invalidated by the downgrade (validation_reports.invalidation_reason).
ROLLBACK_REASON = (
    "Video checks removed by a rollback of video validation for validation-only content "
    "(e5b8d2c4a917). Request a new report for this version."
)
_REMOVED_IDS = sa.text(
    "SELECT id FROM validation_runs WHERE client_creative_id IS NOT NULL AND input_kind = 'video'"
    " UNION ALL SELECT id FROM jobs WHERE client_creative_id IS NOT NULL"
    " AND kind = 'video_validation'"
)
# Only reports of versions that had such a job or run can name one.
_REPORTS = sa.text(
    "SELECT r.id, r.components FROM validation_reports r WHERE EXISTS ("
    " SELECT 1 FROM validation_runs v WHERE v.client_creative_id = r.creative_id"
    " AND v.client_creative_version = r.creative_version AND v.input_kind = 'video'"
    " UNION ALL SELECT 1 FROM jobs j WHERE j.client_creative_id = r.creative_id"
    " AND j.client_creative_version = r.creative_version AND j.kind = 'video_validation')"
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
    # Clears the removed job and run ids from the media checks in place; True if any was there.
    changed = False
    for component in components:
        checks = component.get("media_checks") if isinstance(component, dict) else None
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


def upgrade() -> None:
    _replace_checks(CLIENT_ONLY)


def downgrade() -> None:
    _invalidate_reports_of_removed_checks()
    op.execute(
        "DELETE FROM validation_runs WHERE client_creative_id IS NOT NULL AND input_kind = 'video'"
    )
    # Everything that references the jobs goes with them.
    op.execute(
        "DELETE FROM outbox_events WHERE job_id IN (SELECT id FROM jobs"
        " WHERE client_creative_id IS NOT NULL AND kind = 'video_validation')"
    )
    op.execute(
        "DELETE FROM validation_spend WHERE job_id IN (SELECT id FROM jobs"
        " WHERE client_creative_id IS NOT NULL AND kind = 'video_validation')"
    )
    op.execute(
        "DELETE FROM job_operator_actions WHERE job_id IN (SELECT id FROM jobs"
        " WHERE client_creative_id IS NOT NULL AND kind = 'video_validation')"
    )
    op.execute(
        "DELETE FROM jobs WHERE client_creative_id IS NOT NULL AND kind = 'video_validation'"
    )
    _replace_checks(CLIENT_ONLY_BEFORE)
