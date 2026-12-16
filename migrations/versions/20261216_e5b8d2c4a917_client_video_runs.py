"""Video validation of validation-only uploads (NRC-40 with NRC-9).

A validation-only report now checks an uploaded video with the same video validation job (kind
video_validation) and run (input kind video) a generated creative's video gets, owned by the
client creative version. The one_creative CHECKs on jobs and validation_runs allowed a
validation-only owner for image and caption checks (and publications, for jobs); they now allow
video checks too. Only the CHECKs change: each is dropped and added again with the wider list, a
short lock and a scan (no production data exists yet, as for f3c7a1d9e5b2). marketing_worker
already reads client_creative_versions (8d3a5c1e7f20).

Downgrade refuses, before changing anything, while any validation-only video job or run exists:
their spend, operator actions and outbox events are the audit trail, and deleting them could not
be undone by upgrading again. With none, it only puts the narrower CHECKs back.

Revision ID: e5b8d2c4a917
Revises: fd50f2bfa90e
Create Date: 2026-12-16 12:00:00.000000
"""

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
# Counts the rows the narrower CHECKs would reject; the downgrade refuses while any exist.
_CLIENT_VIDEO_ROWS = sa.text(
    "SELECT (SELECT count(*) FROM jobs WHERE client_creative_id IS NOT NULL"
    " AND kind = 'video_validation')"
    " + (SELECT count(*) FROM validation_runs WHERE client_creative_id IS NOT NULL"
    " AND input_kind = 'video')"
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


def upgrade() -> None:
    _replace_checks(CLIENT_ONLY)


def downgrade() -> None:
    if count := op.get_bind().scalar(_CLIENT_VIDEO_ROWS):
        raise RuntimeError(
            f"Refusing to downgrade e5b8d2c4a917: {count} validation-only video job(s) or run(s)"
            " exist, and removing them would delete their spend and operator history. Archive"
            " them under a reviewed plan first."
        )
    _replace_checks(CLIENT_ONLY_BEFORE)
