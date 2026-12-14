# Human approvals (NRC-12): manifest binding, gates, separation, conflicts and invalidation.

import hashlib
import json
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy import event, func, select, text, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession

from app.api.deps import get_approval_rules, get_request_time
from app.core.errors import ApprovalNotFreshError, ConflictError
from app.db.session import bind_tenant
from app.models import (
    Approval,
    ApprovalInvalidation,
    ChannelAccount,
    Membership,
    MembershipStudy,
    PolicyBundle,
    StudySnapshot,
    ValidationRun,
)
from app.models.channel_accounts import AccountChannel, AccountState
from app.models.enums import (
    BundleLifecycleState,
    Channel,
    ExecutionState,
    Language,
    Outcome,
    RecruitmentStatus,
    ValidationInputKind,
)
from app.models.social_access import SocialSet, SocialSetAccount
from app.schemas.validations import RuleResultValue
from app.services import approvals, image_run_pins
from app.services.approval_placement import DispatchPlacement
from app.services.approvals import ApprovalRules
from app.services.channel_accounts import CAPABILITY_VERSION
from app.services.image_run_pins import ImageRunPin
from app.services.validations import input_hash
from scripts.seed_demo import SYNTHETIC_FACTS
from tests.approval_flow import (
    ACCOUNT_ID,
    API,
    CLEAN_PROMPT,
    OTHER_ACCOUNT_ID,
    PLACEMENT,
    REASON,
    RISKY_PROMPT,
    add_image,
    create_creative,
    decide,
    edit,
    get_manifest,
    history,
    image_pin,
    image_run,
    review_accounts,
    validate,
)
from tests.conftest import (
    ALL_ROLES,
    APP_ROLE,
    AuthHeaders,
    World,
    add_policy_bundle,
    app_session,
    as_role,
    as_tenant_owner,
    bind_test_tenant,
    owner_session,
    set_one_person_mode,
    worker_sessions,
)
from tests.social_world import FAKE_TOKEN

# Extra members of tenant A, on top of the world's creator-a and reviewer-a.
EXTRA_MEMBERS = {
    "author-reviewer-a": ["creator", "reviewer"],
    "reviewer2-a": ["reviewer"],
    "admin-a": ["admin"],
    "policy-admin-a": ["policy_admin"],
    # Every role: acts alone once one-person mode is on (NRC-65).
    "solo-a": ALL_ROLES,
}


@dataclass
class Knobs:
    # The request clock and the separation rule, changeable inside a test.
    now: datetime | None = None
    require_separation: bool = True


@pytest.fixture
def knobs() -> Knobs:
    return Knobs()


@pytest.fixture
def app_overrides(knobs: Knobs) -> dict[Callable[..., object], Callable[..., object]]:
    async def clock() -> datetime:
        return knobs.now or datetime.now(UTC)

    async def rules() -> ApprovalRules:
        return ApprovalRules(validity_days=30, require_separation=knobs.require_separation)

    return {get_request_time: clock, get_approval_rules: rules}


@pytest.fixture(autouse=True)
async def extra_members(connection: AsyncConnection, world: World) -> None:
    async with owner_session(connection, world.a.tenant_id) as db:
        db.add_all(review_accounts(world.a.tenant_id))
        db.add_all(
            Membership(tenant_id=world.a.tenant_id, user_sub=sub, roles=roles)
            for sub, roles in EXTRA_MEMBERS.items()
        )
        await db.flush()
        db.add_all(
            MembershipStudy(tenant_id=world.a.tenant_id, user_sub=sub, study_id=study)
            for sub in EXTRA_MEMBERS
            for study in (world.a.study_id, world.a.closed_study_id)
        )


@asynccontextmanager
async def _app_db(connection: AsyncConnection, tenant_id: UUID) -> AsyncIterator[AsyncSession]:
    # As the API role, bound to the tenant; committed (a savepoint of the test) on exit.
    async with app_session(connection) as db:
        await bind_tenant(db, tenant_id)
        yield db
        await db.commit()


async def _prepare(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    connection: AsyncConnection,
    world: World,
    *,
    sub: str = "creator-a",
    prompt: str | None = None,
    caption_run: bool = True,
    image: bool = True,
    image_results: dict[str, RuleResultValue] | None = None,
    image_outcome: Outcome | None = None,
    post_format: str = "feed_image",
) -> dict[str, Any]:
    # A creative whose brief, caption and image are validated (unless told otherwise).
    extra = {} if prompt is None else {"prompt": prompt}
    creative = await create_creative(
        client, auth, world.a, sub=sub, post_format=post_format, **extra
    )
    worker = worker_sessions(connection)
    await validate(client, auth, world.a.tenant_id, creative["id"], 1, "brief", worker, sub=sub)
    if caption_run:
        await validate(client, auth, world.a.tenant_id, creative["id"], 1, "text", worker, sub=sub)
    # The worker's session left its role on the shared connection: back to the API's, as world
    # leaves it, for the test's own statements.
    await as_role(connection, APP_ROLE)
    if image:
        async with _app_db(connection, world.a.tenant_id) as db:
            asset_id, checksum = await add_image(db, world.a, creative["id"], 1, generated_by=sub)
            db.add(
                image_run(
                    world.a,
                    creative["id"],
                    1,
                    checksum,
                    pin=await image_pin(db, asset_id),
                    results=image_results,
                    outcome=image_outcome,
                )
            )
    return creative


async def _approved(
    client: httpx.AsyncClient, auth: AuthHeaders, connection: AsyncConnection, world: World
) -> tuple[dict[str, Any], dict[str, Any]]:
    creative = await _prepare(client, auth, connection, world)
    view = await get_manifest(client, auth, world.a.tenant_id, creative["id"])
    response = await decide(client, auth, world.a.tenant_id, view)
    assert response.status_code == 201, response.text
    approval: dict[str, Any] = response.json()
    return creative, approval


async def _count(connection: AsyncConnection, tenant_id: UUID, model: type[Any]) -> int:
    await bind_test_tenant(connection, tenant_id)
    return int(await connection.scalar(select(func.count()).select_from(model)) or 0)


async def _invalidations(connection: AsyncConnection, tenant_id: UUID) -> set[tuple[str, str]]:
    await bind_test_tenant(connection, tenant_id)
    rows = await connection.execute(
        select(ApprovalInvalidation.reason, ApprovalInvalidation.source)
    )
    return {(str(reason), str(source)) for reason, source in rows}


async def _dispatch(
    connection: AsyncConnection,
    tenant_id: UUID,
    approval_id: str,
    now: datetime | None = None,
    placement: DispatchPlacement = PLACEMENT,
) -> approvals.DispatchClearance:
    async with app_session(connection) as db:
        await bind_tenant(db, tenant_id)
        return await approvals.assert_dispatch_allowed(
            db, tenant_id, UUID(approval_id), placement=placement, now=now
        )


def _codes(body: dict[str, Any]) -> list[str]:
    return [blocker["code"] for blocker in body["blockers"]]


# ---- Approving exactly what was shown.


async def test_reviewer_approves_the_validated_version_and_the_history_shows_it(
    client: httpx.AsyncClient, connection: AsyncConnection, world: World, auth: AuthHeaders
) -> None:
    creative = await _prepare(client, auth, connection, world)
    view = await get_manifest(client, auth, world.a.tenant_id, creative["id"])

    response = await decide(client, auth, world.a.tenant_id, view, reason="Matches the brief.")
    record = await history(client, auth, world.a.tenant_id, creative["id"])

    assert (view["approvable"], view["blockers"], view["adjudications_required"]) == (
        True,
        [],
        [],
    )
    manifest = view["manifest"]
    assert manifest["manifest_schema"] == "approval-manifest-v1"
    assert [run["input_kind"] for run in manifest["validation_runs"]] == ["brief", "text", "image"]
    assert manifest["placement"]["channel_account_id"] == str(ACCOUNT_ID)
    assert manifest["content"]["script"] is None
    assert manifest["media_authorizations"] == []
    assert manifest["creative"]["authors"] == ["creator-a"]
    assert response.status_code == 201, response.text
    approval = response.json()
    assert approval["decision"] == "APPROVE"
    assert approval["sequence"] == 1
    assert approval["manifest_sha256"] == view["manifest_sha256"]
    assert approval["manifest"] == manifest
    assert (approval["approver_sub"], approval["approver_roles"]) == ("reviewer-a", ["reviewer"])
    assert approval["permission_policy"] == {
        "policy": "approval-permissions-v1",
        "capability": "approval:decide",
        "approver_roles": ["reviewer"],
        "separation_required": True,
        "validity_days": 30,
        "one_person_mode": False,
        "self_approved": False,
    }
    expires_at = datetime.fromisoformat(approval["expires_at"])
    assert timedelta(days=29) < expires_at - datetime.now(UTC) <= timedelta(days=30)
    assert (approval["fresh"], approval["stale_reasons"], approval["invalidations"]) == (
        True,
        [],
        [],
    )
    assert [item["approval_id"] for item in record["items"]] == [approval["approval_id"]]
    assert record["effective"] == {
        "state": "APPROVED",
        "approval_id": approval["approval_id"],
        "decision_version": 1,
        "current_version": 1,
        "fresh": True,
        "stale_reasons": [],
        "next_action": "DISPATCH",
        "blockers": [],
    }


async def test_manifest_hash_is_sha256_of_canonical_json(
    client: httpx.AsyncClient, connection: AsyncConnection, world: World, auth: AuthHeaders
) -> None:
    creative = await _prepare(client, auth, connection, world)

    first = await get_manifest(client, auth, world.a.tenant_id, creative["id"])
    again = await get_manifest(client, auth, world.a.tenant_id, creative["id"], sub="creator-a")

    canonical = json.dumps(
        first["manifest"], sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    assert first["manifest_sha256"] == hashlib.sha256(canonical.encode()).hexdigest()
    assert again["manifest_sha256"] == first["manifest_sha256"]


async def test_a_tampered_manifest_hash_is_refused(
    client: httpx.AsyncClient, connection: AsyncConnection, world: World, auth: AuthHeaders
) -> None:
    creative = await _prepare(client, auth, connection, world)
    view = await get_manifest(client, auth, world.a.tenant_id, creative["id"])

    response = await decide(client, auth, world.a.tenant_id, view, manifest_sha256="0" * 64)

    assert response.status_code == 409
    assert response.json()["code"] == "APPROVAL_MANIFEST_MISMATCH"
    assert response.json()["details"]["manifest_sha256"] == view["manifest_sha256"]
    assert await _count(connection, world.a.tenant_id, Approval) == 0


async def test_a_manifest_shown_before_an_edit_cannot_approve_either_version(
    client: httpx.AsyncClient, connection: AsyncConnection, world: World, auth: AuthHeaders
) -> None:
    creative = await _prepare(client, auth, connection, world)
    view = await get_manifest(client, auth, world.a.tenant_id, creative["id"])
    assert (await edit(client, auth, world.a.tenant_id, creative["id"], 1)).status_code == 200

    old_version = await decide(client, auth, world.a.tenant_id, view)
    new_version = await decide(client, auth, world.a.tenant_id, {**view, "creative_version": 2})

    assert old_version.status_code == 409
    assert old_version.json()["code"] == "APPROVAL_NOT_ALLOWED"
    assert "NOT_CURRENT_VERSION" in _codes(old_version.json()["details"])
    assert new_version.status_code == 409
    assert new_version.json()["code"] == "APPROVAL_MANIFEST_MISMATCH"
    assert await _count(connection, world.a.tenant_id, Approval) == 0


async def test_a_frontend_supplied_pass_is_rejected_as_an_unknown_field(
    client: httpx.AsyncClient, connection: AsyncConnection, world: World, auth: AuthHeaders
) -> None:
    creative = await _prepare(client, auth, connection, world, caption_run=False)
    view = await get_manifest(client, auth, world.a.tenant_id, creative["id"])

    response = await client.post(
        f"{API}/approvals",
        headers=auth("reviewer-a", world.a.tenant_id, **{"Idempotency-Key": uuid4().hex}),
        json={
            "creative_id": creative["id"],
            "creative_version": 1,
            "manifest_sha256": view["manifest_sha256"],
            "decision": "APPROVE",
            "expected_sequence": 0,
            "validation_outcome": "PASS",
        },
    )
    plain = await decide(client, auth, world.a.tenant_id, view)

    assert response.status_code == 422
    assert plain.status_code == 409
    assert _codes(plain.json()["details"]) == ["VALIDATION_MISSING"]
    assert plain.json()["details"]["blockers"][0]["input_kind"] == "text"


# ---- Who may decide.


async def test_another_tenants_creative_is_not_found(
    client: httpx.AsyncClient, connection: AsyncConnection, world: World, auth: AuthHeaders
) -> None:
    foreign = await create_creative(client, auth, world.b, sub="creator-b")
    view = {
        "creative_id": foreign["id"],
        "creative_version": 1,
        "manifest_sha256": "a" * 64,
        "latest_sequence": 0,
    }
    reviewer = auth("reviewer-a", world.a.tenant_id)

    decision = await decide(client, auth, world.a.tenant_id, view, account=ACCOUNT_ID)
    guessed = await decide(
        client,
        auth,
        world.a.tenant_id,
        {**view, "creative_id": str(uuid4())},
        account=ACCOUNT_ID,
    )
    manifest = await client.get(
        f"{API}/creatives/{foreign['id']}/approval-manifest", headers=reviewer
    )
    record = await client.get(f"{API}/creatives/{foreign['id']}/approvals", headers=reviewer)

    assert [r.status_code for r in (decision, guessed, manifest, record)] == [404] * 4


@pytest.mark.parametrize("sub", ["creator-a", "admin-a", "policy-admin-a"])
async def test_roles_without_the_approval_capability_cannot_decide(
    client: httpx.AsyncClient,
    connection: AsyncConnection,
    world: World,
    auth: AuthHeaders,
    sub: str,
) -> None:
    creative = await _prepare(client, auth, connection, world)
    view = await get_manifest(client, auth, world.a.tenant_id, creative["id"])

    response = await decide(client, auth, world.a.tenant_id, view, sub=sub)

    assert response.status_code == 403
    assert response.json()["code"] == "FORBIDDEN"


async def test_the_author_cannot_approve_their_own_creative(
    client: httpx.AsyncClient, connection: AsyncConnection, world: World, auth: AuthHeaders
) -> None:
    creative = await _prepare(client, auth, connection, world, sub="author-reviewer-a")
    view = await get_manifest(client, auth, world.a.tenant_id, creative["id"])

    response = await decide(client, auth, world.a.tenant_id, view, sub="author-reviewer-a")

    assert response.status_code == 403
    assert response.json()["code"] == "SELF_APPROVAL_NOT_ALLOWED"
    assert await _count(connection, world.a.tenant_id, Approval) == 0


async def test_an_editor_of_an_earlier_version_cannot_approve_a_later_one(
    client: httpx.AsyncClient, connection: AsyncConnection, world: World, auth: AuthHeaders
) -> None:
    creative = await create_creative(client, auth, world.a)
    edited = await edit(client, auth, world.a.tenant_id, creative["id"], 1, sub="author-reviewer-a")
    assert edited.status_code == 200
    await edit(client, auth, world.a.tenant_id, creative["id"], 2, caption="Third caption.")
    view = await get_manifest(client, auth, world.a.tenant_id, creative["id"])

    response = await decide(client, auth, world.a.tenant_id, view, sub="author-reviewer-a")

    assert view["manifest"]["creative"]["authors"] == ["author-reviewer-a", "creator-a"]
    assert response.json()["code"] == "SELF_APPROVAL_NOT_ALLOWED"


async def test_the_image_generator_counts_as_an_author(
    client: httpx.AsyncClient, connection: AsyncConnection, world: World, auth: AuthHeaders
) -> None:
    creative = await _prepare(client, auth, connection, world, image=False)
    async with _app_db(connection, world.a.tenant_id) as db:
        asset_id, checksum = await add_image(
            db, world.a, creative["id"], 1, generated_by="author-reviewer-a"
        )
        db.add(image_run(world.a, creative["id"], 1, checksum, pin=await image_pin(db, asset_id)))
    view = await get_manifest(client, auth, world.a.tenant_id, creative["id"])

    response = await decide(client, auth, world.a.tenant_id, view, sub="author-reviewer-a")

    assert response.json()["code"] == "SELF_APPROVAL_NOT_ALLOWED"


async def test_separation_switched_off_lets_an_author_approve(
    client: httpx.AsyncClient,
    connection: AsyncConnection,
    world: World,
    auth: AuthHeaders,
    knobs: Knobs,
) -> None:
    # Local and demo only (Settings refuses it elsewhere); recorded in the permission policy.
    knobs.require_separation = False
    creative = await _prepare(client, auth, connection, world, sub="author-reviewer-a")
    view = await get_manifest(client, auth, world.a.tenant_id, creative["id"])

    response = await decide(client, auth, world.a.tenant_id, view, sub="author-reviewer-a")

    assert response.status_code == 201, response.text
    assert response.json()["permission_policy"]["separation_required"] is False


# ---- One-person mode (NRC-65).


async def test_one_person_mode_lets_a_login_with_every_role_approve_its_own_post(
    client: httpx.AsyncClient, connection: AsyncConnection, world: World, auth: AuthHeaders
) -> None:
    await set_one_person_mode(connection, world.a.tenant_id)
    creative = await _prepare(client, auth, connection, world, sub="solo-a")
    view = await get_manifest(client, auth, world.a.tenant_id, creative["id"], sub="solo-a")

    response = await decide(client, auth, world.a.tenant_id, view, sub="solo-a")

    assert response.status_code == 201, response.text
    approval = response.json()
    assert approval["approver_sub"] == "solo-a"
    assert view["manifest"]["creative"]["authors"] == ["solo-a"]
    assert approval["permission_policy"] == {
        "policy": "approval-permissions-v1",
        "capability": "approval:decide",
        "approver_roles": sorted(ALL_ROLES),
        "separation_required": False,
        "validity_days": 30,
        "one_person_mode": True,
        "self_approved": True,
    }


async def test_one_person_mode_still_stops_a_login_without_every_role(
    client: httpx.AsyncClient, connection: AsyncConnection, world: World, auth: AuthHeaders
) -> None:
    await set_one_person_mode(connection, world.a.tenant_id)
    creative = await _prepare(client, auth, connection, world, sub="author-reviewer-a")
    view = await get_manifest(client, auth, world.a.tenant_id, creative["id"])

    response = await decide(client, auth, world.a.tenant_id, view, sub="author-reviewer-a")

    assert response.status_code == 403
    assert response.json()["code"] == "SELF_APPROVAL_NOT_ALLOWED"
    assert await _count(connection, world.a.tenant_id, Approval) == 0


async def test_without_one_person_mode_every_role_still_cannot_self_approve(
    client: httpx.AsyncClient, connection: AsyncConnection, world: World, auth: AuthHeaders
) -> None:
    creative = await _prepare(client, auth, connection, world, sub="solo-a")
    view = await get_manifest(client, auth, world.a.tenant_id, creative["id"])

    response = await decide(client, auth, world.a.tenant_id, view, sub="solo-a")

    assert response.status_code == 403
    assert response.json()["code"] == "SELF_APPROVAL_NOT_ALLOWED"


async def test_one_person_mode_records_a_second_persons_approval_as_not_self_approved(
    client: httpx.AsyncClient, connection: AsyncConnection, world: World, auth: AuthHeaders
) -> None:
    await set_one_person_mode(connection, world.a.tenant_id)
    creative = await _prepare(client, auth, connection, world)
    view = await get_manifest(client, auth, world.a.tenant_id, creative["id"])

    response = await decide(client, auth, world.a.tenant_id, view, sub="solo-a")

    assert response.status_code == 201, response.text
    policy = response.json()["permission_policy"]
    assert (policy["one_person_mode"], policy["self_approved"]) == (True, False)


# ---- Gates.


async def test_a_failed_brief_blocks_approval_and_cannot_be_adjudicated(
    client: httpx.AsyncClient, connection: AsyncConnection, world: World, auth: AuthHeaders
) -> None:
    creative = await _prepare(client, auth, connection, world, prompt=RISKY_PROMPT)
    view = await get_manifest(client, auth, world.a.tenant_id, creative["id"])
    brief_run = view["manifest"]["validation_runs"][0]["validation_run_id"]

    response = await decide(
        client,
        auth,
        world.a.tenant_id,
        view,
        adjudications=[{"validation_run_id": brief_run, "rule_id": "REC-04", "reason": REASON}],
    )

    assert view["approvable"] is False
    assert _codes(view) == ["VALIDATION_FAILED"]
    assert response.status_code == 409
    details = response.json()["details"]
    assert _codes(details) == ["VALIDATION_FAILED"]
    assert details["invalid_adjudications"] == [
        {"validation_run_id": brief_run, "rule_id": "REC-04"}
    ]


async def test_a_failed_image_blocks_approval(
    client: httpx.AsyncClient, connection: AsyncConnection, world: World, auth: AuthHeaders
) -> None:
    creative = await _prepare(
        client, auth, connection, world, image_results={"REC-09": RuleResultValue.FAIL}
    )

    view = await get_manifest(client, auth, world.a.tenant_id, creative["id"])

    assert _codes(view) == ["VALIDATION_FAILED"]
    assert view["blockers"][0]["input_kind"] == "image"


async def test_a_mandatory_rule_unable_to_assess_blocks_and_cannot_be_adjudicated(
    client: httpx.AsyncClient, connection: AsyncConnection, world: World, auth: AuthHeaders
) -> None:
    creative = await _prepare(
        client,
        auth,
        connection,
        world,
        image_results={"REC-09": RuleResultValue.UNABLE_TO_ASSESS},
    )
    view = await get_manifest(client, auth, world.a.tenant_id, creative["id"])
    image_run_id = view["manifest"]["validation_runs"][2]["validation_run_id"]

    response = await decide(
        client,
        auth,
        world.a.tenant_id,
        view,
        adjudications=[{"validation_run_id": image_run_id, "rule_id": "REC-09", "reason": REASON}],
    )

    assert _codes(view) == ["RULE_UNABLE_TO_ASSESS"]
    assert view["blockers"][0]["rule_id"] == "REC-09"
    assert view["adjudications_required"] == []
    assert response.status_code == 409
    assert response.json()["details"]["invalid_adjudications"] == [
        {"validation_run_id": image_run_id, "rule_id": "REC-09"}
    ]


@pytest.mark.parametrize(
    ("rule_id", "result"),
    [
        pytest.param("REC-09", RuleResultValue.NEEDS_REVIEW, id="mandatory-needs-review"),
        pytest.param("REC-06", RuleResultValue.FAIL, id="optional-fail"),
    ],
)
async def test_an_item_needing_review_is_approved_only_with_an_adjudication(
    client: httpx.AsyncClient,
    connection: AsyncConnection,
    world: World,
    auth: AuthHeaders,
    rule_id: str,
    result: RuleResultValue,
) -> None:
    creative = await _prepare(client, auth, connection, world, image_results={rule_id: result})
    view = await get_manifest(client, auth, world.a.tenant_id, creative["id"])
    image_run_id = view["manifest"]["validation_runs"][2]["validation_run_id"]
    answer = {"validation_run_id": image_run_id, "rule_id": rule_id}

    missing = await decide(client, auth, world.a.tenant_id, view)
    too_short = await decide(
        client, auth, world.a.tenant_id, view, adjudications=[{**answer, "reason": "ok"}]
    )
    approved = await decide(
        client,
        auth,
        world.a.tenant_id,
        view,
        adjudications=[{**answer, "reason": REASON, "evidence": "Protocol v3, page 12"}],
    )

    assert view["approvable"] is True
    assert [(i["rule_id"], i["result"]) for i in view["adjudications_required"]] == [
        (rule_id, result.value)
    ]
    assert missing.status_code == 409
    assert missing.json()["details"]["missing_adjudications"][0]["rule_id"] == rule_id
    assert too_short.status_code == 422
    assert approved.status_code == 201, approved.text
    [stored] = approved.json()["adjudications"]
    assert (stored["rule_id"], stored["result"], stored["reason"]) == (
        rule_id,
        result.value,
        REASON,
    )
    assert stored["evidence"] == "Protocol v3, page 12"


async def test_adjudicating_a_rule_that_passed_is_refused(
    client: httpx.AsyncClient, connection: AsyncConnection, world: World, auth: AuthHeaders
) -> None:
    creative = await _prepare(client, auth, connection, world)
    view = await get_manifest(client, auth, world.a.tenant_id, creative["id"])
    brief_run = view["manifest"]["validation_runs"][0]["validation_run_id"]

    response = await decide(
        client,
        auth,
        world.a.tenant_id,
        view,
        adjudications=[{"validation_run_id": brief_run, "rule_id": "REC-01", "reason": REASON}],
    )

    assert response.status_code == 409
    assert response.json()["details"]["invalid_adjudications"] == [
        {"validation_run_id": brief_run, "rule_id": "REC-01"}
    ]


async def test_needs_review_without_a_rule_to_resolve_stays_blocked(
    client: httpx.AsyncClient, connection: AsyncConnection, world: World, auth: AuthHeaders
) -> None:
    # The outcome says NEEDS_REVIEW but every rule passed: nothing a reviewer may settle.
    creative = await _prepare(client, auth, connection, world, image_outcome=Outcome.NEEDS_REVIEW)

    view = await get_manifest(client, auth, world.a.tenant_id, creative["id"])

    assert _codes(view) == ["VALIDATION_UNRESOLVED"]


# A Story image is published as an image, so it is gated like a feed image (NRC-32).
IMAGE_FORMATS = pytest.mark.parametrize("post_format", ["feed_image", "story_image"])


@IMAGE_FORMATS
async def test_without_an_image_the_version_cannot_be_approved(
    client: httpx.AsyncClient,
    connection: AsyncConnection,
    world: World,
    auth: AuthHeaders,
    post_format: str,
) -> None:
    creative = await _prepare(client, auth, connection, world, image=False, post_format=post_format)

    view = await get_manifest(client, auth, world.a.tenant_id, creative["id"])

    assert _codes(view) == ["IMAGE_MISSING"]


@IMAGE_FORMATS
async def test_an_image_without_a_stored_validation_cannot_be_approved(
    client: httpx.AsyncClient,
    connection: AsyncConnection,
    world: World,
    auth: AuthHeaders,
    post_format: str,
) -> None:
    creative = await _prepare(client, auth, connection, world, image=False, post_format=post_format)
    async with _app_db(connection, world.a.tenant_id) as db:
        await add_image(db, world.a, creative["id"], 1)

    view = await get_manifest(client, auth, world.a.tenant_id, creative["id"])
    response = await decide(client, auth, world.a.tenant_id, view)

    assert _codes(view) == ["IMAGE_NOT_VALIDATED"]
    assert view["approvable"] is False
    assert response.status_code == 409


@IMAGE_FORMATS
async def test_an_image_with_a_passing_validation_is_approved(
    client: httpx.AsyncClient,
    connection: AsyncConnection,
    world: World,
    auth: AuthHeaders,
    post_format: str,
) -> None:
    creative = await _prepare(client, auth, connection, world, post_format=post_format)

    view = await get_manifest(client, auth, world.a.tenant_id, creative["id"])
    response = await decide(client, auth, world.a.tenant_id, view)

    assert _codes(view) == []
    assert view["manifest"]["placement"]["post_format"] == post_format
    assert "image" in {run["input_kind"] for run in view["manifest"]["validation_runs"]}
    assert response.status_code == 201, response.text


async def test_a_failed_story_image_blocks_approval(
    client: httpx.AsyncClient, connection: AsyncConnection, world: World, auth: AuthHeaders
) -> None:
    creative = await _prepare(
        client,
        auth,
        connection,
        world,
        image_results={"REC-09": RuleResultValue.FAIL},
        post_format="story_image",
    )

    view = await get_manifest(client, auth, world.a.tenant_id, creative["id"])
    response = await decide(client, auth, world.a.tenant_id, view)

    assert _codes(view) == ["VALIDATION_FAILED"]
    assert response.status_code == 409


async def test_an_image_validation_of_other_bytes_does_not_count(
    client: httpx.AsyncClient, connection: AsyncConnection, world: World, auth: AuthHeaders
) -> None:
    creative = await _prepare(client, auth, connection, world, image=False)
    async with _app_db(connection, world.a.tenant_id) as db:
        asset_id, _ = await add_image(db, world.a, creative["id"], 1)
        db.add(image_run(world.a, creative["id"], 1, "f" * 64, pin=await image_pin(db, asset_id)))

    view = await get_manifest(client, auth, world.a.tenant_id, creative["id"])

    assert _codes(view) == ["IMAGE_NOT_VALIDATED"]
    assert view["blockers"][0]["validation_run_id"] is not None


async def test_an_image_run_of_another_asset_with_identical_bytes_does_not_clear_the_image(
    client: httpx.AsyncClient, connection: AsyncConnection, world: World, auth: AuthHeaders
) -> None:
    creative = await _prepare(client, auth, connection, world, image=False)
    async with _app_db(connection, world.a.tenant_id) as db:
        first, checksum = await add_image(db, world.a, creative["id"], 1, content=b"same bytes")
        # The version's image now: another asset with exactly the same bytes.
        second, same = await add_image(db, world.a, creative["id"], 1, content=b"same bytes")
        assert same == checksum
        db.add(image_run(world.a, creative["id"], 1, checksum, pin=await image_pin(db, first)))

    view = await get_manifest(client, auth, world.a.tenant_id, creative["id"])
    refused = await decide(client, auth, world.a.tenant_id, view)

    assert view["manifest"]["asset"]["asset_id"] == str(second)
    assert _codes(view) == ["IMAGE_NOT_VALIDATED"]
    assert refused.status_code == 409, refused.text
    assert _codes(refused.json()["details"]) == ["IMAGE_NOT_VALIDATED"]

    # A run of the version's own image clears it.
    async with _app_db(connection, world.a.tenant_id) as db:
        db.add(image_run(world.a, creative["id"], 1, checksum, pin=await image_pin(db, second)))
    cleared = await get_manifest(client, auth, world.a.tenant_id, creative["id"])
    assert cleared["blockers"] == []


async def test_an_image_run_of_another_stored_version_of_the_asset_does_not_clear_it(
    client: httpx.AsyncClient, connection: AsyncConnection, world: World, auth: AuthHeaders
) -> None:
    creative = await _prepare(client, auth, connection, world, image=False)
    async with _app_db(connection, world.a.tenant_id) as db:
        asset_id, checksum = await add_image(db, world.a, creative["id"], 1)
        other_version = ImageRunPin(
            asset_id=asset_id, s3_version_id="3HL4kqtJlcpXroDTDmJ.rmSpXd3dIbrHY"
        )
        db.add(image_run(world.a, creative["id"], 1, checksum, pin=other_version))

    view = await get_manifest(client, auth, world.a.tenant_id, creative["id"])

    assert view["manifest"]["asset"]["s3_version_id"] != other_version.s3_version_id
    assert _codes(view) == ["IMAGE_NOT_VALIDATED"]
    assert view["blockers"][0]["validation_run_id"] is not None


async def test_without_nrc_8_pins_no_image_run_clears_an_image(
    client: httpx.AsyncClient,
    connection: AsyncConnection,
    world: World,
    auth: AuthHeaders,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # This build's own reader: validation_runs has no asset columns, so the stored run of the
    # exact image (bytes, asset and version) still clears nothing. Fail closed.
    monkeypatch.setattr(image_run_pins, "IMAGE_RUN_PINS", image_run_pins.UNPINNED)
    creative = await _prepare(client, auth, connection, world)

    view = await get_manifest(client, auth, world.a.tenant_id, creative["id"])
    refused = await decide(client, auth, world.a.tenant_id, view)

    assert _codes(view) == ["IMAGE_NOT_VALIDATED"]
    assert refused.status_code == 409, refused.text
    assert await _count(connection, world.a.tenant_id, Approval) == 0


async def test_a_validation_against_an_older_policy_is_stale(
    client: httpx.AsyncClient, connection: AsyncConnection, world: World, auth: AuthHeaders
) -> None:
    creative = await _prepare(client, auth, connection, world)
    async with as_tenant_owner(connection, world.a.tenant_id):
        await add_policy_bundle(connection, world.a.tenant_id, 2)

    view = await get_manifest(client, auth, world.a.tenant_id, creative["id"])

    assert _codes(view) == ["VALIDATION_STALE", "VALIDATION_STALE", "IMAGE_NOT_VALIDATED"]


async def test_a_run_of_an_older_policy_stored_later_does_not_hide_the_current_one(
    client: httpx.AsyncClient, connection: AsyncConnection, world: World, auth: AuthHeaders
) -> None:
    # Validation is a worker job (NRC-7): a run queued under an older policy can be stored after
    # the current one. The gate reads the current run, not merely the newest.
    creative = await _prepare(client, auth, connection, world)
    current = await get_manifest(client, auth, world.a.tenant_id, creative["id"])
    async with as_tenant_owner(connection, world.a.tenant_id):
        older_bundle = await add_policy_bundle(
            connection, world.a.tenant_id, 2, state=BundleLifecycleState.RETIRED
        )
    stored_at = datetime.now(UTC) + timedelta(minutes=1)
    late_run_id = uuid4()
    async with _app_db(connection, world.a.tenant_id) as db:
        db.add(
            ValidationRun(
                id=late_run_id,
                tenant_id=world.a.tenant_id,
                creative_id=UUID(creative["id"]),
                creative_version=1,
                input_kind=ValidationInputKind.BRIEF,
                state=ExecutionState.SUCCEEDED,
                outcome=Outcome.PASS,
                input_hash=input_hash(ValidationInputKind.BRIEF, CLEAN_PROMPT),
                policy_bundle_id=older_bundle,
                policy_bundle_version=2,
                study_snapshot_version=1,
                result={"gates": [], "rule_results": [], "findings": [], "coverage_gaps": []},
                created_by="creator-a",
                evaluated_at=stored_at,
                created_at=stored_at,
            )
        )

    view = await get_manifest(client, auth, world.a.tenant_id, creative["id"])

    assert view["blockers"] == []
    assert view["manifest"]["validation_runs"] == current["manifest"]["validation_runs"]
    assert late_run_id not in {
        UUID(run["validation_run_id"]) for run in view["manifest"]["validation_runs"]
    }


async def test_a_closed_study_blocks_approval(
    client: httpx.AsyncClient, connection: AsyncConnection, world: World, auth: AuthHeaders
) -> None:
    creative = await _prepare(client, auth, connection, world)
    await _new_snapshot(connection, world, RecruitmentStatus.CLOSED)

    view = await get_manifest(client, auth, world.a.tenant_id, creative["id"])

    assert _codes(view) == ["STUDY_CLOSED", "STUDY_CHANGED"]


async def _recruitment_window(
    connection: AsyncConnection,
    world: World,
    *,
    starts_at: datetime | None = None,
    ends_at: datetime | None = None,
) -> None:
    # The approved window on the version's own snapshot (no new snapshot, so no STUDY_CHANGED);
    # its stored status stays RECRUITING.
    async with owner_session(connection, world.a.tenant_id) as db:
        await db.execute(
            update(StudySnapshot)
            .where(StudySnapshot.id == world.a.snapshot_id)
            .values(recruitment_starts_at=starts_at, recruitment_ends_at=ends_at)
        )


async def test_an_approval_is_refused_once_the_recruitment_end_date_has_passed(
    client: httpx.AsyncClient,
    connection: AsyncConnection,
    world: World,
    auth: AuthHeaders,
    knobs: Knobs,
) -> None:
    creative = await _prepare(client, auth, connection, world)
    ends_at = datetime.now(UTC) + timedelta(days=1)
    await _recruitment_window(connection, world, ends_at=ends_at)
    shown_while_open = await get_manifest(client, auth, world.a.tenant_id, creative["id"])
    assert shown_while_open["approvable"], shown_while_open["blockers"]

    # The end instant itself is already past (NRC-2's half-open window).
    knobs.now = ends_at
    view = await get_manifest(client, auth, world.a.tenant_id, creative["id"])
    response = await decide(client, auth, world.a.tenant_id, shown_while_open)

    assert _codes(view) == ["STUDY_CLOSED"]
    assert "has ended" in view["blockers"][0]["message"]
    assert response.status_code == 409, response.text
    assert response.json()["code"] == "APPROVAL_NOT_ALLOWED"
    assert _codes(response.json()["details"]) == ["STUDY_CLOSED"]
    assert await _count(connection, world.a.tenant_id, Approval) == 0


async def test_an_approval_is_refused_before_the_recruitment_start_date(
    client: httpx.AsyncClient, connection: AsyncConnection, world: World, auth: AuthHeaders
) -> None:
    creative = await _prepare(client, auth, connection, world)
    await _recruitment_window(connection, world, starts_at=datetime.now(UTC) + timedelta(days=7))

    view = await get_manifest(client, auth, world.a.tenant_id, creative["id"])
    response = await decide(client, auth, world.a.tenant_id, view)

    assert _codes(view) == ["STUDY_CLOSED"]
    assert "has not started" in view["blockers"][0]["message"]
    assert response.status_code == 409, response.text
    assert _codes(response.json()["details"]) == ["STUDY_CLOSED"]


async def test_an_open_ended_recruitment_window_still_approves(
    client: httpx.AsyncClient,
    connection: AsyncConnection,
    world: World,
    auth: AuthHeaders,
    knobs: Knobs,
) -> None:
    creative = await _prepare(client, auth, connection, world)
    started = datetime.now(UTC) - timedelta(days=30)
    await _recruitment_window(connection, world, starts_at=started)
    knobs.now = datetime.now(UTC) + timedelta(days=20)

    view = await get_manifest(client, auth, world.a.tenant_id, creative["id"])
    response = await decide(client, auth, world.a.tenant_id, view)

    assert view["blockers"] == []
    assert response.status_code == 201, response.text


# ---- Duplicates and conflicts.


async def test_a_repeated_approval_records_one_decision(
    client: httpx.AsyncClient, connection: AsyncConnection, world: World, auth: AuthHeaders
) -> None:
    creative = await _prepare(client, auth, connection, world)
    view = await get_manifest(client, auth, world.a.tenant_id, creative["id"])

    first = await decide(client, auth, world.a.tenant_id, view, key="approve-key-0001")
    same_key = await decide(client, auth, world.a.tenant_id, view, key="approve-key-0001")
    new_key = await decide(client, auth, world.a.tenant_id, view, key="approve-key-0002")

    assert first.status_code == 201
    assert "Idempotent-Replayed" not in first.headers
    for again in (same_key, new_key):
        assert again.status_code == 201
        assert again.headers["Idempotent-Replayed"] == "true"
        assert again.json()["approval_id"] == first.json()["approval_id"]
    assert await _count(connection, world.a.tenant_id, Approval) == 1


async def test_conflicting_decisions_are_guarded_by_the_sequence(
    client: httpx.AsyncClient, connection: AsyncConnection, world: World, auth: AuthHeaders
) -> None:
    creative = await _prepare(client, auth, connection, world)
    view = await get_manifest(client, auth, world.a.tenant_id, creative["id"])
    approved = await decide(client, auth, world.a.tenant_id, view)
    reason = "The image does not match the study population."

    late = await decide(
        client, auth, world.a.tenant_id, view, decision="REJECT", sub="reviewer2-a", reason=reason
    )
    rejected = await decide(
        client,
        auth,
        world.a.tenant_id,
        view,
        decision="REJECT",
        sub="reviewer2-a",
        reason=reason,
        expected_sequence=1,
    )
    record = await history(client, auth, world.a.tenant_id, creative["id"])

    assert late.status_code == 409
    assert late.json()["code"] == "DECISION_CONFLICT"
    assert late.json()["details"] == {"current_sequence": 1}
    assert rejected.status_code == 201, rejected.text
    assert rejected.json()["sequence"] == 2
    newest, oldest = record["items"]
    assert newest["decision"] == "REJECT"
    assert (newest["fresh"], newest["expires_at"], newest["reason"]) == (None, None, reason)
    assert oldest["approval_id"] == approved.json()["approval_id"]
    assert oldest["stale_reasons"] == ["SUPERSEDED"]
    assert [(i["reason"], i["source"]) for i in oldest["invalidations"]] == [
        ("SUPERSEDED", "decision")
    ]
    assert (record["effective"]["state"], record["effective"]["next_action"]) == (
        "REJECTED",
        "REVISE",
    )
    with pytest.raises(ApprovalNotFreshError):
        await _dispatch(connection, world.a.tenant_id, approved.json()["approval_id"])


@pytest.mark.parametrize(
    "body",
    [
        pytest.param({"decision": "REJECT"}, id="reject-without-reason"),
        pytest.param({"decision": "REQUEST_CHANGES", "reason": "short"}, id="short-reason"),
        pytest.param(
            {
                "decision": "REJECT",
                "reason": "Not suitable for this audience.",
                "adjudications": [
                    {"validation_run_id": str(uuid4()), "rule_id": "REC-01", "reason": REASON}
                ],
            },
            id="adjudication-with-reject",
        ),
        pytest.param({"decision": "APPROVE", "manifest_sha256": "XYZ"}, id="bad-hash"),
        pytest.param({"decision": "APPROVE", "expected_sequence": -1}, id="negative-sequence"),
    ],
)
async def test_malformed_decisions_return_field_errors(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders, body: dict[str, Any]
) -> None:
    payload = {
        "creative_id": str(uuid4()),
        "creative_version": 1,
        "manifest_sha256": "a" * 64,
        "expected_sequence": 0,
        **body,
    }

    response = await client.post(
        f"{API}/approvals",
        headers=auth("reviewer-a", world.a.tenant_id, **{"Idempotency-Key": uuid4().hex}),
        json=payload,
    )

    assert response.status_code == 422
    assert response.json()["code"] == "VALIDATION_FAILED"


async def test_a_request_for_changes_asks_the_creator_to_revise(
    client: httpx.AsyncClient, connection: AsyncConnection, world: World, auth: AuthHeaders
) -> None:
    creative = await _prepare(client, auth, connection, world, prompt=RISKY_PROMPT)
    view = await get_manifest(client, auth, world.a.tenant_id, creative["id"])

    response = await decide(
        client,
        auth,
        world.a.tenant_id,
        view,
        decision="REQUEST_CHANGES",
        reason="Remove the promise of guaranteed results.",
    )
    await edit(client, auth, world.a.tenant_id, creative["id"], 1)
    after_edit = await history(client, auth, world.a.tenant_id, creative["id"])

    assert response.status_code == 201, response.text
    assert after_edit["effective"]["state"] == "CHANGES_REQUESTED"
    assert after_edit["effective"]["next_action"] == "RESOLVE_BLOCKERS"
    assert after_edit["effective"]["current_version"] == 2


async def test_history_pages_newest_first(
    client: httpx.AsyncClient, connection: AsyncConnection, world: World, auth: AuthHeaders
) -> None:
    creative, approval = await _approved(client, auth, connection, world)
    view = await get_manifest(client, auth, world.a.tenant_id, creative["id"])
    await decide(
        client,
        auth,
        world.a.tenant_id,
        view,
        decision="REQUEST_CHANGES",
        sub="reviewer2-a",
        reason="Please shorten the caption.",
    )

    first = await history(client, auth, world.a.tenant_id, creative["id"], limit=1)
    second = await history(
        client, auth, world.a.tenant_id, creative["id"], limit=1, cursor=first["next_cursor"]
    )

    assert [i["sequence"] for i in first["items"]] == [2]
    assert first["next_cursor"] == 2
    assert [i["approval_id"] for i in second["items"]] == [approval["approval_id"]]
    assert second["next_cursor"] is None
    assert second["effective"] == first["effective"]


# ---- Invalidation.


@dataclass(frozen=True, slots=True)
class Scene:
    client: httpx.AsyncClient
    auth: AuthHeaders
    connection: AsyncConnection
    world: World
    creative: dict[str, Any]
    knobs: Knobs


async def _new_snapshot(
    connection: AsyncConnection, world: World, status: RecruitmentStatus
) -> None:
    async with owner_session(connection, world.a.tenant_id) as db:
        db.add(
            StudySnapshot(
                id=uuid4(),
                tenant_id=world.a.tenant_id,
                study_id=world.a.study_id,
                version=2,
                title="[SYNTHETIC] Open study",
                recruitment_status=status,
                language=Language.EN,
                facts=SYNTHETIC_FACTS,
                source_ref="synthetic:test-fixture",
                approved_by="synthetic-fixture",
                approved_at=datetime(2026, 11, 30, tzinfo=UTC),
                is_synthetic=True,
            )
        )


async def _edit(scene: Scene) -> None:
    response = await edit(
        scene.client, scene.auth, scene.world.a.tenant_id, scene.creative["id"], 1
    )
    assert response.status_code == 200


async def _new_policy(scene: Scene) -> None:
    async with as_tenant_owner(scene.connection, scene.world.a.tenant_id):
        await add_policy_bundle(scene.connection, scene.world.a.tenant_id, 2)


async def _policy_retracted(scene: Scene) -> None:
    async with as_tenant_owner(scene.connection, scene.world.a.tenant_id):
        await scene.connection.execute(
            update(PolicyBundle).values(lifecycle_state=BundleLifecycleState.RETIRED)
        )


async def _study_changed(scene: Scene) -> None:
    await _new_snapshot(scene.connection, scene.world, RecruitmentStatus.RECRUITING)


async def _study_closed(scene: Scene) -> None:
    await _new_snapshot(scene.connection, scene.world, RecruitmentStatus.CLOSED)


async def _recruitment_ended(scene: Scene) -> None:
    # The study still says RECRUITING; the dispatch runs after its approved end date.
    ends_at = datetime.now(UTC) + timedelta(days=1)
    await _recruitment_window(scene.connection, scene.world, ends_at=ends_at)
    scene.knobs.now = ends_at + timedelta(minutes=1)


async def _expired(scene: Scene) -> None:
    scene.knobs.now = datetime.now(UTC) + timedelta(days=31)


async def _revalidated(scene: Scene) -> None:
    # The image validated again, as NRC-8 will store it. Inserted rather than sent through the
    # API: runs stored in one test transaction share now() as created_at, and the latest run is
    # picked by created_at.
    view = await get_manifest(
        scene.client, scene.auth, scene.world.a.tenant_id, scene.creative["id"]
    )
    async with _app_db(scene.connection, scene.world.a.tenant_id) as db:
        asset = view["manifest"]["asset"]
        db.add(
            image_run(
                scene.world.a,
                scene.creative["id"],
                1,
                asset["checksum_sha256"],
                pin=ImageRunPin(UUID(asset["asset_id"]), asset["s3_version_id"]),
            )
        )


async def _new_image(scene: Scene) -> None:
    async with _app_db(scene.connection, scene.world.a.tenant_id) as db:
        await add_image(db, scene.world.a, scene.creative["id"], 1)


CHANGES: list[Any] = [
    pytest.param(_edit, ["CONTENT_CHANGED"], "edit", id="edit"),
    pytest.param(_new_policy, ["POLICY_CHANGED"], "dispatch", id="policy-activated"),
    pytest.param(_policy_retracted, ["POLICY_CHANGED"], "dispatch", id="policy-retracted"),
    pytest.param(_study_changed, ["STUDY_CHANGED"], "dispatch", id="study-changed"),
    pytest.param(_study_closed, ["STUDY_CHANGED", "STUDY_CLOSED"], "dispatch", id="study-closed"),
    pytest.param(_recruitment_ended, ["STUDY_CLOSED"], "dispatch", id="recruitment-ended"),
    pytest.param(_expired, ["EXPIRED"], "dispatch", id="approval-expired"),
    pytest.param(_revalidated, ["VALIDATION_CHANGED"], "dispatch", id="new-validation-run"),
    pytest.param(_new_image, ["ASSET_CHANGED"], "dispatch", id="new-image"),
]


@pytest.mark.parametrize(("change", "reasons", "recorded_by"), CHANGES)
async def test_every_relevant_change_makes_the_approval_stale(
    client: httpx.AsyncClient,
    connection: AsyncConnection,
    world: World,
    auth: AuthHeaders,
    knobs: Knobs,
    change: Callable[[Scene], Awaitable[None]],
    reasons: list[str],
    recorded_by: str,
) -> None:
    creative, approval = await _approved(client, auth, connection, world)
    assert (await _dispatch(connection, world.a.tenant_id, approval["approval_id"])).asset_id

    await change(Scene(client, auth, connection, world, creative, knobs))
    record = await history(client, auth, world.a.tenant_id, creative["id"])
    with pytest.raises(ApprovalNotFreshError) as refused:
        await _dispatch(connection, world.a.tenant_id, approval["approval_id"], now=knobs.now)

    [item] = record["items"]
    assert (item["fresh"], sorted(item["stale_reasons"])) == (False, reasons)
    assert record["effective"]["state"] == "STALE"
    assert record["effective"]["next_action"] in {"REVIEW", "RESOLVE_BLOCKERS"}
    stale = (refused.value.details or {})["stale_reasons"]
    assert isinstance(stale, list)
    assert sorted(stale) == reasons
    recorded = await _invalidations(connection, world.a.tenant_id)
    assert recorded == {(reason, recorded_by) for reason in reasons}


async def test_the_dispatch_guard_clears_exactly_the_approved_image(
    client: httpx.AsyncClient, connection: AsyncConnection, world: World, auth: AuthHeaders
) -> None:
    _, approval = await _approved(client, auth, connection, world)

    clearance = await _dispatch(connection, world.a.tenant_id, approval["approval_id"])

    assert clearance.creative_version == 1
    assert clearance.manifest_sha256 == approval["manifest_sha256"]
    assert str(clearance.asset_id) == approval["manifest"]["asset"]["asset_id"]
    assert clearance.asset_ids == (clearance.asset_id,)
    assert clearance.placement == PLACEMENT
    assert await _invalidations(connection, world.a.tenant_id) == set()


async def test_the_dispatch_guard_refuses_a_rejection(
    client: httpx.AsyncClient, connection: AsyncConnection, world: World, auth: AuthHeaders
) -> None:
    creative = await _prepare(client, auth, connection, world)
    view = await get_manifest(client, auth, world.a.tenant_id, creative["id"])
    rejected = await decide(
        client, auth, world.a.tenant_id, view, decision="REJECT", reason="Wrong study audience."
    )

    with pytest.raises(ApprovalNotFreshError, match="not an approval"):
        await _dispatch(connection, world.a.tenant_id, rejected.json()["approval_id"])


# ---- Placement: an approval covers one channel account and destination.


async def test_a_manifest_without_a_channel_account_cannot_be_approved(
    client: httpx.AsyncClient, connection: AsyncConnection, world: World, auth: AuthHeaders
) -> None:
    creative = await _prepare(client, auth, connection, world)
    view = await get_manifest(client, auth, world.a.tenant_id, creative["id"], account=None)

    response = await decide(client, auth, world.a.tenant_id, view)

    assert view["manifest"]["placement"]["channel_account_id"] is None
    assert (view["approvable"], _codes(view)) == (False, ["PLACEMENT_MISSING"])
    assert response.status_code == 409
    assert response.json()["code"] == "APPROVAL_NOT_ALLOWED"
    assert _codes(response.json()["details"]) == ["PLACEMENT_MISSING"]
    assert await _count(connection, world.a.tenant_id, Approval) == 0


async def test_a_manifest_shown_for_one_account_cannot_approve_another(
    client: httpx.AsyncClient, connection: AsyncConnection, world: World, auth: AuthHeaders
) -> None:
    creative = await _prepare(client, auth, connection, world)
    view = await get_manifest(client, auth, world.a.tenant_id, creative["id"])
    other = await get_manifest(
        client, auth, world.a.tenant_id, creative["id"], account=OTHER_ACCOUNT_ID
    )

    response = await decide(client, auth, world.a.tenant_id, view, account=OTHER_ACCOUNT_ID)

    assert other["manifest_sha256"] != view["manifest_sha256"]
    assert response.status_code == 409
    assert response.json()["code"] == "APPROVAL_MANIFEST_MISMATCH"
    assert response.json()["details"]["manifest_sha256"] == other["manifest_sha256"]
    assert await _count(connection, world.a.tenant_id, Approval) == 0


async def _account(
    connection: AsyncConnection,
    tenant_id: UUID,
    *,
    channel: AccountChannel = AccountChannel.FACEBOOK,
    state: AccountState = AccountState.CONNECTED,
    in_ungranted_set: bool = False,
) -> UUID:
    # A channel account like NRC-13 stores it; optionally in a social set no group is granted.
    account_id = uuid4()
    async with owner_session(connection, tenant_id) as db:
        db.add(
            ChannelAccount(
                id=account_id,
                tenant_id=tenant_id,
                channel=channel,
                provider_account_id=str(account_id.int)[:15],
                page_id=str(account_id.int)[:15],
                name="Synthetic Clinic East",
                state=state,
                token_encrypted=None if state is AccountState.DISCONNECTED else FAKE_TOKEN,
                capability_version=CAPABILITY_VERSION,
                connected_by="admin-a",
                connected_at=datetime(2026, 11, 30, tzinfo=UTC),
            )
        )
        if in_ungranted_set:
            social_set = SocialSet(
                tenant_id=tenant_id, name="Brand East", name_key="brand east", created_by="admin-a"
            )
            db.add(social_set)
            await db.flush()
            db.add(
                SocialSetAccount(
                    tenant_id=tenant_id,
                    account_id=account_id,
                    social_set_id=social_set.id,
                    added_by="admin-a",
                )
            )
    return account_id


async def _unusable_account(connection: AsyncConnection, world: World, case: str) -> UUID:
    match case:
        case "unknown":
            return uuid4()
        case "other-tenant":
            return await _account(connection, world.b.tenant_id)
        case "disconnected":
            return await _account(connection, world.a.tenant_id, state=AccountState.DISCONNECTED)
        case "instagram":
            return await _account(connection, world.a.tenant_id, channel=AccountChannel.INSTAGRAM)
        case "not-granted":
            return await _account(connection, world.a.tenant_id, in_ungranted_set=True)
        case _:
            raise ValueError(case)


@pytest.mark.parametrize(
    "case", ["unknown", "other-tenant", "disconnected", "instagram", "not-granted"]
)
async def test_an_account_the_reviewer_cannot_publish_to_is_not_found(
    client: httpx.AsyncClient,
    connection: AsyncConnection,
    world: World,
    auth: AuthHeaders,
    case: str,
) -> None:
    creative = await _prepare(client, auth, connection, world)
    view = await get_manifest(client, auth, world.a.tenant_id, creative["id"])
    account = await _unusable_account(connection, world, case)

    manifest = await client.get(
        f"{API}/creatives/{creative['id']}/approval-manifest",
        headers=auth("reviewer-a", world.a.tenant_id),
        params={"channel_account_id": str(account)},
    )
    response = await decide(client, auth, world.a.tenant_id, view, account=account)

    assert manifest.status_code == 404, manifest.text
    assert response.status_code == 404, response.text
    assert response.json()["code"] == "NOT_FOUND"
    assert await _count(connection, world.a.tenant_id, Approval) == 0


async def test_a_page_of_a_meta_app_in_development_mode_can_be_approved_for(
    client: httpx.AsyncClient, connection: AsyncConnection, world: World, auth: AuthHeaders
) -> None:
    creative = await _prepare(client, auth, connection, world)
    account = await _account(connection, world.a.tenant_id, state=AccountState.TEST_ONLY)

    view = await get_manifest(client, auth, world.a.tenant_id, creative["id"], account=account)
    response = await decide(client, auth, world.a.tenant_id, view)

    assert response.status_code == 201, response.text
    assert response.json()["manifest"]["placement"]["channel_account_id"] == str(account)


ELSEWHERE: list[Any] = [
    pytest.param(
        DispatchPlacement(Channel.FACEBOOK, OTHER_ACCOUNT_ID),
        "APPROVAL_PLACEMENT_MISMATCH",
        ["channel_account_id"],
        id="other-account",
    ),
    pytest.param(
        DispatchPlacement(
            Channel.FACEBOOK, ACCOUNT_ID, destination_url="https://example.org/other-study"
        ),
        "APPROVAL_PLACEMENT_MISMATCH",
        ["destination_url"],
        id="other-destination",
    ),
    pytest.param(
        DispatchPlacement(Channel.FACEBOOK, ACCOUNT_ID, audience="Adults over 65"),
        "APPROVAL_PLACEMENT_MISMATCH",
        ["audience"],
        id="other-audience",
    ),
    pytest.param(
        DispatchPlacement(Channel.FACEBOOK, ACCOUNT_ID, site="Leeds"),
        "APPROVAL_PLACEMENT_MISMATCH",
        ["site"],
        id="other-site",
    ),
    pytest.param(
        DispatchPlacement(Channel.FACEBOOK, None),
        "APPROVAL_PLACEMENT_MISSING",
        ["channel_account_id"],
        id="no-account",
    ),
]


@pytest.mark.parametrize(("target", "code", "fields"), ELSEWHERE)
async def test_clearance_for_one_account_or_destination_does_not_authorise_another(
    client: httpx.AsyncClient,
    connection: AsyncConnection,
    world: World,
    auth: AuthHeaders,
    target: DispatchPlacement,
    code: str,
    fields: list[str],
) -> None:
    _, approval = await _approved(client, auth, connection, world)

    with pytest.raises(ConflictError) as refused:
        await _dispatch(connection, world.a.tenant_id, approval["approval_id"], placement=target)
    cleared = await _dispatch(connection, world.a.tenant_id, approval["approval_id"])

    assert refused.value.code == code
    assert (refused.value.details or {})["fields"] == fields
    # The approval stays good for its own placement: nothing is recorded against it.
    assert cleared.placement.channel_account_id == ACCOUNT_ID
    assert await _invalidations(connection, world.a.tenant_id) == set()


async def test_reconcile_records_each_invalidation_once(
    client: httpx.AsyncClient, connection: AsyncConnection, world: World, auth: AuthHeaders
) -> None:
    _, approval = await _approved(client, auth, connection, world)
    await _study_closed(Scene(client, auth, connection, world, {}, Knobs()))

    async with _app_db(connection, world.a.tenant_id) as db:
        first = await approvals.reconcile_approvals(db, world.a.tenant_id)
    async with _app_db(connection, world.a.tenant_id) as db:
        second = await approvals.reconcile_approvals(db, world.a.tenant_id)

    assert (first, second) == (2, 0)
    assert await _invalidations(connection, world.a.tenant_id) == {
        ("STUDY_CHANGED", "reconcile"),
        ("STUDY_CLOSED", "reconcile"),
    }
    await bind_test_tenant(connection, world.a.tenant_id)
    details = await connection.scalar(
        select(ApprovalInvalidation.details).where(
            ApprovalInvalidation.approval_id == UUID(approval["approval_id"]),
            ApprovalInvalidation.reason == "STUDY_CHANGED",
        )
    )
    assert details == {"approved_snapshot_version": 1, "current_snapshot_version": 2}


async def test_reconcile_leaves_fresh_approvals_alone(
    client: httpx.AsyncClient, connection: AsyncConnection, world: World, auth: AuthHeaders
) -> None:
    await _approved(client, auth, connection, world)

    async with _app_db(connection, world.a.tenant_id) as db:
        recorded = await approvals.reconcile_approvals(db, world.a.tenant_id)

    assert recorded == 0


# Approvals checked in one reconcile run of the query-count test, and the statements one batch
# may take whatever its size (candidates, creatives, sequences, policy, versions, authors,
# images, runs, snapshots, one insert, and the empty next batch).
RECONCILE_CREATIVES = 6
RECONCILE_MAX_QUERIES = 12


@contextmanager
def _queries(connection: AsyncConnection) -> Iterator[list[str]]:
    # Every data statement sent on the test's connection (not savepoints or session settings).
    seen: list[str] = []
    target = connection.sync_connection
    assert target is not None

    def count(*args: Any) -> None:
        statement = str(args[2])
        if statement.lstrip().upper().startswith(("SELECT", "INSERT", "UPDATE", "WITH")) and (
            "set_config" not in statement
        ):
            seen.append(statement)

    event.listen(target, "before_cursor_execute", count)
    try:
        yield seen
    finally:
        event.remove(target, "before_cursor_execute", count)


async def test_reconcile_checks_a_batch_with_a_fixed_number_of_queries(
    client: httpx.AsyncClient, connection: AsyncConnection, world: World, auth: AuthHeaders
) -> None:
    tenant_id = world.a.tenant_id
    approved = [
        await _approved(client, auth, connection, world) for _ in range(RECONCILE_CREATIVES)
    ]
    for creative, _ in approved[:2]:
        assert (await edit(client, auth, tenant_id, creative["id"], 1)).status_code == 200
    async with _app_db(connection, tenant_id) as db:
        await add_image(db, world.a, approved[2][0]["id"], 1)
    await _new_policy(Scene(client, auth, connection, world, {}, Knobs()))

    with _queries(connection) as seen:
        async with _app_db(connection, tenant_id) as db:
            recorded = await approvals.reconcile_approvals(db, tenant_id)
    await bind_test_tenant(connection, tenant_id)
    rows = await connection.execute(
        select(
            ApprovalInvalidation.approval_id,
            ApprovalInvalidation.reason,
            ApprovalInvalidation.source,
        )
    )

    ids = [UUID(approval["approval_id"]) for _, approval in approved]
    expected = (
        {(approval_id, "CONTENT_CHANGED", "edit") for approval_id in ids[:2]}
        | {(approval_id, "POLICY_CHANGED", "reconcile") for approval_id in ids[2:]}
        | {(ids[2], "ASSET_CHANGED", "reconcile")}
    )
    assert {(a, str(reason), str(source)) for a, reason, source in rows} == expected
    assert recorded == len(ids[2:]) + 1
    assert len(seen) <= RECONCILE_MAX_QUERIES, len(seen)
    # The batch path agrees with the single-creative path the history uses.
    for creative, approval in approved[2:]:
        [item] = (await history(client, auth, tenant_id, creative["id"]))["items"]
        reasons = {reason for a, reason, _ in expected if str(a) == approval["approval_id"]}
        assert set(item["stale_reasons"]) == reasons


# ---- Database guarantees.


@pytest.mark.parametrize("table", ["approvals", "approval_invalidations"])
async def test_tables_are_tenant_isolated_and_insert_only(
    connection: AsyncConnection, table: str
) -> None:
    flags = (
        await connection.execute(
            text(
                "SELECT relrowsecurity, relforcerowsecurity FROM pg_class"
                " WHERE relname = :t AND relkind = 'r'"
            ),
            {"t": table},
        )
    ).one()
    grants = await connection.execute(
        text(
            "SELECT grantee, privilege_type FROM information_schema.role_table_grants"
            " WHERE table_name = :t AND grantee IN ('marketing_app', 'marketing_worker')"
        ),
        {"t": table},
    )

    assert tuple(flags) == (True, True)
    assert {(row.grantee, row.privilege_type) for row in grants} == {
        ("marketing_app", "SELECT"),
        ("marketing_app", "INSERT"),
    }


async def test_the_api_role_cannot_rewrite_a_decision(
    client: httpx.AsyncClient, connection: AsyncConnection, world: World, auth: AuthHeaders
) -> None:
    await _approved(client, auth, connection, world)
    await bind_test_tenant(connection, world.a.tenant_id)

    with pytest.raises(DBAPIError, match="permission denied"):
        async with connection.begin_nested():
            await connection.execute(text("UPDATE approvals SET decision = 'APPROVE'"))


async def test_other_tenants_decisions_are_invisible_to_unfiltered_queries(
    client: httpx.AsyncClient, connection: AsyncConnection, world: World, auth: AuthHeaders
) -> None:
    await _approved(client, auth, connection, world)

    assert await _count(connection, world.a.tenant_id, Approval) == 1
    assert await _count(connection, world.b.tenant_id, Approval) == 0
