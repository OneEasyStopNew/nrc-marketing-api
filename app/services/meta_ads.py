"""The Meta ad account of each social set (NRC-51).

An admin runs a separate ads login (ads_read, ads_management, business_management), picks one of
the ad accounts it lists and binds it to a social set. Organic connect (NRC-13) never asks for
these permissions and is unaffected by them. Everything here reads from Meta; nothing creates,
edits or pauses ads, and nothing can spend.

The token kept for an ad account is the admin's long-lived user token, encrypted with the
context "meta-ad-account:<tenant>:<row id>". It never appears in a response or a log line.
"""

import logging
from collections.abc import Mapping
from datetime import UTC, datetime
from types import MappingProxyType
from typing import Final
from uuid import UUID, uuid4

from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.access import TenantContext
from app.core.crypto import TokenCipher, TokenDecryptError
from app.core.errors import (
    AccountNotOfferedError,
    ConnectSessionClosedError,
    DependencyUnavailableError,
    NotFoundError,
)
from app.models import SocialSet, SocialSetAdAccount
from app.models.channel_accounts import AccountState, ConnectPurpose, ConnectStatus
from app.models.social_access import AccessEventAction
from app.schemas.ad_accounts import (
    NEAR_CAP_PCT,
    AdAccountBindRequest,
    AdAccountCapabilities,
    AdAccountFacts,
    AdAccountHealthRead,
    AdAccountPaymentRead,
    MetaAdsConnectionRead,
    PaymentState,
    RejectedAdRead,
    SocialSetAdAccountRead,
)
from app.schemas.channel_accounts import MetaConnectStart, MetaConnectStarted
from app.services.account_access import record_event
from app.services.channel_accounts import (
    PUBLISHABLE,
    MetaConfig,
    own_session,
    session_context,
    start_connect,
)
from app.services.meta_graph import (
    ADS_SCOPES,
    MetaAdAccount,
    MetaAdsGraph,
    MetaGraphError,
    RejectedAd,
    TokenInfo,
)

logger = logging.getLogger(__name__)

# Meta's AdAccount account_status and disable_reason values (Marketing API AdAccount reference).
ACCOUNT_STATUS: Final[Mapping[int, str]] = MappingProxyType(
    {
        1: "ACTIVE",
        2: "DISABLED",
        3: "UNSETTLED",
        7: "PENDING_RISK_REVIEW",
        8: "PENDING_SETTLEMENT",
        9: "IN_GRACE_PERIOD",
        100: "PENDING_CLOSURE",
        101: "CLOSED",
        201: "ANY_ACTIVE",
        202: "ANY_CLOSED",
    }
)
DISABLE_REASON: Final[Mapping[int, str]] = MappingProxyType(
    {
        0: "NONE",
        1: "ADS_INTEGRITY_POLICY",
        2: "ADS_IP_REVIEW",
        3: "RISK_PAYMENT",
        4: "GRAY_ACCOUNT_SHUT_DOWN",
        5: "ADS_AFC_REVIEW",
        6: "BUSINESS_INTEGRITY_RAR",
        7: "PERMANENT_CLOSE",
        8: "UNUSED_RESELLER_ACCOUNT",
        9: "UNUSED_ACCOUNT",
        10: "UMBRELLA_AD_ACCOUNT",
        11: "BUSINESS_MANAGER_INTEGRITY_POLICY",
        12: "MISREPRESENTED_AD_ACCOUNT",
        13: "AOAB_DESHARE_LEGAL_ENTITY",
        14: "CTX_THREAD_REVIEW",
        15: "COMPROMISED_AD_ACCOUNT",
    }
)
ACTIVE: Final = 1
# account_status values that mean Meta could not charge the payment method.
PAYMENT_FAILED_STATUSES: Final = frozenset({3, 8, 9})
DISABLED: Final = 2
RISK_PAYMENT: Final = 3
UNDER_REVIEW_STATUSES: Final = frozenset({7})
CLOSED_STATUSES: Final = frozenset({100, 101})
# Meta's Billing & payments page for one ad account (funds, payment methods, receipts).
BILLING_URL: Final = (
    "https://business.facebook.com/billing_hub/payment_settings/?asset_id={account}"
)
SPEND_CAP_REACHED: Final = (
    "The account spending limit set in Meta is used up; Meta pauses every campaign of the "
    "account until it is raised or reset there."
)
# Graph error 100: the object does not exist or this token can no longer load it.
OBJECT_NOT_REACHABLE: Final = 100
READ_SCOPE: Final = "ads_read"
MANAGE_SCOPE: Final = "ads_management"


def _now() -> datetime:
    return datetime.now(UTC)


def _token_context(tenant_id: UUID, row_id: UUID) -> str:
    return f"meta-ad-account:{tenant_id}:{row_id}"


def seal_ad_account_token(cipher: TokenCipher, row: SocialSetAdAccount, token: str) -> str:
    # The token encrypted at rest, bound to the tenant and this row (ad_account_token opens it).
    return cipher.encrypt(token, context=_token_context(row.tenant_id, row.id))


def ad_account_token(cipher: TokenCipher, row: SocialSetAdAccount) -> SecretStr:
    """The bound admin's token, for Marketing API calls on this ad account (NRC-52).

    Raises:
        TokenDecryptError: no token is stored (disconnected) or it does not open with this key.
    """
    if row.token_encrypted is None:
        raise TokenDecryptError("no token is stored for this ad account")
    return SecretStr(
        cipher.decrypt(row.token_encrypted, context=_token_context(row.tenant_id, row.id))
    )


def derive_state(missing: list[str], config: MetaConfig) -> tuple[AccountState, str | None]:
    """The NRC-13 states, for an ad account. Standard access through app roles is enough."""
    if missing:
        return (
            AccountState.PERMISSION_MISSING,
            f"Meta did not grant: {', '.join(sorted(missing))}. Connect the ad account again "
            "and allow them.",
        )
    if config.mode == "development":
        return (
            AccountState.TEST_ONLY,
            "The Meta app is in development mode: only ad accounts of people with a role on the "
            "app can be used.",
        )
    if config.ads_access == "in_review":
        return (
            AccountState.PENDING_APP_REVIEW,
            "Advanced Access for the ads permissions is in Meta App Review.",
        )
    return AccountState.CONNECTED, None


def _name(names: Mapping[int, str], value: object) -> str:
    return names.get(value, "UNKNOWN") if isinstance(value, int) else "UNKNOWN"


def _facts(source: MetaAdAccount | SocialSetAdAccount) -> dict[str, object]:
    account_id = source.account_id if isinstance(source, MetaAdAccount) else source.ad_account_id
    return {
        "ad_account_id": account_id,
        "name": source.name,
        "currency": source.currency,
        "timezone_name": source.timezone_name,
        "account_status": source.account_status,
        "account_status_name": _name(ACCOUNT_STATUS, source.account_status),
        "disable_reason": source.disable_reason,
        "disable_reason_name": _name(DISABLE_REASON, source.disable_reason),
        "spend_cap": source.spend_cap,
        "amount_spent": source.amount_spent,
        "business_id": source.business_id,
        "business_name": source.business_name,
    }


def capabilities(row: SocialSetAdAccount) -> AdAccountCapabilities:
    usable = row.state in PUBLISHABLE
    granted = set(row.granted_scopes)
    reasons: list[str] = []
    if not usable:
        reasons.append(f"The ad account is {row.state.value}.")
    reasons.extend(
        f"Meta did not grant {scope}."
        for scope in (READ_SCOPE, MANAGE_SCOPE)
        if scope not in granted
    )
    manage = usable and MANAGE_SCOPE in granted
    if row.account_status != ACTIVE:
        status = _name(ACCOUNT_STATUS, row.account_status)
        reasons.append(f"Meta reports the ad account as {status}; ads will not deliver.")
    capped = spend_cap_reached(row)
    if capped:
        reasons.append(SPEND_CAP_REACHED)
    return AdAccountCapabilities(
        read_ads=usable and READ_SCOPE in granted,
        manage_ads=manage,
        can_deliver=manage and row.account_status == ACTIVE and not capped,
        reasons=reasons,
    )


def spend_cap_reached(row: SocialSetAdAccount) -> bool:
    """The account spending limit set in Meta is used up, as of the last check: Meta pauses every
    campaign of the account, even an ACTIVE one, until the limit is raised or reset there."""
    # Meta reports spend_cap 0 for an account without a limit.
    cap = row.spend_cap
    return cap is not None and cap > 0 and row.amount_spent >= cap


def payment(row: SocialSetAdAccount) -> AdAccountPaymentRead:
    """Payment state and spend against the account limit, from the last check.

    Nothing here calls Meta or changes money; billing_url sends the admin to Meta to fix it.
    """
    status, reason = row.account_status, row.disable_reason
    message: str | None = None
    if status == ACTIVE:
        state = PaymentState.OK
    elif status in PAYMENT_FAILED_STATUSES or (status == DISABLED and reason == RISK_PAYMENT):
        state = PaymentState.PAYMENT_FAILED
        message = (
            "Meta could not charge the ad account's payment method, so ads stop until it is "
            "paid. Fix it in Meta's billing settings."
        )
    elif status in UNDER_REVIEW_STATUSES:
        state = PaymentState.UNDER_REVIEW
        message = "Meta is reviewing the ad account; ads will not deliver until it is cleared."
    elif status == DISABLED:
        state = PaymentState.DISABLED
        message = (
            f"Meta disabled the ad account ({_name(DISABLE_REASON, reason)}). "
            "Check Account Quality in Meta Business Suite."
        )
    elif status in CLOSED_STATUSES:
        state = PaymentState.CLOSED
        message = "The ad account is closed in Meta."
    else:
        state = PaymentState.UNKNOWN
        message = f"Meta reports the ad account as {_name(ACCOUNT_STATUS, status)}."
    # Meta reports spend_cap 0 for an account without a limit.
    cap = row.spend_cap or None
    remaining = None if cap is None else max(0, cap - row.amount_spent)
    used_pct = None if cap is None else (row.amount_spent * 100) // cap
    near = used_pct is not None and used_pct >= NEAR_CAP_PCT
    if state is PaymentState.OK and spend_cap_reached(row):
        message = SPEND_CAP_REACHED
    return AdAccountPaymentRead(
        state=state,
        message=message,
        spend_cap=cap,
        amount_spent=row.amount_spent,
        remaining_before_cap=remaining,
        cap_used_pct=used_pct,
        near_cap=near,
        billing_url=BILLING_URL.format(account=row.ad_account_id),
    )


def to_read(row: SocialSetAdAccount) -> SocialSetAdAccountRead:
    return SocialSetAdAccountRead.model_validate(
        {
            **_facts(row),
            "id": row.id,
            "social_set_id": row.social_set_id,
            "state": row.state,
            "state_reason": row.state_reason,
            "permissions": sorted(row.granted_scopes),
            "missing_permissions": list(row.missing_permissions),
            "connected_by": row.connected_by,
            "connected_at": row.connected_at,
            "expires_at": row.token_expires_at,
            "last_checked_at": row.last_checked_at,
            "disconnected_at": row.disconnected_at,
            "capabilities": capabilities(row),
            "payment": payment(row),
        }
    )


async def start_ads_connect(
    db: AsyncSession, ctx: TenantContext, config: MetaConfig, body: MetaConnectStart
) -> MetaConnectStarted:
    return await start_connect(db, ctx, config, body, purpose=ConnectPurpose.ADS)


async def get_ads_connection(
    db: AsyncSession, ctx: TenantContext, connection_id: UUID
) -> MetaAdsConnectionRead:
    session = await own_session(db, ctx, connection_id, purpose=ConnectPurpose.ADS)
    granted = set(session.granted_scopes or [])
    waiting = session.status is ConnectStatus.AWAITING_SELECTION
    return MetaAdsConnectionRead(
        connection_id=session.id,
        status=session.status,
        error_code=session.error_code,
        expires_at=session.expires_at,
        permissions=sorted(granted & set(ADS_SCOPES)),
        missing_permissions=[s for s in ADS_SCOPES if s not in granted]
        if session.granted_scopes is not None
        else [],
        ad_accounts=[
            AdAccountFacts.model_validate(
                {
                    **item,
                    "account_status_name": _name(ACCOUNT_STATUS, item["account_status"]),
                    "disable_reason_name": _name(DISABLE_REASON, item["disable_reason"]),
                }
            )
            for item in (session.candidates or [])
        ]
        if waiting
        else [],
    )


async def _social_set(db: AsyncSession, ctx: TenantContext, set_id: UUID) -> None:
    found = await db.scalar(
        select(SocialSet.id).where(SocialSet.tenant_id == ctx.tenant_id, SocialSet.id == set_id)
    )
    if found is None:
        raise NotFoundError("Social set not found.")


async def _row(
    db: AsyncSession, ctx: TenantContext, set_id: UUID, *, lock: bool = False
) -> SocialSetAdAccount:
    query = select(SocialSetAdAccount).where(
        SocialSetAdAccount.tenant_id == ctx.tenant_id,
        SocialSetAdAccount.social_set_id == set_id,
    )
    row = await db.scalar(query.with_for_update() if lock else query)
    if row is None:
        raise NotFoundError("This social set has no ad account.")
    return row


async def get_ad_account(
    db: AsyncSession, ctx: TenantContext, set_id: UUID
) -> SocialSetAdAccountRead:
    return to_read(await _row(db, ctx, set_id))


async def _claim(
    db: AsyncSession, ctx: TenantContext, set_id: UUID, account: MetaAdAccount
) -> SocialSetAdAccount:
    # Insert-if-absent, then lock: two admins binding the same set at once end up on one row.
    # The placeholder values are overwritten by _apply_facts()/_apply_access() before commit.
    await db.execute(
        pg_insert(SocialSetAdAccount)
        .values(
            id=uuid4(),
            tenant_id=ctx.tenant_id,
            social_set_id=set_id,
            ad_account_id=account.account_id,
            name=account.name,
            currency=account.currency,
            timezone_name=account.timezone_name,
            account_status=account.account_status,
            disable_reason=account.disable_reason,
            amount_spent=account.amount_spent,
            state=AccountState.DISCONNECTED,
            connected_by=ctx.principal.sub,
            connected_at=_now(),
        )
        .on_conflict_do_nothing(index_elements=["tenant_id", "social_set_id"])
    )
    return (
        await db.scalars(
            select(SocialSetAdAccount)
            .where(
                SocialSetAdAccount.tenant_id == ctx.tenant_id,
                SocialSetAdAccount.social_set_id == set_id,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).one()


def _apply_facts(row: SocialSetAdAccount, account: MetaAdAccount) -> None:
    row.ad_account_id = account.account_id
    row.name = account.name
    row.currency = account.currency
    row.timezone_name = account.timezone_name
    row.account_status = account.account_status
    row.disable_reason = account.disable_reason
    row.spend_cap = account.spend_cap
    row.amount_spent = account.amount_spent
    row.business_id = account.business_id
    row.business_name = account.business_name


def _apply_access(row: SocialSetAdAccount, info: TokenInfo, config: MetaConfig) -> None:
    missing = [scope for scope in ADS_SCOPES if scope not in info.scopes]
    row.state, row.state_reason = derive_state(missing, config)
    row.granted_scopes = sorted(info.scopes & set(ADS_SCOPES))
    row.missing_permissions = missing
    row.token_expires_at = info.expires_at


async def bind_ad_account(
    db: AsyncSession,
    ctx: TenantContext,
    config: MetaConfig,
    graph: MetaAdsGraph,
    set_id: UUID,
    body: AdAccountBindRequest,
) -> SocialSetAdAccountRead:
    """Bind one ad account from a finished ads login to the social set, replacing any earlier one.

    Raises:
        NotFoundError: the login is not the caller's ads login, or the set is not in the tenant.
        ConnectSessionClosedError: the login already bound, failed or expired.
        AccountNotOfferedError: the login did not list this ad account (or no longer reaches it).
        DependencyUnavailableError: Meta did not answer.
    """
    session = await own_session(db, ctx, body.connection_id, purpose=ConnectPurpose.ADS, lock=True)
    if session.status is not ConnectStatus.AWAITING_SELECTION:
        raise ConnectSessionClosedError(details={"status": session.status.value})
    if session.expires_at <= _now() or session.user_token_encrypted is None:
        raise ConnectSessionClosedError(details={"status": "expired"})
    offered = {str(item["ad_account_id"]) for item in (session.candidates or [])}
    if body.ad_account_id not in offered:
        raise AccountNotOfferedError(details={"ad_account_id": body.ad_account_id})
    await _social_set(db, ctx, set_id)
    try:
        token = SecretStr(
            config.cipher.decrypt(
                session.user_token_encrypted,
                context=session_context(session.tenant_id, session.id),
            )
        )
    except TokenDecryptError:
        raise ConnectSessionClosedError(details={"status": "expired"}) from None
    try:
        # Fresh facts and permissions: nothing from the callback is trusted for binding.
        info = await graph.debug_token(token)
        account = await graph.ad_account(token, body.ad_account_id)
    except MetaGraphError as exc:
        logger.warning("meta ad account bind failed: code=%s subcode=%s", exc.code, exc.subcode)
        if exc.code == OBJECT_NOT_REACHABLE:
            # Unknown object or no permission on it any more: access was removed in between.
            raise AccountNotOfferedError(details={"ad_account_id": body.ad_account_id}) from None
        raise DependencyUnavailableError("Meta did not answer; try again.") from None
    if not info.is_valid:
        raise ConnectSessionClosedError(details={"status": "expired"})

    row = await _claim(db, ctx, set_id, account)
    previous = row.ad_account_id if row.state is not AccountState.DISCONNECTED else None
    _apply_facts(row, account)
    _apply_access(row, info, config)
    row.token_encrypted = config.cipher.encrypt(
        token.get_secret_value(), context=_token_context(row.tenant_id, row.id)
    )
    now = _now()
    row.meta_user_id = session.meta_user_id
    row.connected_by = ctx.principal.sub
    row.connected_at = now
    row.last_checked_at = now
    row.disconnected_at = None
    row.disconnected_by = None
    row.updated_at = now
    session.status = ConnectStatus.COMPLETED
    session.completed_at = now
    session.user_token_encrypted = None
    await record_event(
        db,
        ctx.tenant_id,
        AccessEventAction.AD_ACCOUNT_BOUND,
        actor=ctx.principal.sub,
        social_set_id=set_id,
        details={
            "ad_account_id": row.ad_account_id,
            "state": row.state.value,
            "replaced_ad_account_id": previous if previous != row.ad_account_id else None,
        },
    )
    await db.commit()
    return to_read(row)


async def disconnect_ad_account(
    db: AsyncSession, ctx: TenantContext, set_id: UUID
) -> SocialSetAdAccountRead:
    """Unbind the set's ad account and forget its token. Idempotent; ads on Meta are untouched."""
    row = await _row(db, ctx, set_id, lock=True)
    if row.state is not AccountState.DISCONNECTED:
        now = _now()
        row.state = AccountState.DISCONNECTED
        row.state_reason = "Disconnected in Marketing. Connect an ad account again to use ads."
        row.token_encrypted = None
        row.token_expires_at = None
        row.disconnected_by = ctx.principal.sub
        row.disconnected_at = now
        row.updated_at = now
        await record_event(
            db,
            ctx.tenant_id,
            AccessEventAction.AD_ACCOUNT_UNBOUND,
            actor=ctx.principal.sub,
            social_set_id=set_id,
            details={"ad_account_id": row.ad_account_id},
        )
    await db.commit()
    return to_read(row)


def _rejection(ad: RejectedAd) -> RejectedAdRead:
    return RejectedAdRead(
        ad_id=ad.ad_id, name=ad.name, effective_status=ad.effective_status, reasons=list(ad.reasons)
    )


async def check_ad_account(
    db: AsyncSession, ctx: TenantContext, config: MetaConfig, graph: MetaAdsGraph, set_id: UUID
) -> AdAccountHealthRead:
    """Ask Meta for the token, account status, disable reason and recently disapproved ads.

    When Meta does not answer, nothing changes and DependencyUnavailableError is raised.
    """
    row = await _row(db, ctx, set_id, lock=True)
    if row.state is AccountState.DISCONNECTED or row.token_encrypted is None:
        # Read before the rollback, which expires the row's attributes.
        unchanged = AdAccountHealthRead(
            ad_account=to_read(row), checked=False, recent_rejections=[]
        )
        await db.rollback()
        return unchanged
    before = (row.state, row.account_status, row.disable_reason, tuple(row.missing_permissions))
    rejections: list[RejectedAd] = []
    info: TokenInfo | None = None
    try:
        token = SecretStr(
            config.cipher.decrypt(
                row.token_encrypted, context=_token_context(row.tenant_id, row.id)
            )
        )
        info = await graph.debug_token(token)
        if info.is_valid:
            _apply_facts(row, await graph.ad_account(token, row.ad_account_id))
            if READ_SCOPE in info.scopes:
                rejections = await graph.rejected_ads(token, row.ad_account_id)
    except TokenDecryptError:
        info = None
    except MetaGraphError as exc:
        if not exc.token_invalid:
            logger.warning("meta ad check failed: code=%s subcode=%s", exc.code, exc.subcode)
            await db.rollback()
            raise DependencyUnavailableError("Meta did not answer; try again.") from None
        info = None

    now = _now()
    if info is None or not info.is_valid:
        expired = info is not None and info.expires_at is not None and info.expires_at <= now
        row.state = AccountState.EXPIRED if expired else AccountState.REVOKED
        row.state_reason = (
            "Meta access has expired. Connect the ad account again."
            if expired
            else "Meta no longer accepts this access (removed or password changed). Connect "
            "the ad account again."
        )
    else:
        _apply_access(row, info, config)
    row.last_checked_at = now
    row.updated_at = now
    after = (row.state, row.account_status, row.disable_reason, tuple(row.missing_permissions))
    if after != before:
        await record_event(
            db,
            ctx.tenant_id,
            AccessEventAction.AD_ACCOUNT_STATE_CHANGED,
            actor=None,
            social_set_id=set_id,
            details={
                "ad_account_id": row.ad_account_id,
                "from_state": before[0].value,
                "to_state": row.state.value,
                "account_status": row.account_status,
                "disable_reason": row.disable_reason,
                "missing_permissions": list(row.missing_permissions),
            },
        )
    await db.commit()
    return AdAccountHealthRead(
        ad_account=to_read(row),
        checked=True,
        recent_rejections=[_rejection(ad) for ad in rejections],
    )
