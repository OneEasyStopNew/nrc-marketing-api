# Connecting YouTube channels through Google sign-in (NRC-37), the way NRC-13 connects Meta
# accounts: one-time state, PKCE, offline access, explicit channel choice by the admin who started
# the sign-in, encrypted refresh token, check, reconnect and revoke on disconnect.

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
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.access import TenantContext
from app.core.config import Settings
from app.core.crypto import TokenCipher, TokenDecryptError
from app.core.errors import (
    AccountInUseElsewhereError,
    AccountNotOfferedError,
    AccountNotPublishableError,
    ConnectSessionClosedError,
    DependencyUnavailableError,
    FeatureNotAvailableError,
    NotFoundError,
)
from app.db.session import bind_tenant
from app.models import ChannelAccount, YouTubeConnectSession
from app.models.channel_accounts import AccountChannel, AccountState
from app.models.youtube import YouTubeConnectStatus
from app.schemas.channel_accounts import ChannelAccountRead
from app.schemas.youtube import (
    YouTubeBindRequest,
    YouTubeChannelCandidate,
    YouTubeConnectionRead,
    YouTubeConnectStart,
    YouTubeConnectStarted,
)
from app.services import account_access
from app.services.channel_accounts import PUBLISHABLE, BeforeWipe, to_read
from app.services.channel_capabilities.youtube import RECORD
from app.services.youtube_api import REQUESTED_SCOPES, YouTubeApi, YouTubeApiError, YouTubeChannel
from app.services.youtube_publishing import PrivacyStatus, YouTubePublishTarget

logger = logging.getLogger(__name__)

CALLBACK_PATH: Final = "/webhooks/youtube/oauth/callback"
# Google ends refresh tokens of a Testing-status consent screen after 7 days.
TESTING_REFRESH_LIFETIME: Final = timedelta(days=7)
NOT_LINKED: Final = "channel:is_linked"
ACTIVE_INDEX: Final = "uq_channel_accounts_youtube_active"


@dataclass(frozen=True, slots=True)
class YouTubeConfig:
    # Everything connecting needs, present only when every setting is filled in.
    client_id: str
    redirect_uri: str
    accounts_base_url: str
    web_app_url: str
    ttl: timedelta
    mode: str
    cipher: TokenCipher


def youtube_config(settings: Settings) -> YouTubeConfig | None:
    if not (
        settings.google_oauth_client_id
        and settings.google_oauth_client_secret
        and settings.youtube_oauth_redirect_uri
        and settings.web_app_url
        and settings.token_encryption_key
    ):
        return None
    return YouTubeConfig(
        client_id=settings.google_oauth_client_id,
        redirect_uri=str(settings.youtube_oauth_redirect_uri),
        accounts_base_url=str(settings.google_accounts_base_url).rstrip("/"),
        web_app_url=str(settings.web_app_url).rstrip("/"),
        ttl=timedelta(seconds=settings.youtube_connect_ttl_seconds),
        mode=settings.youtube_app_mode,
        cipher=TokenCipher(settings.token_encryption_key),
    )


def require_config(config: YouTubeConfig | None) -> YouTubeConfig:
    if config is None:
        raise FeatureNotAvailableError("Connecting YouTube channels is not configured here yet.")
    return config


def _hash(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


def _now() -> datetime:
    return datetime.now(UTC)


def _session_context(tenant_id: UUID, session_id: UUID) -> str:
    return f"youtube-connect:{tenant_id}:{session_id}"


def account_context(tenant_id: UUID, account_id: UUID) -> str:
    # The same record binding as Meta tokens: a ciphertext moved to another row does not decrypt.
    return f"channel-account:{tenant_id}:{account_id}"


def _challenge(verifier: str) -> str:
    # PKCE S256: base64url(SHA-256(verifier)) without padding (RFC 7636).
    digest = hashlib.sha256(verifier.encode()).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode()


def missing_for(granted: Iterable[str], channel: YouTubeChannel) -> list[str]:
    granted = set(granted)
    missing = [scope for scope in REQUESTED_SCOPES if scope not in granted]
    if not channel.is_linked:
        missing.append(NOT_LINKED)
    return missing


def derive_state(missing: list[str], mode: str) -> tuple[AccountState, str | None]:
    if missing:
        return (
            AccountState.PERMISSION_MISSING,
            f"Google did not grant: {', '.join(missing)}. Reconnect and tick every box on "
            "Google's screen; an unlinked channel must be set up on YouTube first.",
        )
    if mode == "testing":
        return (
            AccountState.TEST_ONLY,
            "The Google sign-in is in Testing: only its listed test users can connect, Google "
            "ends access after 7 days, and uploads are private.",
        )
    if mode == "unaudited":
        return (
            AccountState.CONNECTED,
            "Uploads are private until the Google project passes YouTube's API compliance audit.",
        )
    return AccountState.CONNECTED, None


async def youtube_account(
    db: AsyncSession, tenant_id: UUID, account_id: UUID, *, lock: bool = False
) -> ChannelAccount:
    # Explicit tenant filter on top of RLS; another tenant's id is a plain 404.
    query = select(ChannelAccount).where(
        ChannelAccount.tenant_id == tenant_id,
        ChannelAccount.id == account_id,
        ChannelAccount.channel == AccountChannel.YOUTUBE,
    )
    account = await db.scalar(query.with_for_update() if lock else query)
    if account is None:
        raise NotFoundError("Account not found.")
    return account


async def start_connect(
    db: AsyncSession,
    ctx: TenantContext,
    config: YouTubeConfig,
    body: YouTubeConnectStart,
    *,
    reconnect_account_id: UUID | None = None,
) -> YouTubeConnectStarted:
    if reconnect_account_id is not None:
        await youtube_account(db, ctx.tenant_id, reconnect_account_id)
    secret = secrets.token_urlsafe(32)
    verifier = secrets.token_urlsafe(64)
    session_id = uuid4()
    session = YouTubeConnectSession(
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
        status=YouTubeConnectStatus.WAITING_FOR_GOOGLE,
        expires_at=_now() + config.ttl,
    )
    db.add(session)
    await db.flush()
    query = urlencode(
        {
            "client_id": config.client_id,
            "redirect_uri": config.redirect_uri,
            "response_type": "code",
            "scope": " ".join(REQUESTED_SCOPES),
            # Offline access gives a refresh token; prompt=consent makes Google send one again on
            # reconnect (it only sends it with a fresh consent).
            "access_type": "offline",
            "prompt": "consent",
            # The tenant travels in the state so the callback can scope its lookup; the secret
            # part proves the request, and only its hash is stored.
            "state": f"{ctx.tenant_id.hex}.{secret}",
            "code_challenge": _challenge(verifier),
            "code_challenge_method": "S256",
        }
    )
    await db.commit()
    return YouTubeConnectStarted(
        connection_id=session.id,
        authorization_url=f"{config.accounts_base_url}/o/oauth2/v2/auth?{query}",
        expires_at=session.expires_at,
    )


def _landing(config: YouTubeConfig, path: str, **params: str) -> str:
    return f"{config.web_app_url}{path}?{urlencode(params)}"


async def handle_callback(
    db: AsyncSession,
    config: YouTubeConfig,
    api: YouTubeApi,
    *,
    state: str | None,
    code: str | None,
    error: str | None,
) -> str:
    """Finish the Google side of a sign-in and return where to send the browser.

    The answer never carries a token, only the connection id and an outcome. A state that is
    unknown, already used or malformed gets a generic failure and changes nothing.
    """
    tenant_hex, _, secret = (state or "").partition(".")
    try:
        tenant_id = UUID(hex=tenant_hex)
    except ValueError:
        return _landing(config, "/accounts", youtube_connect="failed", reason="invalid_state")
    await bind_tenant(db, tenant_id)
    session = await db.scalar(
        select(YouTubeConnectSession)
        .where(
            YouTubeConnectSession.tenant_id == tenant_id,
            YouTubeConnectSession.state_hash == _hash(secret),
        )
        .with_for_update()
    )
    if (
        session is None
        or not secret
        or session.status is not YouTubeConnectStatus.WAITING_FOR_GOOGLE
    ):
        await db.rollback()
        return _landing(config, "/accounts", youtube_connect="failed", reason="invalid_state")

    session.callback_at = _now()
    outcome = await _finish_sign_in(db, config, api, session, code=code, error=error)
    await db.commit()
    return _landing(
        config, session.return_path, youtube_connection=str(session.id), youtube_connect=outcome
    )


def _fail(session: YouTubeConnectSession, reason: str) -> str:
    session.status = YouTubeConnectStatus.FAILED
    session.error_code = reason
    return "failed"


async def _finish_sign_in(
    db: AsyncSession,
    config: YouTubeConfig,
    api: YouTubeApi,
    session: YouTubeConnectSession,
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
        channels = await api.my_channels(tokens.access_token)
    except YouTubeApiError as exc:
        logger.warning("google sign-in failed: status=%s reason=%s", exc.status, exc.reason)
        return _fail(session, "google_error")
    if tokens.refresh_token is None:
        return _fail(session, "no_refresh_token")
    if not channels:
        return _fail(session, "no_channel")

    session.granted_scopes = sorted(tokens.scopes)
    session.candidates = [
        {
            "channel_id": channel.id,
            "title": channel.title,
            "handle": channel.handle,
            "missing_permissions": missing_for(tokens.scopes, channel),
        }
        for channel in channels
    ]
    if session.reconnect_account_id is not None:
        return await _refresh_reconnected(
            db,
            config,
            session,
            channels,
            tokens.scopes,
            tokens.refresh_token,
            tokens.refresh_expires_at,
        )
    session.refresh_token_encrypted = config.cipher.encrypt(
        tokens.refresh_token.get_secret_value(),
        context=_session_context(session.tenant_id, session.id),
    )
    session.status = YouTubeConnectStatus.AWAITING_SELECTION
    # The admin picks the channel after landing back in the app: give them the full window again.
    session.expires_at = _now() + config.ttl
    return "select_channel"


async def _refresh_reconnected(
    db: AsyncSession,
    config: YouTubeConfig,
    session: YouTubeConnectSession,
    channels: list[YouTubeChannel],
    granted: frozenset[str],
    refresh_token: SecretStr,
    refresh_expires_at: datetime | None,
) -> str:
    if session.reconnect_account_id is None:  # pragma: no cover - checked by the caller
        return _fail(session, "account_not_offered")
    try:
        account = await youtube_account(
            db, session.tenant_id, session.reconnect_account_id, lock=True
        )
    except NotFoundError:
        return _fail(session, "account_not_offered")
    channel = next((c for c in channels if c.id == account.provider_account_id), None)
    if channel is None:
        # Signed in with a Google account that does not reach this channel.
        return _fail(session, "account_not_offered")
    # NRC-31: reviving a disconnected channel counts against the limit like a new one.
    if (
        account.state is AccountState.DISCONNECTED
        and await account_access.connection_overflow(
            db, account.tenant_id, [(account.channel.value, account.provider_account_id)]
        )
        is not None
    ):
        return _fail(session, "account_limit_reached")
    try:
        async with db.begin_nested():
            apply_channel(
                config,
                account,
                channel,
                granted,
                refresh_token,
                refresh_expires_at,
                session.initiated_by,
            )
            await db.flush()
    except IntegrityError as exc:
        if ACTIVE_INDEX not in str(exc.orig):
            raise
        return _fail(session, "account_in_use_elsewhere")
    session.status = YouTubeConnectStatus.COMPLETED
    session.completed_at = _now()
    return "reconnected"


def apply_channel(
    config: YouTubeConfig,
    account: ChannelAccount,
    channel: YouTubeChannel,
    granted: frozenset[str],
    refresh_token: SecretStr,
    refresh_expires_at: datetime | None,
    user_sub: str,
) -> None:
    now = _now()
    missing = missing_for(granted, channel)
    account.state, account.state_reason = derive_state(missing, config.mode)
    account.granted_scopes = sorted(granted & set(REQUESTED_SCOPES))
    account.missing_permissions = missing
    account.page_id = channel.id
    account.name = channel.title
    account.handle = channel.handle
    account.token_encrypted = config.cipher.encrypt(
        refresh_token.get_secret_value(),
        context=account_context(account.tenant_id, account.id),
    )
    account.token_expires_at = refresh_expires_at or (
        now + TESTING_REFRESH_LIFETIME if config.mode == "testing" else None
    )
    # NRC-31: the registry version this account was connected under.
    account.capability_version = RECORD.version
    account.connected_by = user_sub
    account.connected_at = now
    account.last_checked_at = now
    account.disconnected_at = None
    account.disconnected_by = None
    account.updated_at = now


async def _own_session(
    db: AsyncSession, ctx: TenantContext, connection_id: UUID, *, lock: bool = False
) -> YouTubeConnectSession:
    # Only the admin who started a sign-in may see or use what it found.
    query = select(YouTubeConnectSession).where(
        YouTubeConnectSession.tenant_id == ctx.tenant_id,
        YouTubeConnectSession.id == connection_id,
        YouTubeConnectSession.initiated_by == ctx.principal.sub,
    )
    session = await db.scalar(query.with_for_update() if lock else query)
    if session is None:
        raise NotFoundError("Connection not found.")
    return session


async def get_connection(
    db: AsyncSession, ctx: TenantContext, connection_id: UUID
) -> YouTubeConnectionRead:
    session = await _own_session(db, ctx, connection_id)
    offered = [str(item["channel_id"]) for item in session.candidates or []]
    connected = set(
        await db.scalars(
            select(ChannelAccount.provider_account_id).where(
                ChannelAccount.tenant_id == ctx.tenant_id,
                ChannelAccount.channel == AccountChannel.YOUTUBE,
                ChannelAccount.state != AccountState.DISCONNECTED,
                ChannelAccount.provider_account_id.in_(offered),
            )
        )
    )
    candidates = [
        YouTubeChannelCandidate.model_validate(
            {
                **item,
                "can_publish": not item["missing_permissions"],
                "already_connected": item["channel_id"] in connected,
            }
        )
        for item in session.candidates or []
    ]
    return YouTubeConnectionRead(
        connection_id=session.id,
        status=session.status,
        error_code=session.error_code,
        expires_at=session.expires_at,
        candidates=candidates if session.status is YouTubeConnectStatus.AWAITING_SELECTION else [],
    )


async def bind_channel(
    db: AsyncSession,
    ctx: TenantContext,
    config: YouTubeConfig,
    api: YouTubeApi,
    connection_id: UUID,
    body: YouTubeBindRequest,
) -> ChannelAccountRead:
    """Connect the channel the admin picked. Only a channel this sign-in listed can be bound."""
    session = await _own_session(db, ctx, connection_id, lock=True)
    if session.status is not YouTubeConnectStatus.AWAITING_SELECTION:
        raise ConnectSessionClosedError(
            "This Google sign-in can no longer connect channels; start a new one.",
            details={"status": session.status.value},
        )
    if session.expires_at <= _now() or session.refresh_token_encrypted is None:
        raise ConnectSessionClosedError(
            "This Google sign-in has expired; start a new one.", details={"status": "expired"}
        )
    offered = {str(item["channel_id"]) for item in session.candidates or []}
    not_offered = AccountNotOfferedError(
        "That channel was not offered by this Google sign-in.",
        details={"channel": AccountChannel.YOUTUBE.value, "account": body.channel_id},
    )
    if body.channel_id not in offered:
        raise not_offered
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
        # Fresh permissions and channel details: nothing from the callback is trusted for binding.
        tokens = await api.refresh(refresh_token)
        channels = {channel.id: channel for channel in await api.my_channels(tokens.access_token)}
    except YouTubeApiError as exc:
        logger.warning("youtube bind failed: status=%s reason=%s", exc.status, exc.reason)
        if exc.token_invalid:
            raise ConnectSessionClosedError(
                "Google no longer accepts this sign-in; start a new one.",
                details={"status": "revoked"},
            ) from None
        raise DependencyUnavailableError("Google did not answer; try again.") from None
    channel = channels.get(body.channel_id)
    if channel is None:
        raise not_offered
    # NRC-31: refuse a channel over the tenant's connected-account limit (409, nothing bound).
    await account_access.ensure_connection_capacity(
        db, ctx.tenant_id, [(AccountChannel.YOUTUBE.value, channel.id)]
    )
    account = await _claim_account(db, ctx, channel)
    try:
        async with db.begin_nested():
            apply_channel(
                config,
                account,
                channel,
                tokens.scopes,
                tokens.refresh_token or refresh_token,
                tokens.refresh_expires_at,
                ctx.principal.sub,
            )
            await db.flush()
    except IntegrityError as exc:
        if ACTIVE_INDEX not in str(exc.orig):
            raise
        await db.rollback()
        raise AccountInUseElsewhereError(
            details={"channel": AccountChannel.YOUTUBE.value, "account": channel.id}
        ) from None
    session.status = YouTubeConnectStatus.COMPLETED
    session.completed_at = _now()
    session.refresh_token_encrypted = None
    await db.commit()
    return to_read(account)


async def _claim_account(
    db: AsyncSession, ctx: TenantContext, channel: YouTubeChannel
) -> ChannelAccount:
    # Insert-if-absent, then lock, as NRC-13 does: two admins binding the same channel at once
    # end up on one row. The placeholder (DISCONNECTED) is overwritten by apply_channel().
    now = _now()
    await db.execute(
        pg_insert(ChannelAccount)
        .values(
            id=uuid4(),
            tenant_id=ctx.tenant_id,
            channel=AccountChannel.YOUTUBE,
            provider_account_id=channel.id,
            page_id=channel.id,
            name=channel.title,
            state=AccountState.DISCONNECTED,
            capability_version=RECORD.version,
            connected_by=ctx.principal.sub,
            connected_at=now,
        )
        .on_conflict_do_nothing(index_elements=["tenant_id", "channel", "provider_account_id"])
    )
    return (
        await db.scalars(
            select(ChannelAccount)
            .where(
                ChannelAccount.tenant_id == ctx.tenant_id,
                ChannelAccount.channel == AccountChannel.YOUTUBE,
                ChannelAccount.provider_account_id == channel.id,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).one()


async def check_channel(
    db: AsyncSession, ctx: TenantContext, config: YouTubeConfig, api: YouTubeApi, account_id: UUID
) -> ChannelAccountRead:
    """Ask Google whether the stored refresh token still works and reaches the channel."""
    account = await youtube_account(db, ctx.tenant_id, account_id, lock=True)
    if account.state is AccountState.DISCONNECTED or account.token_encrypted is None:
        await db.rollback()
        return to_read(account)
    now = _now()
    try:
        refresh_token = SecretStr(
            config.cipher.decrypt(
                account.token_encrypted,
                context=account_context(account.tenant_id, account.id),
            )
        )
        tokens = await api.refresh(refresh_token)
        channel = next(
            (c for c in await api.my_channels(tokens.access_token) if c.id == account.page_id),
            None,
        )
    except TokenDecryptError:
        mark_lost(account, now)
    except YouTubeApiError as exc:
        if not exc.token_invalid:
            await db.rollback()
            raise DependencyUnavailableError("Google did not answer; try again.") from None
        mark_lost(account, now)
    else:
        if channel is None:
            account.state = AccountState.REVOKED
            account.state_reason = (
                "This Google sign-in no longer reaches the channel. Reconnect the channel."
            )
        else:
            missing = missing_for(tokens.scopes, channel)
            account.state, account.state_reason = derive_state(missing, config.mode)
            account.missing_permissions = missing
            account.granted_scopes = sorted(tokens.scopes & set(REQUESTED_SCOPES))
            account.name = channel.title
            account.handle = channel.handle
            account.capability_version = RECORD.version
            if tokens.refresh_token is not None:
                store_refresh_token(config.cipher, account, tokens.refresh_token)
    account.last_checked_at = now
    account.updated_at = now
    await db.commit()
    return to_read(account)


def mark_lost(account: ChannelAccount, now: datetime) -> None:
    # Google refused the refresh token: expired when its known lifetime has passed, else revoked.
    expired = account.token_expires_at is not None and account.token_expires_at <= now
    account.state = AccountState.EXPIRED if expired else AccountState.REVOKED
    account.state_reason = (
        "Google access has expired (7-day limit while the sign-in is in Testing). Reconnect "
        "the channel."
        if expired
        else "Google no longer accepts this channel's access (removed in the Google account or "
        "password changed). Reconnect the channel."
    )
    account.updated_at = now


def store_refresh_token(cipher: TokenCipher, account: ChannelAccount, token: SecretStr) -> None:
    account.token_encrypted = cipher.encrypt(
        token.get_secret_value(), context=account_context(account.tenant_id, account.id)
    )


def revoke_on_disconnect(config: YouTubeConfig, api: YouTubeApi) -> BeforeWipe:
    """A disconnect hook that ends the Google grant before the token is forgotten.

    Best effort: if Google does not answer, the account is still disconnected here and the token
    deleted; the grant then lapses after 6 months unused or when the owner removes the app in
    their Google account.
    """

    async def revoke(account: ChannelAccount) -> None:
        if account.channel is not AccountChannel.YOUTUBE or account.token_encrypted is None:
            return
        try:
            token = SecretStr(
                config.cipher.decrypt(
                    account.token_encrypted,
                    context=account_context(account.tenant_id, account.id),
                )
            )
            await api.revoke(token)
        except TokenDecryptError:
            logger.warning(
                "youtube revoke skipped: token does not decrypt (account %s)", account.id
            )
        except YouTubeApiError as exc:
            logger.warning(
                "youtube revoke failed (account %s): status=%s reason=%s",
                account.id,
                exc.status,
                exc.reason,
            )

    return revoke


def allowed_privacy(mode: str) -> frozenset[PrivacyStatus]:
    # Our rule, not YouTube's (it stopped forcing private on 2 Nov 2026): uploads stay private
    # until the Google project has passed YouTube's API compliance audit.
    if mode == "audited":
        return frozenset(PrivacyStatus)
    return frozenset({PrivacyStatus.PRIVATE})


async def load_publish_target(
    db: AsyncSession,
    tenant_id: UUID,
    account_id: UUID,
    config: YouTubeConfig,
    api: YouTubeApi,
) -> YouTubePublishTarget:
    """A fresh access token and the upload rules for one send, checked right before it.

    For the NRC-14 worker, after dispatch_gate.check_dispatch allowed the send, on a session
    bound to the tenant. Another tenant's account is a 404 (NotFoundError). Refuses
    (AccountNotPublishableError, 409) an account that is not publishable now, lacks a scope, has
    an unreadable token, or whose refresh token Google refuses (the account is then marked
    REVOKED or EXPIRED). Commits only the account changes it makes.

    Raises:
        NotFoundError: no YouTube account with this id in this tenant.
        AccountNotPublishableError: see above; details.reason says why.
        DependencyUnavailableError: Google did not answer; retry later.
    """
    account = await youtube_account(db, tenant_id, account_id, lock=True)
    if account.state not in PUBLISHABLE:
        state = account.state.value  # read before the rollback expires the row
        await db.rollback()
        raise AccountNotPublishableError(details={"reason": state})
    if account.missing_permissions or not set(REQUESTED_SCOPES) <= set(account.granted_scopes):
        missing = sorted(set(REQUESTED_SCOPES) - set(account.granted_scopes))
        await db.rollback()
        raise AccountNotPublishableError(
            details={"reason": "permission_missing", "missing": missing}
        )
    now = _now()
    try:
        refresh_token = SecretStr(
            config.cipher.decrypt(
                account.token_encrypted or "",
                context=account_context(account.tenant_id, account.id),
            )
        )
    except TokenDecryptError:
        mark_lost(account, now)
        await db.commit()
        raise AccountNotPublishableError(details={"reason": "token_unreadable"}) from None
    try:
        tokens = await api.refresh(refresh_token)
    except YouTubeApiError as exc:
        if not exc.token_invalid:
            await db.rollback()
            raise DependencyUnavailableError("Google did not answer; try again.") from None
        mark_lost(account, now)
        reason = account.state.value
        await db.commit()
        raise AccountNotPublishableError(details={"reason": reason}) from None
    if not set(REQUESTED_SCOPES) <= tokens.scopes:
        # The owner removed a permission in their Google account since the last check. The
        # worker may change only the dispatch-check columns (no granted_scopes); the next
        # check or reconnect refreshes the rest.
        account.missing_permissions = [s for s in REQUESTED_SCOPES if s not in tokens.scopes]
        account.state, account.state_reason = derive_state(account.missing_permissions, config.mode)
        account.updated_at = now
        missing = list(account.missing_permissions)
        await db.commit()
        raise AccountNotPublishableError(
            details={"reason": "permission_missing", "missing": missing}
        )
    if tokens.refresh_token is not None:
        store_refresh_token(config.cipher, account, tokens.refresh_token)
        account.updated_at = now
    target = YouTubePublishTarget(
        tenant_id=account.tenant_id,
        account_id=account.id,
        channel_id=account.provider_account_id,
        access_token=tokens.access_token,
        access_expires_at=tokens.expires_at,
        allowed_privacy=allowed_privacy(config.mode),
    )
    await db.commit()
    return target
