"""Which stored image the approval gate's image validation runs checked (the NRC-8 seam).

An image run clears an image only when it names the same asset and the same stored object
version (S3 version id) as the approval manifest, besides equal bytes: another asset with
identical bytes, or another stored version of the same asset, is not the image the run checked.
An image with no stored version is never cleared.

NRC-8 (#36) records the checked asset and its stored version on validation_runs (asset_id,
asset_s3_version_id), and IMAGE_RUN_PINS reads them. A run without them (a text run, or a run
stored before #36) names no image.
"""

from dataclasses import dataclass
from typing import Protocol
from uuid import UUID

from sqlalchemy import ColumnElement, and_, false
from sqlalchemy.orm import InstrumentedAttribute

from app.models import ValidationRun

# A column of a correlated image row (NRC-32: the review queue checks every listed image of
# many versions in one statement). A stored version is never a Python None: that would match
# runs naming no version.
type PinColumn[T] = ColumnElement[T] | InstrumentedAttribute[T]


@dataclass(frozen=True, slots=True)
class ImageRunPin:
    """One stored image: the asset and the version of its stored object."""

    asset_id: UUID
    s3_version_id: str


class ImageRunPins(Protocol):
    """Reads the stored image an image validation run checked."""

    def pinned_to(
        self, asset_id: UUID | PinColumn[UUID], s3_version_id: str | PinColumn[str | None]
    ) -> ColumnElement[bool]:
        """SQL condition on ValidationRun: the run checked exactly this stored image (a NULL
        stored version matches no run)."""
        ...

    def pin_of(self, run: ValidationRun) -> ImageRunPin | None:
        """The stored image the run checked, or None when it names none."""
        ...


class _Unpinned:
    # A build without NRC-8's columns: no run names an image.
    def pinned_to(
        self, asset_id: UUID | PinColumn[UUID], s3_version_id: str | PinColumn[str | None]
    ) -> ColumnElement[bool]:
        return false()

    def pin_of(self, run: ValidationRun) -> ImageRunPin | None:
        return None


class _ColumnPins:
    # NRC-8's columns: validation_runs.asset_id and asset_s3_version_id.
    def pinned_to(
        self, asset_id: UUID | PinColumn[UUID], s3_version_id: str | PinColumn[str | None]
    ) -> ColumnElement[bool]:
        return and_(
            ValidationRun.asset_id == asset_id,
            ValidationRun.asset_s3_version_id == s3_version_id,
        )

    def pin_of(self, run: ValidationRun) -> ImageRunPin | None:
        if run.asset_id is None or run.asset_s3_version_id is None:
            return None
        return ImageRunPin(asset_id=run.asset_id, s3_version_id=run.asset_s3_version_id)


UNPINNED: ImageRunPins = _Unpinned()
# What the gate reads (app.services.approval_gate looks it up at call time).
IMAGE_RUN_PINS: ImageRunPins = _ColumnPins()
