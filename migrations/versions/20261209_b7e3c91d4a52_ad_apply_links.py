"""Apply links for ads (NRC-63): a study's apply page, and the approved copy a link ad uses.

- study_ad_settings.apply_url: the study's page on NRC's "Apply to Study" site, set by a tenant
  admin with the IRB number and monthly cap. Null: the study's ads run without a link.
- ad_runs.ad_message, ad_image_bucket, ad_image_key, ad_image_version_id: the approved caption and
  image of a link ad, fixed when the run is created. Meta can't add a link or button to an
  existing Facebook post, so a link ad is its own copy of the approved post. The signed URL Meta
  fetches the image from is made when the creative is created and never stored.

Columns only: the tables keep their RLS policies and grants (marketing_app already has SELECT,
INSERT, UPDATE on both; the worker's auto-pause never reads these columns).

Revision ID: b7e3c91d4a52
Revises: 8985eefe38a6
Create Date: 2026-12-09 16:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "b7e3c91d4a52"
down_revision: str | None = "8985eefe38a6"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("study_ad_settings", sa.Column("apply_url", sa.Text(), nullable=True))
    op.add_column("ad_runs", sa.Column("ad_message", sa.Text(), nullable=True))
    op.add_column("ad_runs", sa.Column("ad_image_bucket", sa.String(length=255), nullable=True))
    op.add_column("ad_runs", sa.Column("ad_image_key", sa.Text(), nullable=True))
    op.add_column(
        "ad_runs", sa.Column("ad_image_version_id", sa.String(length=1024), nullable=True)
    )


def downgrade() -> None:
    op.drop_column("ad_runs", "ad_image_version_id")
    op.drop_column("ad_runs", "ad_image_key")
    op.drop_column("ad_runs", "ad_image_bucket")
    op.drop_column("ad_runs", "ad_message")
    op.drop_column("study_ad_settings", "apply_url")
