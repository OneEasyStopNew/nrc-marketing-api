# Creative drafts: creation, idempotency, versioned edits and isolation.

from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncConnection

from app.db.session import bind_tenant
from app.models import Asset, Job, Membership, MembershipStudy, OutboxEvent, ValidationRun
from app.models.enums import ExecutionState, Outcome, ValidationInputKind
from app.services.domain_events import DRAFT_CHANGED_EVENT
from tests.conftest import (
    CREATOR_A_NAME,
    AuthHeaders,
    SeededTenant,
    World,
    _session,
    owner_session,
)

CREATIVES = "/v1/marketing/creatives"


def _draft(study_id: UUID, **overrides: object) -> dict[str, object]:
    return {
        "study_id": str(study_id),
        "prompt": "Invite adults with high blood pressure to learn about the study.",
        "caption": "Learn about a research study near you.",
        "language": "en",
        "channel": "facebook",
        "post_format": "feed_image",
        **overrides,
    }


async def _create(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, key: str | None = None
) -> dict[str, Any]:
    response = await client.post(
        CREATIVES,
        headers=auth("creator-a", world.a.tenant_id, **{"Idempotency-Key": key or uuid4().hex}),
        json=_draft(world.a.study_id),
    )
    assert response.status_code == 201, response.text
    body: dict[str, Any] = response.json()
    return body


async def test_create_returns_version_1_with_etag(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders
) -> None:
    response = await client.post(
        CREATIVES,
        headers=auth("creator-a", world.a.tenant_id, **{"Idempotency-Key": "create-key-1"}),
        json=_draft(world.a.study_id),
    )

    assert response.status_code == 201
    body = response.json()
    assert body["version"] == 1
    assert body["original_prompt"] == body["current_prompt"]
    assert body["study_snapshot_id"] == str(world.a.snapshot_id)
    assert body["validation_runs"] == []
    assert response.headers["ETag"] == '"1"'
    assert response.headers["Location"] == f"{CREATIVES}/{body['id']}"


async def test_same_key_and_body_replays_the_original(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders
) -> None:
    first = await _create(client, auth, world, key="replay-key-1")

    response = await client.post(
        CREATIVES,
        headers=auth("creator-a", world.a.tenant_id, **{"Idempotency-Key": "replay-key-1"}),
        json=_draft(world.a.study_id),
    )

    assert response.status_code == 201
    assert response.json()["id"] == first["id"]
    assert response.headers["Idempotent-Replayed"] == "true"


async def test_same_key_with_different_body_is_rejected(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders
) -> None:
    await _create(client, auth, world, key="reuse-key-1")

    response = await client.post(
        CREATIVES,
        headers=auth("creator-a", world.a.tenant_id, **{"Idempotency-Key": "reuse-key-1"}),
        json=_draft(world.a.study_id, prompt="A different prompt."),
    )

    assert response.status_code == 409
    assert response.json()["code"] == "IDEMPOTENCY_KEY_REUSED"


async def test_closed_study_rejects_new_creatives(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders
) -> None:
    response = await client.post(
        CREATIVES,
        headers=auth("creator-a", world.a.tenant_id, **{"Idempotency-Key": "closed-key-1"}),
        json=_draft(world.a.closed_study_id),
    )

    assert response.status_code == 409
    assert response.json()["code"] == "STUDY_CLOSED"


async def test_foreign_study_is_not_found(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders
) -> None:
    response = await client.post(
        CREATIVES,
        headers=auth("creator-a", world.a.tenant_id, **{"Idempotency-Key": "foreign-key-1"}),
        json=_draft(world.b.study_id),
    )

    assert response.status_code == 404


@pytest.mark.parametrize(
    "overrides",
    [
        pytest.param({"language": "fr"}, id="unsupported-language"),
        pytest.param({"prompt": "   "}, id="blank-prompt"),
        pytest.param({"prompt": "x" * 4001}, id="prompt-too-long"),
        pytest.param({"is_approved": True}, id="unknown-field"),
    ],
)
async def test_invalid_drafts_return_field_errors(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders, overrides: dict[str, object]
) -> None:
    response = await client.post(
        CREATIVES,
        headers=auth("creator-a", world.a.tenant_id, **{"Idempotency-Key": uuid4().hex}),
        json=_draft(world.a.study_id, **overrides),
    )

    assert response.status_code == 422
    body = response.json()
    assert body["code"] == "VALIDATION_FAILED"
    assert body["details"]["fields"]
    assert "input" not in body["details"]["fields"][0]


async def test_text_is_stored_in_nfc_form(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders
) -> None:
    decomposed = "Café study 🙂"  # e + combining acute accent

    response = await client.post(
        CREATIVES,
        headers=auth("creator-a", world.a.tenant_id, **{"Idempotency-Key": uuid4().hex}),
        json=_draft(world.a.study_id, prompt=decomposed),
    )

    assert response.status_code == 201
    assert response.json()["current_prompt"] == "Café study 🙂"


async def test_missing_idempotency_key_is_rejected(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders
) -> None:
    response = await client.post(
        CREATIVES, headers=auth("creator-a", world.a.tenant_id), json=_draft(world.a.study_id)
    )

    assert response.status_code == 422


async def test_edit_creates_new_version_and_keeps_original_prompt(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders
) -> None:
    created = await _create(client, auth, world)

    response = await client.patch(
        f"{CREATIVES}/{created['id']}",
        headers=auth("creator-a", world.a.tenant_id, **{"If-Match": '"1"'}),
        json={"current_prompt": "Revised prompt.", "caption": None},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["version"] == 2
    assert body["current_prompt"] == "Revised prompt."
    assert body["caption"] is None
    assert body["original_prompt"] == created["original_prompt"]
    assert response.headers["ETag"] == '"2"'


async def test_stale_edit_returns_412_with_current_version(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders
) -> None:
    created = await _create(client, auth, world)
    url = f"{CREATIVES}/{created['id']}"
    headers = auth("creator-a", world.a.tenant_id, **{"If-Match": '"1"'})
    first = await client.patch(url, headers=headers, json={"current_prompt": "Edit one."})

    second = await client.patch(url, headers=headers, json={"current_prompt": "Edit two."})

    assert first.status_code == 200
    assert second.status_code == 412
    assert second.json()["details"] == {"current_version": 2}
    current = await client.get(url, headers=auth("creator-a", world.a.tenant_id))
    assert current.json()["current_prompt"] == "Edit one."


@pytest.mark.parametrize("if_match", [None, "1", 'W/"1"'])
async def test_edit_requires_quoted_if_match(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders, if_match: str | None
) -> None:
    created = await _create(client, auth, world)
    extra = {} if if_match is None else {"If-Match": if_match}

    response = await client.patch(
        f"{CREATIVES}/{created['id']}",
        headers=auth("creator-a", world.a.tenant_id, **extra),
        json={"current_prompt": "Edit."},
    )

    assert response.status_code == 428


async def test_empty_edit_is_rejected(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders
) -> None:
    created = await _create(client, auth, world)

    response = await client.patch(
        f"{CREATIVES}/{created['id']}",
        headers=auth("creator-a", world.a.tenant_id, **{"If-Match": '"1"'}),
        json={},
    )

    assert response.status_code == 422


async def test_other_tenant_cannot_read_or_edit_by_id(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders
) -> None:
    created = await _create(client, auth, world)
    url = f"{CREATIVES}/{created['id']}"

    read = await client.get(url, headers=auth("creator-b", world.b.tenant_id))
    edit = await client.patch(
        url,
        headers=auth("creator-b", world.b.tenant_id, **{"If-Match": '"1"'}),
        json={"current_prompt": "Hijacked."},
    )
    spoofed_tenant = await client.get(url, headers=auth("creator-b", world.a.tenant_id))

    assert read.status_code == 404
    assert edit.status_code == 404
    assert spoofed_tenant.status_code == 403


async def test_version_history_pages_newest_first(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders
) -> None:
    created = await _create(client, auth, world)
    url = f"{CREATIVES}/{created['id']}"
    for version in (1, 2):
        response = await client.patch(
            url,
            headers=auth("creator-a", world.a.tenant_id, **{"If-Match": f'"{version}"'}),
            json={"current_prompt": f"Edit {version}."},
        )
        assert response.status_code == 200

    first_page = await client.get(
        f"{url}/versions", params={"limit": 2}, headers=auth("creator-a", world.a.tenant_id)
    )
    second_page = await client.get(
        f"{url}/versions",
        params={"limit": 2, "cursor": first_page.json()["next_cursor"]},
        headers=auth("creator-a", world.a.tenant_id),
    )

    assert [item["version"] for item in first_page.json()["items"]] == [3, 2]
    assert first_page.json()["next_cursor"] == 2
    assert [item["version"] for item in second_page.json()["items"]] == [1]
    assert second_page.json()["next_cursor"] is None


async def test_generation_refuses_a_brief_that_was_never_validated(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders
) -> None:
    created = await _create(client, auth, world)

    response = await client.post(
        "/v1/marketing/creative-jobs",
        headers=auth("creator-a", world.a.tenant_id, **{"Idempotency-Key": uuid4().hex}),
        json={"creative_id": created["id"], "creative_version": 1, "kind": "image_generation"},
    )

    assert response.status_code == 409
    assert response.json()["code"] == "VALIDATION_NOT_PASSED"
    assert response.json()["details"] == {"validation_run_id": None, "status": "NOT_VALIDATED"}


async def test_media_library_is_empty_without_generated_images(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders
) -> None:
    response = await client.get("/v1/marketing/media", headers=auth("creator-a", world.a.tenant_id))

    assert response.status_code == 200
    assert response.json() == {"items": [], "next_cursor": None}


async def test_version_history_names_the_author(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders
) -> None:
    named = await _create(client, auth, world)
    unnamed = await client.post(
        CREATIVES,
        headers=auth("creator-b", world.b.tenant_id, **{"Idempotency-Key": uuid4().hex}),
        json=_draft(world.b.study_id),
    )

    named_versions = await client.get(
        f"{CREATIVES}/{named['id']}/versions", headers=auth("creator-a", world.a.tenant_id)
    )
    unnamed_versions = await client.get(
        f"{CREATIVES}/{unnamed.json()['id']}/versions",
        headers=auth("creator-b", world.b.tenant_id),
    )

    assert named_versions.json()["items"][0]["created_by"] == "creator-a"
    assert named_versions.json()["items"][0]["created_by_name"] == CREATOR_A_NAME
    assert unnamed_versions.json()["items"][0]["created_by"] == "creator-b"
    assert unnamed_versions.json()["items"][0]["created_by_name"] is None


async def _create_for(
    client: httpx.AsyncClient, auth: AuthHeaders, tenant: SeededTenant, sub: str
) -> dict[str, Any]:
    response = await client.post(
        CREATIVES,
        headers=auth(sub, tenant.tenant_id, **{"Idempotency-Key": uuid4().hex}),
        json=_draft(tenant.study_id),
    )
    assert response.status_code == 201, response.text
    body: dict[str, Any] = response.json()
    return body


async def _store_asset(
    connection: AsyncConnection,
    tenant: SeededTenant,
    creative_id: str,
    version: int,
    created_at: datetime,
) -> str:
    # A succeeded job and its asset row, as the worker leaves them (no object storage needed).
    async with _session(connection) as db:
        await bind_tenant(db, tenant.tenant_id)
        job = Job(
            tenant_id=tenant.tenant_id,
            kind="image_generation",
            creative_id=UUID(creative_id),
            creative_version=version,
            study_snapshot_id=tenant.snapshot_id,
            study_snapshot_version=1,
            state=ExecutionState.SUCCEEDED,
            max_attempts=1,
            deadline_at=created_at + timedelta(minutes=10),
            created_by="creator",
        )
        db.add(job)
        await db.flush()
        asset = Asset(
            tenant_id=tenant.tenant_id,
            creative_id=UUID(creative_id),
            creative_version=version,
            job_id=job.id,
            origin="generated",
            bucket="fake",
            s3_key=f"fake/{uuid4()}.png",
            mime_type="image/png",
            width_px=1,
            height_px=1,
            size_bytes=1,
            checksum_sha256="0" * 64,
            created_by="creator",
            created_at=created_at,
        )
        db.add(asset)
        await db.commit()
    return str(asset.id)


async def test_asset_id_is_the_current_versions_image_and_clears_after_an_edit(
    client: httpx.AsyncClient, connection: AsyncConnection, world: World, auth: AuthHeaders
) -> None:
    created = await _create(client, auth, world)
    url = f"{CREATIVES}/{created['id']}"
    assert created["asset_id"] is None
    asset_id = await _store_asset(connection, world.a, created["id"], 1, datetime.now(UTC))

    current = await client.get(url, headers=auth("creator-a", world.a.tenant_id))
    edited = await client.patch(
        url,
        headers=auth("creator-a", world.a.tenant_id, **{"If-Match": '"1"'}),
        json={"current_prompt": "Revised prompt."},
    )
    after_edit = await client.get(url, headers=auth("creator-a", world.a.tenant_id))

    assert current.json()["asset_id"] == asset_id
    assert edited.status_code == 200
    assert edited.json()["asset_id"] is None
    assert after_edit.json()["asset_id"] is None


async def test_asset_id_is_the_newest_image_of_the_version(
    client: httpx.AsyncClient, connection: AsyncConnection, world: World, auth: AuthHeaders
) -> None:
    created = await _create(client, auth, world)
    now = datetime.now(UTC)
    # Stored newest first, so insertion order cannot be what picks the winner.
    newest = await _store_asset(connection, world.a, created["id"], 1, now)
    await _store_asset(connection, world.a, created["id"], 1, now - timedelta(minutes=5))

    response = await client.get(
        f"{CREATIVES}/{created['id']}", headers=auth("creator-a", world.a.tenant_id)
    )

    assert response.json()["asset_id"] == newest


async def test_asset_id_never_shows_another_tenants_image(
    client: httpx.AsyncClient, connection: AsyncConnection, world: World, auth: AuthHeaders
) -> None:
    mine = await _create(client, auth, world)
    theirs = await _create_for(client, auth, world.b, "creator-b")
    their_asset = await _store_asset(connection, world.b, theirs["id"], 1, datetime.now(UTC))

    my_view = await client.get(
        f"{CREATIVES}/{mine['id']}", headers=auth("creator-a", world.a.tenant_id)
    )
    their_view = await client.get(
        f"{CREATIVES}/{theirs['id']}", headers=auth("creator-b", world.b.tenant_id)
    )

    assert my_view.json()["asset_id"] is None
    assert their_view.json()["asset_id"] == their_asset


async def _store_run(
    connection: AsyncConnection,
    tenant: SeededTenant,
    creative_id: str,
    kind: ValidationInputKind,
    created_at: datetime,
    *,
    version: int = 1,
    asset_id: str | None = None,
    policy_version: int = 1,
    outcome: Outcome = Outcome.PASS,
) -> str:
    # A finished run as the validation worker stores it; image runs pin their asset.
    assert tenant.policy_bundle_id is not None
    run_id = uuid4()
    async with owner_session(connection, tenant.tenant_id) as db:
        db.add(
            ValidationRun(
                id=run_id,
                tenant_id=tenant.tenant_id,
                creative_id=UUID(creative_id),
                creative_version=version,
                input_kind=kind,
                state=ExecutionState.SUCCEEDED,
                outcome=outcome,
                input_hash="1" * 64,
                asset_id=None if asset_id is None else UUID(asset_id),
                asset_checksum_sha256=None if asset_id is None else "0" * 64,
                policy_bundle_id=tenant.policy_bundle_id,
                policy_bundle_version=policy_version,
                study_snapshot_version=1,
                result={"gates": [], "rule_results": [], "findings": [], "coverage_gaps": []},
                created_by="creator-a",
                evaluated_at=created_at,
                created_at=created_at,
            )
        )
    return str(run_id)


async def test_detail_returns_the_newest_run_of_each_check_of_the_current_version(
    client: httpx.AsyncClient, connection: AsyncConnection, world: World, auth: AuthHeaders
) -> None:
    created = await _create(client, auth, world)
    asset_id = await _store_asset(connection, world.a, created["id"], 1, datetime.now(UTC))
    now = datetime.now(UTC)
    # Stored out of order, so insertion order cannot be what picks the newest.
    image = await _store_run(
        connection, world.a, created["id"], ValidationInputKind.IMAGE, now, asset_id=asset_id
    )
    caption = await _store_run(connection, world.a, created["id"], ValidationInputKind.TEXT, now)
    brief = await _store_run(connection, world.a, created["id"], ValidationInputKind.BRIEF, now)
    await _store_run(
        connection,
        world.a,
        created["id"],
        ValidationInputKind.BRIEF,
        now - timedelta(minutes=5),
        outcome=Outcome.FAIL,
    )

    response = await client.get(
        f"{CREATIVES}/{created['id']}", headers=auth("creator-a", world.a.tenant_id)
    )

    assert response.status_code == 200
    runs = response.json()["validation_runs"]
    assert [(run["validation_run_id"], run["input_kind"]) for run in runs] == [
        (brief, "brief"),
        (caption, "text"),
        (image, "image"),
    ]
    assert all(run["creative_version"] == 1 for run in runs)
    assert all(run["state"] == "SUCCEEDED" and run["outcome"] == "PASS" for run in runs)
    assert all(run["is_current"] for run in runs)
    assert [run["asset_id"] for run in runs] == [None, None, asset_id]


async def test_detail_leaves_out_runs_of_older_versions(
    client: httpx.AsyncClient, connection: AsyncConnection, world: World, auth: AuthHeaders
) -> None:
    created = await _create(client, auth, world)
    url = f"{CREATIVES}/{created['id']}"
    await _store_run(
        connection, world.a, created["id"], ValidationInputKind.BRIEF, datetime.now(UTC)
    )

    edited = await client.patch(
        url,
        headers=auth("creator-a", world.a.tenant_id, **{"If-Match": '"1"'}),
        json={"caption": "A new caption."},
    )
    caption = await _store_run(
        connection, world.a, created["id"], ValidationInputKind.TEXT, datetime.now(UTC), version=2
    )
    current = await client.get(url, headers=auth("creator-a", world.a.tenant_id))

    assert edited.status_code == 200
    assert edited.json()["validation_runs"] == []
    assert [run["validation_run_id"] for run in current.json()["validation_runs"]] == [caption]


async def test_detail_run_checked_under_an_older_policy_is_not_current(
    client: httpx.AsyncClient, connection: AsyncConnection, world: World, auth: AuthHeaders
) -> None:
    created = await _create(client, auth, world)
    run_id = await _store_run(
        connection,
        world.a,
        created["id"],
        ValidationInputKind.BRIEF,
        datetime.now(UTC),
        policy_version=0,
    )

    detail = await client.get(
        f"{CREATIVES}/{created['id']}", headers=auth("creator-a", world.a.tenant_id)
    )
    single = await client.get(
        f"/v1/marketing/validations/{run_id}", headers=auth("creator-a", world.a.tenant_id)
    )

    assert detail.json()["validation_runs"][0]["is_current"] is False
    assert single.json()["is_current"] is False


async def test_version_history_returns_each_versions_own_image(
    client: httpx.AsyncClient, connection: AsyncConnection, world: World, auth: AuthHeaders
) -> None:
    created = await _create(client, auth, world)
    url = f"{CREATIVES}/{created['id']}"
    now = datetime.now(UTC)
    first = await _store_asset(connection, world.a, created["id"], 1, now)
    await _store_asset(connection, world.a, created["id"], 1, now - timedelta(minutes=5))
    await client.patch(
        url,
        headers=auth("creator-a", world.a.tenant_id, **{"If-Match": '"1"'}),
        json={"current_prompt": "Revised prompt."},
    )
    await client.patch(
        url,
        headers=auth("creator-a", world.a.tenant_id, **{"If-Match": '"2"'}),
        json={"caption": "Revised caption."},
    )
    third = await _store_asset(connection, world.a, created["id"], 3, now)

    versions = await client.get(f"{url}/versions", headers=auth("creator-a", world.a.tenant_id))
    detail = await client.get(url, headers=auth("creator-a", world.a.tenant_id))

    assert versions.status_code == 200
    assert [(item["version"], item["asset_id"]) for item in versions.json()["items"]] == [
        (3, third),
        (2, None),
        (1, first),
    ]
    # The current version's entry and the detail name the same image.
    assert detail.json()["asset_id"] == third


async def test_version_history_names_each_versions_own_author(
    client: httpx.AsyncClient, connection: AsyncConnection, world: World, auth: AuthHeaders
) -> None:
    async with owner_session(connection, world.a.tenant_id) as db:
        db.add(Membership(tenant_id=world.a.tenant_id, user_sub="creator-c", roles=["creator"]))
        await db.flush()
        db.add(
            MembershipStudy(
                tenant_id=world.a.tenant_id, user_sub="creator-c", study_id=world.a.study_id
            )
        )
    created = await _create(client, auth, world)
    url = f"{CREATIVES}/{created['id']}"
    edited = await client.patch(
        url,
        headers=auth("creator-c", world.a.tenant_id, **{"If-Match": '"1"'}),
        json={"caption": "Revised caption."},
    )

    versions = await client.get(f"{url}/versions", headers=auth("creator-a", world.a.tenant_id))

    assert edited.status_code == 200, edited.text
    assert [
        (item["version"], item["created_by"], item["created_by_name"])
        for item in versions.json()["items"]
    ] == [(2, "creator-c", None), (1, "creator-a", CREATOR_A_NAME)]


# Text in the image and the story format (NRC-2)


async def test_image_text_is_versioned_and_can_be_cleared(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders
) -> None:
    created = await client.post(
        CREATIVES,
        headers=auth("creator-a", world.a.tenant_id, **{"Idempotency-Key": uuid4().hex}),
        json=_draft(world.a.study_id, image_text="High blood pressure?\nSee if you qualify"),
    )
    url = f"{CREATIVES}/{created.json()['id']}"

    cleared = await client.patch(
        url,
        headers=auth("creator-a", world.a.tenant_id, **{"If-Match": '"1"'}),
        json={"image_text": None},
    )
    history = await client.get(f"{url}/versions", headers=auth("creator-a", world.a.tenant_id))

    assert created.status_code == 201
    assert created.json()["image_text"] == "High blood pressure?\nSee if you qualify"
    assert cleared.status_code == 200
    assert cleared.json()["image_text"] is None
    assert cleared.json()["current_prompt"] == created.json()["current_prompt"]
    assert [item["image_text"] for item in history.json()["items"]] == [
        None,
        "High blood pressure?\nSee if you qualify",
    ]


async def test_draft_without_image_text_has_none(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders
) -> None:
    created = await _create(client, auth, world)

    assert created["image_text"] is None


async def test_editing_other_fields_keeps_image_text(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders
) -> None:
    created = await client.post(
        CREATIVES,
        headers=auth("creator-a", world.a.tenant_id, **{"Idempotency-Key": uuid4().hex}),
        json=_draft(world.a.study_id, image_text="See if you qualify"),
    )

    edited = await client.patch(
        f"{CREATIVES}/{created.json()['id']}",
        headers=auth("creator-a", world.a.tenant_id, **{"If-Match": '"1"'}),
        json={"caption": "A new caption."},
    )

    assert edited.status_code == 200
    assert edited.json()["image_text"] == "See if you qualify"


async def test_image_text_line_endings_and_trailing_spaces_are_normalized(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders
) -> None:
    response = await client.post(
        CREATIVES,
        headers=auth("creator-a", world.a.tenant_id, **{"Idempotency-Key": uuid4().hex}),
        json=_draft(world.a.study_id, image_text="Line one  \r\nLine two\n"),
    )

    assert response.status_code == 201
    assert response.json()["image_text"] == "Line one\nLine two"


@pytest.mark.parametrize(
    "image_text",
    [
        pytest.param("", id="empty"),
        pytest.param("   ", id="blank"),
        pytest.param("One\n\nTwo", id="blank-line-inside"),
        pytest.param("\n".join(["Line"] * 7), id="seven-lines"),
        pytest.param("x" * 301, id="too-long"),
    ],
)
async def test_invalid_image_text_returns_a_field_error(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders, image_text: str
) -> None:
    response = await client.post(
        CREATIVES,
        headers=auth("creator-a", world.a.tenant_id, **{"Idempotency-Key": uuid4().hex}),
        json=_draft(world.a.study_id, image_text=image_text),
    )

    assert response.status_code == 422
    fields = response.json()["details"]["fields"]
    assert "image_text" in fields[0]["loc"]


async def test_image_text_at_the_limits_is_accepted(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders
) -> None:
    six_lines = "\n".join(["Line"] * 6)
    longest = "x" * 300

    responses = [
        await client.post(
            CREATIVES,
            headers=auth("creator-a", world.a.tenant_id, **{"Idempotency-Key": uuid4().hex}),
            json=_draft(world.a.study_id, image_text=text),
        )
        for text in (six_lines, longest)
    ]

    assert [r.status_code for r in responses] == [201, 201]


async def test_story_format_is_offered_and_accepted(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders
) -> None:
    context = await client.get(
        "/v1/marketing/context", headers=auth("creator-a", world.a.tenant_id)
    )
    created = await client.post(
        CREATIVES,
        headers=auth("creator-a", world.a.tenant_id, **{"Idempotency-Key": uuid4().hex}),
        json=_draft(world.a.study_id, post_format="story_image"),
    )

    story = next(
        f
        for f in context.json()["post_formats"]
        if (f["channel"], f["post_format"]) == ("facebook", "story_image")
    )
    assert story == {
        "channel": "facebook",
        "post_format": "story_image",
        "has_image": True,
        "aspect_ratio": "9:16",
        "width_px": 1080,
        "height_px": 1920,
        "link_fields": ["call_to_action", "destination_url"],
        "refused_fields": [],
        "mime_type": "image/png",
        "media_kind": "image",
        "min_duration_seconds": None,
        "max_duration_seconds": None,
    }
    assert created.status_code == 201
    assert created.json()["post_format"] == "story_image"


async def test_an_older_version_is_read_with_its_own_text_image_and_runs(
    client: httpx.AsyncClient, connection: AsyncConnection, world: World, auth: AuthHeaders
) -> None:
    # Media links to the version an image belongs to; its results must be that version's.
    created = await _create(client, auth, world)
    url = f"{CREATIVES}/{created['id']}"
    reader = auth("creator-a", world.a.tenant_id)
    now = datetime.now(UTC)
    first_image = await _store_asset(connection, world.a, created["id"], 1, now)
    first_run = await _store_run(
        connection, world.a, created["id"], ValidationInputKind.IMAGE, now, asset_id=first_image
    )
    await client.patch(
        url,
        headers=auth("creator-a", world.a.tenant_id, **{"If-Match": '"1"'}),
        json={"caption": "A new caption."},
    )
    second_run = await _store_run(
        connection, world.a, created["id"], ValidationInputKind.TEXT, now, version=2
    )

    older = await client.get(url, headers=reader, params={"creative_version": 1})
    current = await client.get(url, headers=reader)

    assert older.status_code == 200, older.text
    body = older.json()
    assert (body["version"], body["current_version"]) == (1, 2)
    assert body["caption"] == "Learn about a research study near you."
    assert body["asset_id"] == first_image
    assert [run["validation_run_id"] for run in body["validation_runs"]] == [first_run]
    # Edits stay on the newest version, whatever version was read.
    assert older.headers["ETag"] == '"2"'
    assert (current.json()["version"], current.json()["current_version"]) == (2, 2)
    assert current.json()["asset_id"] is None
    assert [run["validation_run_id"] for run in current.json()["validation_runs"]] == [second_run]


async def test_asking_for_the_current_version_matches_the_plain_read(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders
) -> None:
    created = await _create(client, auth, world)
    url = f"{CREATIVES}/{created['id']}"
    reader = auth("creator-a", world.a.tenant_id)

    plain = await client.get(url, headers=reader)
    pinned = await client.get(url, headers=reader, params={"creative_version": 1})

    assert pinned.status_code == 200
    assert pinned.json() == plain.json()
    assert pinned.headers["ETag"] == plain.headers["ETag"] == '"1"'


async def test_an_edit_after_reading_an_older_version_uses_the_current_version(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders
) -> None:
    created = await _create(client, auth, world)
    url = f"{CREATIVES}/{created['id']}"
    await client.patch(
        url,
        headers=auth("creator-a", world.a.tenant_id, **{"If-Match": '"1"'}),
        json={"caption": "A new caption."},
    )
    older = await client.get(
        url, headers=auth("creator-a", world.a.tenant_id), params={"creative_version": 1}
    )

    stale = await client.patch(
        url,
        headers=auth("creator-a", world.a.tenant_id, **{"If-Match": '"1"'}),
        json={"caption": "Edited from the old view."},
    )
    edited = await client.patch(
        url,
        headers=auth("creator-a", world.a.tenant_id, **{"If-Match": older.headers["ETag"]}),
        json={"caption": "Edited from the old view."},
    )

    assert stale.status_code == 412
    assert edited.status_code == 200, edited.text
    assert edited.json()["version"] == 3


@pytest.mark.parametrize("version", [2, 99])
async def test_a_version_that_does_not_exist_is_not_found(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders, version: int
) -> None:
    created = await _create(client, auth, world)

    response = await client.get(
        f"{CREATIVES}/{created['id']}",
        headers=auth("creator-a", world.a.tenant_id),
        params={"creative_version": version},
    )

    assert response.status_code == 404
    assert response.json()["code"] == "NOT_FOUND"


@pytest.mark.parametrize("version", ["0", "-1", "two", "1.5"])
async def test_an_invalid_version_is_a_field_error(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders, version: str
) -> None:
    created = await _create(client, auth, world)

    response = await client.get(
        f"{CREATIVES}/{created['id']}",
        headers=auth("creator-a", world.a.tenant_id),
        params={"creative_version": version},
    )

    assert response.status_code == 422
    assert response.json()["code"] == "VALIDATION_FAILED"


async def test_another_tenant_cannot_read_an_older_version(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders
) -> None:
    created = await _create(client, auth, world)

    response = await client.get(
        f"{CREATIVES}/{created['id']}",
        headers=auth("creator-b", world.b.tenant_id),
        params={"creative_version": 1},
    )

    assert response.status_code == 404


async def _edit(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, creative_id: str, version: int
) -> None:
    response = await client.patch(
        f"{CREATIVES}/{creative_id}",
        headers=auth("creator-a", world.a.tenant_id, **{"If-Match": f'"{version}"'}),
        json={"caption": f"Caption {version + 1}."},
    )
    assert response.status_code == 200, response.text


async def test_validation_runs_cover_every_version_newest_first(
    client: httpx.AsyncClient, connection: AsyncConnection, world: World, auth: AuthHeaders
) -> None:
    created = await _create(client, auth, world)
    await _edit(client, auth, world, created["id"], 1)
    await _edit(client, auth, world, created["id"], 2)
    now = datetime.now(UTC)
    old_brief = await _store_run(
        connection, world.a, created["id"], ValidationInputKind.BRIEF, now, version=1
    )
    # An older run of the same check must lose to the newer one.
    await _store_run(
        connection,
        world.a,
        created["id"],
        ValidationInputKind.TEXT,
        now - timedelta(minutes=5),
        version=2,
        outcome=Outcome.FAIL,
    )
    text = await _store_run(
        connection, world.a, created["id"], ValidationInputKind.TEXT, now, version=2
    )
    brief = await _store_run(
        connection, world.a, created["id"], ValidationInputKind.BRIEF, now, version=2
    )
    stale = await _store_run(
        connection,
        world.a,
        created["id"],
        ValidationInputKind.BRIEF,
        now,
        version=3,
        policy_version=0,
    )

    response = await client.get(
        f"{CREATIVES}/{created['id']}/validation-runs",
        headers=auth("creator-a", world.a.tenant_id),
    )

    assert response.status_code == 200
    items = response.json()["items"]
    assert [(item["validation_run_id"], item["creative_version"]) for item in items] == [
        (stale, 3),
        (brief, 2),
        (text, 2),
        (old_brief, 1),
    ]
    assert [item["is_current"] for item in items] == [False, True, True, True]
    assert all(item["outcome"] == "PASS" for item in items[1:])


async def test_validation_runs_of_an_unchecked_creative_are_empty(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders
) -> None:
    created = await _create(client, auth, world)

    response = await client.get(
        f"{CREATIVES}/{created['id']}/validation-runs",
        headers=auth("creator-a", world.a.tenant_id),
    )

    assert response.status_code == 200
    assert response.json() == {"items": []}


async def test_another_tenant_cannot_read_validation_runs(
    client: httpx.AsyncClient, connection: AsyncConnection, world: World, auth: AuthHeaders
) -> None:
    created = await _create(client, auth, world)
    await _store_run(
        connection, world.a, created["id"], ValidationInputKind.BRIEF, datetime.now(UTC)
    )

    response = await client.get(
        f"{CREATIVES}/{created['id']}/validation-runs",
        headers=auth("creator-b", world.b.tenant_id),
    )

    assert response.status_code == 404


async def _draft_events(
    connection: AsyncConnection, tenant: SeededTenant, creative_id: str
) -> list[dict[str, Any]]:
    async with owner_session(connection, tenant.tenant_id) as db:
        rows = await db.scalars(
            select(OutboxEvent)
            .where(
                OutboxEvent.event_type == DRAFT_CHANGED_EVENT,
                OutboxEvent.payload["creative_id"].astext == creative_id,
            )
            .order_by(OutboxEvent.payload["version"].as_integer())
        )
        events = list(rows)
    assert all(event.job_id is None for event in events)
    return [
        {key: value for key, value in event.payload.items() if key != "traceparent"}
        for event in events
    ]


async def test_create_and_edit_each_write_one_draft_changed_event(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders, connection: AsyncConnection
) -> None:
    created = await _create(client, auth, world, key="event-key-1")
    await _create(client, auth, world, key="event-key-1")  # a replay writes nothing
    url = f"{CREATIVES}/{created['id']}"
    edited = await client.patch(
        url,
        headers=auth("creator-a", world.a.tenant_id, **{"If-Match": '"1"'}),
        json={"current_prompt": "Revised prompt."},
    )

    assert edited.status_code == 200
    common = {
        "event_version": 1,
        "tenant_id": str(world.a.tenant_id),
        "creative_id": created["id"],
        "study_id": str(world.a.study_id),
    }
    assert await _draft_events(connection, world.a, created["id"]) == [
        {**common, "version": 1, "change": "created"},
        {**common, "version": 2, "change": "edited"},
    ]


async def test_a_refused_edit_writes_no_draft_changed_event(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders, connection: AsyncConnection
) -> None:
    created = await _create(client, auth, world)
    url = f"{CREATIVES}/{created['id']}"

    stale = await client.patch(
        url,
        headers=auth("creator-a", world.a.tenant_id, **{"If-Match": '"9"'}),
        json={"current_prompt": "Too late."},
    )
    bad_link = await client.patch(
        url,
        headers=auth("creator-a", world.a.tenant_id, **{"If-Match": '"1"'}),
        json={"site": "not-a-site-of-this-study"},
    )

    assert stale.status_code == 412
    assert bad_link.status_code == 422
    events = await _draft_events(connection, world.a, created["id"])
    assert [event["change"] for event in events] == ["created"]
