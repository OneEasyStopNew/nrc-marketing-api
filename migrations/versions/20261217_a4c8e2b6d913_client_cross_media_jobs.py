"""Cross-media validation jobs of validation-only versions (NRC-40).

A validation-only report now checks the caption and the text read from its images and videos
together with a cross-media validation job (kind cross_media_validation), owned by the client
creative version like the caption, image and video jobs. The one_creative CHECK on jobs allowed a
validation-only owner for image, caption and video checks (and publications); it now allows this
kind too. Only that CHECK changes: it is dropped and added again with the wider list, a short
lock and a scan (no production data exists yet, as for e5b8d2c4a917). The job's run is a text run
(validation_runs.input_kind text), which the validation_runs CHECK already allows, so that table
is untouched. marketing_worker already reads what the job needs (client_creative_versions,
client_creative_media, validation_runs).

Downgrade refuses, before changing anything, while any validation-only cross-media job exists:
their spend, operator actions and outbox events are the audit trail, and deleting them could not
be undone by upgrading again. With none, it only puts the narrower CHECK back.

Revision ID: a4c8e2b6d913
Revises: e5b8d2c4a917
Create Date: 2026-12-17 10:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "a4c8e2b6d913"
down_revision: str | None = "e5b8d2c4a917"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Which jobs may belong to a validation-only creative, after and before this revision. Constants,
# never input.
CLIENT_JOB_KINDS: str = (
    "kind IN ('cross_media_validation', 'image_validation', 'text_validation',"
    " 'video_validation', 'publication')"
)
CLIENT_JOB_KINDS_BEFORE: str = (
    "kind IN ('image_validation', 'text_validation', 'video_validation', 'publication')"
)
# Counts the rows the narrower CHECK would reject; the downgrade refuses while any exist.
_CLIENT_CROSS_MEDIA_JOBS = sa.text(
    "SELECT count(*) FROM jobs WHERE client_creative_id IS NOT NULL"
    " AND kind = 'cross_media_validation'"
)


def _owner_check(client_only: str) -> str:
    return (
        "(creative_id IS NOT NULL AND creative_version IS NOT NULL"
        " AND client_creative_id IS NULL AND client_creative_version IS NULL)"
        " OR (creative_id IS NULL AND creative_version IS NULL"
        " AND client_creative_id IS NOT NULL AND client_creative_version IS NOT NULL"
        f" AND {client_only})"
    )


def _replace_check(client_only: str) -> None:
    op.drop_constraint(op.f("ck_jobs_one_creative"), "jobs", type_="check")
    op.create_check_constraint(op.f("ck_jobs_one_creative"), "jobs", _owner_check(client_only))


def upgrade() -> None:
    _replace_check(CLIENT_JOB_KINDS)


def downgrade() -> None:
    if count := op.get_bind().scalar(_CLIENT_CROSS_MEDIA_JOBS):
        raise RuntimeError(
            f"Refusing to downgrade a4c8e2b6d913: {count} validation-only cross-media job(s)"
            " exist, and removing them would delete their spend and operator history. Archive"
            " them under a reviewed plan first."
        )
    _replace_check(CLIENT_JOB_KINDS_BEFORE)
