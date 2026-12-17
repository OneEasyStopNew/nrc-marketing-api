# Who gets a tenant's alert emails, from the ops script (NRC-100, scripts.alert_recipients).
# Synthetic tenants and addresses only.

import argparse
import asyncio
from collections.abc import AsyncIterator
from uuid import UUID, uuid4

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, AsyncSession, create_async_engine
from sqlalchemy.pool import NullPool

from app.db.session import TenantSession, bind_tenant
from app.models import AlertRecipient, OutboxEvent
from app.services.alert_emails import ALERT_EMAIL_EVENT, AlertEmailKind
from app.services.providers.ses_email import MAX_RECIPIENTS
from scripts.alert_recipients import (
    AlertRecipientsError,
    _parser,
    _run,
    add_recipients,
    list_recipients,
    main,
    parse_by,
    parse_emails,
    queue_test_email,
    remove_recipients,
)
from scripts.grant_access import UnknownTenantError
from tests.conftest import IntegrationEnv, SeededTenant, World, owner_session

LOCK_WAIT_TIMEOUT_SECONDS = 10.0


def _addresses(count: int, start: int = 0) -> list[str]:
    return [f"person{number:03d}@nrc.example" for number in range(start, start + count)]


async def _stored(db: AsyncSession, tenant_id: UUID) -> list[str]:
    return list(
        await db.scalars(
            select(AlertRecipient.email)
            .where(AlertRecipient.tenant_id == tenant_id)
            .order_by(AlertRecipient.email)
        )
    )


# ---- add


async def test_add_lowercases_stores_who_added_and_a_rerun_changes_nothing(
    connection: AsyncConnection, world: World
) -> None:
    tenant = world.a.tenant_id
    async with owner_session(connection, tenant) as db:
        first = await add_recipients(
            db, tenant, parse_emails(["First@NRC.example", "second@nrc.example"]), "asha"
        )
    async with owner_session(connection, tenant) as db:
        again = await add_recipients(
            db, tenant, parse_emails(["FIRST@nrc.example", "third@nrc.example"]), "ben"
        )
        rows = (
            await db.execute(
                select(AlertRecipient.email, AlertRecipient.created_by).order_by(
                    AlertRecipient.email
                )
            )
        ).all()

    assert (first.added, first.already_there, first.total) == (2, 0, 2)
    assert (again.added, again.already_there, again.total) == (1, 1, 3)
    # The re-added address keeps the person who first added it.
    assert [tuple(row) for row in rows] == [
        ("first@nrc.example", "asha"),
        ("second@nrc.example", "asha"),
        ("third@nrc.example", "ben"),
    ]


async def test_the_same_address_twice_in_one_command_counts_once() -> None:
    assert parse_emails(["a@nrc.example", "A@nrc.example"]) == ["a@nrc.example"]


async def test_add_accepts_exactly_the_limit_and_refuses_one_over_without_a_partial_write(
    connection: AsyncConnection, world: World
) -> None:
    tenant = world.a.tenant_id
    async with owner_session(connection, tenant) as db:
        full = await add_recipients(db, tenant, _addresses(MAX_RECIPIENTS), "asha")
    assert full.total == MAX_RECIPIENTS

    async with owner_session(connection, tenant) as db:
        with pytest.raises(AlertRecipientsError, match="at most 50 recipients"):
            await add_recipients(db, tenant, ["extra@nrc.example"], "asha")
        # One existing address plus one new: only the new one counts against the limit.
        with pytest.raises(AlertRecipientsError, match="Nothing was changed"):
            await add_recipients(db, tenant, [*_addresses(1), "extra@nrc.example"], "asha")
        assert len(await _stored(db, tenant)) == MAX_RECIPIENTS
        assert "extra@nrc.example" not in await _stored(db, tenant)
        # At the limit, an address already there is not "one over".
        same = await add_recipients(db, tenant, _addresses(MAX_RECIPIENTS), "asha")
    assert (same.added, same.already_there) == (0, MAX_RECIPIENTS)


async def test_an_add_that_would_pass_the_limit_refuses_all_its_addresses(
    connection: AsyncConnection, world: World
) -> None:
    tenant = world.a.tenant_id
    async with owner_session(connection, tenant) as db:
        await add_recipients(db, tenant, _addresses(MAX_RECIPIENTS - 1), "asha")
        with pytest.raises(AlertRecipientsError, match="2 would be added"):
            await add_recipients(db, tenant, ["x@nrc.example", "y@nrc.example"], "asha")
        assert len(await _stored(db, tenant)) == MAX_RECIPIENTS - 1


@pytest.mark.parametrize("position", [1, 2, 3])
async def test_a_bad_address_in_any_position_refuses_the_command_and_names_the_position(
    position: int,
) -> None:
    raw = ["a@nrc.example", "b@nrc.example", "c@nrc.example"]
    raw[position - 1] = "secret-person at nrc.example"
    with pytest.raises(AlertRecipientsError, match=f"--email number {position}: ") as raised:
        parse_emails(raw)
    assert "secret-person" not in str(raised.value)


def test_a_bad_address_writes_nothing_and_exits_non_zero(
    capsys: pytest.CaptureFixture[str],
) -> None:
    # Checked before any connection opens, so no database is needed (and none is touched).
    with pytest.raises(SystemExit, match=r"^2$") as raised:
        main(
            [
                "add",
                "--tenant-id",
                str(uuid4()),
                "--by",
                "asha",
                "--email",
                "good@nrc.example",
                "--email",
                "bad one@nrc.example",
            ]
        )
    captured = capsys.readouterr()
    assert raised.value.code == 2
    assert "--email number 2" in captured.err
    assert "good@nrc.example" not in captured.out + captured.err
    assert "Traceback" not in captured.err


@pytest.mark.parametrize("value", ["", "   ", "x" * 129, "two\nlines", "a\u2028b", "tab\there"])
def test_by_must_be_one_line_of_1_to_128_characters(value: str) -> None:
    with pytest.raises(argparse.ArgumentTypeError, match=r"--by must"):
        parse_by(value)


def test_by_accepts_the_limit_and_strips() -> None:
    assert parse_by("  " + "x" * 128 + " ") == "x" * 128


def test_add_requires_by() -> None:
    with pytest.raises(SystemExit, match=r"^2$"):
        _parser().parse_args(["add", "--tenant-id", str(uuid4()), "--email", "a@nrc.example"])


# ---- remove and list


async def test_remove_takes_off_only_the_named_addresses_and_reports_the_rest(
    connection: AsyncConnection, world: World
) -> None:
    tenant = world.a.tenant_id
    async with owner_session(connection, tenant) as db:
        await add_recipients(db, tenant, _addresses(3), "asha")
        result = await remove_recipients(
            db, tenant, parse_emails(["PERSON001@nrc.example", "nobody@nrc.example"])
        )
        left = await _stored(db, tenant)
        listed = await list_recipients(db, tenant)
    assert (result.removed, result.not_on_list, result.total) == (1, 1, 2)
    assert left == ["person000@nrc.example", "person002@nrc.example"]
    assert listed == tuple(left)


async def test_another_tenants_list_is_untouched(connection: AsyncConnection, world: World) -> None:
    a, b = world.a.tenant_id, world.b.tenant_id
    async with owner_session(connection, a) as db:
        await add_recipients(db, a, ["shared@nrc.example"], "asha")
    async with owner_session(connection, b) as db:
        await add_recipients(db, b, ["shared@nrc.example", "only-b@nrc.example"], "ben")
    async with owner_session(connection, a) as db:
        await remove_recipients(db, a, ["shared@nrc.example"])
        assert await _stored(db, a) == []
    async with owner_session(connection, b) as db:
        assert await list_recipients(db, b) == ("only-b@nrc.example", "shared@nrc.example")
        # Filling tenant A to the limit does not count tenant B's addresses.
    async with owner_session(connection, a) as db:
        full = await add_recipients(db, a, _addresses(MAX_RECIPIENTS), "asha")
    assert full.total == MAX_RECIPIENTS


async def test_an_unknown_tenant_is_refused_by_every_command_and_nothing_is_created(
    connection: AsyncConnection, world: World
) -> None:
    ghost = uuid4()
    async with owner_session(connection, world.a.tenant_id) as db:
        with pytest.raises(UnknownTenantError, match="no tenant with id"):
            await add_recipients(db, ghost, ["a@nrc.example"], "asha")
        with pytest.raises(UnknownTenantError, match="no tenant with id"):
            await remove_recipients(db, ghost, ["a@nrc.example"])
        with pytest.raises(UnknownTenantError, match="no tenant with id"):
            await list_recipients(db, ghost)
        with pytest.raises(UnknownTenantError, match="no tenant with id"):
            await queue_test_email(db, ghost)
        total = await db.scalar(select(func.count()).select_from(AlertRecipient))
        events = await db.scalar(
            select(func.count())
            .select_from(OutboxEvent)
            .where(OutboxEvent.event_type == ALERT_EMAIL_EVENT)
        )
    assert (total, events) == (0, 0)


# ---- test


async def test_test_queues_a_labelled_event_for_the_tenant(
    connection: AsyncConnection, world: World
) -> None:
    tenant = world.a.tenant_id
    async with owner_session(connection, tenant) as db:
        await add_recipients(db, tenant, _addresses(2), "asha")
        count = await queue_test_email(db, tenant)
        events = (
            await db.scalars(select(OutboxEvent).where(OutboxEvent.event_type == ALERT_EMAIL_EVENT))
        ).all()
    assert count == 2
    assert [(event.tenant_id, event.payload["kind"]) for event in events] == [
        (tenant, AlertEmailKind.TEST.value)
    ]
    # Ids only: the payload names no address.
    assert "nrc.example" not in str(events[0].payload)


async def test_test_refuses_when_the_tenant_has_no_recipients(
    connection: AsyncConnection, world: World
) -> None:
    other = world.b.tenant_id
    async with owner_session(connection, other) as db:
        await add_recipients(db, other, ["only-b@nrc.example"], "ben")
    tenant = world.a.tenant_id
    async with owner_session(connection, tenant) as db:
        with pytest.raises(AlertRecipientsError, match="no alert recipients"):
            await queue_test_email(db, tenant)
        queued = await db.scalar(
            select(func.count())
            .select_from(OutboxEvent)
            .where(OutboxEvent.event_type == ALERT_EMAIL_EVENT)
        )
    assert queued == 0


# ---- On committed data: the command's output, an unknown tenant, two adds at once


@pytest.fixture
async def owner_engine(test_env: IntegrationEnv) -> AsyncIterator[AsyncEngine]:
    engine = create_async_engine(
        test_env.test_migration_database_url.get_secret_value(), poolclass=NullPool
    )
    yield engine
    await engine.dispose()


async def _command(monkeypatch: pytest.MonkeyPatch, test_env: IntegrationEnv, *argv: str) -> None:
    monkeypatch.setenv(
        "MIGRATION_DATABASE_URL", test_env.test_migration_database_url.get_secret_value()
    )
    await _run(_parser().parse_args(argv))


async def test_add_remove_and_test_print_counts_and_never_an_address(
    committed_tenant: SeededTenant,
    test_env: IntegrationEnv,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    tenant = str(committed_tenant.tenant_id)
    address = "private.person@nrc.example"
    await _command(
        monkeypatch, test_env, "add", "--tenant-id", tenant, "--by", "asha", "--email", address
    )
    await _command(monkeypatch, test_env, "test", "--tenant-id", tenant)
    await _command(monkeypatch, test_env, "remove", "--tenant-id", tenant, "--email", address)
    output = capsys.readouterr().out

    assert "Added 1, already there 0" in output
    assert "queued, not sent" in output
    assert "ALERT_EMAIL_MODE=live" in output
    assert "Removed 1, not on the list 0" in output
    assert "private.person" not in output
    assert "nrc.example" not in output


async def test_list_prints_the_addresses_the_operator_asked_for(
    committed_tenant: SeededTenant,
    test_env: IntegrationEnv,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    tenant = str(committed_tenant.tenant_id)
    await _command(
        monkeypatch, test_env, "add", "--tenant-id", tenant, "--by", "asha",
        "--email", "b@nrc.example", "--email", "a@nrc.example",
    )  # fmt: skip
    capsys.readouterr()
    await _command(monkeypatch, test_env, "list", "--tenant-id", tenant)
    assert capsys.readouterr().out.splitlines() == ["a@nrc.example", "b@nrc.example"]


def test_an_unknown_tenant_exits_non_zero_without_a_traceback_and_creates_nothing(
    test_env: IntegrationEnv,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv(
        "MIGRATION_DATABASE_URL", test_env.test_migration_database_url.get_secret_value()
    )
    ghost = uuid4()
    with pytest.raises(SystemExit, match=r"^2$") as raised:
        main(["add", "--tenant-id", str(ghost), "--by", "asha", "--email", "a@nrc.example"])
    captured = capsys.readouterr()
    assert raised.value.code == 2
    assert f"no tenant with id {ghost}" in captured.err
    assert "Traceback" not in captured.err
    assert "a@nrc.example" not in captured.out + captured.err


async def test_two_adds_at_once_cannot_both_pass_the_limit(
    committed_tenant: SeededTenant, owner_engine: AsyncEngine
) -> None:
    tenant = committed_tenant.tenant_id
    async with AsyncSession(owner_engine, sync_session_class=TenantSession) as db:
        await add_recipients(db, tenant, _addresses(MAX_RECIPIENTS - 1), "asha")
        await db.commit()

    first = AsyncSession(owner_engine, sync_session_class=TenantSession)
    second = AsyncSession(owner_engine, sync_session_class=TenantSession)
    try:
        # The first run holds the tenant lock with its row uncommitted; the second must wait
        # for it, then count the committed row and refuse.
        await add_recipients(first, tenant, ["first@nrc.example"], "asha")
        waiting = asyncio.create_task(add_recipients(second, tenant, ["second@nrc.example"], "ben"))
        await _wait_for_lock_waiter(owner_engine)
        assert not waiting.done()
        await first.commit()
        with pytest.raises(AlertRecipientsError, match="at most 50 recipients"):
            await asyncio.wait_for(waiting, LOCK_WAIT_TIMEOUT_SECONDS)
        await second.rollback()
    finally:
        await first.close()
        await second.close()

    async with AsyncSession(owner_engine, sync_session_class=TenantSession) as db:
        await bind_tenant(db, tenant)
        stored = await _stored(db, tenant)
    assert len(stored) == MAX_RECIPIENTS
    assert "first@nrc.example" in stored
    assert "second@nrc.example" not in stored


async def _wait_for_lock_waiter(engine: AsyncEngine) -> None:
    # A backend of this test database waiting on a lock, bounded by a timeout, never a sleep.
    async def waiter_exists() -> None:
        while True:
            async with engine.connect() as conn:
                waiting = await conn.scalar(
                    text(
                        "SELECT count(*) FROM pg_stat_activity "
                        "WHERE datname = current_database() AND wait_event_type = 'Lock'"
                    )
                )
            if waiting:
                return
            await asyncio.sleep(0.02)

    await asyncio.wait_for(waiter_exists(), LOCK_WAIT_TIMEOUT_SECONDS)
