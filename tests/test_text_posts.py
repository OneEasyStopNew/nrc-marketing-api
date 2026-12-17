# Text-only Facebook posts (NRC-14): draft, image paths refused, approval without an image, and
# how they show in the review queue. Publishing them: tests/test_text_post_publishing.py.

from typing import Any
from uuid import uuid4

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncConnection

from app.models.enums import (
    FORMAT_SPECS,
    TEXT_POST_FORMATS,
    Channel,
    PostFormat,
    brief_spec,
    format_spec,
)
from app.services.approval_search import channel_label
from tests.approval_flow import (
    API,
    CAPTION,
    create_creative,
    get_manifest,
    review_accounts,
    validate,
)
from tests.conftest import (
    APP_ROLE,
    AuthHeaders,
    Sessions,
    World,
    _creative,
    _post_job,
    as_role,
    owner_session,
    worker_sessions,
)
from tests.instagram_upload_world import attach

CREATIVES = f"{API}/creatives"
SEARCH = f"{API}/approvals/search"


@pytest.fixture(autouse=True)
async def accounts(connection: AsyncConnection, world: World) -> None:
    # The Facebook Pages a reviewer approves posts for.
    async with owner_session(connection, world.a.tenant_id) as db:
        db.add_all(review_accounts(world.a.tenant_id))


def _draft(world: World, **overrides: object) -> dict[str, object]:
    return {
        "study_id": str(world.a.study_id),
        "prompt": "Invite adults with high blood pressure to learn about the study.",
        "caption": "This is a research study. Taking part is voluntary.",
        "language": "en",
        "channel": "facebook",
        "post_format": "text",
        **overrides,
    }


async def _post_draft(
    client: httpx.AsyncClient, auth: AuthHeaders, world: World, **overrides: object
) -> httpx.Response:
    return await client.post(
        CREATIVES,
        headers=auth("creator-a", world.a.tenant_id, **{"Idempotency-Key": uuid4().hex}),
        json=_draft(world, **overrides),
    )


async def _validated_text_post(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    connection: AsyncConnection,
    world: World,
    *,
    caption: str | None,
) -> dict[str, Any]:
    # A Facebook text draft with its brief validated, and its caption too when it has one.
    creative = await create_creative(client, auth, world.a, caption=caption, post_format="text")
    worker = worker_sessions(connection)
    await validate(client, auth, world.a.tenant_id, creative["id"], 1, "brief", worker)
    if caption is not None:
        await validate(client, auth, world.a.tenant_id, creative["id"], 1, "text", worker)
    await as_role(connection, APP_ROLE)
    return creative


async def _queue(client: httpx.AsyncClient, auth: AuthHeaders, world: World) -> dict[str, Any]:
    response = await client.post(
        SEARCH,
        headers=auth("reviewer-a", world.a.tenant_id),
        json={"sort": "submitted_at", "direction": "desc", "page": 1, "page_size": 20},
    )
    assert response.status_code == 200, response.text
    page: dict[str, Any] = response.json()
    return page


def test_text_lives_outside_the_image_specs() -> None:
    assert format_spec(Channel.FACEBOOK, PostFormat.TEXT) is None
    assert brief_spec(Channel.FACEBOOK, PostFormat.TEXT) is not None
    assert brief_spec(Channel.INSTAGRAM, PostFormat.TEXT) is None
    assert {PostFormat.TEXT} == TEXT_POST_FORMATS
    assert all(post_format is not PostFormat.TEXT for _, post_format in FORMAT_SPECS)


@pytest.mark.parametrize(
    ("channel", "post_format", "label"),
    [
        (Channel.FACEBOOK, PostFormat.TEXT, "Facebook · Text post"),
        (Channel.FACEBOOK, PostFormat.FEED_IMAGE, "Facebook · Feed image"),
        (Channel.INSTAGRAM, PostFormat.STORY_IMAGE, "Instagram · Story image"),
    ],
)
def test_channel_label_names_a_text_post(
    channel: Channel, post_format: PostFormat, label: str
) -> None:
    assert channel_label(channel, post_format) == label


async def test_a_facebook_text_draft_is_offered_and_created(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders
) -> None:
    context = await client.get(f"{API}/context", headers=auth("creator-a", world.a.tenant_id))

    created = await _post_draft(client, auth, world)

    assert context.status_code == 200, context.text
    offered = [
        option for option in context.json()["post_formats"] if option["post_format"] == "text"
    ]
    assert offered == [
        {
            "channel": "facebook",
            "post_format": "text",
            "has_image": False,
            "aspect_ratio": None,
            "width_px": None,
            "height_px": None,
            "link_fields": ["headline", "call_to_action", "destination_url"],
            "refused_fields": [],
            "mime_type": None,
            "media_kind": None,
            "accepted_aspect_ratios": [],
            "min_duration_seconds": None,
            "max_duration_seconds": None,
        }
    ]
    assert created.status_code == 201, created.text
    body = created.json()
    assert (body["channel"], body["post_format"], body["asset_id"]) == ("facebook", "text", None)
    assert body["brief_issues"] == []


async def test_an_instagram_text_draft_is_refused(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders
) -> None:
    response = await _post_draft(client, auth, world, channel="instagram")

    assert response.status_code == 422, response.text
    assert "post_format 'text' is not offered on 'instagram'" in response.text


async def test_a_text_draft_with_part_of_a_link_reports_the_missing_fields(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders
) -> None:
    response = await _post_draft(
        client, auth, world, destination_url="https://example.org/studies/bp"
    )

    assert response.status_code == 201, response.text
    assert response.json()["brief_issues"] == [
        {"field": "headline", "code": "REQUIRED_WITH_LINK"},
        {"field": "call_to_action", "code": "REQUIRED_WITH_LINK"},
    ]


async def test_image_generation_is_refused_for_a_text_draft(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders, sessions: Sessions
) -> None:
    creative_id = await _creative(client, auth, world.a, sessions, post_format="text")

    response = await _post_job(client, auth, world, creative_id)

    assert response.status_code == 409, response.text
    assert response.json()["code"] == "GENERATION_NOT_ELIGIBLE"
    assert response.json()["details"] == {"reason": "FORMAT_NOT_ALLOWED"}


async def test_attaching_media_to_a_text_draft_is_refused(
    client: httpx.AsyncClient, world: World, auth: AuthHeaders
) -> None:
    creative = (await _post_draft(client, auth, world)).json()

    response = await attach(client, auth, world.a.tenant_id, creative["id"], uuid4())

    assert response.status_code == 409, response.text
    assert response.json()["code"] == "MEDIA_ATTACH_NOT_SUPPORTED"
    assert response.json()["details"] == {"channel": "facebook", "post_format": "text"}


async def test_a_text_draft_without_a_caption_is_not_approvable_nor_queued(
    client: httpx.AsyncClient, connection: AsyncConnection, world: World, auth: AuthHeaders
) -> None:
    creative = await _validated_text_post(client, auth, connection, world, caption=None)

    view = await get_manifest(client, auth, world.a.tenant_id, creative["id"])
    page = await _queue(client, auth, world)

    assert view["approvable"] is False
    assert [blocker["code"] for blocker in view["blockers"]] == ["CAPTION_MISSING"]
    assert creative["id"] not in {item["creative_id"] for item in page["items"]}


async def test_a_text_draft_with_brief_and_caption_runs_is_approved_without_an_image(
    client: httpx.AsyncClient, connection: AsyncConnection, world: World, auth: AuthHeaders
) -> None:
    creative = await _validated_text_post(client, auth, connection, world, caption=CAPTION)

    page = await _queue(client, auth, world)
    view = await get_manifest(client, auth, world.a.tenant_id, creative["id"])
    decided = await client.post(
        f"{API}/approvals",
        headers=auth("reviewer-a", world.a.tenant_id, **{"Idempotency-Key": uuid4().hex}),
        json={
            "creative_id": creative["id"],
            "creative_version": 1,
            "channel_account_id": view["manifest"]["placement"]["channel_account_id"],
            "manifest_sha256": view["manifest_sha256"],
            "decision": "APPROVE",
            "expected_sequence": view["latest_sequence"],
            "reason": "Caption matches the approved study facts.",
        },
    )

    entry = next(item for item in page["items"] if item["creative_id"] == creative["id"])
    assert (entry["state"], entry["channel_label"]) == ("PENDING", "Facebook · Text post")
    assert (view["approvable"], view["blockers"]) == (True, [])
    manifest = view["manifest"]
    assert [run["input_kind"] for run in manifest["validation_runs"]] == ["brief", "text"]
    assert manifest["asset"] is None
    assert manifest["placement"]["post_format"] == "text"
    assert decided.status_code == 201, decided.text
