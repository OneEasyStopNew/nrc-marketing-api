"""Bind a SIMULATED Meta ad account to a social set, for demo testing of ads (NRC-52).

Usage (runs as the database owner, MIGRATION_DATABASE_URL, with the API's settings):
    uv run python -m scripts.seed_simulated_ad_account --tenant-id <tenant-uuid> \
        --social-set-id <set-uuid> --by <operator>

Only with APP_ENV=local or demo and ADS_MODE=simulator: binding a real ad account needs the Meta
ads login, and the ads simulator needs a bound account to create campaigns on. The account is
named "<name> (SIMULATED)", its id starts with 9000 like the simulator's ids, it is ACTIVE with no
spend cap and nothing spent, and its token is a placeholder sealed with TOKEN_ENCRYPTION_KEY (use
the API's key) that Meta would refuse. Runs still need the study's ad settings (IRB number,
monthly cap, same currency) like any other. Refused while AD_SPEND_SYNC_ENABLED=true: the spend
sync (scheduled and manual) always asks the real Meta, and a CONNECTED account with ads_read
would be sent to it. Switch the sync off first, and keep it off while the account is bound.
Running it again returns the same account; a set that already has another ad account (or a
disconnected one) is refused, never overwritten.
"""

import argparse
import asyncio
import json
import re
from datetime import UTC, datetime
from typing import Final
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.pool import NullPool

from app.core.config import NON_PRODUCTION_ENVS, OwnerDatabaseSettings, Settings, get_settings
from app.core.crypto import TokenCipher
from app.db.session import TenantSession, bind_tenant
from app.models import SocialSet, SocialSetAdAccount, Tenant
from app.models.channel_accounts import AccountState
from app.services.meta_ads import ACTIVE, seal_ad_account_token
from app.services.meta_graph import ADS_SCOPES

SIMULATED_AD_ACCOUNT_ID: Final = "900000000000003"
SIMULATED_SUFFIX: Final = " (SIMULATED)"
DEFAULT_NAME: Final = "Demo Ad Account"
DEFAULT_CURRENCY: Final = "USD"
DEFAULT_TIMEZONE: Final = "America/New_York"
# Meta's disable_reason 0: NONE.
NOT_DISABLED: Final = 0
# Not a token: a fixed placeholder, sealed like a real one so the decrypt path runs.
PLACEHOLDER_TOKEN: Final = "simulated-ad-account-token-not-valid-for-meta"  # noqa: S105
STATE_REASON: Final = (
    "SIMULATED ad account for demo testing (ADS_MODE=simulator): nothing reaches Meta or spends."
)
_CURRENCY = re.compile(r"[A-Z]{3}", re.ASCII)


class SimulatedAdAccountRefusedError(RuntimeError):
    # The environment may not hold a simulated ad account, or the set cannot take one.
    pass


def check_environment(settings: Settings) -> TokenCipher:
    """The cipher to seal the placeholder token with.

    Raises:
        SimulatedAdAccountRefusedError: not local/demo, not ADS_MODE=simulator, the ad spend
            sync is on, or no TOKEN_ENCRYPTION_KEY.
    """
    if settings.app_env not in NON_PRODUCTION_ENVS or settings.ads_mode != "simulator":
        raise SimulatedAdAccountRefusedError(
            "a simulated ad account needs APP_ENV=local or demo and ADS_MODE=simulator "
            f"(APP_ENV={settings.app_env!r}, ADS_MODE={settings.ads_mode!r})"
        )
    if settings.ad_spend_sync_enabled:
        raise SimulatedAdAccountRefusedError(
            "a simulated ad account needs AD_SPEND_SYNC_ENABLED=false: the spend sync always asks "
            "the real Meta and would call it with the simulated account "
            f"(AD_SPEND_SYNC_ENABLED={settings.ad_spend_sync_enabled})"
        )
    if settings.token_encryption_key is None:
        raise SimulatedAdAccountRefusedError("TOKEN_ENCRYPTION_KEY is required (use the API's key)")
    return TokenCipher(settings.token_encryption_key)


async def seed_simulated_ad_account(
    db: AsyncSession,
    settings: Settings,
    tenant_id: UUID,
    social_set_id: UUID,
    *,
    by: str,
    name: str = DEFAULT_NAME,
    currency: str = DEFAULT_CURRENCY,
) -> tuple[SocialSetAdAccount, bool]:
    """The set's simulated ad account and whether it was bound now. The caller commits.

    Raises:
        SimulatedAdAccountRefusedError: see check_environment; the tenant or set is unknown; the
            currency is not a three-letter code; or the set already has another ad account.
    """
    cipher = check_environment(settings)
    if not _CURRENCY.fullmatch(currency):
        raise SimulatedAdAccountRefusedError(f"currency must be like USD, got {currency!r}")
    if await db.get(Tenant, tenant_id) is None:
        raise SimulatedAdAccountRefusedError(f"no tenant with id {tenant_id}")
    await bind_tenant(db, tenant_id)
    social_set = await db.scalar(
        select(SocialSet.id).where(SocialSet.tenant_id == tenant_id, SocialSet.id == social_set_id)
    )
    if social_set is None:
        raise SimulatedAdAccountRefusedError(
            f"tenant {tenant_id} has no social set with id {social_set_id}"
        )
    existing = await db.scalar(
        select(SocialSetAdAccount).where(
            SocialSetAdAccount.tenant_id == tenant_id,
            SocialSetAdAccount.social_set_id == social_set_id,
        )
    )
    if existing is not None:
        if (
            existing.ad_account_id == SIMULATED_AD_ACCOUNT_ID
            and existing.state is not AccountState.DISCONNECTED
        ):
            return existing, False
        # A real binding, or a disconnected one, is someone's history: never replace it here.
        raise SimulatedAdAccountRefusedError(
            f"social set {social_set_id} already has ad account {existing.ad_account_id} "
            f"({existing.state.value}); use another set for the demo"
        )
    row = SocialSetAdAccount(
        tenant_id=tenant_id,
        social_set_id=social_set_id,
        ad_account_id=SIMULATED_AD_ACCOUNT_ID,
        name=f"{name.strip()}{SIMULATED_SUFFIX}",
        currency=currency,
        timezone_name=DEFAULT_TIMEZONE,
        account_status=ACTIVE,
        disable_reason=NOT_DISABLED,
        spend_cap=None,
        amount_spent=0,
        state=AccountState.CONNECTED,
        state_reason=STATE_REASON,
        granted_scopes=list(ADS_SCOPES),
        missing_permissions=[],
        connected_by=by,
        connected_at=datetime.now(UTC),
    )
    db.add(row)
    # The token is bound to the row id, which exists only after the insert.
    await db.flush()
    row.token_encrypted = seal_ad_account_token(cipher, row, PLACEHOLDER_TOKEN)
    await db.flush()
    return row, True


async def _run(
    tenant_id: UUID, social_set_id: UUID, by: str, name: str, currency: str
) -> dict[str, object]:
    settings = get_settings()
    engine = create_async_engine(
        OwnerDatabaseSettings().migration_database_url.get_secret_value(), poolclass=NullPool
    )
    try:
        async with AsyncSession(engine, sync_session_class=TenantSession) as db:
            row, created = await seed_simulated_ad_account(
                db, settings, tenant_id, social_set_id, by=by, name=name, currency=currency
            )
            result: dict[str, object] = {
                "tenant_id": str(tenant_id),
                "social_set_id": str(social_set_id),
                "ad_account_row_id": str(row.id),
                "name": row.name,
                "currency": row.currency,
                "created": created,
            }
            await db.commit()
    finally:
        await engine.dispose()
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    parser.add_argument("--tenant-id", type=UUID, required=True)
    parser.add_argument("--social-set-id", type=UUID, required=True)
    parser.add_argument("--by", required=True, help="Who bound it (kept on the account).")
    parser.add_argument("--name", default=DEFAULT_NAME, help="Shown with a (SIMULATED) suffix.")
    parser.add_argument(
        "--currency", default=DEFAULT_CURRENCY, help="Must match the study's ad settings."
    )
    args = parser.parse_args()
    try:
        result = asyncio.run(
            _run(args.tenant_id, args.social_set_id, args.by, args.name, args.currency)
        )
    except SimulatedAdAccountRefusedError as err:
        parser.error(str(err))
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
