# POST /publications/search: the Publications page's list, tab counts and calendar marks, in the
# shape the web app's zod schemas read (web PR #17, workspace.ts). Publications are inserted as
# rows in the states under test; nothing here schedules or sends anything.

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Final
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncConnection

from app.models import Creative, CreativeVersion, Publication, Study, StudySnapshot
from app.models.channel_accounts import AccountChannel
from app.models.enums import Channel, Language, PostFormat, RecruitmentStatus
from app.models.publications import PublicationState
from app.schemas.channel_capabilities import ContentType
from app.schemas.publication_search import PublicationView
from app.services.publication_search import DISPLAY_STATE, VIEW_STATES, like_pattern
from scripts.export_openapi import CONTRACT_PATH
from scripts.seed_demo import SYNTHETIC_FACTS
from tests.conftest import AuthHeaders, Sessions, World, owner_session
from tests.publication_world import MANIFEST, PUBLICATIONS, FakeGuard, FakeMedia, FakeMeta, Scene
from tests.social_world import Api, add_account

SEARCH: Final = f"{PUBLICATIONS}/search"
EXAMPLES: Final = Path(__file__).resolve().parents[1] / "contracts" / "examples"
BASE: Final = {"sort": "created_at", "direction": "asc", "page": 1, "page_size": 10}
CREATED: Final = datetime(2026, 11, 20, 9, 0, tzinfo=UTC)

# The web app's zod schemas (workspace.ts), restated: every answer must parse under them.
UI_STATES: Final = {
    "SCHEDULED",
    "QUEUED",
    "PROCESSING",
    "PUBLISHED",
    "PARTIAL",
    "FAILED",
    "BLOCKED",
    "CANCELLED",
    "UNKNOWN",
    "MANUAL",
}
UI_CHANNELS: Final = {
    "facebook",
    "instagram",
    "threads",
    "tiktok",
    "linkedin",
    "youtube",
    "pinterest",
    "snapchat",
}
WALL_TIME: Final = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(:\d{2})?")
ISO_OFFSET: Final = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(:\d{2}(\.\d+)?)?(Z|[+-]\d{2}:\d{2})")
DAY: Final = re.compile(r"\d{4}-\d{2}-\d{2}")
ITEM_KEYS: Final = {
    "publication_id",
    "creative_id",
    "creative_version",
    "study_title",
    "caption",
    "publish_at",
    "timezone",
    "state",
    "state_reason",
    "created_by",
    "created_at",
    "channels",
}
CHANNEL_KEYS: Final = {
    "account_id",
    "channel",
    "account_name",
    "format",
    "state",
    "permalink",
    "error",
}


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _nullable_str(value: object) -> bool:
    return value is None or isinstance(value, str)


def assert_ui_page(page: Mapping[str, Any]) -> None:
    """PublicationPageSchema: required keys, types, enum values, formats and nullability."""
    assert {"items", "total", "page", "page_size", "counts", "by_day"} <= page.keys()
    assert _is_int(page["total"])
    assert page["total"] >= 0
    assert _is_int(page["page"])
    assert page["page"] > 0
    assert _is_int(page["page_size"])
    assert page["page_size"] > 0
    assert set(page["counts"]) <= {view.value for view in PublicationView}
    assert all(_is_int(n) and n >= 0 for n in page["counts"].values())
    assert all(DAY.fullmatch(day) for day in page["by_day"])
    assert all(_is_int(n) and n >= 0 for n in page["by_day"].values())
    for item in page["items"]:
        assert item.keys() >= ITEM_KEYS
        for key in ("publication_id", "creative_id", "study_title", "caption", "timezone"):
            assert isinstance(item[key], str), key
        assert isinstance(item["created_by"], str)
        assert _is_int(item["creative_version"])
        assert item["publish_at"] is None or WALL_TIME.fullmatch(item["publish_at"])
        assert item["state"] in UI_STATES
        assert _nullable_str(item["state_reason"])
        assert ISO_OFFSET.fullmatch(item["created_at"]), item["created_at"]
        assert isinstance(item["channels"], list)
        for target in item["channels"]:
            assert target.keys() >= CHANNEL_KEYS
            assert isinstance(target["account_id"], str)
            assert isinstance(target["account_name"], str)
            assert isinstance(target["format"], str)
            assert target["channel"] in UI_CHANNELS
            assert target["state"] in UI_STATES
            assert _nullable_str(target["permalink"])
            assert _nullable_str(target["error"])


@dataclass
class Catalog:
    """Tenant A's publications, by name. publisher-a sees Brand North: the Pages (a_fb, a_fb2)
    and the Instagram account (a_ig); not the hidden study's creative nor Brand South."""

    scene: Scene
    ids: dict[str, str]
    hidden_account: UUID

    def name_of(self, publication_id: str) -> str:
        return next(name for name, value in self.ids.items() if value == publication_id)

    async def search(
        self,
        body: Mapping[str, object] | None = None,
        *,
        sub: str = "publisher-a",
        **fields: object,
    ) -> httpx.Response:
        # BASE, changed by body, then by fields.
        return await self.scene.client.post(
            SEARCH, headers=self.scene.headers(sub), json={**BASE, **(body or {}), **fields}
        )

    async def names(
        self,
        body: Mapping[str, object] | None = None,
        *,
        sub: str = "publisher-a",
        **fields: object,
    ) -> list[str]:
        response = await self.search(body, sub=sub, **fields)
        assert response.status_code == 200, response.text
        assert_ui_page(response.json())
        return [self.name_of(item["publication_id"]) for item in response.json()["items"]]


async def _study(connection: AsyncConnection, tenant: UUID, title: str) -> tuple[UUID, UUID]:
    # A study nobody is a member of, with an approved snapshot for creative versions to pin.
    study_id, snapshot_id = uuid4(), uuid4()
    async with owner_session(connection, tenant) as db:
        db.add(Study(id=study_id, tenant_id=tenant, title=title))
        await db.flush()
        db.add(
            StudySnapshot(
                id=snapshot_id,
                tenant_id=tenant,
                study_id=study_id,
                version=1,
                title=title,
                recruitment_status=RecruitmentStatus.RECRUITING,
                language=Language.EN,
                facts=SYNTHETIC_FACTS,
                source_ref="synthetic:test-fixture",
                approved_by="synthetic-fixture",
                approved_at=datetime(2026, 11, 1, tzinfo=UTC),
                is_synthetic=True,
            )
        )
    return study_id, snapshot_id


async def _creative(
    connection: AsyncConnection, tenant: UUID, study: UUID, snapshot: UUID, caption: str | None
) -> UUID:
    creative_id = uuid4()
    async with owner_session(connection, tenant) as db:
        db.add(
            Creative(
                id=creative_id,
                tenant_id=tenant,
                study_id=study,
                original_prompt="Invite adults to learn about the study.",
                current_version=1,
                created_by="creator-a",
            )
        )
        await db.flush()
        db.add(
            CreativeVersion(
                tenant_id=tenant,
                creative_id=creative_id,
                version=1,
                prompt="Invite adults to learn about the study.",
                caption=caption,
                study_snapshot_id=snapshot,
                language=Language.EN,
                channel=Channel.FACEBOOK,
                post_format=PostFormat.FEED_IMAGE,
                created_by="creator-a",
            )
        )
    return creative_id


@dataclass(frozen=True, slots=True)
class Row:
    creative: UUID
    account: UUID
    state: PublicationState
    local: str | None  # wall time "YYYY-MM-DDTHH:MM", None for publish-now
    zone: str | None = None
    channel: AccountChannel = AccountChannel.FACEBOOK
    code: str | None = None
    message: str | None = None
    permalink: str | None = None
    asset: UUID | None = None


async def _insert(scene: Scene, minute: int, row: Row) -> str:
    approval = await scene.approve(row.creative, 1, row.asset)
    local = None if row.local is None else datetime.fromisoformat(row.local)
    publication_id = uuid4()
    created_at = CREATED + timedelta(minutes=minute)

    async def add(db: Any) -> None:
        db.add(
            Publication(
                id=publication_id,
                tenant_id=scene.tenant,
                creative_id=row.creative,
                creative_version=1,
                approval_id=approval,
                approval_manifest_hash=MANIFEST,
                channel_account_id=row.account,
                channel=row.channel,
                content_type=ContentType.TEXT if row.asset is None else ContentType.IMAGE,
                asset_id=row.asset,
                state=row.state,
                state_code=row.code,
                state_message=row.message,
                publish_now=local is None,
                scheduled_local_time=local,
                timezone=row.zone,
                dispatch_at=created_at,
                capability_version="test",
                dispatch_authorization={},
                permalink_url=row.permalink,
                correlation_id="search-test",
                created_by="publisher-a",
                created_at=created_at,
                updated_at=created_at,
            )
        )

    await scene.owner(add)
    return str(publication_id)


@pytest.fixture
async def catalog(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    connection: AsyncConnection,
    world: World,
    sessions: Sessions,
) -> Catalog:
    scene = Scene(client, auth, connection, world, sessions, FakeGuard(), FakeMeta(), FakeMedia())
    await scene.build()
    assert scene.social is not None
    tenant, social = scene.tenant, scene.social
    hidden_account = await add_account(connection, tenant, name="Synthetic Clinic East")
    await Api(client, auth, tenant).team("Brand South", [hidden_account], ["publisher-a2"], "view")
    # Versions pin study A's snapshot whatever the study: only the tenant is checked by the FK.
    snapshot = world.a.snapshot_id
    hidden_study, hidden_snapshot = await _study(connection, tenant, "[SYNTHETIC] Hidden study")
    open_study = world.a.study_id
    bp = await _creative(
        connection,
        tenant,
        open_study,
        snapshot,
        "Adults with high blood pressure may join a study.",
    )
    sleep = await _creative(
        connection, tenant, open_study, snapshot, "Sleep study: 50% of spots left_now."
    )
    closed = await _creative(connection, tenant, world.a.closed_study_id, snapshot, None)
    hidden = await _creative(connection, tenant, hidden_study, hidden_snapshot, "Hidden caption")
    image = await scene.add_upload()
    rows = {
        "scheduled_ny": Row(
            bp, social.a_fb, PublicationState.SCHEDULED, "2026-12-10T09:30", "America/New_York"
        ),
        "queued_now": Row(bp, social.a_fb2, PublicationState.QUEUED, None),
        "validating_ig": Row(
            bp,
            social.a_ig,
            PublicationState.VALIDATING,
            "2026-12-10T15:00",
            "UTC",
            channel=AccountChannel.INSTAGRAM,
        ),
        "failed_london": Row(
            sleep,
            social.a_fb,
            PublicationState.FAILED,
            "2026-12-11T08:00",
            "Europe/London",
            code="META_REJECTED",
            message="Meta rejected the post: the text is too long.",
        ),
        "published": Row(
            sleep,
            social.a_fb2,
            PublicationState.PUBLISHED,
            "2026-12-01T10:00",
            "UTC",
            permalink="https://www.facebook.com/1234_5678",
            asset=image,
        ),
        "cancelled_kolkata": Row(
            closed,
            social.a_fb,
            PublicationState.CANCELLED,
            "2026-12-12T18:00",
            "Asia/Kolkata",
        ),
        "unknown_now": Row(
            closed,
            social.a_fb2,
            PublicationState.UNKNOWN,
            None,
            code="SUBMIT_TIMEOUT",
            message="Meta did not answer; the post may be live.",
        ),
        "submitting": Row(
            sleep, social.a_ig, PublicationState.SUBMITTING, None, channel=AccountChannel.INSTAGRAM
        ),
        # Not visible to publisher-a: a study they are not in, an account outside their groups.
        "hidden_study": Row(
            hidden, social.a_fb, PublicationState.SCHEDULED, "2026-12-10T10:00", "UTC"
        ),
        "hidden_account": Row(
            bp, hidden_account, PublicationState.SCHEDULED, "2026-12-10T11:00", "UTC"
        ),
    }
    ids = {
        name: await _insert(scene, minute, row) for minute, (name, row) in enumerate(rows.items())
    }
    return Catalog(scene, ids, hidden_account)


VISIBLE: Final = [
    "scheduled_ny",
    "queued_now",
    "validating_ig",
    "failed_london",
    "published",
    "cancelled_kolkata",
    "unknown_now",
    "submitting",
]


def test_every_backend_state_is_shown_and_sits_in_exactly_one_view() -> None:
    assert set(DISPLAY_STATE) == set(PublicationState)
    for state in PublicationState:
        assert sum(state in states for states in VIEW_STATES.values()) == 1, state
    assert {shown.value for shown in DISPLAY_STATE.values()} <= UI_STATES - {"PARTIAL", "MANUAL"}


def test_like_pattern_takes_wildcards_literally() -> None:
    assert like_pattern("50%_a\\b") == "%50\\%\\_a\\\\b%"


async def test_lists_only_what_the_caller_can_see_with_counts_and_days(catalog: Catalog) -> None:
    response = await catalog.search()

    assert response.status_code == 200, response.text
    page = response.json()
    assert_ui_page(page)
    assert [catalog.name_of(item["publication_id"]) for item in page["items"]] == VISIBLE
    assert page["total"] == 8
    assert page["counts"] == {"upcoming": 4, "attention": 2, "history": 2}
    # Publish-now posts have no wall time, so no day; days are the wall time's own date.
    assert page["by_day"] == {
        "2026-12-01": 1,
        "2026-12-10": 2,
        "2026-12-11": 1,
        "2026-12-12": 1,
    }


async def test_maps_one_publication_to_the_ui_shape(catalog: Catalog) -> None:
    items = {
        catalog.name_of(item["publication_id"]): item
        for item in (await catalog.search()).json()["items"]
    }
    assert catalog.scene.social is not None

    scheduled = items["scheduled_ny"]
    assert scheduled["publish_at"] == "2026-12-10T09:30:00"
    assert scheduled["timezone"] == "America/New_York"
    assert scheduled["state"] == "SCHEDULED"
    assert scheduled["state_reason"] is None
    assert scheduled["study_title"] == "[SYNTHETIC] Open study"
    assert scheduled["caption"] == "Adults with high blood pressure may join a study."
    assert scheduled["created_at"] == "2026-11-20T09:00:00Z"
    assert scheduled["channels"] == [
        {
            "account_id": str(catalog.scene.social.a_fb),
            "channel": "facebook",
            "account_name": "Synthetic Clinic North",
            "format": "Text post",
            "state": "SCHEDULED",
            "permalink": None,
            "error": None,
        }
    ]
    queued = items["queued_now"]
    assert (queued["publish_at"], queued["timezone"], queued["state"]) == (None, "UTC", "QUEUED")
    failed = items["failed_london"]
    assert failed["state_reason"] == "Meta rejected the post: the text is too long."
    assert failed["channels"][0]["error"] == failed["state_reason"]
    published = items["published"]
    assert published["channels"][0]["permalink"] == "https://www.facebook.com/1234_5678"
    assert published["channels"][0]["format"] == "Feed image"
    assert published["channels"][0]["error"] is None
    # Backend VALIDATING and SUBMITTING are "sending" in the UI.
    assert items["validating_ig"]["state"] == "PROCESSING"
    assert items["validating_ig"]["state_reason"] == "Running the last checks before sending."
    assert items["validating_ig"]["channels"][0]["channel"] == "instagram"
    assert items["submitting"]["channels"][0]["state"] == "PROCESSING"
    assert items["cancelled_kolkata"]["caption"] == ""
    assert items["cancelled_kolkata"]["study_title"] == "[SYNTHETIC] Closed study"


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ({"view": "upcoming"}, ["scheduled_ny", "queued_now", "validating_ig", "submitting"]),
        ({"view": "attention"}, ["failed_london", "unknown_now"]),
        ({"view": "history"}, ["published", "cancelled_kolkata"]),
        ({"state": ["PROCESSING"]}, ["validating_ig", "submitting"]),
        ({"state": ["FAILED", "UNKNOWN"]}, ["failed_london", "unknown_now"]),
        ({"state": ["PARTIAL", "MANUAL"]}, []),
        ({"state": []}, VISIBLE),
        ({"channel": ["instagram"]}, ["validating_ig", "submitting"]),
        ({"channel": ["tiktok"]}, []),
        (
            {"publish_from": "2026-12-10", "publish_to": "2026-12-10"},
            ["scheduled_ny", "validating_ig"],
        ),
        ({"publish_from": "2026-12-11"}, ["failed_london", "cancelled_kolkata"]),
        ({"publish_to": "2026-12-01"}, ["published"]),
        ({"q": "clinic south"}, ["queued_now", "published", "unknown_now"]),
        ({"q": "HIGH BLOOD"}, ["scheduled_ny", "queued_now", "validating_ig"]),
        ({"q": "closed study"}, ["cancelled_kolkata", "unknown_now"]),
        ({"q": "50%"}, ["failed_london", "published", "submitting"]),
        # Wildcards are literal: "5%" would otherwise match any id with a 5, "c_n" "Clinic North".
        ({"q": "5%"}, []),
        ({"q": "c_n"}, []),
        ({"q": "left_now"}, ["failed_london", "published", "submitting"]),
        ({"q": "   "}, VISIBLE),
        (
            {"view": "upcoming", "channel": ["facebook"], "q": "blood"},
            ["scheduled_ny", "queued_now"],
        ),
    ],
)
async def test_filters(catalog: Catalog, body: dict[str, object], expected: list[str]) -> None:
    assert await catalog.names(body) == expected


async def test_search_by_publication_or_creative_id(catalog: Catalog) -> None:
    publication_id = catalog.ids["failed_london"]

    assert await catalog.names(q=publication_id.upper()) == ["failed_london"]
    assert await catalog.names(q=publication_id[:13]) == ["failed_london"]


async def test_counts_ignore_the_view_and_total_follows_it(catalog: Catalog) -> None:
    page = (await catalog.search(view="attention", channel=["facebook"])).json()

    assert page["total"] == 2
    assert page["counts"] == {"upcoming": 2, "attention": 2, "history": 2}
    assert page["by_day"] == {"2026-12-01": 1, "2026-12-10": 1, "2026-12-11": 1, "2026-12-12": 1}


@pytest.mark.parametrize(
    ("sort", "direction", "expected"),
    [
        ("created_at", "desc", list(reversed(VISIBLE))),
        # The instant it goes out: publish-now posts at their queue time (20 Nov), then 12-01
        # 10:00Z, 12-10 14:30Z (09:30 New York), 15:00Z, 12-11 08:00Z (London), 12-12 12:30Z
        # (18:00 Kolkata).
        (
            "publish_at",
            "asc",
            [
                "queued_now",
                "unknown_now",
                "submitting",
                "published",
                "scheduled_ny",
                "validating_ig",
                "failed_london",
                "cancelled_kolkata",
            ],
        ),
    ],
)
async def test_sorting(catalog: Catalog, sort: str, direction: str, expected: list[str]) -> None:
    assert await catalog.names(sort=sort, direction=direction) == expected


async def test_sort_by_creative_breaks_ties_by_id(catalog: Catalog) -> None:
    items = (await catalog.search(sort="creative_id", direction="asc")).json()["items"]

    keys = [(item["creative_id"], item["publication_id"]) for item in items]
    assert keys == sorted(keys)


async def test_paging_and_a_page_past_the_end(catalog: Catalog) -> None:
    first = (await catalog.search(page_size=10, page=1, sort="created_at")).json()
    second = await catalog.names(page_size=10, page=2)
    past = (await catalog.search(page=9, view="attention")).json()

    assert first["page"] == 1
    assert len(first["items"]) == 8
    assert second == VISIBLE  # only one page: page 2 answers page 1
    assert past["page"] == 1
    assert [catalog.name_of(i["publication_id"]) for i in past["items"]] == [
        "failed_london",
        "unknown_now",
    ]


async def test_pages_never_repeat_or_skip(
    catalog: Catalog, connection: AsyncConnection, world: World
) -> None:
    # Eleven more queued posts on new creatives: 19 visible, two pages of 10.
    assert catalog.scene.social is not None
    for minute in range(11):
        creative = await _creative(
            connection, world.a.tenant_id, world.a.study_id, world.a.snapshot_id, "Extra post"
        )
        catalog.ids[f"extra_{minute}"] = await _insert(
            catalog.scene,
            100 + minute,
            Row(creative, catalog.scene.social.a_fb, PublicationState.QUEUED, None),
        )

    pages = [(await catalog.search(page=n, sort="publish_at")).json() for n in (1, 2)]

    seen = [item["publication_id"] for page in pages for item in page["items"]]
    assert [page["total"] for page in pages] == [19, 19]
    assert [len(page["items"]) for page in pages] == [10, 9]
    assert len(set(seen)) == 19


async def test_visibility_follows_get_publications(
    catalog: Catalog, auth: AuthHeaders, world: World
) -> None:
    client = catalog.scene.client
    # publisher-a2's group sees only Brand South; the Instagram account is in Brand North with
    # the Facebook Pages (NRC-15 publishes to it), so only publisher-a's group sees it.
    other_group = await catalog.names(sub="publisher-a2")
    # creator-a may read but is in no access group.
    creator = await catalog.names(sub="creator-a")
    listed = await client.get(PUBLICATIONS, headers=catalog.scene.headers("publisher-a2"))
    other_tenant = await client.post(
        SEARCH, headers=auth("publisher-b", world.b.tenant_id), json=BASE
    )
    no_token = await client.post(SEARCH, json=BASE, headers={"X-Tenant-Id": str(world.a.tenant_id)})

    assert other_group == ["hidden_account"]
    assert {catalog.name_of(str(p["publication_id"])) for p in listed.json()["items"]} == set(
        other_group
    )
    assert creator == []
    assert other_tenant.status_code == 200
    assert other_tenant.json()["items"] == []
    assert other_tenant.json()["counts"] == {"upcoming": 0, "attention": 0, "history": 0}
    assert no_token.status_code == 401


async def test_needs_no_idempotency_key_and_writes_nothing(catalog: Catalog) -> None:
    before = await catalog.scene.client.get(PUBLICATIONS, headers=catalog.scene.headers())

    first = await catalog.search()
    again = await catalog.search()

    after = await catalog.scene.client.get(PUBLICATIONS, headers=catalog.scene.headers())
    assert first.status_code == again.status_code == 200
    assert first.json() == again.json()
    assert "idempotent-replayed" not in first.headers
    assert before.json() == after.json()


@pytest.mark.parametrize(
    "change",
    [
        {"page_size": 25},
        {"page_size": 100},
        {"page": 0},
        {"sort": "state"},
        {"direction": "up"},
        {"view": "calendar"},
        {"state": ["VALIDATING"]},
        {"channel": ["myspace"]},
        {"publish_from": "2026-12-1"},
        {"publish_from": "10/12/2026"},
        {"publish_from": 1765324800},
        {"publish_from": "2026-02-30"},
        {"publish_from": "2026-12-11", "publish_to": "2026-12-10"},
        {"q": "x" * 201},
        {"unknown": True},
        {"sort": None},
    ],
)
async def test_rejects_bad_requests(catalog: Catalog, change: dict[str, object]) -> None:
    response = await catalog.search(change)

    assert response.status_code == 422, response.text


async def test_missing_sort_or_page_is_rejected(catalog: Catalog) -> None:
    response = await catalog.scene.client.post(
        SEARCH, headers=catalog.scene.headers(), json={"page": 1, "page_size": 10}
    )

    assert response.status_code == 422


def _example_pages() -> list[tuple[str, dict[str, Any]]]:
    examples = json.loads((EXAMPLES / "publications_search.json").read_text(encoding="utf-8"))
    return [(name, value["body"]) for name, value in examples.items() if not name.startswith("_")]


@pytest.mark.parametrize(("name", "body"), _example_pages())
def test_examples_satisfy_the_ui_schema(name: str, body: dict[str, Any]) -> None:
    assert_ui_page(body)


def test_contract_asks_no_idempotency_key() -> None:
    contract = json.loads(CONTRACT_PATH.read_text(encoding="utf-8"))
    operation = contract["paths"]["/v1/marketing/publications/search"]["post"]

    assert [p["name"] for p in operation.get("parameters", [])] == ["X-Tenant-Id"]
