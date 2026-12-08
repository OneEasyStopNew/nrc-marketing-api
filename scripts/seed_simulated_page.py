"""Add a SIMULATED Facebook Page to a tenant, for the demo fallback (NRC-49).

Usage (runs as the database owner, MIGRATION_DATABASE_URL, with the worker's settings):
    uv run python -m scripts.seed_simulated_page --tenant-id <tenant-uuid> --by <operator>

Only with APP_ENV=local or demo and PUBLISHING_MODE=simulator: without a Meta app nobody can
connect a real Page, and the simulator needs an account to publish to. The account is named
"<name> (SIMULATED)", its Page id starts with 9000 like the simulator's ids, and its token is a
placeholder sealed with TOKEN_ENCRYPTION_KEY (use the worker's key) that Meta would refuse. It is
otherwise an ordinary connected account: put it in a social set and grant a group PUBLISH on it
(admin API) before anyone publishes to it. Running it again returns the same account.
"""

import argparse
import asyncio
import json
from datetime import UTC, datetime
from typing import Final
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.pool import NullPool

from app.core.config import NON_PRODUCTION_ENVS, OwnerDatabaseSettings, Settings, get_settings
from app.core.crypto import TokenCipher
from app.db.session import TenantSession, bind_tenant
from app.models import ChannelAccount, Tenant
from app.models.channel_accounts import AccountChannel, AccountState
from app.services.channel_accounts import CAPABILITY_VERSION, seal_account_token
from app.services.meta_graph import FACEBOOK_SCOPES

SIMULATED_PAGE_ID: Final = "900000000000001"
SIMULATED_SUFFIX: Final = " (SIMULATED)"
DEFAULT_NAME: Final = "Demo Clinic Page"
# Not a token: a fixed placeholder, sealed like a real one so the worker's decrypt path runs.
PLACEHOLDER_TOKEN: Final = "simulated-page-token-not-valid-for-meta"  # noqa: S105
STATE_REASON: Final = (
    "SIMULATED Page for the demo fallback (PUBLISHING_MODE=simulator): posts never reach Facebook."
)


class SimulatedPageRefusedError(RuntimeError):
    # The environment may not hold simulated accounts, or the tenant is unknown.
    pass


def check_environment(settings: Settings) -> TokenCipher:
    """The cipher to seal the placeholder token with.

    Raises:
        SimulatedPageRefusedError: not local/demo, not PUBLISHING_MODE=simulator, or no
            TOKEN_ENCRYPTION_KEY.
    """
    if settings.app_env not in NON_PRODUCTION_ENVS or settings.publishing_mode != "simulator":
        raise SimulatedPageRefusedError(
            "a simulated Page needs APP_ENV=local or demo and PUBLISHING_MODE=simulator "
            f"(APP_ENV={settings.app_env!r}, PUBLISHING_MODE={settings.publishing_mode!r})"
        )
    if settings.token_encryption_key is None:
        raise SimulatedPageRefusedError("TOKEN_ENCRYPTION_KEY is required (use the worker's key)")
    return TokenCipher(settings.token_encryption_key)


async def seed_simulated_page(
    db: AsyncSession,
    settings: Settings,
    tenant_id: UUID,
    *,
    by: str,
    name: str = DEFAULT_NAME,
) -> tuple[ChannelAccount, bool]:
    """The tenant's simulated Facebook Page and whether it was created now. The caller commits.

    Raises:
        SimulatedPageRefusedError: see check_environment, or no tenant has this id.
    """
    cipher = check_environment(settings)
    if await db.get(Tenant, tenant_id) is None:
        raise SimulatedPageRefusedError(f"no tenant with id {tenant_id}")
    await bind_tenant(db, tenant_id)
    existing = await db.scalar(
        select(ChannelAccount).where(
            ChannelAccount.tenant_id == tenant_id,
            ChannelAccount.channel == AccountChannel.FACEBOOK,
            ChannelAccount.provider_account_id == SIMULATED_PAGE_ID,
        )
    )
    if existing is not None:
        return existing, False
    account = ChannelAccount(
        tenant_id=tenant_id,
        channel=AccountChannel.FACEBOOK,
        provider_account_id=SIMULATED_PAGE_ID,
        page_id=SIMULATED_PAGE_ID,
        name=f"{name.strip()}{SIMULATED_SUFFIX}",
        state=AccountState.CONNECTED,
        state_reason=STATE_REASON,
        granted_scopes=list(FACEBOOK_SCOPES),
        missing_permissions=[],
        capability_version=CAPABILITY_VERSION,
        connected_by=by,
        connected_at=datetime.now(UTC),
    )
    db.add(account)
    await db.flush()
    account.token_encrypted = seal_account_token(cipher, account, PLACEHOLDER_TOKEN)
    await db.flush()
    return account, True


async def _run(tenant_id: UUID, by: str, name: str) -> dict[str, object]:
    settings = get_settings()
    engine = create_async_engine(
        OwnerDatabaseSettings().migration_database_url.get_secret_value(), poolclass=NullPool
    )
    try:
        async with AsyncSession(engine, sync_session_class=TenantSession) as db:
            account, created = await seed_simulated_page(db, settings, tenant_id, by=by, name=name)
            result: dict[str, object] = {
                "tenant_id": str(tenant_id),
                "channel_account_id": str(account.id),
                "name": account.name,
                "created": created,
            }
            await db.commit()
    finally:
        await engine.dispose()
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    parser.add_argument("--tenant-id", type=UUID, required=True)
    parser.add_argument("--by", required=True, help="Who added it (kept on the account).")
    parser.add_argument("--name", default=DEFAULT_NAME, help="Shown with a (SIMULATED) suffix.")
    args = parser.parse_args()
    try:
        result = asyncio.run(_run(args.tenant_id, args.by, args.name))
    except SimulatedPageRefusedError as err:
        parser.error(str(err))
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
