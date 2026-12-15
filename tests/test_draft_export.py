"""GET /creatives/{id}/export: the review draft of a stored version (NRC-11)."""

import logging
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncConnection

from app.api.deps import get_optional_storage
from app.db.session import bind_tenant
from app.models import Asset, Job, OutboxEvent, PolicyBundle, ValidationRun
from app.models.enums import BundleLifecycleState, ExecutionState, Outcome, ValidationInputKind
from tests.conftest import (
    AuthHeaders,
    SeededTenant,
    World,
    _session,
    add_policy_bundle,
    as_tenant_owner,
    owner_session,
    seed_uploaded_asset,
)

CREATIVES = "/v1/marketing/creatives"
SIGNED_URL = "https://signed.example.test/never-logged"


class SigningStorage:
    # Only signs links. Any other call is a test failure: export reads stored rows, no files.
    def __init__(self) -> None:
        self.signed: list[str] = []

    async def presigned_get(
        self,
        key: str,
        *,
        version_id: str | None = None,
        expires_in: int,
        download_name: str | None = None,
    ) -> str:
        self.signed.append(key)
        return SIGNED_URL

    def __getattr__(self, name: str) -> object:
        raise AssertionError(f"export must not call storage.{name}")


@pytest.fixture
def storage(
    app_overrides: dict[Callable[..., object], Callable[..., object]],
) -> SigningStorage:
    signing = SigningStorage()
    app_overrides[get_optional_storage] = lambda: signing
    return signing


async def _create(
    client: httpx.AsyncClient, auth: AuthHeaders, tenant: SeededTenant, sub: str = "creator-a"
) -> dict[str, Any]:
    response = await client.post(
        CREATIVES,
        headers=auth(sub, tenant.tenant_id, **{"Idempotency-Key": uuid4().hex}),
        json={
            "study_id": str(tenant.study_id),
            "prompt": "Invite adults with high blood pressure to learn about the study.",
            "caption": "Learn about a research study near you.",
            "image_text": "Join the study",
            "language": "en",
            "channel": "instagram",
            "post_format": "feed_image",
        },
    )
    assert response.status_code == 201, response.text
    body: dict[str, Any] = response.json()
    return body


async def _store_generated(
    connection: AsyncConnection,
    tenant: SeededTenant,
    creative_id: str,
    version: int,
    created_at: datetime | None = None,
) -> str:
    # created_at is explicit where a test stores two images: now() is fixed per transaction.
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
            deadline_at=datetime.now(UTC) + timedelta(minutes=10),
            created_by="creator-a",
        )
        db.add(job)
        await db.flush()
        asset = Asset(
            tenant_id=tenant.tenant_id,
            creative_id=UUID(creative_id),
            creative_version=version,
            job_id=job.id,
            origin="generated",
            bucket="synthetic-bucket",
            s3_key=f"generated/{uuid4()}.png",
            s3_version_id="v1",
            mime_type="image/png",
            width_px=1080,
            height_px=1080,
            size_bytes=2048,
            checksum_sha256="0" * 64,
            provider="simulator",
            model="simulated-image",
            created_by="creator-a",
            created_at=created_at or datetime.now(UTC),
        )
        db.add(asset)
        await db.commit()
        return str(asset.id)


async def _store_attached_copy(
    connection: AsyncConnection, tenant: SeededTenant, creative_id: str, version: int
) -> tuple[str, str]:
    # What POST /creatives/{id}/media leaves: the upload and its Instagram JPEG copy.
    upload_id = await seed_uploaded_asset(connection, tenant)
    async with owner_session(connection, tenant.tenant_id) as db:
        copy = Asset(
            tenant_id=tenant.tenant_id,
            creative_id=UUID(creative_id),
            creative_version=version,
            study_id=tenant.study_id,
            upload_id=UUID(upload_id),
            name="synthetic.png",
            origin="converted",
            bucket="synthetic-bucket",
            s3_key=f"generated/{uuid4()}.jpg",
            s3_version_id="v1",
            mime_type="image/jpeg",
            width_px=1080,
            height_px=1350,
            size_bytes=4096,
            checksum_sha256="1" * 64,
            created_by="creator-a",
        )
        db.add(copy)
        await db.flush()
        return upload_id, str(copy.id)


async def _store_run(
    connection: AsyncConnection,
    tenant: SeededTenant,
    creative_id: str,
    kind: ValidationInputKind,
    *,
    version: int = 1,
    outcome: Outcome = Outcome.PASS,
    state: ExecutionState = ExecutionState.SUCCEEDED,
    gaps: list[dict[str, Any]] | None = None,
    asset_id: str | None = None,
    bundle: tuple[UUID, int] | None = None,
) -> str:
    # bundle is (id, version) of the policy bundle the run was checked against (default: the
    # tenant's seeded bundle 1).
    bundle_id, bundle_version = bundle or (tenant.policy_bundle_id, 1)
    assert bundle_id is not None
    run_id = uuid4()
    now = datetime.now(UTC)
    async with owner_session(connection, tenant.tenant_id) as db:
        db.add(
            ValidationRun(
                id=run_id,
                tenant_id=tenant.tenant_id,
                creative_id=UUID(creative_id),
                creative_version=version,
                input_kind=kind,
                state=state,
                outcome=outcome,
                input_hash="1" * 64,
                asset_id=None if asset_id is None else UUID(asset_id),
                asset_checksum_sha256=None if asset_id is None else "0" * 64,
                policy_bundle_id=bundle_id,
                policy_bundle_version=bundle_version,
                study_snapshot_version=1,
                result={
                    "gates": [],
                    "rule_results": [],
                    "findings": [],
                    "coverage_gaps": gaps or [],
                },
                created_by="creator-a",
                evaluated_at=now,
                created_at=now,
            )
        )
    return str(run_id)


async def _export(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    tenant: SeededTenant,
    creative_id: str,
    *,
    sub: str = "creator-a",
    version: int | None = None,
) -> httpx.Response:
    return await client.get(
        f"{CREATIVES}/{creative_id}/export",
        headers=auth(sub, tenant.tenant_id),
        params={} if version is None else {"version": version},
    )


async def _rows(connection: AsyncConnection, tenant: SeededTenant) -> tuple[int, int, int]:
    # Jobs, outbox events and validation runs: export must add none.
    async with owner_session(connection, tenant.tenant_id) as db:
        return (
            await db.scalar(select(func.count()).select_from(Job)) or 0,
            await db.scalar(select(func.count()).select_from(OutboxEvent)) or 0,
            await db.scalar(select(func.count()).select_from(ValidationRun)) or 0,
        )


async def test_a_generated_image_is_exported_with_its_checks(
    storage: SigningStorage,
    client: httpx.AsyncClient,
    connection: AsyncConnection,
    world: World,
    auth: AuthHeaders,
) -> None:
    created = await _create(client, auth, world.a)
    asset_id = await _store_generated(connection, world.a, created["id"], 1)
    brief = await _store_run(connection, world.a, created["id"], ValidationInputKind.BRIEF)
    image = await _store_run(
        connection, world.a, created["id"], ValidationInputKind.IMAGE, asset_id=asset_id
    )

    response = await _export(client, auth, world.a, created["id"])

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "DRAFT"
    assert body["creative_version"] == 1
    assert body["caption"] == "Learn about a research study near you."
    assert body["image_text"] == "Join the study"
    assert (body["language"], body["channel"], body["post_format"]) == (
        "en",
        "instagram",
        "feed_image",
    )
    assert body["image"]["asset_id"] == asset_id
    assert body["image"]["origin"] == "generated"
    assert body["image"]["download_url"] == SIGNED_URL
    assert body["policy_bundle_version"] == 1
    assert [(check["input_kind"], check["validation_run_id"]) for check in body["checks"]] == [
        ("brief", brief),
        ("image", image),
    ]
    assert all(check["outcome"] == "PASS" and check["is_current"] for check in body["checks"])
    assert body["latest_validation"]["is_current"] is True


async def test_an_uploaded_image_attached_to_the_version_is_exported(
    storage: SigningStorage,
    client: httpx.AsyncClient,
    connection: AsyncConnection,
    world: World,
    auth: AuthHeaders,
) -> None:
    created = await _create(client, auth, world.a)
    upload_id, copy_id = await _store_attached_copy(connection, world.a, created["id"], 1)

    response = await _export(client, auth, world.a, created["id"])

    assert response.status_code == 200, response.text
    image = response.json()["image"]
    assert image["asset_id"] == copy_id
    assert image["origin"] == "converted"
    assert image["mime_type"] == "image/jpeg"
    assert image["asset_id"] != upload_id
    assert image["download_url"] == SIGNED_URL


async def test_an_older_version_is_exported_with_its_own_text_image_and_checks(
    storage: SigningStorage,
    client: httpx.AsyncClient,
    connection: AsyncConnection,
    world: World,
    auth: AuthHeaders,
) -> None:
    created = await _create(client, auth, world.a)
    asset_id = await _store_generated(connection, world.a, created["id"], 1)
    run_id = await _store_run(connection, world.a, created["id"], ValidationInputKind.BRIEF)
    edit = await client.patch(
        f"{CREATIVES}/{created['id']}",
        headers=auth("creator-a", world.a.tenant_id, **{"If-Match": '"1"'}),
        json={"caption": "Second version caption."},
    )
    assert edit.status_code == 200

    old = await _export(client, auth, world.a, created["id"], version=1)
    current = await _export(client, auth, world.a, created["id"])

    assert old.status_code == 200, old.text
    body = old.json()
    assert body["creative_version"] == 1
    assert body["caption"] == "Learn about a research study near you."
    assert body["image"]["asset_id"] == asset_id
    assert [check["validation_run_id"] for check in body["checks"]] == [run_id]
    # Version 1 is no longer the current version, so its latest check is not current either.
    assert body["latest_validation"]["validation_run_id"] == run_id
    assert body["latest_validation"]["is_current"] is False
    # The edit made version 2 current and it has no image.
    assert current.status_code == 409
    assert current.json()["code"] == "EXPORT_NOT_READY"


async def test_a_version_without_an_image_is_not_ready(
    storage: SigningStorage, client: httpx.AsyncClient, world: World, auth: AuthHeaders
) -> None:
    created = await _create(client, auth, world.a)

    response = await _export(client, auth, world.a, created["id"])

    assert response.status_code == 409
    assert response.json()["code"] == "EXPORT_NOT_READY"
    assert "image" in response.json()["message"]
    assert storage.signed == []


async def test_an_unknown_version_is_404(
    storage: SigningStorage, client: httpx.AsyncClient, world: World, auth: AuthHeaders
) -> None:
    created = await _create(client, auth, world.a)

    response = await _export(client, auth, world.a, created["id"], version=7)

    assert response.status_code == 404
    assert response.json()["code"] == "NOT_FOUND"
    assert response.json()["message"] == "Version not found."


async def test_version_must_be_a_positive_number(
    storage: SigningStorage, client: httpx.AsyncClient, world: World, auth: AuthHeaders
) -> None:
    created = await _create(client, auth, world.a)

    response = await _export(client, auth, world.a, created["id"], version=0)

    assert response.status_code == 422


async def test_another_tenants_creative_is_404(
    storage: SigningStorage,
    client: httpx.AsyncClient,
    connection: AsyncConnection,
    world: World,
    auth: AuthHeaders,
) -> None:
    mine = await _create(client, auth, world.a)
    await _store_generated(connection, world.a, mine["id"], 1)

    response = await _export(client, auth, world.b, mine["id"], sub="creator-b")

    assert response.status_code == 404
    assert response.json()["code"] == "NOT_FOUND"
    assert storage.signed == []


async def test_failed_and_review_checks_are_exported_with_their_labels_and_gaps(
    storage: SigningStorage,
    client: httpx.AsyncClient,
    connection: AsyncConnection,
    world: World,
    auth: AuthHeaders,
) -> None:
    created = await _create(client, auth, world.a)
    asset_id = await _store_generated(connection, world.a, created["id"], 1)
    await _store_run(
        connection, world.a, created["id"], ValidationInputKind.BRIEF, outcome=Outcome.FAIL
    )
    await _store_run(
        connection,
        world.a,
        created["id"],
        ValidationInputKind.IMAGE,
        outcome=Outcome.NEEDS_REVIEW,
        asset_id=asset_id,
        gaps=[{"rule_id": "REC-07", "reason": "Image text was not read.", "code": "OCR_FAILED"}],
    )
    await _store_run(
        connection,
        world.a,
        created["id"],
        ValidationInputKind.IMAGE_TEXT,
        state=ExecutionState.FAILED,
        outcome=Outcome.NEEDS_REVIEW,
    )

    response = await _export(client, auth, world.a, created["id"])

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "DRAFT"
    by_kind = {check["input_kind"]: check for check in body["checks"]}
    assert set(by_kind) == {"brief", "image", "image_text"}
    assert by_kind["brief"]["outcome"] == "FAIL"
    assert by_kind["image"]["outcome"] == "NEEDS_REVIEW"
    assert by_kind["image"]["coverage_gaps"] == [
        {"rule_id": "REC-07", "reason": "Image text was not read.", "code": "OCR_FAILED"}
    ]
    assert by_kind["image_text"]["state"] == "FAILED"
    assert by_kind["brief"]["coverage_gaps"] == []
    assert "approved" not in body


async def _activate_bundle_2(connection: AsyncConnection, tenant: SeededTenant) -> UUID:
    async with as_tenant_owner(connection, tenant.tenant_id):
        return await add_policy_bundle(connection, tenant.tenant_id, 2)


async def test_stored_checks_keep_their_own_policy_bundle_after_a_policy_switch(
    storage: SigningStorage,
    client: httpx.AsyncClient,
    connection: AsyncConnection,
    world: World,
    auth: AuthHeaders,
) -> None:
    created = await _create(client, auth, world.a)
    await _store_generated(connection, world.a, created["id"], 1)
    await _store_run(connection, world.a, created["id"], ValidationInputKind.BRIEF)
    await _activate_bundle_2(connection, world.a)

    response = await _export(client, auth, world.a, created["id"])

    body = response.json()
    # The stored evidence stays bundle 1; only the separate field names the active bundle.
    assert body["policy_bundle_version"] == 1
    assert [check["policy_bundle_version"] for check in body["checks"]] == [1]
    assert body["active_policy_bundle_version"] == 2
    assert body["checks"][0]["is_current"] is False


async def test_checks_run_under_different_bundles_are_each_traceable_in_an_older_version(
    storage: SigningStorage,
    client: httpx.AsyncClient,
    connection: AsyncConnection,
    world: World,
    auth: AuthHeaders,
) -> None:
    created = await _create(client, auth, world.a)
    asset_id = await _store_generated(connection, world.a, created["id"], 1)
    await _store_run(connection, world.a, created["id"], ValidationInputKind.BRIEF)
    bundle_2 = await _activate_bundle_2(connection, world.a)
    await _store_run(
        connection,
        world.a,
        created["id"],
        ValidationInputKind.IMAGE,
        asset_id=asset_id,
        bundle=(bundle_2, 2),
    )
    edit = await client.patch(
        f"{CREATIVES}/{created['id']}",
        headers=auth("creator-a", world.a.tenant_id, **{"If-Match": '"1"'}),
        json={"caption": "Second version caption."},
    )
    assert edit.status_code == 200

    response = await _export(client, auth, world.a, created["id"], version=1)

    body = response.json()
    assert {c["input_kind"]: c["policy_bundle_version"] for c in body["checks"]} == {
        "brief": 1,
        "image": 2,
    }
    # No single bundle covers the whole draft, so the top-level field does not pick one.
    assert body["policy_bundle_version"] is None
    assert body["active_policy_bundle_version"] == 2


async def test_with_no_active_policy_the_stored_bundle_is_still_exported(
    storage: SigningStorage,
    client: httpx.AsyncClient,
    connection: AsyncConnection,
    world: World,
    auth: AuthHeaders,
) -> None:
    created = await _create(client, auth, world.a)
    await _store_generated(connection, world.a, created["id"], 1)
    await _store_run(connection, world.a, created["id"], ValidationInputKind.BRIEF)
    async with as_tenant_owner(connection, world.a.tenant_id):
        await connection.execute(
            update(PolicyBundle)
            .where(PolicyBundle.tenant_id == world.a.tenant_id)
            .values(lifecycle_state=BundleLifecycleState.RETIRED)
        )

    response = await _export(client, auth, world.a, created["id"])

    body = response.json()
    assert body["active_policy_bundle_version"] is None
    assert body["policy_bundle_version"] == 1


async def test_an_image_check_of_an_older_image_is_marked_as_not_the_exported_one(
    storage: SigningStorage,
    client: httpx.AsyncClient,
    connection: AsyncConnection,
    world: World,
    auth: AuthHeaders,
) -> None:
    created = await _create(client, auth, world.a)
    now = datetime.now(UTC)
    checked = await _store_generated(
        connection, world.a, created["id"], 1, created_at=now - timedelta(minutes=5)
    )
    await _store_run(
        connection, world.a, created["id"], ValidationInputKind.IMAGE, asset_id=checked
    )
    exported = await _store_generated(connection, world.a, created["id"], 1, created_at=now)

    response = await _export(client, auth, world.a, created["id"])

    body = response.json()
    assert body["image"]["asset_id"] == exported
    assert exported != checked
    assert body["checks"][0]["asset_id"] == checked
    assert body["checks"][0]["checked_exported_image"] is False


async def test_an_image_check_of_the_exported_image_says_so_and_text_checks_say_null(
    storage: SigningStorage,
    client: httpx.AsyncClient,
    connection: AsyncConnection,
    world: World,
    auth: AuthHeaders,
) -> None:
    created = await _create(client, auth, world.a)
    asset_id = await _store_generated(connection, world.a, created["id"], 1)
    await _store_run(connection, world.a, created["id"], ValidationInputKind.BRIEF)
    await _store_run(
        connection, world.a, created["id"], ValidationInputKind.IMAGE, asset_id=asset_id
    )

    response = await _export(client, auth, world.a, created["id"])

    flags = {c["input_kind"]: c["checked_exported_image"] for c in response.json()["checks"]}
    assert flags == {"brief": None, "image": True}


@pytest.fixture
def without_storage(
    app_overrides: dict[Callable[..., object], Callable[..., object]],
) -> None:
    # Requested before `client`, which reads the overrides when it builds the app.
    app_overrides[get_optional_storage] = lambda: None


async def test_missing_object_storage_is_503(
    without_storage: None,
    client: httpx.AsyncClient,
    connection: AsyncConnection,
    world: World,
    auth: AuthHeaders,
) -> None:
    created = await _create(client, auth, world.a)
    await _store_generated(connection, world.a, created["id"], 1)

    response = await _export(client, auth, world.a, created["id"])

    assert response.status_code == 503


async def test_export_calls_no_provider_and_stores_nothing(
    storage: SigningStorage,
    client: httpx.AsyncClient,
    connection: AsyncConnection,
    world: World,
    auth: AuthHeaders,
    caplog: pytest.LogCaptureFixture,
) -> None:
    created = await _create(client, auth, world.a)
    await _store_generated(connection, world.a, created["id"], 1)
    await _store_run(connection, world.a, created["id"], ValidationInputKind.BRIEF)
    before = await _rows(connection, world.a)
    caplog.set_level(logging.DEBUG)

    response = await _export(client, auth, world.a, created["id"])

    assert response.status_code == 200
    # No job (so no provider call), no outbox event and no new check were created; the storage
    # fake only signed one link (any read or write on it fails the test).
    assert await _rows(connection, world.a) == before
    assert len(storage.signed) == 1
    assert SIGNED_URL not in caplog.text


async def test_export_needs_a_token(
    storage: SigningStorage, client: httpx.AsyncClient, world: World
) -> None:
    response = await client.get(
        f"{CREATIVES}/{uuid4()}/export", headers={"X-Tenant-Id": str(world.a.tenant_id)}
    )

    assert response.status_code == 401


async def test_export_needs_membership_of_the_tenant(
    storage: SigningStorage,
    client: httpx.AsyncClient,
    connection: AsyncConnection,
    world: World,
    auth: AuthHeaders,
) -> None:
    created = await _create(client, auth, world.a)
    await _store_generated(connection, world.a, created["id"], 1)

    # creator-b holds no role in tenant A: the reader dependency refuses before any lookup.
    response = await _export(client, auth, world.a, created["id"], sub="creator-b")

    assert response.status_code == 403
    assert storage.signed == []
