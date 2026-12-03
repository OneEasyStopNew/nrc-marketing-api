"""Which stored image the approval gate's image validation runs checked (the NRC-8 seam).

An image run clears an image only when it names the same asset and the same stored object
version (S3 version id) as the approval manifest, besides equal bytes: another asset with
identical bytes, or another stored version of the same asset, is not the image the run checked.
An image with no stored version is never cleared.

NRC-8 (#36) records the checked asset and its stored version on validation_runs (asset_id,
asset_s3_version_id). This build does not have those columns, so no run is pinned to any image
and every image shows IMAGE_NOT_VALIDATED (fail closed, in every publishing mode). When #36 is
merged, IMAGE_RUN_PINS reads its columns instead.
"""

from dataclasses import dataclass
from typing import Protocol
from uuid import UUID

from sqlalchemy import ColumnElement, false

from app.models import ValidationRun


@dataclass(frozen=True, slots=True)
class ImageRunPin:
    """One stored image: the asset and the version of its stored object."""

    asset_id: UUID
    s3_version_id: str


class ImageRunPins(Protocol):
    """Reads the stored image an image validation run checked."""

    def pinned_to(self, pin: ImageRunPin) -> ColumnElement[bool]:
        """SQL condition on ValidationRun: the run checked exactly this stored image."""
        ...

    def pin_of(self, run: ValidationRun) -> ImageRunPin | None:
        """The stored image the run checked, or None when it names none."""
        ...


class _Unpinned:
    # validation_runs has no asset columns in this build: no run names an image.
    def pinned_to(self, pin: ImageRunPin) -> ColumnElement[bool]:
        return false()

    def pin_of(self, run: ValidationRun) -> ImageRunPin | None:
        return None


UNPINNED: ImageRunPins = _Unpinned()
# What the gate reads (app.services.approval_gate looks it up at call time).
IMAGE_RUN_PINS: ImageRunPins = UNPINNED
