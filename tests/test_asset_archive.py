"""Removing a file from the media library (soft delete) and restoring it (NRC-3).

Real routes, Postgres/RLS and creatives; only URL signing is replaced. Archive and restore never
delete bytes or the asset row; they add rows to asset_archive_events.
"""

import json
import unicodedata
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, async_sessionmaker

from app.core.config import get_settings
from app.core.errors import AssetArchivedError
from app.db.session import bind_tenant
from app.models.assets import ARCHIVE_REASON_MAX_CHARS
from app.services import archive
from app.services.storage import ObjectStorage
from app.workers.connector import run_once
from tests.conftest import (
    APP_ROLE,
    AuthHeaders,
    FakeSink,
    RoleSession,
    ScriptedProvider,
    Sessions,
    World,
    _creative,
    _post_job,
)

ASSETS = "/v1/marketing/assets"
MEDIA = "/v1/marketing/media"
CREATIVES = "/v1/marketing/creatives"
CHECKSUM = "0" * 64


@pytest.fixture(autouse=True)
def signed_urls(monkeypatch: pytest.MonkeyPatch) -> None:
    async def sign(
        self: ObjectStorage, key: str, *, version_id: str | None, expires_in: int
    ) -> str:
        return "https://storage.example.test/image.png?signature=synthetic"

    monkeypatch.setattr(ObjectStorage, "presigned_get", sign)


async def _owner_sql(
    connection: AsyncConnection,
    tenant_id: UUID,
    statement: str,
    params: dict[str, Any] | None = None,
) -> list[Any]:
    # As the table owner with the tenant bound (FORCE RLS applies to the owner too).
    await connection.execute(text("RESET ROLE"))
    await connection.execute(
        text("SELECT set_config('app.tenant_id', :t, true)"), {"t": str(tenant_id)}
    )
    result = await connection.execute(text(statement), params or {})
    rows = list(result.all()) if result.returns_rows else []
    await connection.execute(text(f"SET LOCAL ROLE {APP_ROLE}"))
    return rows


async def _uploaded(
    connection: AsyncConnection,
    world: World,
    *,
    created_by: str = "creator-a",
    video: bool = False,
) -> UUID:
    # A READY upload and its asset in tenant A's open study.
    asset_id = uuid4()
    params = {
        "id": asset_id,
        "tenant": world.a.tenant_id,
        "study": world.a.study_id,
        "checksum": CHECKSUM,
        "key": f"uploads/2026/12/{asset_id}.{'mp4' if video else 'png'}",
        "by": created_by,
        "mime": "video/mp4" if video else "image/png",
        "video": video,
    }
    await _owner_sql(
        connection,
        world.a.tenant_id,
        "INSERT INTO media_uploads (id, tenant_id, study_id, purpose, state, name,"
        " declared_mime_type, declared_size_bytes, declared_checksum_sha256, bucket, s3_key,"
        " upload_url_expires_at, identifiable_person, created_by)"
        " VALUES (:id, :tenant, :study, 'creative_media', 'READY', '[SYNTHETIC] photo.png',"
        " :mime, 1024, :checksum, 'synthetic-bucket', :key, now(), 'no', :by)",
        params,
    )
    await _owner_sql(
        connection,
        world.a.tenant_id,
        "INSERT INTO assets (id, tenant_id, origin, upload_id, study_id, name, bucket, s3_key,"
        " mime_type, width_px, height_px, size_bytes, checksum_sha256, created_by,"
        " duration_ms, frame_rate, container, video_codec, audio_codec, has_audio, inspector,"
        " inspector_version)"
        " VALUES (:id, :tenant, 'uploaded', :id, :study, '[SYNTHETIC] photo.png',"
        " 'synthetic-bucket', :key, :mime, 10, 10, 1024, :checksum, :by,"
        " CASE WHEN :video THEN 2000 END, CASE WHEN :video THEN 30 END,"
        " CASE WHEN :video THEN 'mp4' END, CASE WHEN :video THEN 'h264' END,"
        " CASE WHEN :video THEN 'aac' END, CASE WHEN :video THEN true END,"
        " CASE WHEN :video THEN 'ffprobe' END, CASE WHEN :video THEN 'synthetic' END)",
        params,
    )
    return asset_id


async def _add_member(connection: AsyncConnection, world: World, sub: str, role: str) -> None:
    # Another member of tenant A with access to its open study.
    tenant = world.a.tenant_id
    await _owner_sql(
        connection,
        tenant,
        "INSERT INTO memberships (tenant_id, user_sub, roles) VALUES (:t, :sub, ARRAY[:role])",
        {"t": tenant, "sub": sub, "role": role},
    )
    await _owner_sql(
        connection,
        tenant,
        "INSERT INTO membership_studies (tenant_id, user_sub, study_id) VALUES (:t, :sub, :s)",
        {"t": tenant, "sub": sub, "s": world.a.study_id},
    )


async def _events(connection: AsyncConnection, world: World, asset_id: UUID) -> list[str]:
    rows = await _owner_sql(
        connection,
        world.a.tenant_id,
        "SELECT action FROM asset_archive_events WHERE asset_id = :a ORDER BY created_at, id",
        {"a": asset_id},
    )
    return [row.action for row in rows]


def _archive(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    asset_id: UUID,
    *,
    sub: str = "creator-a",
    json: dict[str, Any] | None = None,
) -> Any:
    return client.post(
        f"{ASSETS}/{asset_id}/archive", headers=auth(sub, world.a.tenant_id), json=json
    )


def _restore(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    asset_id: UUID,
    sub: str = "creator-a",
) -> Any:
    return client.post(f"{ASSETS}/{asset_id}/restore", headers=auth(sub, world.a.tenant_id))


async def _listed(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, **params: Any
) -> set[str]:
    response = await client.get(MEDIA, headers=auth("creator-a", world.a.tenant_id), params=params)
    assert response.status_code == 200, response.text
    return {item["asset_id"] for item in response.json()["items"]}


async def test_archive_hides_a_file_from_the_library_and_restore_brings_it_back(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, connection: AsyncConnection
) -> None:
    asset_id = await _uploaded(connection, world)
    assert str(asset_id) in await _listed(client, auth, world)

    archived = await _archive(client, auth, world, asset_id, json={"reason": "Wrong study photo"})

    assert archived.status_code == 200, archived.text
    body = archived.json()
    assert body["asset_id"] == str(asset_id)
    assert body["archived"]["archived_by"] == "creator-a"
    assert body["archived"]["reason"] == "Wrong study photo"
    assert body["archived"]["archived_at"]
    assert str(asset_id) not in await _listed(client, auth, world)
    # History keeps working: the asset and its link are still served, marked archived.
    read = await client.get(f"{ASSETS}/{asset_id}", headers=auth("creator-a", world.a.tenant_id))
    assert read.status_code == 200
    assert read.json()["archived"]["reason"] == "Wrong study photo"
    assert read.json()["download_url"]

    restored = await _restore(client, auth, world, asset_id)

    assert restored.status_code == 200, restored.text
    assert restored.json() == {"asset_id": str(asset_id), "archived": None}
    assert str(asset_id) in await _listed(client, auth, world)
    read = await client.get(f"{ASSETS}/{asset_id}", headers=auth("creator-a", world.a.tenant_id))
    assert read.json()["archived"] is None
    assert await _events(connection, world, asset_id) == ["archived", "restored"]
    # Nothing was deleted.
    rows = await _owner_sql(
        connection,
        world.a.tenant_id,
        "SELECT count(*) AS n FROM assets WHERE id = :a",
        {"a": asset_id},
    )
    assert rows[0].n == 1


async def test_a_video_is_archived_and_restored_like_an_image(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, connection: AsyncConnection
) -> None:
    asset_id = await _uploaded(connection, world, video=True)
    headers = auth("creator-a", world.a.tenant_id)

    async def videos(**params: str) -> list[dict[str, Any]]:
        response = await client.get(MEDIA, params={"kind": "video", **params}, headers=headers)
        assert response.status_code == 200, response.text
        items: list[dict[str, Any]] = response.json()["items"]
        return items

    assert [item["asset_id"] for item in await videos()] == [str(asset_id)]
    assert str(asset_id) not in await _listed(client, auth, world)

    archived = await _archive(client, auth, world, asset_id, json={"reason": "Old cut"})

    assert archived.status_code == 200, archived.text
    assert await videos() == []
    shown = await videos(include_archived="true")
    assert [item["asset_id"] for item in shown] == [str(asset_id)]
    assert shown[0]["archived"]["reason"] == "Old cut"
    assert shown[0]["video"]["duration_ms"] == 2000
    read = await client.get(f"{ASSETS}/{asset_id}", headers=headers)
    assert (read.json()["kind"], read.json()["archived"]["reason"]) == ("video", "Old cut")

    assert (await _restore(client, auth, world, asset_id)).status_code == 200
    assert [item["asset_id"] for item in await videos()] == [str(asset_id)]
    assert await _events(connection, world, asset_id) == ["archived", "restored"]


async def test_repeating_archive_or_restore_changes_nothing(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, connection: AsyncConnection
) -> None:
    asset_id = await _uploaded(connection, world)
    # Restoring a file that was never archived is a no-op too.
    assert (await _restore(client, auth, world, asset_id)).status_code == 200

    first = await _archive(client, auth, world, asset_id, json={"reason": "First"})
    second = await _archive(client, auth, world, asset_id, json={"reason": "Second"})

    assert first.status_code == second.status_code == 200
    # The repeat reports the archive that is in effect; its own reason is not recorded.
    assert second.json() == first.json()
    assert (await _restore(client, auth, world, asset_id)).status_code == 200
    assert (await _restore(client, auth, world, asset_id)).status_code == 200
    assert await _events(connection, world, asset_id) == ["archived", "restored"]


async def test_archive_needs_a_login(
    client: httpx.AsyncClient, world: World, connection: AsyncConnection
) -> None:
    asset_id = await _uploaded(connection, world)

    response = await client.post(f"{ASSETS}/{asset_id}/archive")

    assert response.status_code == 401


@pytest.mark.parametrize("path", ["archive", "restore"])
async def test_roles_without_media_archive_are_refused(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    connection: AsyncConnection,
    path: str,
) -> None:
    asset_id = await _uploaded(connection, world)

    response = await client.post(
        f"{ASSETS}/{asset_id}/{path}", headers=auth("reviewer-a", world.a.tenant_id)
    )

    assert response.status_code == 403
    assert "media:archive" in response.json()["message"]
    assert await _events(connection, world, asset_id) == []


async def test_a_creator_may_archive_only_their_own_files_and_an_admin_any(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, connection: AsyncConnection
) -> None:
    await _add_member(connection, world, "creator-a2", "creator")
    await _add_member(connection, world, "admin-a", "admin")
    asset_id = await _uploaded(connection, world, created_by="creator-a")

    other_creator = await _archive(client, auth, world, asset_id, sub="creator-a2")
    assert other_creator.status_code == 403
    assert other_creator.json()["code"] == "FORBIDDEN"

    admin = await _archive(client, auth, world, asset_id, sub="admin-a")
    assert admin.status_code == 200, admin.text
    assert admin.json()["archived"]["archived_by"] == "admin-a"
    assert (await _restore(client, auth, world, asset_id, sub="creator-a2")).status_code == 403
    assert (await _restore(client, auth, world, asset_id, sub="creator-a")).status_code == 200


async def test_another_tenants_or_an_unknown_file_is_not_found(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, connection: AsyncConnection
) -> None:
    asset_id = await _uploaded(connection, world)

    other_tenant = await client.post(
        f"{ASSETS}/{asset_id}/archive", headers=auth("creator-b", world.b.tenant_id)
    )
    unknown = await _archive(client, auth, world, uuid4())

    assert other_tenant.status_code == 404
    assert unknown.status_code == 404
    assert await _events(connection, world, asset_id) == []


async def test_a_file_in_a_study_the_caller_cannot_see_is_not_found(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, connection: AsyncConnection
) -> None:
    asset_id = await _uploaded(connection, world)
    await _owner_sql(
        connection,
        world.a.tenant_id,
        "DELETE FROM membership_studies WHERE user_sub = 'creator-a' AND study_id = :s",
        {"s": world.a.study_id},
    )

    response = await _archive(client, auth, world, asset_id)

    assert response.status_code == 404


async def test_a_drafts_current_image_is_in_use_until_the_draft_moves_on(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    sessions: Sessions,
    connection: AsyncConnection,
) -> None:
    creative_id = await _creative(client, auth, world.a, sessions)
    assert (await _post_job(client, auth, world, creative_id)).status_code == 202
    sink = FakeSink()
    while await run_once(sessions, {"simulator": ScriptedProvider()}, sink, get_settings()):
        pass
    asset_id = sink.stored[0]

    refused = await _archive(client, auth, world, asset_id)

    assert refused.status_code == 409, refused.text
    assert refused.json()["code"] == "ASSET_IN_USE"
    assert refused.json()["details"] == {"creatives": [str(creative_id)]}
    assert await _events(connection, world, asset_id) == []

    # An edit makes a new version without an image, so the old one is only history now.
    edited = await client.patch(
        f"{CREATIVES}/{creative_id}",
        headers=auth("creator-a", world.a.tenant_id, **{"If-Match": '"1"'}),
        json={"current_prompt": "Revised prompt.", "caption": None},
    )
    assert edited.status_code == 200, edited.text
    assert (await _archive(client, auth, world, asset_id)).status_code == 200


async def test_include_archived_lists_archived_files_for_people_who_can_archive(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, connection: AsyncConnection
) -> None:
    kept = await _uploaded(connection, world)
    removed = await _uploaded(connection, world)
    assert (await _archive(client, auth, world, removed)).status_code == 200

    everything = await client.get(
        MEDIA, headers=auth("creator-a", world.a.tenant_id), params={"include_archived": "true"}
    )
    reviewer = await client.get(
        MEDIA, headers=auth("reviewer-a", world.a.tenant_id), params={"include_archived": "true"}
    )

    assert everything.status_code == 200
    archived_by_id = {item["asset_id"]: item["archived"] for item in everything.json()["items"]}
    assert archived_by_id[str(kept)] is None
    assert archived_by_id[str(removed)]["archived_by"] == "creator-a"
    assert reviewer.status_code == 403
    assert reviewer.json()["code"] == "FORBIDDEN"
    # Without the flag, reviewers still read the library as before.
    plain = await client.get(MEDIA, headers=auth("reviewer-a", world.a.tenant_id))
    assert {item["asset_id"] for item in plain.json()["items"]} == {str(kept)}


@pytest.mark.parametrize(
    ("reason", "accepted"),
    [
        pytest.param("x" * ARCHIVE_REASON_MAX_CHARS, True, id="at-the-limit"),
        pytest.param("x" * (ARCHIVE_REASON_MAX_CHARS + 1), False, id="one-over"),
        # Regression class (api#23): NFC can lengthen text past the column size.
        pytest.param("क़" * ARCHIVE_REASON_MAX_CHARS, False, id="too-long-after-nfc"),
        pytest.param("   ", False, id="blank"),
        pytest.param("bad\x07reason", False, id="control-character"),
    ],
)
async def test_the_reason_is_checked_after_normalising(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    connection: AsyncConnection,
    reason: str,
    accepted: bool,
) -> None:
    asset_id = await _uploaded(connection, world)

    response = await _archive(client, auth, world, asset_id, json={"reason": reason})

    assert response.status_code == (200 if accepted else 422), response.text
    if accepted:
        assert response.json()["archived"]["reason"] == unicodedata.normalize("NFC", reason)


async def test_unknown_fields_in_the_archive_body_are_refused(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, connection: AsyncConnection
) -> None:
    asset_id = await _uploaded(connection, world)

    response = await _archive(client, auth, world, asset_id, json={"purge": True})

    assert response.status_code == 422


async def test_an_archived_file_cannot_be_used_for_anything_new(
    world: World, connection: AsyncConnection, client: httpx.AsyncClient, auth: AuthHeaders
) -> None:
    # The check new uses call (image validation, draft attachments, approvals, dispatch).
    asset_id = await _uploaded(connection, world)
    app_sessions = async_sessionmaker(
        bind=connection,
        join_transaction_mode="create_savepoint",
        sync_session_class=RoleSession,
        info={"role": APP_ROLE},
    )
    async with app_sessions() as db:
        await bind_tenant(db, world.a.tenant_id)
        await archive.require_usable(db, world.a.tenant_id, asset_id)

    assert (await _archive(client, auth, world, asset_id)).status_code == 200

    async with app_sessions() as db:
        await bind_tenant(db, world.a.tenant_id)
        with pytest.raises(AssetArchivedError, match="removed from the library"):
            await archive.require_usable(db, world.a.tenant_id, asset_id)


def _example(name: str) -> dict[str, Any]:
    path = Path(__file__).resolve().parents[1] / "contracts" / "examples" / "media-archive.json"
    body: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))[name]["body"]
    return body


async def test_the_contract_examples_match_real_responses(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    sessions: Sessions,
    connection: AsyncConnection,
) -> None:
    # Same keys in the same order, and the same codes and messages, as the API returns.
    asset_id = await _uploaded(connection, world)
    archived = (await _archive(client, auth, world, asset_id, json={"reason": "x"})).json()
    read = await client.get(f"{ASSETS}/{asset_id}", headers=auth("creator-a", world.a.tenant_id))
    listed = await client.get(
        MEDIA, headers=auth("creator-a", world.a.tenant_id), params={"include_archived": "true"}
    )
    forbidden = await client.get(
        MEDIA, headers=auth("reviewer-a", world.a.tenant_id), params={"include_archived": "true"}
    )
    restored = (await _restore(client, auth, world, asset_id)).json()

    assert list(archived) == list(_example("archive_state_archived"))
    assert list(archived["archived"]) == list(_example("archive_state_archived")["archived"])
    assert restored.keys() == _example("archive_state_restored").keys()
    assert list(read.json()) == list(_example("archived_asset"))
    item = listed.json()["items"][0]
    assert list(item) == list(_example("media_page_including_archived")["items"][0])
    expected_forbidden = _example("error_include_archived_forbidden")
    assert {k: forbidden.json()[k] for k in ("code", "message", "details", "retryable")} == {
        k: expected_forbidden[k] for k in ("code", "message", "details", "retryable")
    }

    creative_id = await _creative(client, auth, world.a, sessions)
    assert (await _post_job(client, auth, world, creative_id)).status_code == 202
    sink = FakeSink()
    while await run_once(sessions, {"simulator": ScriptedProvider()}, sink, get_settings()):
        pass
    in_use = (await _archive(client, auth, world, sink.stored[0])).json()
    expected_in_use = _example("error_asset_in_use")
    assert list(in_use) == list(expected_in_use)
    assert {k: in_use[k] for k in ("code", "message", "retryable")} == {
        k: expected_in_use[k] for k in ("code", "message", "retryable")
    }
    assert list(in_use["details"]) == list(expected_in_use["details"])
    expected_archived = _example("error_asset_archived")
    assert (AssetArchivedError.code, AssetArchivedError.default_message) == (
        expected_archived["code"],
        expected_archived["message"],
    )


@pytest.mark.parametrize(
    ("reason", "status"),
    [
        # Joiners are part of emoji sequences and of scripts such as Persian.
        ("Family photo \U0001f468‍\U0001f469‍\U0001f467", 200),
        ("می‌خواهم", 200),
        # Other format characters (a right-to-left override) and control characters stay refused.
        ("Looks like " + chr(0x202E) + "txt.png", 422),
        ("Line one\x00", 422),
    ],
)
async def test_the_archive_reason_allows_joiners_but_not_other_hidden_characters(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    connection: AsyncConnection,
    reason: str,
    status: int,
) -> None:
    asset_id = await _uploaded(connection, world)

    response = await _archive(client, auth, world, asset_id, json={"reason": reason})

    assert response.status_code == status, response.text
