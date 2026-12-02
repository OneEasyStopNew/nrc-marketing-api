"""The approval check every dispatch runs first: a port onto NRC-12's dispatch guard.

NRC-12 (feature/NRC-12-approvals) provides
``app.services.approvals.assert_dispatch_allowed(db, tenant_id, approval_id, *, now=None)``,
which returns a DispatchClearance (approval_id, creative_id, creative_version, manifest_sha256,
asset_id). It must be the first call in the dispatch transaction: it locks the creative row
(FOR UPDATE) and the study (shared advisory lock) until the caller commits, and when the approval
is stale it records the invalidations, COMMITS them itself, and raises ApprovalNotFreshError
(409 APPROVAL_NOT_FRESH, details.stale_reasons). An unknown approval raises NotFoundError.

``ApprovalGuard`` below has exactly that call shape, so the function itself satisfies it. Once
NRC-12 and this branch meet in main, wiring is one line in ``build_approval_guard``:

    from app.services.approvals import assert_dispatch_allowed
    return assert_dispatch_allowed

plus a migration granting marketing_worker what the guard touches (SELECT on approvals, INSERT on
approval_invalidations, UPDATE on creatives for the row lock). Then APPROVAL_GUARD_WIRED becomes
true and the worker accepts PUBLISHING_MODE=live.

NRC-32 (carousels, multi-photo posts) adds one field the clearance must carry: ``asset_ids``, every
approved media item in the approved order (``(asset_id,)`` for one image or video, ``()`` for
text). NRC-12's DispatchClearance has only ``asset_id`` today, so its manifest must approve an
ordered list of media before a carousel can be wired; until then the type check fails at wiring
rather than a carousel going out with items nobody approved.

Until then there is no guard, and dispatch fails closed: every publication is BLOCKED with
APPROVAL_GUARD_UNAVAILABLE and nothing is sent.
"""

from datetime import datetime
from typing import Final, Protocol
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

# Flipped to True in the same change that wires NRC-12's guard; live publishing refuses to start
# while it is False.
APPROVAL_GUARD_WIRED: Final = False


class ApprovalClearance(Protocol):
    """What the guard says may be published: exactly the approved version and image."""

    @property
    def approval_id(self) -> UUID: ...

    @property
    def creative_id(self) -> UUID: ...

    @property
    def creative_version(self) -> int: ...

    @property
    def manifest_sha256(self) -> str: ...

    @property
    def asset_id(self) -> UUID | None: ...

    @property
    def asset_ids(self) -> tuple[UUID, ...]:
        """Every approved media item in the approved order (NRC-32)."""
        ...


class ApprovalGuard(Protocol):
    """Re-checks an approval right before sending; same signature and semantics as NRC-12's
    ``assert_dispatch_allowed``.

    Raises:
        NotFoundError: no such approval in the tenant.
        ConflictError (code APPROVAL_NOT_FRESH): not an approval, or stale; details carry
            stale_reasons. The guard has already committed its evidence.
    """

    async def __call__(
        self,
        db: AsyncSession,
        tenant_id: UUID,
        approval_id: UUID,
        *,
        now: datetime | None = None,
    ) -> ApprovalClearance: ...


def build_approval_guard() -> ApprovalGuard | None:
    """The configured guard, or None while NRC-12 is not on this branch (dispatch fails closed)."""
    return None
