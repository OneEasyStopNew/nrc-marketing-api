# Roles, the capabilities they grant, and the per-request tenant context.

import logging
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from types import MappingProxyType
from typing import Final
from uuid import UUID

from app.auth.tokens import Principal

logger = logging.getLogger(__name__)


class Role(StrEnum):
    CREATOR = "creator"
    REVIEWER = "reviewer"
    POLICY_ADMIN = "policy_admin"
    POLICY_APPROVER = "policy_approver"
    PUBLISHER = "publisher"
    ADMIN = "admin"
    OPERATOR = "operator"


class Capability(StrEnum):
    CREATIVE_READ = "creative:read"
    CREATIVE_WRITE = "creative:write"
    VALIDATION_RUN = "validation:run"
    GENERATION_RUN = "generation:run"
    APPROVAL_DECIDE = "approval:decide"
    POLICY_MANAGE = "policy:manage"
    POLICY_APPROVE = "policy:approve"
    POLICY_ACTIVATE = "policy:activate"
    PUBLICATION_MANAGE = "publication:manage"
    MEMBERSHIP_MANAGE = "membership:manage"
    # Aggregate dashboards (NRC-45). Provider spend is a separate capability: cost is
    # management information, not something every reader of quality figures should see.
    ANALYTICS_READ = "analytics:read"
    SPEND_READ = "spend:read"
    # Remove a file from the media library (soft delete) or restore it. Creators may act on
    # files they created; admins on any file in the studies they can access
    # (app.services.archive).
    MEDIA_ARCHIVE = "media:archive"
    JOB_OPERATE = "job:operate"
    # List and dismiss the alerts about Meta's ad policies, and the weekly review reminder
    # (NRC-70). Held by the people who keep the rules and by admins.
    POLICY_ALERT_MANAGE = "policy_alert:manage"


# Admin is not a super-role: it manages memberships and the library's archive, but cannot
# approve, publish or edit rules.
ROLE_CAPABILITIES: Final[Mapping[Role, frozenset[Capability]]] = MappingProxyType(
    {
        Role.CREATOR: frozenset(
            {
                Capability.CREATIVE_READ,
                Capability.CREATIVE_WRITE,
                Capability.VALIDATION_RUN,
                Capability.GENERATION_RUN,
                Capability.MEDIA_ARCHIVE,
            }
        ),
        Role.REVIEWER: frozenset(
            {
                Capability.CREATIVE_READ,
                Capability.VALIDATION_RUN,
                Capability.APPROVAL_DECIDE,
                Capability.ANALYTICS_READ,
            }
        ),
        # Policy bundle D-16: the policy owner (policy_approver) approves rule meaning and may not
        # activate; the policy administrator activates, rolls back and retires an approved bundle
        # and may not approve. One person may hold both roles; in a one-person-mode tenant
        # (NRC-65) a login holding every capability approves and activates its own bundle.
        Role.POLICY_ADMIN: frozenset(
            {
                Capability.CREATIVE_READ,
                Capability.POLICY_MANAGE,
                Capability.POLICY_ACTIVATE,
                Capability.POLICY_ALERT_MANAGE,
                Capability.ANALYTICS_READ,
            }
        ),
        Role.POLICY_APPROVER: frozenset({Capability.CREATIVE_READ, Capability.POLICY_APPROVE}),
        Role.PUBLISHER: frozenset(
            {Capability.CREATIVE_READ, Capability.PUBLICATION_MANAGE, Capability.ANALYTICS_READ}
        ),
        Role.ADMIN: frozenset(
            {
                Capability.CREATIVE_READ,
                Capability.MEMBERSHIP_MANAGE,
                Capability.MEDIA_ARCHIVE,
                Capability.POLICY_ALERT_MANAGE,
                Capability.ANALYTICS_READ,
                Capability.SPEND_READ,
            }
        ),
        # Replays and settles jobs that wait for an operator. Settling commits or releases
        # credits and provider spend, so it is its own role, not part of admin.
        Role.OPERATOR: frozenset({Capability.CREATIVE_READ, Capability.JOB_OPERATE}),
    }
)


# Every capability there is. One-person mode (NRC-65) lets a login act alone only when it holds
# all of them, so a capability added later fails closed until that login is given it too.
ALL_CAPABILITIES: Final = frozenset(Capability)


def parse_roles(names: Sequence[str]) -> frozenset[Role]:
    # Map stored role names to roles. Unknown names grant nothing (fail closed).
    unknown = [name for name in names if name not in Role]
    if unknown:
        logger.warning("ignoring unknown membership roles: %r", unknown)
    return frozenset(Role(name) for name in names if name in Role)


def capabilities_for(roles: Iterable[Role]) -> frozenset[Capability]:
    return frozenset(capability for role in roles for capability in ROLE_CAPABILITIES[role])


def may_act_alone(one_person_mode: bool, capabilities: Iterable[Capability]) -> bool:
    # The tenant allows it and the login holds every capability, so no partial-role login ever
    # skips the second person (NRC-65).
    return one_person_mode and frozenset(capabilities) >= ALL_CAPABILITIES


@dataclass(frozen=True, slots=True)
class TenantContext:
    # Who is calling, in which tenant, and what they may touch there.

    tenant_id: UUID
    principal: Principal
    roles: frozenset[Role]
    capabilities: frozenset[Capability]
    study_ids: frozenset[UUID]
    # The tenant's one-person mode (NRC-65), read with the membership on every request.
    one_person_mode: bool = False

    @property
    def acts_alone(self) -> bool:
        # May approve, activate and resume its own work (see may_act_alone).
        return may_act_alone(self.one_person_mode, self.capabilities)
