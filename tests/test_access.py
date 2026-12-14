"""Which roles hold which capabilities (app.auth.access)."""

import pytest

from app.auth.access import (
    ALL_CAPABILITIES,
    ROLE_CAPABILITIES,
    Capability,
    Role,
    capabilities_for,
    may_act_alone,
    parse_roles,
)
from scripts.seed_demo import parse_member

COGNITO_SUB = "4c1d8f2e-9a7b-4e3c-b5d6-0f1e2a3b4c5d"
POLICY_CAPABILITIES = {
    Capability.POLICY_MANAGE,
    Capability.POLICY_APPROVE,
    Capability.POLICY_ACTIVATE,
}


@pytest.mark.parametrize(
    ("role", "policy_capabilities"),
    [
        (Role.CREATOR, set()),
        (Role.REVIEWER, set()),
        (Role.POLICY_ADMIN, {Capability.POLICY_MANAGE, Capability.POLICY_ACTIVATE}),
        (Role.POLICY_APPROVER, {Capability.POLICY_APPROVE}),
        (Role.PUBLISHER, set()),
        (Role.ADMIN, set()),
    ],
)
def test_policy_capabilities_per_role(role: Role, policy_capabilities: set[Capability]) -> None:
    assert ROLE_CAPABILITIES[role] & POLICY_CAPABILITIES == policy_capabilities


def test_every_role_is_mapped() -> None:
    assert set(ROLE_CAPABILITIES) == set(Role)


def test_policy_admin_activates_but_cannot_approve() -> None:
    # D-16: the policy administrator activates an approved bundle and may not approve one.
    capabilities = capabilities_for(parse_roles(["policy_admin"]))

    assert Capability.POLICY_ACTIVATE in capabilities
    assert Capability.POLICY_APPROVE not in capabilities


def test_policy_approver_approves_but_cannot_activate_or_edit() -> None:
    # D-16: the policy owner approves and may not activate.
    capabilities = capabilities_for(parse_roles(["policy_approver"]))

    assert capabilities == {Capability.CREATIVE_READ, Capability.POLICY_APPROVE}


def test_both_policy_roles_together_hold_all_policy_capabilities() -> None:
    # One person may hold both roles (D-01, settled for NRC in NRC-65).
    capabilities = capabilities_for(parse_roles(["policy_admin", "policy_approver"]))

    assert capabilities >= POLICY_CAPABILITIES


def test_grant_script_accepts_the_policy_approver_role() -> None:
    assert parse_member(f"{COGNITO_SUB}=policy_approver") == (COGNITO_SUB, ["policy_approver"])


def test_every_role_together_holds_every_capability() -> None:
    # One-person mode (NRC-65) needs one login to be able to hold all of them.
    assert capabilities_for(Role) == ALL_CAPABILITIES == frozenset(Capability)


def test_acting_alone_needs_the_mode_and_every_capability() -> None:
    everything = capabilities_for(Role)
    all_but_one = everything - {Capability.POLICY_APPROVE}

    assert may_act_alone(True, everything)
    assert not may_act_alone(False, everything)
    assert not may_act_alone(True, all_but_one)
    assert not may_act_alone(True, capabilities_for({Role.CREATOR, Role.REVIEWER}))
