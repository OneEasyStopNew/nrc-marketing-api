"""Connecting X accounts (NRC-71), their token lifecycle and the pre-dispatch check.

Accounts are rows in channel_accounts (channel "x"), so the shared list, social sets, access
groups and the dispatch gate (NRC-31) treat them like every other channel. The login is OAuth 2.0
Authorization Code with PKCE (S256), the same shape as the YouTube sign-in: an OAuth state stored
only as a hash, single use, bound to the tenant and to the admin who started it, and a verifier
kept encrypted server-side. Nothing is bound until that admin confirms the profile the login
returned (as for Threads).

X access tokens last 2 hours; offline.access gives a refresh token that X rotates on every use.
Only the refresh token is stored (encrypted, bound to the account row). Each check or send
refreshes it under the account's row lock and stores the new one before using the access token.
"""

import base64
import hashlib
import logging
import secrets
from collections.abc import Iterable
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
from app.models import ChannelAccount, XConnectSession
from app.models.channel_accounts import AccountChannel, AccountState
from app.models.x import XConnectStatus
from app.schemas.channel_accounts import ChannelAccountRead
from app.schemas.x import (
    XConfirmRequest,
    XConnectionRead,
    XConnectStart,
    XConnectStarted,
    XProfileCandidate,
)
from app.services import account_access
from app.services.channel_accounts import PUBLISHABLE, BeforeWipe, to_read
from app.services.channel_capabilities.x import RECORD
from app.services.x_api import XApi, XApiError, XTokens, XUser
from app.services.x_publishing import XPublishTarget

logger = logging.getLogger(__name__)

CALLBACK_PATH: Final = "/webhooks/x/oauth/callback"
REQUIRED_SCOPES: Final = RECORD.scopes
WAITING_REASON: Final = (
    "Waiting for platform access: NRC's X app has no X API access yet, so nothing is "
    "published to this account until it does."
)
NOT_A_TEST_ACCOUNT_REASON: Final = (
    "X access is for testing: only the test X accounts can publish, and this is not one of them."
)
# The reason a send is refused for an account in that state (AccountNotPublishableError).
WAITING_FOR_PLATFORM_ACCESS: Final = "waiting_for_platform_access"


@dataclass(frozen=True, slots=True)
class XConfig:
    # Everything connecting needs, present only when every setting is filled in.
    client_id: str
    redirect_uri: str
    authorize_url: str
    web_app_url: str
    ttl: timedelta
    mode: str
    cipher: TokenCipher
    test_user_ids: frozenset[str] = frozenset()

    def is_test_account(self, x_user_id: str) -> bool:
        # Only in test_only: a listed test account (live is not enabled yet, see config).
        return self.mode == "test_only" and x_user_id in self.test_user_ids


def x_config(settings: Settings) -> XConfig | None:
    if not (
        settings.x_client_id
        and settings.x_client_secret
        and settings.x_oauth_redirect_uri
        and settings.web_app_url
        and settings.token_encryption_key
    ):
        return None
    return XConfig(
        client_id=settings.x_client_id,
        redirect_uri=str(settings.x_oauth_redirect_uri),
        authorize_url=str(settings.x_authorize_url),
        web_app_url=str(settings.web_app_url).rstrip("/"),
        ttl=timedelta(seconds=settings.x_connect_ttl_seconds),
        mode=settings.x_access_mode,
        cipher=TokenCipher(settings.token_encryption_key),
        test_user_ids=frozenset(settings.x_test_user_ids),
    )


def require_x_config(config: XConfig | None) -> XConfig:
    if config is None:
        raise FeatureNotAvailableError(
            "Connecting X accounts is not configured here yet (waiting for platform access)."
        )
    return config


def _hash(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


def _now() -> datetime:
    return datetime.now(UTC)


def _session_context(tenant_id: UUID, session_id: UUID) -> str:
    return f"x-connect:{tenant_id}:{session_id}"


def account_token_context(tenant_id: UUID, account_id: UUID) -> str:
    # The same record binding every channel uses (NRC-13, docs/social-accounts.md).
    return f"channel-account:{tenant_id}:{account_id}"


def _challenge(verifier: str) -> str:
    # PKCE S256: base64url(SHA-256(verifier)) without padding (RFC 7636).
    digest = hashlib.sha256(verifier.encode()).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode()


def missing_scopes(granted: Iterable[str]) -> list[str]:
    granted = set(granted)
    return [scope for scope in REQUIRED_SCOPES if scope not in granted]


def derive_state(
    missing: list[str], mode: str, *, test_account: bool
) -> tuple[AccountState, str | None]:
    if missing:
        return (
            AccountState.PERMISSION_MISSING,
            f"X did not grant: {', '.join(missing)}. Reconnect and allow them.",
        )
    if mode == "test_only" and test_account:
        return (
            AccountState.TEST_ONLY,
            "X access is for testing: publish only to the test X account.",
        )
    if mode == "test_only":
        return AccountState.PENDING_APP_REVIEW, NOT_A_TEST_ACCOUNT_REASON
    # waiting, and live until it is enabled: shown as waiting_for_platform_approval (NRC-31).
    return AccountState.PENDING_APP_REVIEW, WAITING_REASON


# ---- starting the login and the callback


async def start_connect(
    db: AsyncSession,
    ctx: TenantContext,
    config: XConfig,
    body: XConnectStart,
    *,
    reconnect_account_id: UUID | None = None,
) -> XConnectStarted:
    if reconnect_account_id is not None:
        await x_account(db, ctx.tenant_id, reconnect_account_id)
    secret = secrets.token_urlsafe(32)
    verifier = secrets.token_urlsafe(64)
    session_id = uuid4()
    session = XConnectSession(
        id=session_id,
        tenant_id=ctx.tenant_id,
        state_hash=_hash(secret),
        # Kept server-side: a stolen authorization code is useless without it.
        code_verifier_encrypted=config.cipher.encrypt(
            verifier, context=_session_context(ctx.tenant_id, session_id)
        ),
        initiated_by=ctx.principal.sub,
        reconnect_account_id=reconnect_account_id,
        return_path=body.return_path,
        status=XConnectStatus.WAITING_FOR_X,
        expires_at=_now() + config.ttl,
    )
    db.add(session)
    await db.flush()
    query = urlencode(
        {
            "response_type": "code",
            "client_id": config.client_id,
            "redirect_uri": config.redirect_uri,
            "scope": " ".join(REQUIRED_SCOPES),
            # Tenant in clear so the callback can scope its lookup; the secret proves it.
            "state": f"{ctx.tenant_id.hex}.{secret}",
            "code_challenge": _challenge(verifier),
            "code_challenge_method": "S256",
        }
    )
    await db.commit()
    return XConnectStarted(
        connection_id=session.id,
        authorization_url=f"{config.authorize_url}?{query}",
        expires_at=session.expires_at,
    )


def _landing(config: XConfig, path: str, **params: str) -> str:
    return f"{config.web_app_url}{path}?{urlencode(params)}"


async def handle_callback(
    db: AsyncSession,
    config: XConfig,
    api: XApi,
    *,
    state: str | None,
    code: str | None,
    error: str | None,
) -> str:
    """Finish the X side of a login and return where to send the browser.

    The answer never carries a token. A state that is unknown, already used or malformed gets a
    generic failure and changes nothing (X is not called).
    """
    tenant_hex, _, secret = (state or "").partition(".")
    try:
        tenant_id = UUID(hex=tenant_hex)
    except ValueError:
        return _landing(config, "/accounts", x_connect="failed", reason="invalid_state")
    await bind_tenant(db, tenant_id)
    session = await db.scalar(
        select(XConnectSession)
        .where(
            XConnectSession.tenant_id == tenant_id,
            XConnectSession.state_hash == _hash(secret),
        )
        .with_for_update()
    )
    if session is None or not secret or session.status is not XConnectStatus.WAITING_FOR_X:
        await db.rollback()
        return _landing(config, "/accounts", x_connect="failed", reason="invalid_state")

    session.callback_at = _now()
    outcome = await _finish_login(db, config, api, session, code=code, error=error)
    await db.commit()
    return _landing(config, session.return_path, x_connection=str(session.id), x_connect=outcome)


def _fail(session: XConnectSession, reason: str) -> str:
    session.status = XConnectStatus.FAILED
    session.error_code = reason
    session.refresh_token_encrypted = None
    return "failed"


async def _finish_login(
    db: AsyncSession,
    config: XConfig,
    api: XApi,
    session: XConnectSession,
    *,
    code: str | None,
    error: str | None,
) -> str:
    if session.expires_at <= _now():
        return _fail(session, "state_expired")
    if error is not None or not code:
        return _fail(session, "login_cancelled")
    try:
        verifier = SecretStr(
            config.cipher.decrypt(
                session.code_verifier_encrypted,
                context=_session_context(session.tenant_id, session.id),
            )
        )
    except TokenDecryptError:
        return _fail(session, "state_expired")
    try:
        tokens = await api.exchange_code(
            code, redirect_uri=config.redirect_uri, code_verifier=verifier
        )
        user = await api.me(tokens.access_token)
    except XApiError as exc:
        logger.warning("x login failed: status=%s reason=%s", exc.status, exc.reason)
        return _fail(session, "x_error")
    if tokens.refresh_token is None:
        return _fail(session, "no_refresh_token")

    session.x_user_id = user.id
    session.username = user.username
    session.profile_name = user.name
    session.granted_scopes = sorted(tokens.scopes)
    if session.reconnect_account_id is not None:
        return await _refresh_reconnected(db, config, session, user, tokens.refresh_token)
    session.refresh_token_encrypted = config.cipher.encrypt(
        tokens.refresh_token.get_secret_value(),
        context=_session_context(session.tenant_id, session.id),
    )
    session.status = XConnectStatus.AWAITING_SELECTION
    # The admin confirms after landing back in the app: give them the full window again.
    session.expires_at = _now() + config.ttl
    return "confirm_account"


async def _refresh_reconnected(
    db: AsyncSession,
    config: XConfig,
    session: XConnectSession,
    user: XUser,
    refresh_token: SecretStr,
) -> str:
    account = await db.scalar(
        select(ChannelAccount)
        .where(
            ChannelAccount.tenant_id == session.tenant_id,
            ChannelAccount.id == session.reconnect_account_id,
            ChannelAccount.channel == AccountChannel.X,
        )
        .with_for_update()
    )
    if account is None or account.provider_account_id != user.id:
        # Logged in as another X account: never re-point an account.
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
    _apply_profile(config, account, session, refresh_token)
    session.status = XConnectStatus.COMPLETED
    session.completed_at = _now()
    return "reconnected"


def store_refresh_token(cipher: TokenCipher, account: ChannelAccount, token: SecretStr) -> None:
    account.token_encrypted = cipher.encrypt(
        token.get_secret_value(),
        context=account_token_context(account.tenant_id, account.id),
    )


def _apply_profile(
    config: XConfig,
    account: ChannelAccount,
    session: XConnectSession,
    refresh_token: SecretStr,
) -> None:
    granted = frozenset(session.granted_scopes or ())
    missing = missing_scopes(granted)
    now = _now()
    account.state, account.state_reason = derive_state(
        missing, config.mode, test_account=config.is_test_account(account.provider_account_id)
    )
    account.granted_scopes = sorted(granted & set(REQUIRED_SCOPES))
    account.missing_permissions = missing
    account.name = session.profile_name or session.username or account.provider_account_id
    account.handle = session.username
    account.page_id = account.provider_account_id
    store_refresh_token(config.cipher, account, refresh_token)
    # X states no fixed lifetime for a refresh token; it ends when used, revoked or unused.
    account.token_expires_at = None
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
) -> XConnectSession:
    # Only the admin who started a login may see or finish it.
    query = select(XConnectSession).where(
        XConnectSession.tenant_id == ctx.tenant_id,
        XConnectSession.id == connection_id,
        XConnectSession.initiated_by == ctx.principal.sub,
    )
    session = await db.scalar(query.with_for_update() if lock else query)
    if session is None:
        raise NotFoundError("Connection not found.")
    return session


async def get_connection(
    db: AsyncSession, ctx: TenantContext, connection_id: UUID
) -> XConnectionRead:
    session = await _own_session(db, ctx, connection_id)
    profile = None
    if (
        session.status is XConnectStatus.AWAITING_SELECTION
        and session.x_user_id
        and session.username
    ):
        missing = missing_scopes(session.granted_scopes or ())
        connected = await db.scalar(
            select(ChannelAccount.id).where(
                ChannelAccount.tenant_id == ctx.tenant_id,
                ChannelAccount.channel == AccountChannel.X,
                ChannelAccount.provider_account_id == session.x_user_id,
                ChannelAccount.state != AccountState.DISCONNECTED,
            )
        )
        profile = XProfileCandidate(
            x_user_id=session.x_user_id,
            username=session.username,
            name=session.profile_name,
            can_publish=not missing,
            missing_permissions=missing,
            already_connected=connected is not None,
        )
    return XConnectionRead(
        connection_id=session.id,
        status=session.status,
        error_code=session.error_code,
        expires_at=session.expires_at,
        profile=profile,
    )


async def confirm_account(
    db: AsyncSession,
    ctx: TenantContext,
    config: XConfig,
    api: XApi,
    connection_id: UUID,
    body: XConfirmRequest,
) -> ChannelAccountRead:
    """Bind the X account the admin confirmed. Only the one this login returned can be bound.

    Raises:
        NotFoundError: no such login started by this admin in this tenant.
        ConnectSessionClosedError: the login is finished, expired or no longer accepted by X.
        AccountNotOfferedError: another X account than the one the login returned.
        DependencyUnavailableError: X did not answer; try again.
    """
    session = await _own_session(db, ctx, connection_id, lock=True)
    if session.status is not XConnectStatus.AWAITING_SELECTION:
        raise ConnectSessionClosedError(
            "This X login can no longer be confirmed; start a new one.",
            details={"status": session.status.value},
        )
    if session.expires_at <= _now() or session.refresh_token_encrypted is None:
        raise ConnectSessionClosedError(
            "This X login has expired; start a new one.", details={"status": "expired"}
        )
    if body.x_user_id != session.x_user_id:
        raise AccountNotOfferedError(
            "That X account was not returned by this login.",
            details={"channel": AccountChannel.X.value, "account": body.x_user_id},
        )
    try:
        refresh_token = SecretStr(
            config.cipher.decrypt(
                session.refresh_token_encrypted,
                context=_session_context(session.tenant_id, session.id),
            )
        )
    except TokenDecryptError:
        raise ConnectSessionClosedError(details={"status": "expired"}) from None
    try:
        # Fresh permissions and profile: nothing from the callback is trusted for binding.
        tokens = await api.refresh(refresh_token)
    except XApiError as exc:
        logger.warning("x confirm failed: status=%s reason=%s", exc.status, exc.reason)
        if exc.token_invalid:
            raise ConnectSessionClosedError(
                "X no longer accepts this login; start a new one.",
                details={"status": "revoked"},
            ) from None
        raise DependencyUnavailableError("X did not answer; try again.") from None
    if tokens.refresh_token is not None:
        # X ended the old refresh token: keep the new one even if the next call fails.
        refresh_token = tokens.refresh_token
        session.refresh_token_encrypted = config.cipher.encrypt(
            refresh_token.get_secret_value(),
            context=_session_context(session.tenant_id, session.id),
        )
    try:
        user = await api.me(tokens.access_token)
    except XApiError as exc:
        logger.warning("x confirm failed: status=%s reason=%s", exc.status, exc.reason)
        await db.commit()
        raise DependencyUnavailableError("X did not answer; try again.") from None
    if user.id != session.x_user_id:
        raise AccountNotOfferedError(
            details={"channel": AccountChannel.X.value, "account": body.x_user_id}
        )
    session.granted_scopes = sorted(tokens.scopes)
    session.username = user.username
    session.profile_name = user.name

    # NRC-31: refuse an account over the tenant's connected-account limit (409, nothing bound).
    await account_access.ensure_connection_capacity(
        db, ctx.tenant_id, [(AccountChannel.X.value, user.id)]
    )
    account = await _claim_account(db, ctx, user.id)
    _apply_profile(config, account, session, refresh_token)
    session.status = XConnectStatus.COMPLETED
    session.completed_at = _now()
    session.refresh_token_encrypted = None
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
            channel=AccountChannel.X,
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
                ChannelAccount.channel == AccountChannel.X,
                ChannelAccount.provider_account_id == user_id,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).one()


# ---- the token lifecycle


async def x_account(
    db: AsyncSession, tenant_id: UUID, account_id: UUID, *, lock: bool = False
) -> ChannelAccount:
    # Other tenants' ids and non-X accounts are both "not found" here.
    query = select(ChannelAccount).where(
        ChannelAccount.tenant_id == tenant_id,
        ChannelAccount.id == account_id,
        ChannelAccount.channel == AccountChannel.X,
    )
    account = await db.scalar(query.with_for_update() if lock else query)
    if account is None:
        raise NotFoundError("X account not found.")
    return account


def _decrypt(config: XConfig, account: ChannelAccount) -> SecretStr | None:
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


def _lose_access(account: ChannelAccount) -> None:
    account.state = AccountState.REVOKED
    account.state_reason = (
        "X no longer accepts this account's access (removed in X settings, password changed or "
        "the refresh token was used up). Reconnect the account."
    )
    account.updated_at = _now()


async def _refresh(
    db: AsyncSession, config: XConfig, api: XApi, account: ChannelAccount
) -> XTokens | None:
    """New tokens for a locked account, the rotated refresh token stored; None when access is gone.

    Marks the account REVOKED when its token is unreadable or X refuses it. Rolls back and raises
    DependencyUnavailableError when X does not answer.
    """
    token = _decrypt(config, account)
    if token is None:
        _lose_access(account)
        return None
    try:
        tokens = await api.refresh(token)
    except XApiError as exc:
        if not exc.token_invalid:
            await db.rollback()
            raise DependencyUnavailableError("X did not answer; try again.") from None
        _lose_access(account)
        return None
    if tokens.refresh_token is not None:
        store_refresh_token(config.cipher, account, tokens.refresh_token)
    return tokens


async def check_account(
    db: AsyncSession, ctx: TenantContext, config: XConfig, api: XApi, account_id: UUID
) -> ChannelAccountRead:
    # Ask X whether the stored access still works and reaches the same account.
    account = await x_account(db, ctx.tenant_id, account_id, lock=True)
    if account.state is AccountState.DISCONNECTED or account.token_encrypted is None:
        read = to_read(account)  # before the rollback expires the row
        await db.rollback()
        return read
    tokens = await _refresh(db, config, api, account)
    now = _now()
    if tokens is not None:
        try:
            user = await api.me(tokens.access_token)
        except XApiError as exc:
            if not exc.token_invalid:
                # Keep the rotated refresh token: the old one no longer works.
                await db.commit()
                raise DependencyUnavailableError("X did not answer; try again.") from None
            _lose_access(account)
        else:
            if user.id != account.provider_account_id:
                _lose_access(account)
            else:
                missing = missing_scopes(tokens.scopes)
                account.state, account.state_reason = derive_state(
                    missing,
                    config.mode,
                    test_account=config.is_test_account(account.provider_account_id),
                )
                account.missing_permissions = missing
                account.granted_scopes = sorted(tokens.scopes & set(REQUIRED_SCOPES))
                account.name = user.name or user.username
                account.handle = user.username
                account.capability_version = RECORD.version
    account.last_checked_at = now
    account.updated_at = now
    await db.commit()
    return to_read(account)


def revoke_on_disconnect(config: XConfig, api: XApi) -> BeforeWipe:
    """A disconnect hook that ends the X grant before the token is forgotten.

    Best effort: if X does not answer, the account is still disconnected here and the token
    deleted; the owner can also remove the app under X's "Connected apps".
    """

    async def revoke(account: ChannelAccount) -> None:
        if account.channel is not AccountChannel.X or account.token_encrypted is None:
            return
        token = _decrypt(config, account)
        if token is None:
            logger.warning("x revoke skipped: token does not decrypt (account %s)", account.id)
            return
        try:
            await api.revoke(token)
        except XApiError as exc:
            logger.warning(
                "x revoke failed (account %s): status=%s reason=%s",
                account.id,
                exc.status,
                exc.reason,
            )

    return revoke


async def load_publish_target(
    db: AsyncSession, tenant_id: UUID, account_id: UUID, config: XConfig, api: XApi
) -> XPublishTarget:
    """A fresh access token for one send, checked right before it (NRC-14 worker).

    Call after dispatch_gate.check_dispatch allowed the send, on a session bound to the tenant.
    Commits only the account changes it makes (always the rotated refresh token).

    Raises:
        NotFoundError: no X account with this id in this tenant.
        AccountNotPublishableError: details.reason is waiting_for_platform_access (no X access
            yet), another blocking state, permission_missing or access_revoked.
        DependencyUnavailableError: X did not answer; retry later.
    """
    account = await x_account(db, tenant_id, account_id, lock=True)
    if account.state not in PUBLISHABLE:
        reason = (
            WAITING_FOR_PLATFORM_ACCESS
            if account.state is AccountState.PENDING_APP_REVIEW
            else account.state.value
        )
        await db.rollback()
        raise AccountNotPublishableError(details={"reason": reason})
    if not config.is_test_account(account.provider_account_id):
        # Checked again at send time: the mode or the test accounts may have changed since the
        # account connected, and live is not enabled yet.
        await db.rollback()
        raise AccountNotPublishableError(details={"reason": WAITING_FOR_PLATFORM_ACCESS})
    missing = missing_scopes(account.granted_scopes)
    if missing:
        await db.rollback()
        raise AccountNotPublishableError(
            details={"reason": "permission_missing", "missing": missing}
        )
    tokens = await _refresh(db, config, api, account)
    if tokens is None:
        await db.commit()
        raise AccountNotPublishableError(details={"reason": "access_revoked"})
    missing = missing_scopes(tokens.scopes)
    if missing:
        # The owner took a permission back since the last check.
        account.missing_permissions = missing
        account.state, account.state_reason = derive_state(
            missing, config.mode, test_account=config.is_test_account(account.provider_account_id)
        )
        account.updated_at = _now()
        await db.commit()
        raise AccountNotPublishableError(
            details={"reason": "permission_missing", "missing": missing}
        )
    target = XPublishTarget(
        tenant_id=account.tenant_id,
        account_id=account.id,
        x_user_id=account.provider_account_id,
        access_token=tokens.access_token,
    )
    account.updated_at = _now()
    await db.commit()
    return target


async def mark_access_lost(db: AsyncSession, tenant_id: UUID, account_id: UUID) -> None:
    """Record that X refused the account's token during a send (reconnect_required).

    The caller commits, together with its publication's own status change.
    """
    account = await x_account(db, tenant_id, account_id, lock=True)
    if account.state is not AccountState.DISCONNECTED:
        _lose_access(account)
