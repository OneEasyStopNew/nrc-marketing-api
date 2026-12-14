"""The approval check every dispatch runs first: a port onto NRC-12's dispatch guard.

NRC-12 provides ``app.services.approvals.assert_dispatch_allowed(db, tenant_id, approval_id, *,
placement, now=None)``, which returns a DispatchClearance (approval_id, creative_id,
creative_version, manifest_sha256, asset_id, asset_ids, placement). It must be the first call in
the dispatch transaction: it locks the creative row (FOR UPDATE) and the study (shared advisory
lock) until the caller commits, and when the approval is stale it records the invalidations,
COMMITS them itself, and raises ApprovalNotFreshError (409 APPROVAL_NOT_FRESH,
details.stale_reasons). A dispatch to another channel account or destination than the approved
one raises ApprovalPlacementMismatchError / ApprovalPlacementMissingError and records nothing.
An unknown approval raises NotFoundError.

``ApprovalGuard`` below has that call shape, so the function itself satisfies it, and
``build_approval_guard`` returns it (NRC-49). The worker role holds what the guard touches
(migration d8a41f6c2b37: SELECT on approvals, SELECT and INSERT on approval_invalidations,
UPDATE on creatives for the row lock), so live publishing may start.
"""

from collections.abc import Sequence
from datetime import datetime
from typing import Final, Protocol
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.models.enums import CreativeKind, PostFormat
from app.services.approval_placement import DispatchPlacement
from app.services.approvals import assert_dispatch_allowed

# True since NRC-49 wired NRC-12's guard; live publishing refuses to start while it is False.
APPROVAL_GUARD_WIRED: Final = True


class ApprovalClearance(Protocol):
    """What the guard says may be published: exactly the approved version, media, placement and
    post format (NRC-14 compares all of them with the publication)."""

    @property
    def approval_id(self) -> UUID: ...

    @property
    def creative_id(self) -> UUID: ...

    @property
    def creative_version(self) -> int: ...

    @property
    def creative_kind(self) -> CreativeKind: ...

    @property
    def manifest_sha256(self) -> str: ...

    @property
    def asset_ids(self) -> Sequence[UUID]: ...

    @property
    def placement(self) -> DispatchPlacement: ...

    @property
    def post_format(self) -> PostFormat: ...


class ApprovalGuard(Protocol):
    """Re-checks an approval right before sending; NRC-12's ``assert_dispatch_allowed``.

    Raises:
        NotFoundError: no such approval in the tenant.
        ApprovalNotFreshError (409 APPROVAL_NOT_FRESH): not an approval, or stale; details carry
            stale_reasons. The guard has already committed its evidence.
        ApprovalPlacementMissingError, ApprovalPlacementMismatchError: the dispatch goes to an
            account or destination the approval does not cover. Nothing was recorded.
    """

    async def __call__(
        self,
        db: AsyncSession,
        tenant_id: UUID,
        approval_id: UUID,
        *,
        placement: DispatchPlacement,
        now: datetime | None = None,
    ) -> ApprovalClearance: ...


def build_approval_guard() -> ApprovalGuard | None:
    """NRC-12's dispatch guard.

    The optional return type stays: callers keep the fail-closed path (every publication
    BLOCKED with APPROVAL_GUARD_UNAVAILABLE, nothing sent) for a build without a guard.
    """
    guard: ApprovalGuard = assert_dispatch_allowed
    return guard
