"""Connecting Threads profiles (NRC-34), their token lifecycle and the pre-dispatch check.

Accounts are rows in channel_accounts (channel "threads"), so the shared list, social sets,
access groups and the dispatch gate (NRC-31) treat them like every other channel. The login is
the same shape as NRC-13's Meta login: an OAuth state stored only as a hash, single use, bound
to the tenant and to the admin who started it; nothing is bound until that admin confirms the
profile the login returned.
"""

import hashlib
import logging
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Final
from urllib.parse import urlencode
from uuid import UUID, uuid4

from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.access import TenantContext
from app.core.config import Settings
from app.core.crypto import TokenCipher, TokenDecryptError
from app.core.errors import (
    AccountNotOfferedError,
    AccountNotPublishableError,
    ConnectSessionClosedError,
    DependencyUnavailableError,
    FeatureNotAvailableError,
    NotFoundError,
)
from app.db.session import bind_tenant
from app.models import ChannelAccount, ThreadsConnectSession
from app.models.channel_accounts import AccountChannel, AccountState, ConnectStatus
from app.schemas.channel_accounts import ChannelAccountRead
from app.schemas.threads import (
    ThreadsConfirmRequest,
    ThreadsConnectionRead,
    ThreadsConnectStart,
    ThreadsConnectStarted,
    ThreadsProfileCandidate,
)
from app.services import account_access
from app.services.channel_accounts import PUBLISHABLE, to_read
from app.services.channel_capabilities.threads import RECORD
from app.services.threads_api import (
    LongLivedToken,
    ThreadsApi,
    ThreadsApiError,
    ThreadsProfile,
    ThreadsTokenInfo,
)
from app.services.threads_publishing import ThreadsPublishTarget

logger = logging.getLogger(__name__)

CALLBACK_PATH: Final = "/webhooks/threads/oauth/callback"
REQUIRED_SCOPES: Final = RECORD.scopes
# A long-lived token lives 60 days and may be refreshed once it is 24 hours old. Refreshing when
# 30 days are left keeps it valid with margin and is always past the 24-hour minimum.
REFRESH_WHEN_LEFT: Final = timedelta(days=30)


@dataclass(frozen=True, slots=True)
class ThreadsConfig:
    # Everything connecting needs, present only when every setting is filled in.
    app_id: str
    redirect_uri: str
    authorize_url: str
    web_app_url: str
    ttl: timedelta
    mode: str
    cipher: TokenCipher


def threads_config(settings: Settings) -> ThreadsConfig | None:
    if not (
        settings.threads_app_id
        and settings.threads_app_secret
        and settings.threads_oauth_redirect_uri
        and settings.web_app_url
        and settings.token_encryption_key
    ):
        return None
    return ThreadsConfig(
        app_id=settings.threads_app_id,
        redirect_uri=str(settings.threads_oauth_redirect_uri),
        authorize_url=str(settings.threads_authorize_url),
        web_app_url=str(settings.web_app_url).rstrip("/"),
        ttl=timedelta(seconds=settings.threads_connect_ttl_seconds),
        mode=settings.threads_app_mode,
        cipher=TokenCipher(settings.token_encryption_key),
    )


def require_threads_config(config: ThreadsConfig | None) -> ThreadsConfig:
    if config is None:
        raise FeatureNotAvailableError("Connecting Threads accounts is not configured here yet.")
    return config


def _hash(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


def _now() -> datetime:
    return datetime.now(UTC)


def _session_context(tenant_id: UUID, session_id: UUID) -> str:
    return f"threads-connect:{tenant_id}:{session_id}"


def account_token_context(tenant_id: UUID, account_id: UUID) -> str:
    # The same record binding every channel uses (NRC-13, docs/social-accounts.md).
    return f"channel-account:{tenant_id}:{account_id}"


def derive_state(missing: list[str], mode: str) -> tuple[AccountState, str | None]:
    if missing:
        return (
            AccountState.PERMISSION_MISSING,
            f"Threads did not grant: {', '.join(sorted(missing))}. Reconnect and allow them.",
        )
    if mode == "development":
        return (
            AccountState.TEST_ONLY,
            "The Threads app has no Advanced Access yet: only its Threads testers can publish.",
        )
    if mode == "in_review":
        return (
            AccountState.PENDING_APP_REVIEW,
            "App Review for threads_content_publish is pending; publishing is blocked until "
            "Meta approves it.",
        )
    return AccountState.CONNECTED, None


def _missing(granted: frozenset[str]) -> list[str]:
    return [scope for scope in REQUIRED_SCOPES if scope not in granted]


def _token_expiry(token: LongLivedToken, info: ThreadsTokenInfo) -> datetime | None:
    # Whichever ends first: the token, or the person's 90-day permission grant.
    ends = [when for when in (token.expires_at, info.data_access_expires_at) if when is not None]
    return min(ends) if ends else None


# ---- starting the login and the callback


async def start_connect(
    db: AsyncSession,
    ctx: TenantContext,
    config: ThreadsConfig,
    body: ThreadsConnectStart,
    *,
    reconnect_account_id: UUID | None = None,
) -> ThreadsConnectStarted:
    if reconnect_account_id is not None:
        await _threads_account(db, ctx.tenant_id, reconnect_account_id)
    secret = secrets.token_urlsafe(32)
    session = ThreadsConnectSession(
        tenant_id=ctx.tenant_id,
        state_hash=_hash(secret),
        initiated_by=ctx.principal.sub,
        reconnect_account_id=reconnect_account_id,
        return_path=body.return_path,
        status=ConnectStatus.WAITING_FOR_META,
        expires_at=_now() + config.ttl,
    )
    db.add(session)
    await db.flush()
    query = urlencode(
        {
            "client_id": config.app_id,
            "redirect_uri": config.redirect_uri,
            "scope": ",".join(REQUIRED_SCOPES),
            "response_type": "code",
            # Tenant in clear so the callback can scope its lookup; the secret proves it.
            "state": f"{ctx.tenant_id.hex}.{secret}",
        }
    )
    await db.commit()
    return ThreadsConnectStarted(
        connection_id=session.id,
        authorization_url=f"{config.authorize_url}?{query}",
        expires_at=session.expires_at,
    )


def _landing(config: ThreadsConfig, path: str, **params: str) -> str:
    return f"{config.web_app_url}{path}?{urlencode(params)}"


async def handle_callback(
    db: AsyncSession,
    config: ThreadsConfig,
    api: ThreadsApi,
    *,
    state: str | None,
    code: str | None,
    error: str | None,
) -> str:
    """Finish the Threads side of a login and return where to send the browser.

    The answer never carries a token. A state that is unknown, already used or malformed gets a
    generic failure and changes nothing (Threads is not called).
    """
    tenant_hex, _, secret = (state or "").partition(".")
    try:
        tenant_id = UUID(hex=tenant_hex)
    except ValueError:
        return _landing(config, "/accounts", threads_connect="failed", reason="invalid_state")
    await bind_tenant(db, tenant_id)
    session = await db.scalar(
        select(ThreadsConnectSession)
        .where(
            ThreadsConnectSession.tenant_id == tenant_id,
            ThreadsConnectSession.state_hash == _hash(secret),
        )
        .with_for_update()
    )
    if session is None or not secret or session.status is not ConnectStatus.WAITING_FOR_META:
        await db.rollback()
        return _landing(config, "/accounts", threads_connect="failed", reason="invalid_state")

    session.callback_at = _now()
    outcome = await _finish_login(db, config, api, session, code=code, error=error)
    await db.commit()
    return _landing(
        config, session.return_path, threads_connection=str(session.id), threads_connect=outcome
    )


def _fail(session: ThreadsConnectSession, reason: str) -> str:
    session.status = ConnectStatus.FAILED
    session.error_code = reason
    session.user_token_encrypted = None
    return "failed"


async def _finish_login(
    db: AsyncSession,
    config: ThreadsConfig,
    api: ThreadsApi,
    session: ThreadsConnectSession,
    *,
    code: str | None,
    error: str | None,
) -> str:
    if session.expires_at <= _now():
        return _fail(session, "state_expired")
    if error is not None or not code:
        return _fail(session, "login_cancelled")
    try:
        # Threads appends "#_" to the code in some redirects; it is not part of the code.
        short = await api.exchange_code(code.removesuffix("#_"), config.redirect_uri)
        token = await api.long_lived_token(short.access_token)
        profile = await api.profile(token.access_token)
        info = await api.debug_token(token.access_token)
    except ThreadsApiError as exc:
        logger.warning("threads login failed: code=%s subcode=%s", exc.code, exc.subcode)
        return _fail(session, "threads_error")
    if profile.id != short.user_id or not info.is_valid:
        return _fail(session, "threads_error")

    session.threads_user_id = profile.id
    session.username = profile.username
    session.profile_name = profile.name
    session.granted_scopes = sorted(info.scopes)
    session.token_expires_at = _token_expiry(token, info)
    if session.reconnect_account_id is not None:
        return await _refresh_reconnected(db, config, session, profile, token)
    session.user_token_encrypted = config.cipher.encrypt(
        token.access_token.get_secret_value(),
        context=_session_context(session.tenant_id, session.id),
    )
    session.status = ConnectStatus.AWAITING_SELECTION
    # The admin confirms after landing back in the app: give them the full window again.
    session.expires_at = _now() + config.ttl
    return "confirm_account"


async def _refresh_reconnected(
    db: AsyncSession,
    config: ThreadsConfig,
    session: ThreadsConnectSession,
    profile: ThreadsProfile,
    token: LongLivedToken,
) -> str:
    account = await db.scalar(
        select(ChannelAccount)
        .where(
            ChannelAccount.tenant_id == session.tenant_id,
            ChannelAccount.id == session.reconnect_account_id,
            ChannelAccount.channel == AccountChannel.THREADS,
        )
        .with_for_update()
    )
    if account is None or account.provider_account_id != profile.id:
        # Logged in as another Threads profile: never re-point an account.
        return _fail(session, "account_mismatch")
    # NRC-31: reviving a disconnected account counts against the limit like a new one.
    if (
        account.state is AccountState.DISCONNECTED
        and await account_access.connection_overflow(
            db, account.tenant_id, [(account.channel.value, account.provider_account_id)]
        )
        is not None
    ):
        return _fail(session, "account_limit_reached")
    _apply_profile(config, account, session, token.access_token)
    session.status = ConnectStatus.COMPLETED
    session.completed_at = _now()
    return "reconnected"


def _apply_profile(
    config: ThreadsConfig,
    account: ChannelAccount,
    session: ThreadsConnectSession,
    token: SecretStr,
) -> None:
    granted = frozenset(session.granted_scopes or ())
    missing = _missing(granted)
    now = _now()
    account.state, account.state_reason = derive_state(missing, config.mode)
    account.granted_scopes = sorted(granted & set(REQUIRED_SCOPES))
    account.missing_permissions = missing
    account.name = session.profile_name or session.username or account.provider_account_id
    account.handle = session.username
    account.page_id = account.provider_account_id
    # The Threads user is the account itself; stored so the uninstall and deletion callbacks
    # find it the same way as Meta's (NRC-13).
    account.provider_user_id = session.threads_user_id
    account.token_encrypted = config.cipher.encrypt(
        token.get_secret_value(),
        context=account_token_context(account.tenant_id, account.id),
    )
    account.token_expires_at = session.token_expires_at
    account.capability_version = RECORD.version
    account.connected_by = session.initiated_by
    account.connected_at = now
    account.last_checked_at = now
    account.disconnected_at = None
    account.disconnected_by = None
    account.updated_at = now


# ---- reading and confirming a login


async def _own_session(
    db: AsyncSession, ctx: TenantContext, connection_id: UUID, *, lock: bool = False
) -> ThreadsConnectSession:
    # Only the admin who started a login may see or finish it.
    query = select(ThreadsConnectSession).where(
        ThreadsConnectSession.tenant_id == ctx.tenant_id,
        ThreadsConnectSession.id == connection_id,
        ThreadsConnectSession.initiated_by == ctx.principal.sub,
    )
    session = await db.scalar(query.with_for_update() if lock else query)
    if session is None:
        raise NotFoundError("Connection not found.")
    return session


async def get_connection(
    db: AsyncSession, ctx: TenantContext, connection_id: UUID
) -> ThreadsConnectionRead:
    session = await _own_session(db, ctx, connection_id)
    profile = None
    if session.status is ConnectStatus.AWAITING_SELECTION and session.threads_user_id:
        missing = _missing(frozenset(session.granted_scopes or ()))
        connected = await db.scalar(
            select(ChannelAccount.id).where(
                ChannelAccount.tenant_id == ctx.tenant_id,
                ChannelAccount.channel == AccountChannel.THREADS,
                ChannelAccount.provider_account_id == session.threads_user_id,
                ChannelAccount.state != AccountState.DISCONNECTED,
            )
        )
        profile = ThreadsProfileCandidate(
            threads_user_id=session.threads_user_id,
            username=session.username,
            name=session.profile_name,
            can_publish=not missing,
            missing_permissions=missing,
            already_connected=connected is not None,
        )
    return ThreadsConnectionRead(
        connection_id=session.id,
        status=session.status,
        error_code=session.error_code,
        expires_at=session.expires_at,
        profile=profile,
    )


async def confirm_account(
    db: AsyncSession,
    ctx: TenantContext,
    config: ThreadsConfig,
    api: ThreadsApi,
    connection_id: UUID,
    body: ThreadsConfirmRequest,
) -> ChannelAccountRead:
    """Bind the profile the admin confirmed. Only the profile this login returned can be bound."""
    session = await _own_session(db, ctx, connection_id, lock=True)
    if session.status is not ConnectStatus.AWAITING_SELECTION:
        raise ConnectSessionClosedError(
            "This Threads login can no longer be confirmed; start a new one.",
            details={"status": session.status.value},
        )
    if session.expires_at <= _now() or session.user_token_encrypted is None:
        raise ConnectSessionClosedError(
            "This Threads login has expired; start a new one.", details={"status": "expired"}
        )
    if body.threads_user_id != session.threads_user_id:
        raise AccountNotOfferedError(
            "That Threads profile was not returned by this login.",
            details={"channel": AccountChannel.THREADS.value, "account": body.threads_user_id},
        )
    try:
        token = SecretStr(
            config.cipher.decrypt(
                session.user_token_encrypted,
                context=_session_context(session.tenant_id, session.id),
            )
        )
    except TokenDecryptError:
        raise ConnectSessionClosedError(details={"status": "expired"}) from None
    try:
        # Fresh permissions: nothing from the callback is trusted for binding.
        info = await api.debug_token(token)
    except ThreadsApiError as exc:
        logger.warning("threads confirm failed: code=%s subcode=%s", exc.code, exc.subcode)
        raise DependencyUnavailableError("Threads did not answer; try again.") from None
    if not info.is_valid:
        raise ConnectSessionClosedError(
            "Threads no longer accepts this login; start a new one.",
            details={"status": "revoked"},
        )
    session.granted_scopes = sorted(info.scopes)

    # NRC-31: refuse an account over the tenant's connected-account limit (409, nothing bound).
    await account_access.ensure_connection_capacity(
        db, ctx.tenant_id, [(AccountChannel.THREADS.value, body.threads_user_id)]
    )
    account = await _claim_account(db, ctx, body.threads_user_id)
    _apply_profile(config, account, session, token)
    session.status = ConnectStatus.COMPLETED
    session.completed_at = _now()
    session.user_token_encrypted = None
    await db.commit()
    return to_read(account)


async def _claim_account(db: AsyncSession, ctx: TenantContext, user_id: str) -> ChannelAccount:
    # Insert-if-absent, then lock (FA-93): two confirmations at once end on one row. The
    # placeholder values are overwritten by _apply_profile() before commit.
    await db.execute(
        pg_insert(ChannelAccount)
        .values(
            id=uuid4(),
            tenant_id=ctx.tenant_id,
            channel=AccountChannel.THREADS,
            provider_account_id=user_id,
            page_id=user_id,
            name=user_id,
            state=AccountState.DISCONNECTED,
            capability_version=RECORD.version,
            connected_by=ctx.principal.sub,
            connected_at=_now(),
        )
        .on_conflict_do_nothing(index_elements=["tenant_id", "channel", "provider_account_id"])
    )
    return (
        await db.scalars(
            select(ChannelAccount)
            .where(
                ChannelAccount.tenant_id == ctx.tenant_id,
                ChannelAccount.channel == AccountChannel.THREADS,
                ChannelAccount.provider_account_id == user_id,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).one()


# ---- the token lifecycle


async def _threads_account(
    db: AsyncSession, tenant_id: UUID, account_id: UUID, *, lock: bool = False
) -> ChannelAccount:
    # Other tenants' ids and non-Threads accounts are both "not found" here.
    query = select(ChannelAccount).where(
        ChannelAccount.tenant_id == tenant_id,
        ChannelAccount.id == account_id,
        ChannelAccount.channel == AccountChannel.THREADS,
    )
    account = await db.scalar(query.with_for_update() if lock else query)
    if account is None:
        raise NotFoundError("Threads account not found.")
    return account


def _decrypt(config: ThreadsConfig, account: ChannelAccount) -> SecretStr | None:
    if account.token_encrypted is None:
        return None
    try:
        return SecretStr(
            config.cipher.decrypt(
                account.token_encrypted,
                context=account_token_context(account.tenant_id, account.id),
            )
        )
    except TokenDecryptError:
        return None


def _lose_access(account: ChannelAccount, *, expired: bool) -> None:
    account.state = AccountState.EXPIRED if expired else AccountState.REVOKED
    account.state_reason = (
        "Threads access has expired. Reconnect the account."
        if expired
        else "Threads no longer accepts this account's access (removed in Threads settings or "
        "the grant ended). Reconnect the account."
    )
    account.updated_at = _now()


async def _refresh_if_due(
    api: ThreadsApi, config: ThreadsConfig, account: ChannelAccount, token: SecretStr
) -> SecretStr:
    """Refresh a long-lived token with 30 days or less left. A failed refresh keeps the old one.

    Returns the token to use now.
    """
    now = _now()
    if account.token_expires_at is None or account.token_expires_at - now > REFRESH_WHEN_LEFT:
        return token
    try:
        fresh = await api.refresh_token(token)
    except ThreadsApiError as exc:
        # Still valid until it expires; the next check or dispatch tries again.
        logger.warning("threads token refresh failed: account=%s code=%s", account.id, exc.code)
        return token
    account.token_encrypted = config.cipher.encrypt(
        fresh.access_token.get_secret_value(),
        context=account_token_context(account.tenant_id, account.id),
    )
    if fresh.expires_at is not None:
        account.token_expires_at = fresh.expires_at
    account.capability_version = RECORD.version
    account.updated_at = now
    return fresh.access_token


async def check_account(
    db: AsyncSession,
    ctx: TenantContext,
    config: ThreadsConfig,
    api: ThreadsApi,
    account_id: UUID,
) -> ChannelAccountRead:
    """Ask Threads whether the token still works and has the permissions; refresh it if due."""
    account = await _threads_account(db, ctx.tenant_id, account_id, lock=True)
    if account.state is AccountState.DISCONNECTED or account.token_encrypted is None:
        read = to_read(account)  # before the rollback expires the row
        await db.rollback()
        return read
    token = _decrypt(config, account)
    info: ThreadsTokenInfo | None = None
    if token is not None:
        try:
            info = await api.debug_token(token)
        except ThreadsApiError as exc:
            if not exc.token_invalid:
                await db.rollback()
                raise DependencyUnavailableError("Threads did not answer; try again.") from None
    now = _now()
    if (
        token is None
        or info is None
        or not info.is_valid
        or info.user_id
        not in (
            None,
            account.provider_account_id,
        )
    ):
        expired = info is not None and info.expires_at is not None and info.expires_at <= now
        _lose_access(account, expired=expired)
    else:
        missing = _missing(info.scopes)
        account.state, account.state_reason = derive_state(missing, config.mode)
        account.missing_permissions = missing
        account.granted_scopes = sorted(info.scopes & set(REQUIRED_SCOPES))
        if info.expires_at is not None:
            account.token_expires_at = info.expires_at
        await _refresh_if_due(api, config, account, token)
    account.last_checked_at = now
    account.updated_at = now
    await db.commit()
    return to_read(account)


async def load_publish_target(
    db: AsyncSession,
    tenant_id: UUID,
    account_id: UUID,
    config: ThreadsConfig,
    api: ThreadsApi,
) -> ThreadsPublishTarget:
    """The token and Threads user id for one send, checked right before it (NRC-14 worker).

    Call after dispatch_gate.check_dispatch allowed the send, on a session bound to the tenant.
    Refuses (AccountNotPublishableError, 409) an account that is not publishable now, lacks
    threads_content_publish or has an expired or unreadable token, and refreshes a token that is
    due. Commits only the account changes it makes.
    """
    account = await _threads_account(db, tenant_id, account_id, lock=True)
    if account.state not in PUBLISHABLE:
        state = account.state.value  # read before the rollback expires the row
        await db.rollback()
        raise AccountNotPublishableError(details={"reason": state})
    missing = _missing(frozenset(account.granted_scopes))
    if missing:
        await db.rollback()
        raise AccountNotPublishableError(
            details={"reason": "permission_missing", "missing": missing}
        )
    if account.token_expires_at is not None and account.token_expires_at <= _now():
        _lose_access(account, expired=True)
        await db.commit()
        raise AccountNotPublishableError(details={"reason": "token_expired"})
    token = _decrypt(config, account)
    if token is None:
        _lose_access(account, expired=False)
        await db.commit()
        raise AccountNotPublishableError(details={"reason": "token_unreadable"})
    token = await _refresh_if_due(api, config, account, token)
    await db.commit()
    return ThreadsPublishTarget(
        tenant_id=account.tenant_id,
        account_id=account.id,
        threads_user_id=account.provider_account_id,
        access_token=token,
    )


async def mark_access_lost(db: AsyncSession, tenant_id: UUID, account_id: UUID) -> None:
    """Record that Threads refused the account's token during a send (reconnect_required).

    The caller commits, together with its publication's own status change.
    """
    account = await _threads_account(db, tenant_id, account_id, lock=True)
    if account.state is not AccountState.DISCONNECTED:
        _lose_access(account, expired=False)
