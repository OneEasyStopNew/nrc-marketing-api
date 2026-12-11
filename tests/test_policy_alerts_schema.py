# The policy_alerts and policy_review_reminders tables (NRC-70): tenant isolation, which role may
# write what, the one-alert-per-ad key and the dismissal check. Everything here is synthetic.

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Final
from uuid import UUID, uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncConnection

from tests.conftest import World, as_role, bind_test_tenant, owner_sql

APP_ROLE: Final = "marketing_app"
WORKER_ROLE: Final = "marketing_worker"
KIND: Final = "META_AD_DISAPPROVED"
INSERT_SOCIAL_SET: Final = (
    "INSERT INTO social_sets (id, tenant_id, name, name_key, created_by)"
    " VALUES (:id, :t, 'Synthetic set', :key, 'admin')"
)
INSERT_ALERT: Final = (
    "INSERT INTO policy_alerts (id, tenant_id, social_set_id, ad_account_id, kind, meta_ad_id,"
    " ad_name) VALUES (:id, :t, :set, 'act_1', :kind, :ad, 'Synthetic ad')"
)
INSERT_REMINDER: Final = (
    "INSERT INTO policy_review_reminders (tenant_id, user_id, last_dismissed_at)"
    " VALUES (:t, :user, now())"
)


@dataclass(frozen=True, slots=True)
class Alerts:
    set_a: UUID
    set_b: UUID
    alert_a: UUID


async def _insert_alert(
    connection: AsyncConnection, tenant: UUID, social_set: UUID, ad: str = "ad-1"
) -> UUID:
    alert_id = uuid4()
    await connection.execute(
        text(INSERT_ALERT),
        {"id": alert_id, "t": tenant, "set": social_set, "kind": KIND, "ad": ad},
    )
    return alert_id


@asynccontextmanager
async def _refused(connection: AsyncConnection) -> AsyncIterator[None]:
    # A statement the database refuses aborts the transaction, so it runs in a savepoint.
    async with connection.begin_nested():
        yield


@pytest.fixture
async def alerts(connection: AsyncConnection, world: World) -> Alerts:
    set_a, set_b = uuid4(), uuid4()
    await owner_sql(
        connection,
        world.a.tenant_id,
        INSERT_SOCIAL_SET,
        {"id": set_a, "t": world.a.tenant_id, "key": "a"},
    )
    await owner_sql(
        connection,
        world.b.tenant_id,
        INSERT_SOCIAL_SET,
        {"id": set_b, "t": world.b.tenant_id, "key": "b"},
    )
    alert_a = uuid4()
    await owner_sql(
        connection,
        world.a.tenant_id,
        INSERT_ALERT,
        {"id": alert_a, "t": world.a.tenant_id, "set": set_a, "kind": KIND, "ad": "ad-1"},
    )
    return Alerts(set_a=set_a, set_b=set_b, alert_a=alert_a)


async def test_another_tenant_cannot_read_or_update_an_alert(
    connection: AsyncConnection, world: World, alerts: Alerts
) -> None:
    await as_role(connection, APP_ROLE)
    await bind_test_tenant(connection, world.a.tenant_id)
    own = (await connection.execute(text("SELECT count(*) FROM policy_alerts"))).scalar_one()
    await bind_test_tenant(connection, world.b.tenant_id)
    other = (await connection.execute(text("SELECT count(*) FROM policy_alerts"))).scalar_one()
    updated = await connection.execute(
        text(
            "UPDATE policy_alerts SET dismissed_at = now(), dismissed_by = 'admin-b' WHERE id = :id"
        ),
        {"id": alerts.alert_a},
    )

    assert (own, other) == (1, 0)
    assert updated.rowcount == 0
    row = await owner_sql(
        connection,
        world.a.tenant_id,
        "SELECT dismissed_at FROM policy_alerts WHERE id = :id",
        {"id": alerts.alert_a},
    )
    assert row[0].dismissed_at is None


async def test_the_worker_cannot_write_an_alert_for_another_tenant(
    connection: AsyncConnection, world: World, alerts: Alerts
) -> None:
    await as_role(connection, WORKER_ROLE)
    await bind_test_tenant(connection, world.b.tenant_id)

    with pytest.raises(DBAPIError, match="row-level security"):
        async with _refused(connection):
            await _insert_alert(connection, world.a.tenant_id, alerts.set_a, ad="ad-2")


async def test_an_alert_cannot_use_another_tenants_social_set(
    connection: AsyncConnection, world: World, alerts: Alerts
) -> None:
    await as_role(connection, WORKER_ROLE)
    await bind_test_tenant(connection, world.a.tenant_id)

    with pytest.raises(IntegrityError, match="fk_policy_alerts_tenant_id_social_sets"):
        async with _refused(connection):
            await _insert_alert(connection, world.a.tenant_id, alerts.set_b, ad="ad-2")


async def test_the_unique_key_refuses_a_second_alert_for_the_same_ad(
    connection: AsyncConnection, world: World, alerts: Alerts
) -> None:
    await as_role(connection, WORKER_ROLE)
    await bind_test_tenant(connection, world.a.tenant_id)

    with pytest.raises(IntegrityError, match="uq_policy_alerts_ad"):
        async with _refused(connection):
            await _insert_alert(connection, world.a.tenant_id, alerts.set_a, ad="ad-1")
    # Another ad of the tenant, and the same ad id in another tenant, are different keys.
    await _insert_alert(connection, world.a.tenant_id, alerts.set_a, ad="ad-2")
    await bind_test_tenant(connection, world.b.tenant_id)
    await _insert_alert(connection, world.b.tenant_id, alerts.set_b, ad="ad-1")


async def test_the_api_role_can_update_but_not_insert_or_delete_alerts(
    connection: AsyncConnection, world: World, alerts: Alerts
) -> None:
    await as_role(connection, APP_ROLE)
    await bind_test_tenant(connection, world.a.tenant_id)

    updated = await connection.execute(
        text(
            "UPDATE policy_alerts SET dismissed_at = now(), dismissed_by = 'admin-a' WHERE id = :id"
        ),
        {"id": alerts.alert_a},
    )
    with pytest.raises(DBAPIError, match="permission denied for table policy_alerts"):
        async with _refused(connection):
            await _insert_alert(connection, world.a.tenant_id, alerts.set_a, ad="ad-2")
    with pytest.raises(DBAPIError, match="permission denied for table policy_alerts"):
        async with _refused(connection):
            await connection.execute(text("DELETE FROM policy_alerts"))

    assert updated.rowcount == 1


@pytest.mark.parametrize(
    "assignment",
    [
        "resolved_at = now()",
        "reasons = '[\"x\"]'::jsonb",
        "ad_name = 'Changed'",
        "opened_at = now()",
    ],
)
async def test_the_api_role_can_update_only_the_dismissal_columns(
    connection: AsyncConnection, world: World, alerts: Alerts, assignment: str
) -> None:
    await as_role(connection, APP_ROLE)
    await bind_test_tenant(connection, world.a.tenant_id)
    # Fixed statements from the list above, never input.
    statement = text(f"UPDATE policy_alerts SET {assignment} WHERE id = :id")  # noqa: S608

    with pytest.raises(DBAPIError, match="permission denied for table policy_alerts"):
        async with _refused(connection):
            await connection.execute(statement, {"id": alerts.alert_a})


async def test_the_worker_can_insert_and_update_but_not_delete_alerts(
    connection: AsyncConnection, world: World, alerts: Alerts
) -> None:
    await as_role(connection, WORKER_ROLE)
    await bind_test_tenant(connection, world.a.tenant_id)

    inserted = await _insert_alert(connection, world.a.tenant_id, alerts.set_a, ad="ad-2")
    updated = await connection.execute(
        text("UPDATE policy_alerts SET resolved_at = now() WHERE id = :id"),
        {"id": inserted},
    )
    with pytest.raises(DBAPIError, match="permission denied for table policy_alerts"):
        async with _refused(connection):
            await connection.execute(text("DELETE FROM policy_alerts"))

    assert updated.rowcount == 1


async def test_a_new_alert_defaults_to_no_reasons_and_is_open(
    connection: AsyncConnection, world: World, alerts: Alerts
) -> None:
    rows = await owner_sql(
        connection,
        world.a.tenant_id,
        "SELECT reasons, opened_at IS NOT NULL AS opened, last_seen_at IS NOT NULL AS seen,"
        " resolved_at, dismissed_at, dismissed_by FROM policy_alerts WHERE id = :id",
        {"id": alerts.alert_a},
    )

    assert tuple(rows[0]) == ([], True, True, None, None, None)


@pytest.mark.parametrize(
    ("assignment", "allowed"),
    [
        ("dismissed_at = now(), dismissed_by = 'admin-a'", True),
        ("dismissed_at = now()", False),
        ("dismissed_by = 'admin-a'", False),
    ],
)
async def test_dismissed_by_is_set_exactly_when_dismissed_at_is(
    connection: AsyncConnection, world: World, alerts: Alerts, assignment: str, allowed: bool
) -> None:
    await as_role(connection, APP_ROLE)
    await bind_test_tenant(connection, world.a.tenant_id)
    # Fixed statements from the list above, never input.
    statement = text(f"UPDATE policy_alerts SET {assignment} WHERE id = :id")  # noqa: S608

    if allowed:
        result = await connection.execute(statement, {"id": alerts.alert_a})
        assert result.rowcount == 1
    else:
        with pytest.raises(IntegrityError, match="ck_policy_alerts_dismissed_by_matches_at"):
            async with _refused(connection):
                await connection.execute(statement, {"id": alerts.alert_a})


async def test_a_reminder_is_one_row_per_tenant_and_login(
    connection: AsyncConnection, world: World
) -> None:
    await as_role(connection, APP_ROLE)
    await bind_test_tenant(connection, world.a.tenant_id)
    await connection.execute(text(INSERT_REMINDER), {"t": world.a.tenant_id, "user": "admin-a"})
    # Another login of the tenant has its own row.
    await connection.execute(text(INSERT_REMINDER), {"t": world.a.tenant_id, "user": "admin-a2"})
    with pytest.raises(IntegrityError, match="pk_policy_review_reminders"):
        async with _refused(connection):
            await connection.execute(
                text(INSERT_REMINDER), {"t": world.a.tenant_id, "user": "admin-a"}
            )
    updated = await connection.execute(
        text(
            "UPDATE policy_review_reminders SET last_dismissed_at = now() WHERE user_id = 'admin-a'"
        )
    )
    # The same login subject under another tenant is another row, and sees nothing of A's.
    await bind_test_tenant(connection, world.b.tenant_id)
    await connection.execute(text(INSERT_REMINDER), {"t": world.b.tenant_id, "user": "admin-a"})
    in_b = (
        await connection.execute(text("SELECT count(*) FROM policy_review_reminders"))
    ).scalar_one()
    await bind_test_tenant(connection, world.a.tenant_id)
    in_a = (
        await connection.execute(text("SELECT count(*) FROM policy_review_reminders"))
    ).scalar_one()

    assert updated.rowcount == 1
    assert (in_a, in_b) == (2, 1)


async def test_only_the_api_role_touches_reminders_and_it_cannot_delete_them(
    connection: AsyncConnection, world: World
) -> None:
    await as_role(connection, APP_ROLE)
    await bind_test_tenant(connection, world.a.tenant_id)
    with pytest.raises(DBAPIError, match="permission denied for table policy_review_reminders"):
        async with _refused(connection):
            await connection.execute(text("DELETE FROM policy_review_reminders"))

    await as_role(connection, WORKER_ROLE)
    with pytest.raises(DBAPIError, match="permission denied for table policy_review_reminders"):
        async with _refused(connection):
            await connection.execute(text("SELECT count(*) FROM policy_review_reminders"))


async def test_the_grants_are_exactly_the_agreed_ones(connection: AsyncConnection) -> None:
    rows = await connection.execute(
        text(
            "SELECT grantee, table_name, privilege_type FROM information_schema.role_table_grants"
            " WHERE table_name IN ('policy_alerts', 'policy_review_reminders')"
            " AND grantee IN ('marketing_app', 'marketing_worker')"
        )
    )
    granted: dict[tuple[str, str], set[str]] = {}
    for row in rows:
        granted.setdefault((row.grantee, row.table_name), set()).add(row.privilege_type)

    assert granted == {
        # The API's UPDATE on alerts is per column (next test), so no table-level UPDATE shows here.
        (APP_ROLE, "policy_alerts"): {"SELECT"},
        (APP_ROLE, "policy_review_reminders"): {"SELECT", "INSERT", "UPDATE"},
        (WORKER_ROLE, "policy_alerts"): {"SELECT", "INSERT", "UPDATE"},
    }


async def test_the_api_role_updates_exactly_the_dismissal_columns(
    connection: AsyncConnection,
) -> None:
    rows = await connection.execute(
        text(
            "SELECT attname FROM pg_attribute WHERE attrelid = 'policy_alerts'::regclass"
            " AND attnum > 0 AND NOT attisdropped"
            " AND has_column_privilege('marketing_app', 'policy_alerts', attname, 'UPDATE')"
        )
    )

    assert {row.attname for row in rows} == {"dismissed_at", "dismissed_by"}
