# A tenant's first social set, access group and grant from an ops command (NRC-59), and the ops
# scripts the image keeps (.dockerignore). Synthetic tenants and accounts only.

import ast
import fnmatch
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncConnection

from app.core.errors import NotFoundError
from app.models import AccessGroupGrant, AccessGroupMember, SocialSetAccount
from app.models.channel_accounts import AccountState
from app.models.social_access import SetPermission
from scripts.first_social_set import UnknownTenantError, first_social_set
from tests.conftest import World, owner_session
from tests.social_world import add_account, events, seed_social_world

ROOT = Path(__file__).resolve().parents[1]


async def test_a_new_tenant_gets_its_first_set_group_and_grant_and_a_rerun_changes_nothing(
    connection: AsyncConnection, world: World
) -> None:
    social = await seed_social_world(connection, world)
    gone = await add_account(
        connection, world.a.tenant_id, name="Synthetic Old Page", state=AccountState.DISCONNECTED
    )
    tenant = world.a.tenant_id

    async with owner_session(connection, tenant) as db:
        first = await first_social_set(
            db,
            tenant,
            by="test-operator",
            set_name="NRC Pages",
            group_name="NRC Marketing",
            accounts=None,
            members=["publisher-a"],
        )
    async with owner_session(connection, tenant) as db:
        again = await first_social_set(
            db,
            tenant,
            by="test-operator",
            set_name="  nrc pages ",
            group_name="NRC MARKETING",
            accounts=None,
            members=["publisher-a"],
        )

    assert first.set_created
    assert first.group_created
    # Every connected account of the tenant, none of the other tenant's, no disconnected one.
    assert sorted(first.accounts) == sorted([social.a_fb, social.a_fb2, social.a_ig])
    assert gone not in first.accounts
    assert (again.set_created, again.group_created) == (False, False)
    assert (again.social_set_id, again.group_id) == (first.social_set_id, first.group_id)
    assert again.accounts == []
    async with owner_session(connection, tenant) as db:
        bound = set(
            await db.scalars(
                select(SocialSetAccount.account_id).where(
                    SocialSetAccount.social_set_id == first.social_set_id
                )
            )
        )
        members = list(
            await db.scalars(
                select(AccessGroupMember.user_sub).where(
                    AccessGroupMember.group_id == first.group_id
                )
            )
        )
        grants = list(
            await db.scalars(
                select(AccessGroupGrant.permission).where(
                    AccessGroupGrant.group_id == first.group_id,
                    AccessGroupGrant.social_set_id == first.social_set_id,
                )
            )
        )
    assert bound == {social.a_fb, social.a_fb2, social.a_ig}
    assert members == ["publisher-a"]
    assert grants == [SetPermission.PUBLISH]
    # Audited like the API, with the operator named.
    recorded = [
        event
        for event in await events(connection, tenant)
        if event.social_set_id == first.social_set_id or event.group_id == first.group_id
    ]
    assert recorded
    assert {event.actor for event in recorded} == {"ops:test-operator"}


async def test_picked_accounts_only_and_a_view_grant(
    connection: AsyncConnection, world: World
) -> None:
    social = await seed_social_world(connection, world)
    tenant = world.a.tenant_id

    async with owner_session(connection, tenant) as db:
        outcome = await first_social_set(
            db,
            tenant,
            by="test-operator",
            set_name="Brand North",
            group_name="Reviewers",
            accounts=[social.a_fb],
            members=["publisher-a", "publisher-a2"],
            permission=SetPermission.VIEW,
        )

    assert outcome.accounts == [social.a_fb]
    assert outcome.permission == "view"
    async with owner_session(connection, tenant) as db:
        assert set(
            await db.scalars(
                select(SocialSetAccount.account_id).where(SocialSetAccount.tenant_id == tenant)
            )
        ) == {social.a_fb}


async def test_another_tenants_account_or_member_and_an_unknown_tenant_are_refused(
    connection: AsyncConnection, world: World
) -> None:
    social = await seed_social_world(connection, world)
    tenant = world.a.tenant_id

    with pytest.raises(NotFoundError):
        async with owner_session(connection, tenant) as db:
            await first_social_set(
                db,
                tenant,
                by="test-operator",
                set_name="NRC Pages",
                group_name="NRC Marketing",
                accounts=[social.b_fb],
                members=[],
            )
    with pytest.raises(NotFoundError):
        async with owner_session(connection, tenant) as db:
            await first_social_set(
                db,
                tenant,
                by="test-operator",
                set_name="NRC Pages 2",
                group_name="NRC Marketing 2",
                accounts=[],
                members=["publisher-b"],
            )
    unknown = uuid4()
    with pytest.raises(UnknownTenantError):
        async with owner_session(connection, tenant) as db:
            await first_social_set(
                db,
                unknown,
                by="test-operator",
                set_name="NRC Pages",
                group_name="NRC Marketing",
                accounts=[],
                members=[],
            )


# ---- What the image keeps (.dockerignore)

OPS_SCRIPTS = (
    "ensure_db_roles",
    "seed_demo",
    "grant_access",
    "import_policy_graph",
    "import_policy_bundle",
    "build_policy_index",
    "import_study_snapshot",
    "set_social_limits",
    "first_social_set",
    "set_one_person_mode",
    "reconcile_approvals",
    "list_unknown_jobs",
    "job_operations",
)


def _kept(path: str, rules: list[str]) -> bool:
    # Docker's rule order: the last matching pattern wins; "!" keeps.
    kept = True
    for rule in rules:
        negate = rule.startswith("!")
        pattern = rule[1:] if negate else rule
        if fnmatch.fnmatchcase(path, pattern) or path.startswith(pattern.rstrip("/") + "/"):
            kept = negate
    return kept


def _rules() -> list[str]:
    lines = (ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()
    return [line.strip() for line in lines if line.strip() and not line.startswith("#")]


def _script_imports(name: str) -> set[str]:
    tree = ast.parse((ROOT / "scripts" / f"{name}.py").read_text(encoding="utf-8"))
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and (node.module or "").startswith("scripts."):
            found.add((node.module or "").split(".", 1)[1])
    return found


@pytest.mark.parametrize("name", OPS_SCRIPTS)
def test_the_image_keeps_each_ops_script_and_every_script_it_imports(name: str) -> None:
    rules = _rules()
    seen: set[str] = set()
    todo = [name]
    while todo:
        current = todo.pop()
        if current in seen:
            continue
        seen.add(current)
        assert _kept(f"scripts/{current}.py", rules), f"scripts/{current}.py is left out"
        todo.extend(_script_imports(current))


def test_the_image_keeps_the_policy_data_and_leaves_out_dev_and_eval_tools() -> None:
    rules = _rules()
    assert _kept("scripts/data/synthetic_policy_graph.json", rules)
    assert _kept("scripts/data/nrc-ipb-candidate-bundle-v0.3.json", rules)
    for left_out in (
        "scripts/dev_token.py",
        "scripts/higgsfield_smoke.py",
        "scripts/create_local_bucket.py",
        "scripts/eval_judge.py",
        "scripts/data/judge_eval_synthetic.json",
        "scripts/data/image_eval/clean-01.png",
    ):
        assert not _kept(left_out, rules), f"{left_out} would be in the image"
