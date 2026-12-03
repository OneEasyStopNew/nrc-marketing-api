# NRC-49 without NRC-8 (#36): validation_runs has no asset columns here, so the build's image run
# pins (app.services.image_run_pins) name no image and every image is IMAGE_NOT_VALIDATED. Tests
# that need a validated image insert its run as #36 will store it, with the checked asset and
# stored version kept in the run's result under PIN_KEY, and read them back through ResultPins
# (installed by the simulated_image_pins fixture). Merging #36 replaces this with its columns.

from typing import Final
from uuid import UUID

from sqlalchemy import ColumnElement, and_

from app.models import ValidationRun
from app.services.image_run_pins import ImageRunPin

PIN_KEY: Final = "simulated_asset_pin"


def pin_result(pin: ImageRunPin) -> dict[str, str]:
    return {"asset_id": str(pin.asset_id), "s3_version_id": pin.s3_version_id}


class ResultPins:
    """Reads the simulated pin of a test-inserted image run."""

    def pinned_to(self, pin: ImageRunPin) -> ColumnElement[bool]:
        stored = ValidationRun.result[PIN_KEY]
        return and_(
            stored["asset_id"].astext == str(pin.asset_id),
            stored["s3_version_id"].astext == pin.s3_version_id,
        )

    def pin_of(self, run: ValidationRun) -> ImageRunPin | None:
        stored = run.result.get(PIN_KEY)
        if not isinstance(stored, dict):
            return None
        return ImageRunPin(
            asset_id=UUID(str(stored["asset_id"])), s3_version_id=str(stored["s3_version_id"])
        )
