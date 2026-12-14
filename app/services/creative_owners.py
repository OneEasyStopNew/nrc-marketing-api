# Which creative version an approval or publication belongs to: a generated creative
# (creative_id, creative_version) or a validation-only one (client_creative_id,
# client_creative_version, NRC-40). Each table's one_creative CHECK sets exactly one pair.

from dataclasses import dataclass
from typing import Protocol
from uuid import UUID

from app.core.errors import AppError
from app.models.enums import CreativeKind


class Owned(Protocol):
    # A row with both owner pairs (approvals, publications).
    @property
    def creative_id(self) -> UUID | None: ...
    @property
    def creative_version(self) -> int | None: ...
    @property
    def client_creative_id(self) -> UUID | None: ...
    @property
    def client_creative_version(self) -> int | None: ...


@dataclass(frozen=True, slots=True)
class Owner:
    kind: CreativeKind
    creative_id: UUID
    version: int


def owner_of(row: Owned) -> Owner:
    """The creative version the row belongs to.

    Raises:
        AppError: neither pair is set (the CHECK makes this impossible for stored rows).
    """
    if row.client_creative_id is not None and row.client_creative_version is not None:
        return Owner(
            CreativeKind.CLIENT_CREATIVE, row.client_creative_id, row.client_creative_version
        )
    if row.creative_id is None or row.creative_version is None:
        raise AppError("The row names no creative version.")
    return Owner(CreativeKind.CREATIVE, row.creative_id, row.creative_version)


def owner_columns(kind: CreativeKind, creative_id: UUID, version: int) -> dict[str, UUID | int]:
    """The owner pair to set: creative_* for a generated creative, client_creative_* otherwise."""
    if kind is CreativeKind.CLIENT_CREATIVE:
        return {"client_creative_id": creative_id, "client_creative_version": version}
    return {"creative_id": creative_id, "creative_version": version}
