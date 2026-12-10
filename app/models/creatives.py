# Creatives and their immutable versions.

from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKeyConstraint,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base
from app.models.enums import CallToAction, Channel, Language, PostFormat, enum_column


class Creative(Base):
    # A marketing draft. Content lives in CreativeVersion rows; current_version is the latest.

    __tablename__ = "creatives"
    __table_args__ = (
        UniqueConstraint("tenant_id", "id"),
        ForeignKeyConstraint(["tenant_id", "study_id"], ["studies.tenant_id", "studies.id"]),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    tenant_id: Mapped[UUID]
    study_id: Mapped[UUID]
    original_prompt: Mapped[str] = mapped_column(Text)
    current_version: Mapped[int]
    created_by: Mapped[str] = mapped_column(String(128))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class CreativeVersion(Base):
    # Immutable content of one creative version. The app role may insert but never update it.

    __tablename__ = "creative_versions"
    __table_args__ = (
        UniqueConstraint("creative_id", "version"),
        ForeignKeyConstraint(["tenant_id", "creative_id"], ["creatives.tenant_id", "creatives.id"]),
        ForeignKeyConstraint(
            ["tenant_id", "study_snapshot_id"],
            ["study_snapshots.tenant_id", "study_snapshots.id"],
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    tenant_id: Mapped[UUID]
    creative_id: Mapped[UUID]
    version: Mapped[int]
    prompt: Mapped[str] = mapped_column(Text)
    caption: Mapped[str | None] = mapped_column(Text)
    # Exact text to render in the image, one line per line. Null means no text in the image.
    image_text: Mapped[str | None] = mapped_column(Text)
    # Brief fields (NRC-2); null when not filled in. headline is the link headline under the image.
    headline: Mapped[str | None] = mapped_column(Text)
    call_to_action: Mapped[CallToAction | None] = mapped_column(enum_column(CallToAction))
    destination_url: Mapped[str | None] = mapped_column(Text)
    # One of the pinned snapshot's sites, exactly.
    site: Mapped[str | None] = mapped_column(Text)
    audience: Mapped[str | None] = mapped_column(Text)
    visual_instructions: Mapped[str | None] = mapped_column(Text)
    study_snapshot_id: Mapped[UUID]
    language: Mapped[Language] = mapped_column(enum_column(Language))
    channel: Mapped[Channel] = mapped_column(enum_column(Channel))
    post_format: Mapped[PostFormat] = mapped_column(enum_column(PostFormat))
    created_by: Mapped[str] = mapped_column(String(128))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


# Upper bound of any network's multi-image post; the capability registry sets the real one.
MAX_MEDIA_ITEMS = 20


class CreativeMediaItem(Base):
    """One image of a creative version's ordered list (NRC-32): a carousel or multi-photo post.

    Insert only: each change of the list is a new revision of the version's whole list, and the
    highest revision is the list now. A version without rows is a single-image post.
    """

    __tablename__ = "creative_media_items"
    __table_args__ = (
        UniqueConstraint(
            "tenant_id",
            "creative_id",
            "creative_version",
            "revision",
            "asset_id",
            name="uq_creative_media_items_revision_asset",
        ),
        ForeignKeyConstraint(["tenant_id", "creative_id"], ["creatives.tenant_id", "creatives.id"]),
        ForeignKeyConstraint(
            ["creative_id", "creative_version"],
            ["creative_versions.creative_id", "creative_versions.version"],
        ),
        ForeignKeyConstraint(["tenant_id", "asset_id"], ["assets.tenant_id", "assets.id"]),
        CheckConstraint(f"position BETWEEN 0 AND {MAX_MEDIA_ITEMS - 1}", name="position_in_range"),
        CheckConstraint("revision >= 1", name="revision_positive"),
    )

    tenant_id: Mapped[UUID] = mapped_column(primary_key=True)
    creative_id: Mapped[UUID] = mapped_column(primary_key=True)
    creative_version: Mapped[int] = mapped_column(primary_key=True)
    revision: Mapped[int] = mapped_column(primary_key=True)
    position: Mapped[int] = mapped_column(SmallInteger, primary_key=True)
    asset_id: Mapped[UUID]
    created_by: Mapped[str] = mapped_column(String(128))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
