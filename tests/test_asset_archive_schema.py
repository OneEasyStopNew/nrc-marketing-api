# The asset_archive_events table and the media:archive capability, checked in the database
# (NRC-3). Archive and restore behaviour is tested through the endpoints in test_asset_archive.py.

from uuid import UUID, uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncConnection

from app.auth.access import ROLE_CAPABILITIES, Capability, Role
from tests.conftest import APP_ROLE, WORKER_ROLE, SeededTenant, World, as_role

ROLES = (APP_ROLE, WORKER_ROLE)
CHECKSUM = "0" * 64


async def _bind(connection: AsyncConnection, tenant_id: UUID | None) -> None:
    await connection.execute(
        text("SELECT set_config('app.tenant_id', :t, true)"),
        {"t": "" if tenant_id is None else str(tenant_id)},
    )


async def _uploaded_asset(connection: AsyncConnection, tenant: SeededTenant) -> UUID:
    # A READY upload and its asset, inserted as the owner under the tenant's binding.
    asset_id = uuid4()
    params = {
        "id": asset_id,
        "tenant": tenant.tenant_id,
        "study": tenant.study_id,
        "checksum": CHECKSUM,
        "key": f"uploads/2026/12/{asset_id}.png",
    }
    await _bind(connection, tenant.tenant_id)
    await connection.execute(
        text(
            "INSERT INTO media_uploads (id, tenant_id, study_id, purpose, state, name,"
            " declared_mime_type, declared_size_bytes, declared_checksum_sha256, bucket, s3_key,"
            " upload_url_expires_at, identifiable_person, created_by)"
            " VALUES (:id, :tenant, :study, 'creative_media', 'READY', 'synthetic.png',"
            " 'image/png', 1024, :checksum, 'synthetic-bucket', :key, now(), 'no', 'creator-a')"
        ),
        params,
    )
    await connection.execute(
        text(
            "INSERT INTO assets (id, tenant_id, origin, upload_id, study_id, bucket, s3_key,"
            " mime_type, width_px, height_px, size_bytes, checksum_sha256, created_by)"
            " VALUES (:id, :tenant, 'uploaded', :id, :study, 'synthetic-bucket', :key,"
            " 'image/png', 10, 10, 1024, :checksum, 'creator-a')"
        ),
        params,
    )
    return asset_id


async def _archive_event(
    connection: AsyncConnection, tenant_id: UUID, asset_id: UUID, action: str = "archived"
) -> None:
    await _bind(connection, tenant_id)
    await connection.execute(
        text(
            "INSERT INTO asset_archive_events (id, tenant_id, asset_id, action, actor)"
            " VALUES (gen_random_uuid(), :tenant, :asset, :action, 'creator-a')"
        ),
        {"tenant": tenant_id, "asset": asset_id, "action": action},
    )


async def _denied(connection: AsyncConnection, sql: str) -> bool:
    # Whether the statement fails for lack of privilege; nothing it does is kept.
    savepoint = await connection.begin_nested()
    try:
        await connection.execute(text(sql))
    except DBAPIError as error:
        message = str(error)
    else:
        message = ""
    await savepoint.rollback()
    return "permission denied" in message


async def test_the_api_reads_only_its_own_tenants_archive_events(
    connection: AsyncConnection, world: World
) -> None:
    asset_id = await _uploaded_asset(connection, world.a)
    await _archive_event(connection, world.a.tenant_id, asset_id)
    await as_role(connection, APP_ROLE)
    visible: dict[str, int] = {}
    for name, tenant in (("own", world.a.tenant_id), ("other", world.b.tenant_id), ("none", None)):
        await _bind(connection, tenant)
        visible[name] = int(
            await connection.scalar(text("SELECT count(*) FROM asset_archive_events")) or 0
        )

    assert visible == {"own": 1, "other": 0, "none": 0}


async def test_the_api_cannot_write_an_archive_event_for_another_tenant(
    connection: AsyncConnection, world: World
) -> None:
    asset_id = await _uploaded_asset(connection, world.a)
    await as_role(connection, APP_ROLE)
    await _bind(connection, world.b.tenant_id)

    with pytest.raises(DBAPIError, match="row-level security"):
        await connection.execute(
            text(
                "INSERT INTO asset_archive_events (id, tenant_id, asset_id, action, actor)"
                " VALUES (gen_random_uuid(), :tenant, :asset, 'archived', 'creator-b')"
            ),
            {"tenant": world.a.tenant_id, "asset": asset_id},
        )


@pytest.mark.usefixtures("world")
async def test_archive_event_privileges_per_role(connection: AsyncConnection) -> None:
    # Insert-only history: the API appends events; nobody rewrites or deletes them. No worker
    # reads them (the cleanup job keeps archived files because they are assets), so the worker
    # role gets nothing.
    statements = {
        "select": "SELECT count(*) FROM asset_archive_events",
        "insert": "INSERT INTO asset_archive_events (id) VALUES (gen_random_uuid())",
        "update": "UPDATE asset_archive_events SET reason = reason",
        "delete": "DELETE FROM asset_archive_events",
    }
    denied: dict[str, dict[str, bool]] = {}
    for role in ROLES:
        await as_role(connection, role)
        denied[role] = {name: await _denied(connection, sql) for name, sql in statements.items()}

    assert denied[APP_ROLE] == {"select": False, "insert": False, "update": True, "delete": True}
    assert denied[WORKER_ROLE] == {"select": True, "insert": True, "update": True, "delete": True}


async def test_an_archive_event_needs_an_asset_of_the_same_tenant(
    connection: AsyncConnection, world: World
) -> None:
    asset_id = await _uploaded_asset(connection, world.a)

    with pytest.raises(IntegrityError, match="asset_archive_events"):
        await _archive_event(connection, world.b.tenant_id, asset_id)


async def test_an_archive_event_has_a_known_action(
    connection: AsyncConnection, world: World
) -> None:
    asset_id = await _uploaded_asset(connection, world.a)

    with pytest.raises(IntegrityError, match="action"):
        await _archive_event(connection, world.a.tenant_id, asset_id, action="deleted")


def test_media_archive_is_granted_to_creators_and_admins_only() -> None:
    holders = {
        role for role, granted in ROLE_CAPABILITIES.items() if Capability.MEDIA_ARCHIVE in granted
    }

    assert holders == {Role.CREATOR, Role.ADMIN}
    assert Capability.MEDIA_ARCHIVE.value == "media:archive"
