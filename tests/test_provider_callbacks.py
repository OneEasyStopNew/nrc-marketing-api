# Meta and Threads deauthorize and data deletion callbacks (NRC-13). The signed requests are
# built here with fake app secrets; nothing calls Meta. Ids, names and tokens are synthetic.

import base64
import hashlib
import hmac
import json
import logging
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime, timedelta
from typing import Any, Final
from uuid import UUID, uuid4

import httpx
import pytest
from pydantic import HttpUrl, SecretStr
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession

from app.api.routes.channel_accounts import get_meta_config, get_meta_graph
from app.api.routes.provider_callbacks import _MAX_BODY_BYTES, FORM
from app.core.config import Settings, get_settings
from app.core.errors import InvalidSignedRequestError
from app.db.session import bind_tenant
from app.models import (
    ChannelAccount,
    Membership,
    MetaConnectSession,
    SocialAccessEvent,
    SocialSet,
    SocialSetAdAccount,
    ThreadsConnectSession,
)
from app.models.channel_accounts import AccountChannel, AccountState, ConnectStatus
from app.models.data_deletion import DeletionProvider
from app.schemas.social_access import DispatchAuthorization
from app.services import channel_capabilities
from app.services.channel_accounts import require_config
from app.services.dispatch_gate import check_dispatch
from app.services.provider_callbacks import parse_signed_request, user_ref
from tests import conftest
from tests.conftest import AuthHeaders, Sessions, World, app_session, owner_session
from tests.meta_world import FakeGraph, _config, _connect
from tests.social_world import API, Api, seed_social_world

META_SECRET: Final = "meta-app-secret-for-tests-only"  # noqa: S105 (fake)
WRONG_SECRET: Final = "not-the-app-secret"  # noqa: S105 (fake)
THREADS_SECRET: Final = "threads-app-secret-for-tests-only"  # noqa: S105 (fake)
PUBLIC_BASE: Final = "https://api.example.org/stg"
FAKE_TOKEN: Final = "enc:placeholder-not-a-token"  # noqa: S105 (fake, never decrypted)
# Synthetic app-scoped user ids: the person under test, someone else, and a Threads user.
USER: Final = "10229000000000001"
OTHER_USER: Final = "10229000000000002"
THREADS_USER: Final = "26000000000000001"
OTHER_THREADS_USER: Final = "26000000000000002"
META = "/webhooks/meta"
THREADS = "/webhooks/threads"


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def sign(payload: object, secret: str = META_SECRET) -> str:
    # Meta's format: base64url(HMAC-SHA256(secret, encoded payload)) "." encoded payload.
    encoded = _b64(json.dumps(payload).encode())
    mac = hmac.new(secret.encode(), encoded.encode(), hashlib.sha256).digest()
    return f"{_b64(mac)}.{encoded}"


def payload(user_id: object = USER, **overrides: object) -> dict[str, Any]:
    now = int(datetime.now(UTC).timestamp())
    return {
        "algorithm": "HMAC-SHA256",
        "expires": now + 3600,
        "issued_at": now,
        "user_id": user_id,
        **overrides,
    }


@pytest.fixture
def settings() -> list[Settings]:
    # A box, so a test can unset a secret after the client is built.
    return [
        get_settings().model_copy(
            update={
                "meta_app_secret": SecretStr(META_SECRET),
                "threads_app_secret": SecretStr(THREADS_SECRET),
                "public_api_base_url": HttpUrl(PUBLIC_BASE),
            }
        )
    ]


@pytest.fixture
def meta_graph() -> FakeGraph:
    return FakeGraph()


@pytest.fixture
def app_overrides(
    settings: list[Settings], meta_graph: FakeGraph
) -> dict[Callable[..., object], Callable[..., object]]:
    return {
        get_settings: lambda: settings[0],
        get_meta_graph: lambda: meta_graph,
        get_meta_config: lambda: require_config(_config()),
    }


def _capability_version(channel: AccountChannel) -> str:
    record = channel_capabilities.capability_record(channel.value)
    assert record is not None
    return record.version


async def _add_account(
    connection: AsyncConnection,
    tenant_id: UUID,
    channel: AccountChannel,
    *,
    provider_user_id: str | None,
    provider_account_id: str | None = None,
    name: str = "Synthetic Clinic",
    handle: str | None = None,
) -> UUID:
    account_id = uuid4()
    provider_id = provider_account_id or str(uuid4().int)[:15]
    async with owner_session(connection, tenant_id) as db:
        db.add(
            ChannelAccount(
                id=account_id,
                tenant_id=tenant_id,
                channel=channel,
                provider_account_id=provider_id,
                page_id=provider_id,
                provider_user_id=provider_user_id,
                name=name,
                handle=handle,
                state=AccountState.CONNECTED,
                token_encrypted=FAKE_TOKEN,
                capability_version=_capability_version(channel),
                connected_by="admin-a",
                connected_at=datetime(2026, 12, 1, tzinfo=UTC),
            )
        )
    return account_id


async def _add_meta_session(
    connection: AsyncConnection, tenant_id: UUID, meta_user_id: str
) -> UUID:
    session_id = uuid4()
    async with owner_session(connection, tenant_id) as db:
        db.add(
            MetaConnectSession(
                id=session_id,
                tenant_id=tenant_id,
                state_hash=uuid4().hex + uuid4().hex,
                initiated_by="admin-a",
                return_path="/accounts",
                status=ConnectStatus.AWAITING_SELECTION,
                meta_user_id=meta_user_id,
                user_token_encrypted=FAKE_TOKEN,
                granted_scopes=["pages_show_list"],
                candidates=[{"channel": "facebook", "provider_account_id": "1001", "name": "X"}],
                expires_at=datetime.now(UTC) + timedelta(minutes=10),
            )
        )
    return session_id


async def _add_threads_session(
    connection: AsyncConnection, tenant_id: UUID, threads_user_id: str
) -> UUID:
    session_id = uuid4()
    async with owner_session(connection, tenant_id) as db:
        db.add(
            ThreadsConnectSession(
                id=session_id,
                tenant_id=tenant_id,
                state_hash=uuid4().hex + uuid4().hex,
                initiated_by="admin-a",
                return_path="/accounts",
                status=ConnectStatus.AWAITING_SELECTION,
                threads_user_id=threads_user_id,
                username="synthetic.person",
                profile_name="Synthetic Person",
                granted_scopes=["threads_basic"],
                user_token_encrypted=FAKE_TOKEN,
                token_expires_at=datetime.now(UTC) + timedelta(days=30),
                expires_at=datetime.now(UTC) + timedelta(minutes=10),
            )
        )
    return session_id


async def _add_ad_account(connection: AsyncConnection, tenant_id: UUID, meta_user_id: str) -> UUID:
    set_id, row_id = uuid4(), uuid4()
    async with owner_session(connection, tenant_id) as db:
        db.add(
            SocialSet(
                id=set_id,
                tenant_id=tenant_id,
                name="Synthetic Ads Set",
                name_key="synthetic ads set",
                created_by="admin-a",
            )
        )
        await db.flush()
        db.add(
            SocialSetAdAccount(
                id=row_id,
                tenant_id=tenant_id,
                social_set_id=set_id,
                ad_account_id="900000000000001",
                name="Synthetic NRC Sandbox",
                currency="USD",
                timezone_name="America/New_York",
                account_status=1,
                disable_reason=0,
                amount_spent=0,
                state=AccountState.CONNECTED,
                token_encrypted=FAKE_TOKEN,
                meta_user_id=meta_user_id,
                connected_by="admin-a",
                connected_at=datetime(2026, 12, 1, tzinfo=UTC),
            )
        )
    return row_id


async def _rows(connection: AsyncConnection, tenant_id: UUID, model: Any, *ids: UUID) -> list[Any]:
    # Read back as the owner, in the order asked. model is one of the id-keyed models above.
    async with owner_session(connection, tenant_id) as db:
        rows = await db.scalars(select(model).where(model.id.in_(ids)))
        found = {row.id: row for row in rows}
    return [found[i] for i in ids]


async def _events(connection: AsyncConnection, tenant_id: UUID) -> list[SocialAccessEvent]:
    async with app_session(connection) as db:
        await bind_tenant(db, tenant_id)
        return list(
            await db.scalars(select(SocialAccessEvent).order_by(SocialAccessEvent.occurred_at))
        )


async def _post(client: httpx.AsyncClient, path: str, signed: str) -> httpx.Response:
    return await client.post(path, data={"signed_request": signed})


# ---- The signed request


def test_a_valid_signed_request_names_the_user() -> None:
    now = datetime.now(UTC)
    signed = parse_signed_request(sign(payload()), SecretStr(META_SECRET), now=now)

    assert signed.user_id == USER


def test_a_numeric_user_id_is_accepted() -> None:
    signed = parse_signed_request(
        sign(payload(user_id=int(USER))),
        SecretStr(META_SECRET),
        now=datetime.now(UTC),
    )

    assert signed.user_id == USER


def _tampered() -> str:
    sig, _, _ = sign(payload()).partition(".")
    return f"{sig}.{_b64(json.dumps(payload(user_id=OTHER_USER)).encode())}"


def _duplicate_user() -> str:
    issued = int(datetime.now(UTC).timestamp())
    body = f'{{"algorithm": "HMAC-SHA256", "user_id": "1", "user_id": "2", "issued_at": {issued}}}'
    encoded = _b64(body.encode())
    mac = hmac.new(META_SECRET.encode(), encoded.encode(), hashlib.sha256).digest()
    return f"{_b64(mac)}.{encoded}"


@pytest.mark.parametrize(
    "raw",
    [
        pytest.param(None, id="missing"),
        pytest.param("", id="empty"),
        pytest.param("no-dot-at-all", id="no-dot"),
        pytest.param("abc.d*f", id="not-base64url"),
        pytest.param("a.b.c", id="three-parts"),
        pytest.param(sign(payload(), secret=WRONG_SECRET), id="wrong-secret"),
        pytest.param(sign(payload(), secret=THREADS_SECRET), id="threads-secret-for-meta"),
        pytest.param(_tampered(), id="tampered-payload"),
        pytest.param(sign(payload(algorithm="HMAC-SHA1")), id="wrong-algorithm"),
        pytest.param(sign(payload(algorithm="none")), id="algorithm-none"),
        pytest.param(sign({"user_id": USER, "issued_at": 1}), id="no-algorithm"),
        pytest.param(sign(payload(issued_at=1_700_000_000)), id="expired"),
        pytest.param(
            sign(payload(issued_at=int(datetime.now(UTC).timestamp()) + 3600)), id="future"
        ),
        pytest.param(sign(payload(user_id="12; DROP")), id="non-numeric-user"),
        pytest.param(sign(payload(user_id=True)), id="boolean-user"),
        pytest.param(sign(payload(issued_at="now")), id="text-issued-at"),
        pytest.param(sign(["not", "an", "object"]), id="not-an-object"),
        pytest.param(_duplicate_user(), id="duplicate-key"),
        pytest.param("x" * 9000, id="too-long"),
    ],
)
def test_bad_signed_requests_are_refused(raw: str | None) -> None:
    with pytest.raises(InvalidSignedRequestError, match="not valid"):
        parse_signed_request(raw, SecretStr(META_SECRET), now=datetime.now(UTC))


# ---- Deauthorize


@pytest.fixture
async def people(connection: AsyncConnection, world: World) -> dict[str, UUID]:
    # USER connected a Page and an Instagram account in tenant A and a Page in tenant B;
    # OTHER_USER connected another Page in A. THREADS_USER's Threads account is in A and B.
    a, b = world.a.tenant_id, world.b.tenant_id
    return {
        "a_fb": await _add_account(connection, a, AccountChannel.FACEBOOK, provider_user_id=USER),
        "a_ig": await _add_account(
            connection,
            a,
            AccountChannel.INSTAGRAM,
            provider_user_id=USER,
            name="Synthetic IG",
            handle="synthetic.ig",
        ),
        "a_other": await _add_account(
            connection, a, AccountChannel.FACEBOOK, provider_user_id=OTHER_USER
        ),
        "b_fb": await _add_account(connection, b, AccountChannel.FACEBOOK, provider_user_id=USER),
        "a_threads": await _add_account(
            connection,
            a,
            AccountChannel.THREADS,
            provider_user_id=THREADS_USER,
            provider_account_id=THREADS_USER,
            name="Synthetic Person",
            handle="synthetic.person",
        ),
        # An older row without provider_user_id is still found by its Threads user id.
        "b_threads": await _add_account(
            connection,
            b,
            AccountChannel.THREADS,
            provider_user_id=None,
            provider_account_id=THREADS_USER,
        ),
        "a_threads_other": await _add_account(
            connection,
            a,
            AccountChannel.THREADS,
            provider_user_id=OTHER_THREADS_USER,
            provider_account_id=OTHER_THREADS_USER,
        ),
        "a_session": await _add_meta_session(connection, a, USER),
        "a_other_session": await _add_meta_session(connection, a, OTHER_USER),
        "a_threads_session": await _add_threads_session(connection, a, THREADS_USER),
        "b_ads": await _add_ad_account(connection, b, USER),
    }


async def test_deauthorize_disconnects_that_users_accounts_in_every_tenant(
    client: httpx.AsyncClient, connection: AsyncConnection, world: World, people: dict[str, UUID]
) -> None:
    response = await _post(client, f"{META}/deauthorize", sign(payload()))

    assert response.status_code == 204, response.text
    assert response.headers["cache-control"] == "no-store"
    a_fb, a_ig, a_other = await _rows(
        connection,
        world.a.tenant_id,
        ChannelAccount,
        people["a_fb"],
        people["a_ig"],
        people["a_other"],
    )
    (b_fb,) = await _rows(connection, world.b.tenant_id, ChannelAccount, people["b_fb"])
    for account in (a_fb, a_ig, b_fb):
        assert account.state is AccountState.DISCONNECTED
        assert account.token_encrypted is None
        assert account.disconnected_by == "meta:deauthorize"
    assert (a_other.state, a_other.token_encrypted) == (AccountState.CONNECTED, FAKE_TOKEN)
    # Deauthorize keeps the names and the link to the user; only data deletion removes them.
    assert (a_ig.name, a_ig.handle, a_ig.provider_user_id) == ("Synthetic IG", "synthetic.ig", USER)

    session, other_session = await _rows(
        connection,
        world.a.tenant_id,
        MetaConnectSession,
        people["a_session"],
        people["a_other_session"],
    )
    assert (session.status, session.error_code) == (ConnectStatus.FAILED, "access_removed")
    assert session.user_token_encrypted is None
    assert other_session.status is ConnectStatus.AWAITING_SELECTION
    (ads,) = await _rows(connection, world.b.tenant_id, SocialSetAdAccount, people["b_ads"])
    assert (ads.state, ads.token_encrypted) == (AccountState.DISCONNECTED, None)

    history = [
        (e.action, e.actor, e.account_id)
        for e in await _events(connection, world.a.tenant_id)
        if e.actor == "meta:deauthorize"
    ]
    assert sorted(history, key=str) == sorted(
        [
            ("ACCOUNT_DISCONNECTED", "meta:deauthorize", people["a_fb"]),
            ("ACCOUNT_DISCONNECTED", "meta:deauthorize", people["a_ig"]),
        ],
        key=str,
    )
    b_actions = [(e.action, e.actor) for e in await _events(connection, world.b.tenant_id)]
    assert ("AD_ACCOUNT_UNBOUND", "meta:deauthorize") in b_actions
    # Threads accounts belong to the Threads app's users: untouched by a Meta deauthorize.
    (threads,) = await _rows(connection, world.a.tenant_id, ChannelAccount, people["a_threads"])
    assert threads.state is AccountState.CONNECTED


async def test_a_repeated_deauthorize_changes_nothing_more(
    client: httpx.AsyncClient, connection: AsyncConnection, world: World, people: dict[str, UUID]
) -> None:
    first = await _post(client, f"{META}/deauthorize", sign(payload()))
    before = len(await _events(connection, world.a.tenant_id))
    second = await _post(client, f"{META}/deauthorize", sign(payload()))

    assert (first.status_code, second.status_code) == (204, 204)
    assert len(await _events(connection, world.a.tenant_id)) == before


async def test_threads_uninstall_disconnects_only_that_threads_user(
    client: httpx.AsyncClient, connection: AsyncConnection, world: World, people: dict[str, UUID]
) -> None:
    response = await _post(
        client, f"{THREADS}/uninstall", sign(payload(THREADS_USER), THREADS_SECRET)
    )

    assert response.status_code == 204, response.text
    a_threads, a_other, a_fb = await _rows(
        connection,
        world.a.tenant_id,
        ChannelAccount,
        people["a_threads"],
        people["a_threads_other"],
        people["a_fb"],
    )
    (b_threads,) = await _rows(connection, world.b.tenant_id, ChannelAccount, people["b_threads"])
    for account in (a_threads, b_threads):
        assert (account.state, account.token_encrypted) == (AccountState.DISCONNECTED, None)
        assert account.disconnected_by == "threads:uninstall"
    assert a_other.state is AccountState.CONNECTED
    assert a_fb.state is AccountState.CONNECTED
    (session,) = await _rows(
        connection, world.a.tenant_id, ThreadsConnectSession, people["a_threads_session"]
    )
    assert (session.status, session.user_token_encrypted) == (ConnectStatus.FAILED, None)


@pytest.mark.parametrize(
    ("path", "body"),
    [
        pytest.param(f"{META}/deauthorize", {"signed_request": "abc.def"}, id="meta-bad-signature"),
        pytest.param(f"{META}/deauthorize", {}, id="meta-missing-field"),
        pytest.param(f"{META}/data-deletion", {"other": "x"}, id="deletion-missing-field"),
        pytest.param(
            f"{THREADS}/uninstall",
            {"signed_request": sign(payload(THREADS_USER), META_SECRET)},
            id="threads-signed-with-meta-secret",
        ),
        pytest.param(
            f"{META}/deauthorize",
            {"signed_request": sign(payload(algorithm="HMAC-MD5"))},
            id="wrong-algorithm",
        ),
    ],
)
async def test_unverified_callbacks_are_refused_and_change_nothing(
    client: httpx.AsyncClient,
    connection: AsyncConnection,
    world: World,
    people: dict[str, UUID],
    path: str,
    body: dict[str, str],
) -> None:
    response = await client.post(path, data=body)

    assert response.status_code == 400, response.text
    assert response.json()["code"] == "INVALID_SIGNED_REQUEST"
    assert response.json()["details"] is None
    accounts = await _rows(
        connection, world.a.tenant_id, ChannelAccount, people["a_fb"], people["a_threads"]
    )
    assert all(account.state is AccountState.CONNECTED for account in accounts)


async def test_a_json_body_is_not_a_signed_request(client: httpx.AsyncClient) -> None:
    response = await client.post(f"{META}/deauthorize", json={"signed_request": sign(payload())})

    assert response.status_code == 400


def _padded_form(size: int) -> bytes:
    # A valid signed_request plus a filler field, exactly size bytes long.
    head = f"signed_request={sign(payload())}&pad=".encode()
    return head + b"x" * (size - len(head))


@pytest.fixture
def db_opens(monkeypatch: pytest.MonkeyPatch) -> list[None]:
    # One entry per request DB session the API opens (the client fixture builds them here).
    opened: list[None] = []
    real = conftest.app_session

    def counting(conn: AsyncConnection) -> AsyncSession:
        opened.append(None)
        return real(conn)

    monkeypatch.setattr(conftest, "app_session", counting)
    return opened


async def _assert_untouched(
    connection: AsyncConnection, world: World, people: dict[str, UUID]
) -> None:
    (account,) = await _rows(connection, world.a.tenant_id, ChannelAccount, people["a_fb"])
    assert account.state is AccountState.CONNECTED


async def test_an_oversized_chunked_body_is_refused_before_any_db_work(
    client: httpx.AsyncClient,
    connection: AsyncConnection,
    world: World,
    people: dict[str, UUID],
    db_opens: list[None],
) -> None:
    body = _padded_form(_MAX_BODY_BYTES + 1)
    pulled: list[int] = []

    async def chunks() -> AsyncIterator[bytes]:
        # 1 KiB at a time, then far more than the limit: the route must stop pulling early.
        for start in range(0, len(body), 1024):
            pulled.append(start)
            yield body[start : start + 1024]
        for _ in range(1000):
            pulled.append(-1)
            yield b"x" * 1024

    response = await client.post(
        f"{META}/deauthorize", content=chunks(), headers={"Content-Type": FORM}
    )

    assert response.request.headers.get("content-length") is None
    assert response.request.headers["transfer-encoding"] == "chunked"
    assert response.status_code == 400, response.text
    assert response.json()["code"] == "INVALID_SIGNED_REQUEST"
    assert len(pulled) <= len(body) // 1024 + 1
    assert db_opens == []
    await _assert_untouched(connection, world, people)


@pytest.mark.parametrize(
    "declared",
    [
        pytest.param(None, id="honest-content-length"),
        pytest.param("100", id="understated-content-length"),
        pytest.param("9" * 5000, id="absurd-content-length"),
    ],
)
async def test_an_oversized_body_is_refused_whatever_content_length_says(
    client: httpx.AsyncClient,
    connection: AsyncConnection,
    world: World,
    people: dict[str, UUID],
    db_opens: list[None],
    declared: str | None,
) -> None:
    headers = {"Content-Type": FORM}
    if declared is not None:
        headers["Content-Length"] = declared

    response = await client.post(
        f"{META}/deauthorize", content=_padded_form(_MAX_BODY_BYTES + 100), headers=headers
    )

    assert response.request.headers["content-length"] == (declared or str(_MAX_BODY_BYTES + 100))
    assert response.status_code == 400, response.text
    assert response.json()["code"] == "INVALID_SIGNED_REQUEST"
    assert db_opens == []
    await _assert_untouched(connection, world, people)


async def test_a_body_of_exactly_the_maximum_size_is_accepted(
    client: httpx.AsyncClient, connection: AsyncConnection, world: World, people: dict[str, UUID]
) -> None:
    body = _padded_form(_MAX_BODY_BYTES)

    response = await client.post(
        f"{META}/deauthorize", content=body, headers={"Content-Type": FORM}
    )

    assert len(body) == _MAX_BODY_BYTES
    assert response.status_code == 204, response.text
    (account,) = await _rows(connection, world.a.tenant_id, ChannelAccount, people["a_fb"])
    assert account.state is AccountState.DISCONNECTED


async def test_callbacks_answer_501_without_the_app_secret(
    client: httpx.AsyncClient, settings: list[Settings]
) -> None:
    settings[0] = settings[0].model_copy(
        update={"threads_app_secret": None, "public_api_base_url": None}
    )

    threads = await _post(
        client, f"{THREADS}/uninstall", sign(payload(THREADS_USER), THREADS_SECRET)
    )
    deletion = await _post(client, f"{META}/data-deletion", sign(payload()))

    assert (threads.status_code, deletion.status_code) == (501, 501)


# ---- Data deletion


async def test_meta_data_deletion_removes_personal_data_and_keeps_business_records(
    client: httpx.AsyncClient, connection: AsyncConnection, world: World, people: dict[str, UUID]
) -> None:
    response = await _post(client, f"{META}/data-deletion", sign(payload()))

    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    body = response.json()
    code = body["confirmation_code"]
    assert body["url"] == f"{PUBLIC_BASE}/webhooks/meta/data-deletion/{code}"
    assert len(code) == 32
    assert code.isalnum()

    a_fb, a_ig, a_other = await _rows(
        connection,
        world.a.tenant_id,
        ChannelAccount,
        people["a_fb"],
        people["a_ig"],
        people["a_other"],
    )
    for account in (a_fb, a_ig):
        assert (account.state, account.token_encrypted) == (AccountState.DISCONNECTED, None)
        assert account.provider_user_id is None
        assert account.disconnected_by == "meta:data-deletion"
    # The Page and the Instagram professional account are the business, not the person.
    assert (a_ig.name, a_ig.handle) == ("Synthetic IG", "synthetic.ig")
    assert a_other.provider_user_id == OTHER_USER

    session, other_session = await _rows(
        connection,
        world.a.tenant_id,
        MetaConnectSession,
        people["a_session"],
        people["a_other_session"],
    )
    assert (
        session.meta_user_id,
        session.user_token_encrypted,
        session.candidates,
        session.granted_scopes,
    ) == (None, None, None, None)
    assert other_session.meta_user_id == OTHER_USER
    (ads,) = await _rows(connection, world.b.tenant_id, SocialSetAdAccount, people["b_ads"])
    assert (ads.meta_user_id, ads.token_encrypted, ads.name) == (
        None,
        None,
        "Synthetic NRC Sandbox",
    )

    events = await _events(connection, world.a.tenant_id)
    deleted = {e.account_id for e in events if e.action == "ACCOUNT_DATA_DELETED"}
    assert deleted == {people["a_fb"], people["a_ig"]}
    assert all(
        e.actor == "meta:data-deletion" for e in events if e.action == "ACCOUNT_DATA_DELETED"
    )
    # History is kept, and none of it holds the user id.
    assert any(e.action == "ACCOUNT_DISCONNECTED" for e in events)
    assert USER not in json.dumps([e.details for e in events])

    status = await client.get(f"{META}/data-deletion/{code}")
    assert status.status_code == 200
    assert status.json() == {"confirmation_code": code, "status": "completed"}
    assert status.headers["cache-control"] == "no-store"


async def test_threads_data_deletion_removes_the_profile_from_accounts_and_history(
    client: httpx.AsyncClient, connection: AsyncConnection, world: World, people: dict[str, UUID]
) -> None:
    await _post(client, f"{THREADS}/uninstall", sign(payload(THREADS_USER), THREADS_SECRET))
    response = await _post(
        client, f"{THREADS}/data-deletion", sign(payload(THREADS_USER), THREADS_SECRET)
    )

    assert response.status_code == 200, response.text
    code = response.json()["confirmation_code"]
    assert response.json()["url"] == f"{PUBLIC_BASE}/webhooks/threads/data-deletion/{code}"
    (account,) = await _rows(connection, world.a.tenant_id, ChannelAccount, people["a_threads"])
    assert account.provider_account_id.startswith("deleted-")
    assert account.page_id == account.provider_account_id
    assert (account.name, account.handle, account.provider_user_id) == (
        "Deleted Threads profile",
        None,
        None,
    )
    (other,) = await _rows(connection, world.a.tenant_id, ChannelAccount, people["a_threads_other"])
    assert other.provider_account_id == OTHER_THREADS_USER
    (session,) = await _rows(
        connection, world.a.tenant_id, ThreadsConnectSession, people["a_threads_session"]
    )
    assert (session.threads_user_id, session.username, session.profile_name) == (None, None, None)
    for tenant in (world.a.tenant_id, world.b.tenant_id):
        events = await _events(connection, tenant)
        assert THREADS_USER not in json.dumps([e.details for e in events])
        assert "synthetic.person" not in json.dumps([e.details for e in events])
    status = await client.get(f"{THREADS}/data-deletion/{code}")
    assert status.json()["status"] == "completed"
    # A code is only valid on its own provider's status URL.
    assert (await client.get(f"{META}/data-deletion/{code}")).status_code == 404


async def test_repeated_deletion_callbacks_are_idempotent(
    client: httpx.AsyncClient, connection: AsyncConnection, world: World, people: dict[str, UUID]
) -> None:
    # An earlier callback for the same person that never finished: the retry resumes it with
    # the same confirmation code.
    ref = user_ref(SecretStr(META_SECRET), DeletionProvider.META, USER)
    async with app_session(connection) as db:
        unfinished = (
            await db.execute(
                text("SELECT code FROM open_data_deletion_request('meta', :ref, :code)"),
                {"ref": ref, "code": "0" * 32},
            )
        ).scalar_one()
        await db.commit()

    first = await _post(client, f"{META}/data-deletion", sign(payload()))
    events_after_first = len(await _events(connection, world.a.tenant_id))
    second = await _post(client, f"{META}/data-deletion", sign(payload()))

    assert first.json()["confirmation_code"] == unfinished == "0" * 32
    assert second.status_code == 200
    # Nothing is left to delete, so the second request completes at once and changes nothing.
    assert second.json()["confirmation_code"] != unfinished
    assert len(await _events(connection, world.a.tenant_id)) == events_after_first
    for code in (first.json()["confirmation_code"], second.json()["confirmation_code"]):
        assert (await client.get(f"{META}/data-deletion/{code}")).json()["status"] == "completed"


async def test_the_api_role_cannot_read_deletion_requests_directly(
    connection: AsyncConnection, world: World
) -> None:
    async with app_session(connection) as db:
        with pytest.raises(DBAPIError, match="permission denied"):
            await db.execute(text("SELECT * FROM data_deletion_requests"))


@pytest.mark.parametrize(
    ("code", "expected"),
    [("f" * 32, 404), ("not-a-code", 422), ("F" * 32, 422)],
)
async def test_status_of_an_unknown_or_malformed_code(
    client: httpx.AsyncClient, code: str, expected: int
) -> None:
    response = await client.get(f"{META}/data-deletion/{code}")

    assert response.status_code == expected


async def test_nothing_sensitive_is_logged(
    client: httpx.AsyncClient,
    people: dict[str, UUID],
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    signed = sign(payload())
    threads_signed = sign(payload(THREADS_USER), THREADS_SECRET)

    await _post(client, f"{META}/deauthorize", signed)
    await _post(client, f"{META}/data-deletion", signed)
    await _post(client, f"{THREADS}/data-deletion", threads_signed)
    await _post(client, f"{META}/deauthorize", sign(payload(), secret=WRONG_SECRET))

    logged = caplog.text
    for secret_value in (signed, threads_signed, USER, THREADS_USER, META_SECRET, FAKE_TOKEN):
        assert secret_value not in logged
    for part in (*signed.split("."), *threads_signed.split(".")):
        assert part not in logged
    assert "user_ref=" in logged
    assert "signed_request rejected: bad_signature" in logged


# ---- Publishing and connecting


async def test_dispatch_is_blocked_after_deauthorize(
    client: httpx.AsyncClient,
    auth: AuthHeaders,
    connection: AsyncConnection,
    world: World,
    sessions: Sessions,
) -> None:
    social = await seed_social_world(connection, world)
    async with owner_session(connection, world.a.tenant_id) as db:
        account = await db.get(ChannelAccount, social.a_fb)
        assert account is not None
        account.provider_user_id = USER
    api = Api(client, auth, world.a.tenant_id)
    await api.team("Brand North", [social.a_fb], ["publisher-a"], "publish")
    check = await client.post(
        f"{API}/publish-checks",
        headers=api.headers("publisher-a"),
        json={
            "account_id": str(social.a_fb),
            "content_type": "image",
            "study_id": str(world.a.study_id),
        },
    )
    authorization = DispatchAuthorization.model_validate(check.json()["authorization"])

    assert (await _post(client, f"{META}/deauthorize", sign(payload()))).status_code == 204
    async with sessions() as db:
        await bind_tenant(db, world.a.tenant_id)
        decision = await check_dispatch(db, authorization, publication_ref="pub-deauth")
        await db.commit()

    assert (decision.allowed, decision.reason) == (False, "ACCOUNT_NOT_PUBLISHABLE")
    assert decision.details["state"] == "DISCONNECTED"


async def test_binding_meta_accounts_stores_the_connecting_meta_user(
    client: httpx.AsyncClient, auth: AuthHeaders, connection: AsyncConnection, world: World
) -> None:
    async with owner_session(connection, world.a.tenant_id) as db:
        db.add(Membership(tenant_id=world.a.tenant_id, user_sub="admin-a", roles=["admin"]))

    bound = await _connect(client, auth, world)

    assert bound.status_code == 200, bound.text
    ids = [UUID(item["id"]) for item in bound.json()["items"]]
    accounts = await _rows(connection, world.a.tenant_id, ChannelAccount, *ids)
    # FakeGraph.me answers "meta-user-1"; it is never in the API's account responses.
    assert {account.provider_user_id for account in accounts} == {"meta-user-1"}
    assert all("provider_user_id" not in item for item in bound.json()["items"])
