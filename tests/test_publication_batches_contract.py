# NRC-68 contract: the request models refuse bad account lists, single-account approvals are
# unchanged, and the batch endpoints are for publishers and refuse an unknown approval or batch.

from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncConnection

from app.models import Membership
from app.schemas.approvals import ApprovalCreate, ManifestPlacement
from app.schemas.publication_batches import PublicationBatchCreate
from app.services.idempotency import request_hash
from tests.approval_flow import (
    ACCOUNT_ID,
    API,
    OTHER_ACCOUNT_ID,
    create_creative,
    review_accounts,
)
from tests.conftest import AuthHeaders, World, owner_session

HASH = "a" * 64
MANIFEST = f"{API}/creatives/{{}}/approval-manifest"


def _approval(**accounts: object) -> dict[str, Any]:
    return {
        "creative_id": str(uuid4()),
        "creative_version": 1,
        "manifest_sha256": HASH,
        "decision": "APPROVE",
        "expected_sequence": 0,
        **accounts,
    }


def _batch(ids: list[str]) -> dict[str, Any]:
    return {
        "creative_id": str(uuid4()),
        "creative_version": 2,
        "approval_id": str(uuid4()),
        "approval_manifest_hash": HASH,
        "channel_account_ids": ids,
        "content_type": "image",
        "asset_id": str(uuid4()),
        "publish_now": True,
    }


@pytest.mark.parametrize(
    ("accounts", "match"),
    [
        ({"channel_account_id": str(ACCOUNT_ID), "channel_account_ids": [str(ACCOUNT_ID)]}, "both"),
        ({"channel_account_ids": [str(ACCOUNT_ID), str(ACCOUNT_ID)]}, "repeat"),
        ({"channel_account_ids": [str(uuid4()) for _ in range(11)]}, "at most 10"),
        ({"channel_account_ids": []}, "at least 1"),
    ],
)
def test_approval_create_refuses_a_bad_account_list(
    accounts: dict[str, object], match: str
) -> None:
    with pytest.raises(ValidationError, match=match):
        ApprovalCreate.model_validate(_approval(**accounts))


def test_a_single_account_approval_keeps_its_idempotency_fingerprint() -> None:
    # channel_account_ids is left out of the dump when not sent, so the fingerprint matches
    # what was recorded before NRC-68.
    body = ApprovalCreate.model_validate(_approval(channel_account_id=str(ACCOUNT_ID)))

    assert "channel_account_ids" not in body.model_dump(mode="json")
    assert body.account_ids == (ACCOUNT_ID,)
    assert request_hash("reviewer-a", body) == request_hash(
        "reviewer-a", ApprovalCreate.model_validate(body.model_dump(mode="json"))
    )


def test_a_single_account_placement_serializes_as_in_v1() -> None:
    placement = ManifestPlacement(
        channel="facebook",
        post_format="feed_image",
        channel_account_id=ACCOUNT_ID,
        audience=None,
        site=None,
        destination_url=None,
    )

    assert list(placement.model_dump(mode="json")) == [
        "channel",
        "post_format",
        "channel_account_id",
        "audience",
        "site",
        "destination_url",
    ]
    assert placement.account_ids == [ACCOUNT_ID]


@pytest.mark.parametrize(
    ("ids", "match"),
    [
        ([str(ACCOUNT_ID), str(ACCOUNT_ID)], "repeat"),
        ([str(uuid4()) for _ in range(11)], "at most 10"),
        ([], "at least 1"),
    ],
)
def test_publication_batch_create_refuses_a_bad_account_list(ids: list[str], match: str) -> None:
    with pytest.raises(ValidationError, match=match):
        PublicationBatchCreate.model_validate(_batch(ids))


def test_publication_batch_create_takes_no_single_account_field() -> None:
    body = _batch([str(ACCOUNT_ID)]) | {"channel_account_id": str(ACCOUNT_ID)}

    with pytest.raises(ValidationError, match="Extra inputs"):
        PublicationBatchCreate.model_validate(body)


@pytest.fixture(autouse=True)
async def members(connection: AsyncConnection, world: World) -> None:
    async with owner_session(connection, world.a.tenant_id) as db:
        db.add_all(review_accounts(world.a.tenant_id))
        db.add(Membership(tenant_id=world.a.tenant_id, user_sub="publisher-a", roles=["publisher"]))


async def _manifest(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, creative_id: str, params: object
) -> httpx.Response:
    return await client.get(
        MANIFEST.format(creative_id),
        headers=auth("reviewer-a", world.a.tenant_id),
        params=params,  # type: ignore[arg-type]  # httpx takes a list of pairs too
    )


async def test_one_id_in_the_list_gives_the_single_account_manifest(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World
) -> None:
    creative = await create_creative(client, auth, world.a)

    single = await _manifest(
        client, auth, world, creative["id"], {"channel_account_id": str(ACCOUNT_ID)}
    )
    listed = await _manifest(
        client, auth, world, creative["id"], [("channel_account_ids", str(ACCOUNT_ID))]
    )

    assert single.status_code == listed.status_code == 200, listed.text
    assert listed.json() == single.json()
    assert listed.json()["manifest"]["manifest_schema"] == "approval-manifest-v1"
    assert "channel_accounts" not in listed.json()["manifest"]["placement"]


@pytest.mark.parametrize(
    ("params", "status"),
    [
        (
            [
                ("channel_account_ids", str(ACCOUNT_ID)),
                ("channel_account_ids", str(OTHER_ACCOUNT_ID)),
            ],
            200,
        ),
        ([("channel_account_id", str(ACCOUNT_ID)), ("channel_account_ids", str(ACCOUNT_ID))], 422),
        ([("channel_account_ids", str(ACCOUNT_ID)), ("channel_account_ids", str(ACCOUNT_ID))], 422),
        ([("channel_account_ids", str(uuid4())) for _ in range(11)], 422),
    ],
)
async def test_manifest_account_list(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    params: list[tuple[str, str]],
    status: int,
) -> None:
    creative = await create_creative(client, auth, world.a)

    response = await _manifest(client, auth, world, creative["id"], params)

    assert response.status_code == status, response.text
    if status == 200:
        assert response.json()["manifest"]["manifest_schema"] == "approval-manifest-v2"
    else:
        assert response.json()["code"] == "VALIDATION_FAILED"
        assert response.json()["details"]["fields"][0]["loc"] == ["query", "channel_account_ids"]


@pytest.mark.parametrize(
    ("accounts", "status"),
    [
        # Validated, then refused like any decision on an unknown creative.
        ({"channel_account_ids": [str(ACCOUNT_ID), str(OTHER_ACCOUNT_ID)]}, 404),
        ({"channel_account_id": str(ACCOUNT_ID), "channel_account_ids": [str(ACCOUNT_ID)]}, 422),
    ],
)
async def test_approving_several_accounts_takes_a_valid_account_list(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    accounts: dict[str, object],
    status: int,
) -> None:
    response = await client.post(
        f"{API}/approvals",
        headers=auth("reviewer-a", world.a.tenant_id, **{"Idempotency-Key": uuid4().hex}),
        json=_approval(**accounts),
    )

    assert response.status_code == status, response.text


async def test_publication_batch_endpoints_refuse_an_unknown_approval_and_batch(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World
) -> None:
    body = _batch([str(ACCOUNT_ID), str(OTHER_ACCOUNT_ID)])
    batch_id: UUID = uuid4()

    created = await client.post(
        f"{API}/publication-batches",
        headers=auth("publisher-a", world.a.tenant_id, **{"Idempotency-Key": uuid4().hex}),
        json=body,
    )
    by_creator = await client.post(
        f"{API}/publication-batches",
        headers=auth("creator-a", world.a.tenant_id, **{"Idempotency-Key": uuid4().hex}),
        json=body,
    )
    read = await client.get(
        f"{API}/publication-batches/{batch_id}", headers=auth("creator-a", world.a.tenant_id)
    )

    assert created.status_code == 409, created.text
    assert created.json()["code"] == "PUBLICATION_BATCH_NOT_ALLOWED"
    refused = created.json()["details"]["accounts"]
    assert [(a["channel_account_id"], a["reason"]) for a in refused] == [
        (str(ACCOUNT_ID), "APPROVAL_NOT_FOUND"),
        (str(OTHER_ACCOUNT_ID), "APPROVAL_NOT_FOUND"),
    ]
    assert by_creator.status_code == 403
    assert read.status_code == 404
    assert read.json()["code"] == "NOT_FOUND"
