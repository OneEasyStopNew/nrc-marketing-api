# The script of a video creative version (NRC-9): stored on the version like the image text,
# refused on image formats (and image text refused on video formats), shown in the version history
# and carried into the approval manifest as content.script.

import asyncio
from typing import Any
from uuid import uuid4

import httpx
import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from app.schemas.common import MAX_VIDEO_SCRIPT_CHARS
from tests.conftest import ROOT, AuthHeaders, IntegrationEnv, World

API = "/v1/marketing"
CREATIVES = f"{API}/creatives"
SCRIPT = "Nurse: Do you have high blood pressure?\nOn screen: This is a research study."
REVISION = "0ac5b617e07b"
PREVIOUS_REVISION = "e9b4d2a68c15"


def _draft(world: World, **fields: Any) -> dict[str, Any]:
    return {
        "study_id": str(world.a.study_id),
        "prompt": "A nurse explains in 30 seconds what taking part in the study involves.",
        "language": "en",
        "channel": "instagram",
        "post_format": "short_video",
        **fields,
    }


async def _create(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, **fields: Any
) -> httpx.Response:
    return await client.post(
        CREATIVES,
        headers=auth("creator-a", world.a.tenant_id, **{"Idempotency-Key": uuid4().hex}),
        json=_draft(world, **fields),
    )


async def _patch(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    creative_id: str,
    version: int,
    body: dict[str, Any],
) -> httpx.Response:
    return await client.patch(
        f"{CREATIVES}/{creative_id}",
        headers=auth("creator-a", world.a.tenant_id, **{"If-Match": f'"{version}"'}),
        json=body,
    )


def _refused(response: httpx.Response) -> tuple[int, list[tuple[str, str]]]:
    fields = response.json().get("details", {}).get("fields", [])
    return response.status_code, [(item["loc"][-1], item["type"]) for item in fields]


async def test_a_video_draft_keeps_its_script_across_versions(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders
) -> None:
    created = await _create(client, auth, world, video_script=SCRIPT)
    assert created.status_code == 201, created.text
    creative_id = created.json()["id"]

    edited = await _patch(client, auth, world, creative_id, 1, {"caption": "A research study."})
    cleared = await _patch(client, auth, world, creative_id, 2, {"video_script": None})
    versions = await client.get(
        f"{CREATIVES}/{creative_id}/versions", headers=auth("creator-a", world.a.tenant_id)
    )

    assert created.json()["video_script"] == SCRIPT
    # An edit of another field keeps the script; sending null clears it in a new version.
    assert edited.json()["video_script"] == SCRIPT
    assert (cleared.json()["version"], cleared.json()["video_script"]) == (3, None)
    assert [(v["version"], v["video_script"]) for v in versions.json()["items"]] == [
        (3, None),
        (2, SCRIPT),
        (1, SCRIPT),
    ]


async def test_the_script_is_normalised_and_bounded(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders
) -> None:
    crlf = await _create(client, auth, world, video_script="  Line one\r\nLine two  \n")
    at_limit = await _create(client, auth, world, video_script="a" * MAX_VIDEO_SCRIPT_CHARS)
    over = await _create(client, auth, world, video_script="a" * (MAX_VIDEO_SCRIPT_CHARS + 1))
    blank = await _create(client, auth, world, video_script=" \n ")
    control = await _create(client, auth, world, video_script="Line\x07one")

    assert crlf.json()["video_script"] == "Line one\nLine two"
    assert at_limit.status_code == 201
    assert [r.status_code for r in (over, blank, control)] == [422, 422, 422]


async def test_an_image_format_refuses_a_script_and_a_video_format_refuses_image_text(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders
) -> None:
    image_with_script = await _create(
        client, auth, world, post_format="feed_image", video_script=SCRIPT
    )
    video_with_text = await _create(client, auth, world, image_text="See if you qualify")

    assert _refused(image_with_script) == (422, [("video_script", "not_on_format")])
    assert _refused(video_with_text) == (422, [("image_text", "not_on_format")])


async def test_adding_a_script_to_an_image_version_is_refused_without_a_new_version(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders
) -> None:
    created = await _create(client, auth, world, post_format="feed_image")
    creative_id = created.json()["id"]

    refused = await _patch(client, auth, world, creative_id, 1, {"video_script": SCRIPT})
    current = await client.get(
        f"{CREATIVES}/{creative_id}", headers=auth("creator-a", world.a.tenant_id)
    )

    assert _refused(refused) == (422, [("video_script", "not_on_format")])
    assert (current.json()["version"], current.json()["video_script"]) == (1, None)


async def test_the_approval_manifest_carries_the_script(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders
) -> None:
    video = await _create(client, auth, world, video_script=SCRIPT)
    image = await _create(client, auth, world, post_format="feed_image")

    manifests = [
        await client.get(
            f"{CREATIVES}/{created.json()['id']}/approval-manifest",
            headers=auth("reviewer-a", world.a.tenant_id),
        )
        for created in (video, image)
    ]

    assert [m.json()["manifest"]["content"]["script"] for m in manifests] == [SCRIPT, None]


async def test_capabilities_publish_the_script_limit(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders
) -> None:
    response = await client.get(f"{API}/capabilities", headers=auth("creator-a", world.a.tenant_id))

    assert response.json()["text_limits"]["video_script_max_chars"] == MAX_VIDEO_SCRIPT_CHARS


async def _query(url: str, statement: str) -> list[object]:
    engine = create_async_engine(url, poolclass=NullPool)
    try:
        async with engine.connect() as conn:
            return list((await conn.execute(text(statement))).scalars())
    finally:
        await engine.dispose()


async def test_the_revision_downgrades_and_upgrades(
    test_env: IntegrationEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    owner_url = test_env.test_migration_database_url.get_secret_value()
    column = (
        "SELECT count(*) FROM information_schema.columns"
        " WHERE table_name = 'creative_versions' AND column_name = 'video_script'"
    )
    monkeypatch.setenv("MIGRATION_DATABASE_URL", owner_url)
    config = Config(str(ROOT / "alembic.ini"))
    try:
        assert await _query(owner_url, column) == [1]

        # Alembic's env runs its own event loop, so it goes to a thread.
        await asyncio.to_thread(command.downgrade, config, PREVIOUS_REVISION)
        assert await _query(owner_url, column) == [0]

        await asyncio.to_thread(command.upgrade, config, REVISION)
        assert await _query(owner_url, column) == [1]
    finally:
        # Always back to head: the rest of the suite needs the full schema.
        await asyncio.to_thread(command.upgrade, config, "head")
