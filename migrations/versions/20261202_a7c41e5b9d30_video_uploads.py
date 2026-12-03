"""Video uploads (NRC-3): what inspection found about a video, on the upload and its asset.

Expand only: eight nullable columns on media_uploads and on assets (duration, frame rate,
container, video and audio codec, whether there is audio, and the tool and version that found
them). Nothing is backfilled: every existing row is an image and keeps NULL. width_px and
height_px stay NOT NULL because a video has both. The grants do not change: the columns are
covered by the table-level grants of earlier revisions (assets stays SELECT and INSERT).

assets gets a CHECK that a video row has all of its fields and any other row has none, added NOT
VALID and validated in a second step so the table is not scanned under the add's lock.

Revision ID: a7c41e5b9d30
Revises: fcb0f851d9f2
Create Date: 2026-12-02 15:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "a7c41e5b9d30"
down_revision: str | None = "fcb0f851d9f2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TABLES = ("media_uploads", "assets")
VIDEO_COLUMNS = (
    ("duration_ms", sa.Integer()),
    ("frame_rate", sa.Numeric(8, 3)),
    ("container", sa.String(length=32)),
    ("video_codec", sa.String(length=32)),
    ("audio_codec", sa.String(length=32)),
    ("has_audio", sa.Boolean()),
    ("inspector", sa.String(length=32)),
    ("inspector_version", sa.String(length=64)),
)
# The model's name, after the repo's naming convention (ck_<table>_<name>).
VIDEO_CHECK = "ck_assets_video_fields_match_type"
VIDEO_CHECK_SQL = (
    "(mime_type LIKE 'video/%' AND duration_ms IS NOT NULL AND frame_rate IS NOT NULL"
    " AND container IS NOT NULL AND video_codec IS NOT NULL AND has_audio IS NOT NULL"
    " AND inspector IS NOT NULL AND inspector_version IS NOT NULL)"
    " OR (mime_type NOT LIKE 'video/%' AND duration_ms IS NULL AND frame_rate IS NULL"
    " AND container IS NULL AND video_codec IS NULL AND audio_codec IS NULL"
    " AND has_audio IS NULL AND inspector IS NULL AND inspector_version IS NULL)"
)


def upgrade() -> None:
    for table in TABLES:
        for name, column_type in VIDEO_COLUMNS:
            op.add_column(table, sa.Column(name, column_type, nullable=True))
    op.execute(
        f"ALTER TABLE assets ADD CONSTRAINT {VIDEO_CHECK} CHECK ({VIDEO_CHECK_SQL}) NOT VALID"
    )
    op.execute(f"ALTER TABLE assets VALIDATE CONSTRAINT {VIDEO_CHECK}")


def downgrade() -> None:
    op.execute(f"ALTER TABLE assets DROP CONSTRAINT {VIDEO_CHECK}")
    for table in reversed(TABLES):
        for name, _ in reversed(VIDEO_COLUMNS):
            op.drop_column(table, name)
