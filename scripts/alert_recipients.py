"""Manage who gets a tenant's alert emails (NRC-100).

Usage (runs as the database owner, MIGRATION_DATABASE_URL; on staging through deploy/ops-job.sh):
    python -m scripts.alert_recipients list   --tenant-id <tenant-uuid>
    python -m scripts.alert_recipients add    --tenant-id <tenant-uuid> --by <name> \
        --email <address> [--email <address> ...]
    python -m scripts.alert_recipients remove --tenant-id <tenant-uuid> \
        --email <address> [--email ...]
    python -m scripts.alert_recipients test   --tenant-id <tenant-uuid>

- add: addresses are lower-cased. One that is already on the list changes nothing and is reported
  as already there, so a re-run is safe. A tenant has at most MAX_RECIPIENTS addresses (the most
  one email can carry); an add that would go over refuses everything, and two runs at once cannot
  both pass the limit (the tenant row is locked while it counts). --by is kept on each new row
  (created_by); it is self-declared, not a login.
- remove: an address that is not on the list is reported; nothing else changes.
- test: queues one labelled test email to the tenant's recipients, and refuses when there are
  none. It is queued, not sent: the connector worker sends it only when ALERT_EMAIL_MODE=live.
- A bad address (any position) refuses the whole command before anything is written.

The addresses are personal data and the Job's output is kept in cluster logs: only `list`, which
the operator runs to read them, prints addresses. add, remove and test print counts and
positions (--email number 2), never an address. Through deploy/ops-job.sh the arguments are also in
the Job's command for a day, readable by whoever may read Jobs there.
"""

import argparse
import asyncio
import sys
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Final
from uuid import UUID

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.pool import NullPool

from app.core.config import OwnerDatabaseSettings
from app.core.email_address import normalize_email_address
from app.db.session import TenantSession, bind_tenant
from app.models import AlertRecipient, Tenant
from app.services import alert_emails
from app.services.providers.ses_email import MAX_RECIPIENTS
from scripts.grant_access import UnknownTenantError

MAX_BY_CHARS: Final = 128
# AlertRecipient.created_by is String(128): MAX_BY_CHARS must not exceed it.


class AlertRecipientsError(Exception):
    """An expected refusal: shown as one line, with no traceback."""


@dataclass(frozen=True, slots=True)
class AddResult:
    added: int
    already_there: int
    total: int


@dataclass(frozen=True, slots=True)
class RemoveResult:
    removed: int
    not_on_list: int
    total: int


def parse_by(value: str) -> str:
    text = unicodedata.normalize("NFC", value).strip()
    if not text or len(text) > MAX_BY_CHARS or len(text.splitlines()) != 1:
        raise argparse.ArgumentTypeError(f"--by must be one line of 1 to {MAX_BY_CHARS} characters")
    if any(unicodedata.category(char).startswith("C") for char in text):
        raise argparse.ArgumentTypeError("--by must not contain control characters")
    return text


def parse_emails(raw: Sequence[str]) -> list[str]:
    """Normalise every --email; one bad address refuses all, named by its position (from 1).

    The same address given twice counts once. Order is kept.
    """
    seen: dict[str, None] = {}
    for position, value in enumerate(raw, start=1):
        try:
            seen.setdefault(normalize_email_address(value))
        except ValueError as err:
            raise AlertRecipientsError(f"--email number {position}: {err}") from None
    return list(seen)


async def _require_tenant(db: AsyncSession, tenant_id: UUID, *, lock: bool = False) -> None:
    statement = select(Tenant.id).where(Tenant.id == tenant_id)
    if lock:
        # Serialises adds (and test) of one tenant, so the limit below is counted once at a time.
        statement = statement.with_for_update()
    if await db.scalar(statement) is None:
        raise UnknownTenantError(f"no tenant with id {tenant_id}")
    await bind_tenant(db, tenant_id)


async def list_recipients(db: AsyncSession, tenant_id: UUID) -> tuple[str, ...]:
    await _require_tenant(db, tenant_id)
    return await alert_emails.recipients(db, tenant_id)


async def add_recipients(
    db: AsyncSession, tenant_id: UUID, emails: Sequence[str], by: str
) -> AddResult:
    """Add the (already normalised) addresses; refuses all when the tenant would pass the limit."""
    await _require_tenant(db, tenant_id, lock=True)
    existing = set(await alert_emails.recipients(db, tenant_id))
    new = [email for email in emails if email not in existing]
    if len(existing) + len(new) > MAX_RECIPIENTS:
        raise AlertRecipientsError(
            f"a tenant has at most {MAX_RECIPIENTS} recipients: it has {len(existing)} and "
            f"{len(new)} would be added. Nothing was changed."
        )
    db.add_all(AlertRecipient(tenant_id=tenant_id, email=email, created_by=by) for email in new)
    await db.flush()
    return AddResult(len(new), len(emails) - len(new), len(existing) + len(new))


async def remove_recipients(
    db: AsyncSession, tenant_id: UUID, emails: Sequence[str]
) -> RemoveResult:
    await _require_tenant(db, tenant_id, lock=True)
    removed = set(
        await db.scalars(
            delete(AlertRecipient)
            .where(AlertRecipient.tenant_id == tenant_id, AlertRecipient.email.in_(emails))
            .returning(AlertRecipient.email)
        )
    )
    total = len(await alert_emails.recipients(db, tenant_id))
    return RemoveResult(len(removed), len(emails) - len(removed), total)


async def queue_test_email(db: AsyncSession, tenant_id: UUID) -> int:
    """Queue the labelled test email; returns how many recipients it will go to."""
    await _require_tenant(db, tenant_id)
    count = len(await alert_emails.recipients(db, tenant_id))
    if count == 0:
        raise AlertRecipientsError(
            "the tenant has no alert recipients: add one first. Nothing was queued."
        )
    alert_emails.queue_test(db, tenant_id)
    await db.flush()
    return count


async def _run(args: argparse.Namespace) -> None:
    # Every address is checked before the connection opens: a bad one writes nothing.
    emails = parse_emails(args.raw_emails) if args.command in ("add", "remove") else []
    engine = create_async_engine(
        OwnerDatabaseSettings().migration_database_url.get_secret_value(), poolclass=NullPool
    )
    try:
        async with AsyncSession(engine, sync_session_class=TenantSession) as db:
            match args.command:
                case "list":
                    # The operator asked for the addresses: the one place they are printed.
                    for email in await list_recipients(db, args.tenant_id):
                        print(email)
                case "add":
                    added = await add_recipients(db, args.tenant_id, emails, args.by)
                    await db.commit()
                    print(
                        f"Added {added.added}, already there {added.already_there}. "
                        f"The tenant has {added.total} recipient(s)."
                    )
                case "remove":
                    removed = await remove_recipients(db, args.tenant_id, emails)
                    await db.commit()
                    print(
                        f"Removed {removed.removed}, not on the list {removed.not_on_list}. "
                        f"The tenant has {removed.total} recipient(s)."
                    )
                case _:
                    count = await queue_test_email(db, args.tenant_id)
                    await db.commit()
                    print(
                        f"A test email is queued for {count} recipient(s). It is queued, not "
                        "sent: the connector worker sends it only when ALERT_EMAIL_MODE=live."
                    )
    finally:
        await engine.dispose()


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("list", "add", "remove", "test"):
        command = commands.add_parser(name)
        command.add_argument("--tenant-id", type=UUID, required=True)
        if name == "add":
            command.add_argument(
                "--by", type=parse_by, required=True, help="Who adds them (self-declared)."
            )
        if name in ("add", "remove"):
            command.add_argument(
                "--email", dest="raw_emails", action="append", required=True, metavar="ADDRESS"
            )
    return parser


def main(argv: Sequence[str] | None = None) -> None:
    parser = _parser()
    args = parser.parse_args(argv)
    try:
        asyncio.run(_run(args))
    except (AlertRecipientsError, UnknownTenantError) as err:
        print(f"error: {err}", file=sys.stderr)
        raise SystemExit(2) from None


if __name__ == "__main__":
    main()
