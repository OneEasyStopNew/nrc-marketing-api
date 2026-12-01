"""Connecting TikTok creator accounts through Login Kit (NRC-35).

Flow: an admin starts a login (one-time state, stored as a hash) -> TikTok -> the callback swaps
the code for tokens and reads creator_info -> the browser lands on the web app -> the same admin
confirms the account it found. Only then is a channel_accounts row created (or the reconnected
one refreshed). Tokens are stored sealed with TokenCipher, bound to the row they belong to.

TikTok replaces the refresh token on every refresh and the old one stops working, so a refresh
runs under the account's row lock and is committed before the new access token is used.
"""

import hashlib
import json
import logging
import secrets
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Final
from urllib.parse import urlencode
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, SecretStr, ValidationError
from sqlalchemy import select, update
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
    WrongChannelError,
)
from app.db.session import bind_tenant
from app.models import ChannelAccount, TikTokAccountProfile, TikTokConnectSession
from app.models.channel_accounts import AccountChannel, AccountState
from app.models.tiktok import PrivacyLevel, TikTokConnectStatus
from app.schemas.channel_accounts import ChannelAccountRead
from app.schemas.tiktok import (
    TikTokAccountRead,
    TikTokCandidate,
    TikTokConnectionRead,
    TikTokConnectStart,
    TikTokConnectStarted,
    TikTokCreatorOptions,
    TikTokModeCapability,
    TikTokModeStatus,
)
from app.services import account_access, channel_accounts
from app.services.channel_capabilities import tiktok as tiktok_record
from app.services.tiktok_api import (
    REQUESTED_SCOPES,
    SCOPE_PUBLISH,
    SCOPE_UPLOAD,
    CreatorInfo,
    TikTokApi,
    TikTokApiError,
    TikTokTokens,
)

logger = logging.getLogger(__name__)

CALLBACK_PATH: Final = "/webhooks/tiktok/oauth/callback"
AUTHORIZE_PATH: Final = "/v2/auth/authorize/"
# Refresh when less than this is left, so a token never expires in the middle of a send.
REFRESH_MARGIN: Final = timedelta(minutes=10)
PUBLISHING_SCOPES: Final = (SCOPE_PUBLISH, SCOPE_UPLOAD)
PUBLISHABLE: Final = frozenset({AccountState.CONNECTED, AccountState.TEST_ONLY})
_ACCESS_GONE: Final = frozenset({AccountState.EXPIRED, AccountState.REVOKED})
_DEAD: Final = _ACCESS_GONE | {AccountState.DISCONNECTED}
# creator_info answers these when the creator cannot post now; the account itself is fine.
CREATOR_BLOCKED_CODES: Final = frozenset(
    {"spam_risk_too_many_posts", "spam_risk_user_banned_from_posting", "reached_active_user_cap"}
)
DEFAULT_NAME: Final = "TikTok account"


@dataclass(frozen=True, slots=True)
class TikTokConfig:
    # Everything connecting needs, present only when every setting is filled in.
    client_key: str
    redirect_uri: str
    auth_base_url: str
    web_app_url: str
    ttl: timedelta
    audited: bool
    verified_url_prefixes: tuple[str, ...]
    cipher: TokenCipher


def tiktok_config(settings: Settings) -> TikTokConfig | None:
    if not (
        settings.tiktok_client_key
        and settings.tiktok_client_secret
        and settings.tiktok_oauth_redirect_uri
        and settings.web_app_url
        and settings.token_encryption_key
    ):
        return None
    return TikTokConfig(
        client_key=settings.tiktok_client_key,
        redirect_uri=str(settings.tiktok_oauth_redirect_uri),
        auth_base_url=str(settings.tiktok_auth_base_url).rstrip("/"),
        web_app_url=str(settings.web_app_url).rstrip("/"),
        ttl=timedelta(seconds=settings.tiktok_connect_ttl_seconds),
        audited=settings.tiktok_app_audit == "audited",
        verified_url_prefixes=settings.tiktok_verified_url_prefixes,
        cipher=TokenCipher(settings.token_encryption_key),
    )


def require_tiktok_config(config: TikTokConfig | None) -> TikTokConfig:
    if config is None:
        raise FeatureNotAvailableError("Connecting TikTok accounts is not configured here yet.")
    return config


class TokenPair(BaseModel):
    """Access and refresh token, sealed together so one wipe removes both."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    access_token: SecretStr
    refresh_token: SecretStr


class CreatorSnapshot(BaseModel):
    """Safe creator_info fields kept between the callback and the confirmation; no token."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    nickname: str | None = None
    username: str | None = None
    privacy_level_options: tuple[str, ...] = ()
    comment_disabled: bool = True
    duet_disabled: bool = True
    stitch_disabled: bool = True
    max_video_post_duration_sec: int | None = None
    posting_blocked_reason: str | None = None

    @classmethod
    def from_info(cls, info: CreatorInfo) -> CreatorSnapshot:
        return cls(
            nickname=info.nickname,
            username=info.username,
            privacy_level_options=info.privacy_level_options,
            comment_disabled=info.comment_disabled,
            duet_disabled=info.duet_disabled,
            stitch_disabled=info.stitch_disabled,
            max_video_post_duration_sec=info.max_video_post_duration_sec,
        )


def _hash(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


def _now() -> datetime:
    return datetime.now(UTC)


def _session_context(tenant_id: UUID, session_id: UUID) -> str:
    return f"tiktok-connect:{tenant_id}:{session_id}"


def account_token_context(tenant_id: UUID, account_id: UUID) -> str:
    # The same context NRC-13 uses for every channel account (docs/social-accounts.md).
    return f"channel-account:{tenant_id}:{account_id}"


def seal(cipher: TokenCipher, pair: TokenPair, *, context: str) -> str:
    plain = json.dumps(
        {
            "access_token": pair.access_token.get_secret_value(),
            "refresh_token": pair.refresh_token.get_secret_value(),
        },
        allow_nan=False,
    )
    return cipher.encrypt(plain, context=context)


def unseal(cipher: TokenCipher, stored: str, *, context: str) -> TokenPair:
    plain = cipher.decrypt(stored, context=context)
    try:
        return TokenPair.model_validate_json(plain)
    except ValidationError:
        # Never echo the value: it holds the tokens.
        raise TokenDecryptError("stored TikTok tokens have an unexpected shape") from None


def derive_state(granted: frozenset[str], audited: bool) -> tuple[AccountState, str | None]:
    if SCOPE_PUBLISH not in granted:
        return (
            AccountState.PERMISSION_MISSING,
            f"TikTok did not grant {SCOPE_PUBLISH}. Reconnect and allow posting to TikTok.",
        )
    if not audited:
        return (
            AccountState.TEST_ONLY,
            "The TikTok app has not passed TikTok's audit yet: posts stay private (only the "
            "creator sees them), the TikTok account must be private, and such posts never count "
            "as published.",
        )
    return AccountState.CONNECTED, None


def _missing(granted: frozenset[str]) -> list[str]:
    return [scope for scope in PUBLISHING_SCOPES if scope not in granted]


def offered_privacy(options: tuple[str, ...] | list[str], *, audited: bool) -> list[PrivacyLevel]:
    """The privacy levels the post screen may offer. Unaudited apps: only SELF_ONLY."""
    valid = [PrivacyLevel(value) for value in options if value in PrivacyLevel]
    if audited:
        return valid
    return [PrivacyLevel.SELF_ONLY] if PrivacyLevel.SELF_ONLY in valid else []


def mode_capabilities(
    *,
    state: AccountState,
    granted: frozenset[str],
    audited: bool,
    creator: CreatorSnapshot | None,
) -> tuple[TikTokModeCapability, TikTokModeCapability]:
    """(direct_post, upload) for an account in this state with these grants."""

    def blocked(reason: str) -> TikTokModeCapability:
        return TikTokModeCapability(status=TikTokModeStatus.BLOCKED, reason=reason)

    gone = "TikTok access is gone. Reconnect the account." if state in _DEAD else None
    held = creator.posting_blocked_reason if creator is not None else None
    if gone is not None:
        direct = blocked(gone)
    elif SCOPE_PUBLISH not in granted:
        direct = TikTokModeCapability(
            status=TikTokModeStatus.NOT_GRANTED,
            reason=f"Reconnect and allow {SCOPE_PUBLISH} to post directly.",
        )
    elif held is not None:
        direct = blocked(f"TikTok says the creator cannot post now ({held}). Try again later.")
    elif (
        not audited
        and creator is not None
        and (PrivacyLevel.PUBLIC_TO_EVERYONE.value in creator.privacy_level_options)
    ):
        direct = blocked(
            "The TikTok app is unaudited, and TikTok then only accepts posts from private "
            "accounts. Make the TikTok account private, then check it again."
        )
    elif not audited:
        direct = TikTokModeCapability(
            status=TikTokModeStatus.PRIVATE_ONLY,
            reason="Unaudited TikTok app: posts are visible to the creator only.",
        )
    else:
        direct = TikTokModeCapability(status=TikTokModeStatus.AVAILABLE, reason=None)

    if gone is not None:
        upload = blocked(gone)
    elif SCOPE_UPLOAD not in granted:
        upload = TikTokModeCapability(
            status=TikTokModeStatus.NOT_GRANTED,
            reason=f"Reconnect and allow {SCOPE_UPLOAD} to send drafts to the TikTok inbox.",
        )
    elif held == "spam_risk_user_banned_from_posting":
        upload = blocked("TikTok has banned this creator from posting.")
    else:
        upload = TikTokModeCapability(status=TikTokModeStatus.AVAILABLE, reason=None)
    return direct, upload


def _snapshot(profile: TikTokAccountProfile | None) -> CreatorSnapshot | None:
    if profile is None or profile.checked_at is None:
        return None
    return CreatorSnapshot(
        nickname=profile.nickname,
        username=profile.username,
        privacy_level_options=tuple(profile.privacy_level_options),
        comment_disabled=profile.comment_disabled,
        duet_disabled=profile.duet_disabled,
        stitch_disabled=profile.stitch_disabled,
        max_video_post_duration_sec=profile.max_video_post_duration_sec,
        posting_blocked_reason=profile.posting_blocked_reason,
    )


def to_tiktok_read(
    config: TikTokConfig, account: ChannelAccount, profile: TikTokAccountProfile | None
) -> TikTokAccountRead:
    creator = _snapshot(profile)
    granted = frozenset(account.granted_scopes)
    direct, upload = mode_capabilities(
        state=account.state, granted=granted, audited=config.audited, creator=creator
    )
    return TikTokAccountRead(
        account=channel_accounts.to_read(account),
        tiktok=TikTokCreatorOptions(
            nickname=creator.nickname if creator else None,
            username=creator.username if creator else account.handle,
            app_audit="audited" if config.audited else "unaudited",
            privacy_level_options=offered_privacy(
                creator.privacy_level_options if creator else (), audited=config.audited
            ),
            comment_disabled=creator.comment_disabled if creator else True,
            duet_disabled=creator.duet_disabled if creator else True,
            stitch_disabled=creator.stitch_disabled if creator else True,
            max_video_post_duration_sec=creator.max_video_post_duration_sec if creator else None,
            direct_post=direct,
            upload=upload,
            pull_from_url=bool(config.verified_url_prefixes),
            checked_at=profile.checked_at if profile else None,
        ),
    )


# ---- connect


async def tiktok_account(
    db: AsyncSession, tenant_id: UUID, account_id: UUID, *, lock: bool = False
) -> ChannelAccount:
    """One TikTok account of this tenant; 404 for unknown or other tenants' ids."""
    query = select(ChannelAccount).where(
        ChannelAccount.tenant_id == tenant_id, ChannelAccount.id == account_id
    )
    if lock:
        query = query.with_for_update().execution_options(populate_existing=True)
    account = await db.scalar(query)
    if account is None:
        raise NotFoundError("Account not found.")
    if account.channel is not AccountChannel.TIKTOK:
        raise WrongChannelError(
            details={"channel": account.channel.value, "use": f"/channel-accounts/{account.id}"}
        )
    return account


async def _profile(db: AsyncSession, account: ChannelAccount) -> TikTokAccountProfile | None:
    return await db.scalar(
        select(TikTokAccountProfile)
        .where(
            TikTokAccountProfile.tenant_id == account.tenant_id,
            TikTokAccountProfile.account_id == account.id,
        )
        .execution_options(populate_existing=True)
    )


async def start_connect(
    db: AsyncSession,
    ctx: TenantContext,
    config: TikTokConfig,
    body: TikTokConnectStart,
    *,
    reconnect_account_id: UUID | None = None,
) -> TikTokConnectStarted:
    if reconnect_account_id is not None:
        await tiktok_account(db, ctx.tenant_id, reconnect_account_id)
    secret = secrets.token_urlsafe(32)
    session = TikTokConnectSession(
        tenant_id=ctx.tenant_id,
        state_hash=_hash(secret),
        initiated_by=ctx.principal.sub,
        reconnect_account_id=reconnect_account_id,
        return_path=body.return_path,
        status=TikTokConnectStatus.WAITING_FOR_TIKTOK,
        expires_at=_now() + config.ttl,
    )
    db.add(session)
    await db.flush()
    query = urlencode(
        {
            "client_key": config.client_key,
            "response_type": "code",
            "scope": ",".join(REQUESTED_SCOPES),
            "redirect_uri": config.redirect_uri,
            # The tenant travels in the state so the callback can scope its lookup; the secret
            # part proves the request, and only its hash is stored.
            "state": f"{ctx.tenant_id.hex}.{secret}",
            # Always show TikTok's consent page, so the admin sees which account they grant.
            "disable_auto_auth": "1",
        }
    )
    await db.commit()
    return TikTokConnectStarted(
        connection_id=session.id,
        authorization_url=f"{config.auth_base_url}{AUTHORIZE_PATH}?{query}",
        expires_at=session.expires_at,
    )


def _landing(config: TikTokConfig, path: str, **params: str) -> str:
    return f"{config.web_app_url}{path}?{urlencode(params)}"


async def handle_callback(
    db: AsyncSession,
    config: TikTokConfig,
    api: TikTokApi,
    *,
    state: str | None,
    code: str | None,
    error: str | None,
) -> str:
    """Finish the TikTok side of a login and return where to send the browser.

    The answer never carries a token, only the connection id and an outcome. A state that is
    unknown, already used, expired or malformed gets a generic failure and changes nothing.
    """
    invalid = _landing(config, "/accounts", tiktok_connect="failed", reason="invalid_state")
    tenant_hex, _, secret = (state or "").partition(".")
    try:
        tenant_id = UUID(hex=tenant_hex)
    except ValueError:
        return invalid
    if not secret:
        return invalid
    await bind_tenant(db, tenant_id)
    session = await db.scalar(
        select(TikTokConnectSession)
        .where(
            TikTokConnectSession.tenant_id == tenant_id,
            TikTokConnectSession.state_hash == _hash(secret),
        )
        .with_for_update()
    )
    if session is None or session.status is not TikTokConnectStatus.WAITING_FOR_TIKTOK:
        await db.rollback()
        return invalid
    session.callback_at = _now()
    outcome = await _finish_login(db, config, api, session, code=code, error=error)
    await db.commit()
    return _landing(
        config, session.return_path, tiktok_connection=str(session.id), tiktok_connect=outcome
    )


def _fail(session: TikTokConnectSession, reason: str) -> str:
    session.status = TikTokConnectStatus.FAILED
    session.error_code = reason
    return "failed"


async def _finish_login(
    db: AsyncSession,
    config: TikTokConfig,
    api: TikTokApi,
    session: TikTokConnectSession,
    *,
    code: str | None,
    error: str | None,
) -> str:
    if session.expires_at <= _now():
        return _fail(session, "state_expired")
    if error is not None or not code:
        return _fail(session, "login_cancelled")
    try:
        tokens = await api.exchange_code(code, config.redirect_uri)
    except TikTokApiError as exc:
        logger.warning("tiktok code exchange failed: code=%r status=%s", exc.code, exc.http_status)
        return _fail(session, "tiktok_error")
    try:
        creator = await read_creator(api, tokens.access_token, tokens.scopes)
    except TikTokApiError as exc:
        logger.warning("tiktok creator_info failed: code=%r status=%s", exc.code, exc.http_status)
        await _discard(api, tokens)
        return _fail(session, "tiktok_error")
    if session.reconnect_account_id is not None:
        account = await db.scalar(
            select(ChannelAccount).where(
                ChannelAccount.tenant_id == session.tenant_id,
                ChannelAccount.id == session.reconnect_account_id,
            )
        )
        if account is None or account.provider_account_id != tokens.open_id:
            # Signed in as another TikTok user: nothing is kept.
            await _discard(api, tokens)
            return _fail(session, "account_mismatch")
    session.open_id = tokens.open_id
    session.granted_scopes = sorted(tokens.scopes)
    session.token_encrypted = seal(
        config.cipher,
        TokenPair(access_token=tokens.access_token, refresh_token=tokens.refresh_token),
        context=_session_context(session.tenant_id, session.id),
    )
    session.token_expires_at = tokens.expires_at
    session.refresh_expires_at = tokens.refresh_expires_at
    session.creator = creator.model_dump(mode="json") if creator is not None else None
    session.status = TikTokConnectStatus.AWAITING_CONFIRMATION
    # The admin confirms after landing back in the app: give them the full window again.
    session.expires_at = _now() + config.ttl
    return "confirm_account"


async def read_creator(
    api: TikTokApi, token: SecretStr, scopes: frozenset[str]
) -> CreatorSnapshot | None:
    """creator_info, or None without video.publish (TikTok refuses the call then)."""
    if SCOPE_PUBLISH not in scopes:
        return None
    try:
        info = await api.creator_info(token)
    except TikTokApiError as exc:
        if exc.code in CREATOR_BLOCKED_CODES:
            return CreatorSnapshot(posting_blocked_reason=exc.code)
        raise
    return CreatorSnapshot.from_info(info)


async def _discard(api: TikTokApi, tokens: TikTokTokens) -> None:
    # Best effort: a grant we will not keep is handed back to TikTok.
    try:
        await api.revoke(tokens.access_token)
    except TikTokApiError as exc:
        logger.warning("tiktok revoke of an unused grant failed: code=%r", exc.code)


async def _own_session(
    db: AsyncSession, ctx: TenantContext, connection_id: UUID, *, lock: bool = False
) -> TikTokConnectSession:
    # Only the admin who started a login may see or finish it.
    query = select(TikTokConnectSession).where(
        TikTokConnectSession.tenant_id == ctx.tenant_id,
        TikTokConnectSession.id == connection_id,
        TikTokConnectSession.initiated_by == ctx.principal.sub,
    )
    session = await db.scalar(query.with_for_update() if lock else query)
    if session is None:
        raise NotFoundError("Connection not found.")
    return session


def _session_creator(session: TikTokConnectSession) -> CreatorSnapshot | None:
    return CreatorSnapshot.model_validate(session.creator) if session.creator else None


async def get_connection(
    db: AsyncSession, ctx: TenantContext, config: TikTokConfig, connection_id: UUID
) -> TikTokConnectionRead:
    session = await _own_session(db, ctx, connection_id)
    candidate = None
    if session.status is TikTokConnectStatus.AWAITING_CONFIRMATION and session.open_id:
        granted = frozenset(session.granted_scopes or ())
        creator = _session_creator(session)
        state, _ = derive_state(granted, config.audited)
        direct, upload = mode_capabilities(
            state=state, granted=granted, audited=config.audited, creator=creator
        )
        connected = await db.scalar(
            select(ChannelAccount.id).where(
                ChannelAccount.tenant_id == ctx.tenant_id,
                ChannelAccount.channel == AccountChannel.TIKTOK,
                ChannelAccount.provider_account_id == session.open_id,
                ChannelAccount.state != AccountState.DISCONNECTED,
            )
        )
        candidate = TikTokCandidate(
            nickname=creator.nickname if creator else None,
            username=creator.username if creator else None,
            state=state,
            permissions=sorted(granted & set(REQUESTED_SCOPES)),
            missing_permissions=_missing(granted),
            already_connected=connected is not None,
            direct_post=direct,
            upload=upload,
        )
    return TikTokConnectionRead(
        connection_id=session.id,
        status=session.status,
        error_code=session.error_code,
        expires_at=session.expires_at,
        candidate=candidate,
    )


async def confirm_account(
    db: AsyncSession, ctx: TenantContext, config: TikTokConfig, connection_id: UUID
) -> TikTokAccountRead:
    """Bind the TikTok account the login found. Only the admin who started it can confirm."""
    session = await _own_session(db, ctx, connection_id, lock=True)
    closed = "This TikTok login can no longer be confirmed; start a new one."
    if session.status is not TikTokConnectStatus.AWAITING_CONFIRMATION:
        raise ConnectSessionClosedError(closed, details={"status": session.status.value})
    if (
        session.expires_at <= _now()
        or session.token_encrypted is None
        or session.open_id is None
        or session.token_expires_at is None
    ):
        raise ConnectSessionClosedError(closed, details={"status": "expired"})
    try:
        pair = unseal(
            config.cipher,
            session.token_encrypted,
            context=_session_context(session.tenant_id, session.id),
        )
    except TokenDecryptError:
        raise ConnectSessionClosedError(closed, details={"status": "expired"}) from None
    creator = _session_creator(session)
    if session.reconnect_account_id is not None:
        account = await tiktok_account(db, ctx.tenant_id, session.reconnect_account_id, lock=True)
        if account.provider_account_id != session.open_id:
            raise AccountNotOfferedError(
                "This TikTok login is for another TikTok account.",
                details={"channel": AccountChannel.TIKTOK.value, "account": str(account.id)},
            )
        if account.state is AccountState.DISCONNECTED:
            # NRC-31: reviving a disconnected account counts like a new one.
            await account_access.ensure_connection_capacity(
                db, ctx.tenant_id, [(AccountChannel.TIKTOK.value, session.open_id)]
            )
    else:
        # NRC-31: after the provider calls, before any row is created.
        await account_access.ensure_connection_capacity(
            db, ctx.tenant_id, [(AccountChannel.TIKTOK.value, session.open_id)]
        )
        account = await _claim_account(db, ctx, session.open_id, creator)
    granted = frozenset(session.granted_scopes or ())
    _apply_login(config, account, granted, pair, session, ctx.principal.sub, creator)
    await _save_profile(db, account, creator, refresh_expires_at=session.refresh_expires_at)
    session.status = TikTokConnectStatus.COMPLETED
    session.completed_at = _now()
    session.token_encrypted = None
    await db.commit()
    return to_tiktok_read(config, account, await _profile(db, account))


async def _claim_account(
    db: AsyncSession, ctx: TenantContext, open_id: str, creator: CreatorSnapshot | None
) -> ChannelAccount:
    # Insert-if-absent, then lock (FA-93): two confirmations of the same TikTok account end up
    # on one row. The placeholder values are overwritten by _apply_login() before commit.
    await db.execute(
        pg_insert(ChannelAccount)
        .values(
            id=uuid4(),
            tenant_id=ctx.tenant_id,
            channel=AccountChannel.TIKTOK,
            provider_account_id=open_id,
            page_id=open_id,
            name=_display_name(creator),
            state=AccountState.DISCONNECTED,
            capability_version=tiktok_record.RECORD.version,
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
                ChannelAccount.channel == AccountChannel.TIKTOK,
                ChannelAccount.provider_account_id == open_id,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).one()


def _display_name(creator: CreatorSnapshot | None) -> str:
    if creator is None:
        return DEFAULT_NAME
    return creator.nickname or creator.username or DEFAULT_NAME


def _apply_login(
    config: TikTokConfig,
    account: ChannelAccount,
    granted: frozenset[str],
    pair: TokenPair,
    session: TikTokConnectSession,
    user_sub: str,
    creator: CreatorSnapshot | None,
) -> None:
    now = _now()
    account.state, account.state_reason = derive_state(granted, config.audited)
    account.granted_scopes = sorted(granted & set(REQUESTED_SCOPES))
    account.missing_permissions = _missing(granted)
    account.name = _display_name(creator) if creator is not None else account.name
    if creator is not None and creator.username:
        account.handle = creator.username
    account.token_encrypted = seal(
        config.cipher, pair, context=account_token_context(account.tenant_id, account.id)
    )
    account.token_expires_at = session.token_expires_at
    account.capability_version = tiktok_record.RECORD.version
    account.connected_by = user_sub
    account.connected_at = now
    account.last_checked_at = now
    account.disconnected_at = None
    account.disconnected_by = None
    account.updated_at = now


async def _save_profile(
    db: AsyncSession,
    account: ChannelAccount,
    creator: CreatorSnapshot | None,
    *,
    refresh_expires_at: datetime | None,
) -> None:
    now = _now()
    values: dict[str, object] = {"refresh_expires_at": refresh_expires_at, "updated_at": now}
    if creator is not None:
        values |= {
            "nickname": creator.nickname,
            "username": creator.username,
            "privacy_level_options": list(creator.privacy_level_options),
            "comment_disabled": creator.comment_disabled,
            "duet_disabled": creator.duet_disabled,
            "stitch_disabled": creator.stitch_disabled,
            "max_video_post_duration_sec": creator.max_video_post_duration_sec,
            "posting_blocked_reason": creator.posting_blocked_reason,
            "checked_at": now,
        }
    statement = pg_insert(TikTokAccountProfile).values(
        account_id=account.id, tenant_id=account.tenant_id, **values
    )
    await db.execute(statement.on_conflict_do_update(index_elements=["account_id"], set_=values))


# ---- tokens


async def access_token(
    db: AsyncSession,
    config: TikTokConfig,
    api: TikTokApi,
    account: ChannelAccount,
    *,
    stale: SecretStr | None = None,
) -> SecretStr:
    """A working access token for the account, refreshed (and committed) when due.

    stale: a token TikTok just refused; refresh even if it is not due, unless another worker
    has already replaced it.

    Raises:
        AccountNotPublishableError: the grant is gone; the account is marked and committed.
        TikTokApiError: TikTok could not be asked now (transient); nothing changed.
    """
    if not _due(account) and stale is None:
        return _unseal_account(config, account).access_token
    # Refresh under the row lock: TikTok invalidates the old refresh token, so two workers must
    # never spend it at once.
    account = await tiktok_account(db, account.tenant_id, account.id, lock=True)
    # Commit, not rollback, to release the lock: a rollback would expire the loaded row.
    if account.state in _DEAD or account.token_encrypted is None:
        await db.commit()
        raise AccountNotPublishableError(details={"reason": account.state.value})
    try:
        pair = _unseal_account(config, account)
    except TokenDecryptError:
        await _lose_access(db, account, expired=False)
        raise AccountNotPublishableError(details={"reason": "token_unreadable"}) from None
    replaced = stale is not None and (
        pair.access_token.get_secret_value() != stale.get_secret_value()
    )
    if replaced or (stale is None and not _due(account)):
        await db.commit()
        return pair.access_token
    try:
        tokens = await api.refresh(pair.refresh_token)
    except TikTokApiError as exc:
        if exc.transient:
            await db.commit()
            raise
        logger.warning(
            "tiktok refresh refused: account=%s code=%r status=%s",
            account.id,
            exc.code,
            exc.http_status,
        )
        profile = await _profile(db, account)
        expired = (
            profile is not None
            and profile.refresh_expires_at is not None
            and profile.refresh_expires_at <= _now()
        )
        await _lose_access(db, account, expired=expired)
        raise AccountNotPublishableError(
            details={"reason": "token_expired" if expired else "access_revoked"}
        ) from None
    if tokens.open_id != account.provider_account_id:
        await _lose_access(db, account, expired=False)
        raise AccountNotPublishableError(details={"reason": "token_unreadable"})
    _store_tokens(config, account, tokens)
    await db.execute(
        update(TikTokAccountProfile)
        .where(
            TikTokAccountProfile.tenant_id == account.tenant_id,
            TikTokAccountProfile.account_id == account.id,
        )
        .values(refresh_expires_at=tokens.refresh_expires_at, updated_at=_now())
    )
    # Durable before use: the old refresh token no longer works.
    await db.commit()
    return tokens.access_token


def _due(account: ChannelAccount) -> bool:
    expires = account.token_expires_at
    return expires is None or expires - _now() <= REFRESH_MARGIN


def _unseal_account(config: TikTokConfig, account: ChannelAccount) -> TokenPair:
    if account.token_encrypted is None:
        raise TokenDecryptError("no stored TikTok token")
    return unseal(
        config.cipher,
        account.token_encrypted,
        context=account_token_context(account.tenant_id, account.id),
    )


def _store_tokens(config: TikTokConfig, account: ChannelAccount, tokens: TikTokTokens) -> None:
    account.token_encrypted = seal(
        config.cipher,
        TokenPair(access_token=tokens.access_token, refresh_token=tokens.refresh_token),
        context=account_token_context(account.tenant_id, account.id),
    )
    account.token_expires_at = tokens.expires_at
    granted = frozenset(tokens.scopes)
    if account.state not in _DEAD:
        account.state, account.state_reason = derive_state(granted, config.audited)
    account.granted_scopes = sorted(granted & set(REQUESTED_SCOPES))
    account.missing_permissions = _missing(granted)
    account.capability_version = tiktok_record.RECORD.version
    account.updated_at = _now()


async def _lose_access(db: AsyncSession, account: ChannelAccount, *, expired: bool) -> None:
    """Mark the account EXPIRED or REVOKED and forget its tokens; commits."""
    account.state = AccountState.EXPIRED if expired else AccountState.REVOKED
    account.state_reason = (
        "TikTok access has expired. Reconnect the account."
        if expired
        else "TikTok no longer accepts this account's access (removed in TikTok or revoked). "
        "Reconnect the account."
    )
    account.token_encrypted = None
    account.updated_at = _now()
    await db.commit()


async def with_token[T](
    db: AsyncSession,
    config: TikTokConfig,
    api: TikTokApi,
    account: ChannelAccount,
    call: Callable[[SecretStr], Awaitable[T]],
) -> T:
    """Run one TikTok call; on access_token_invalid refresh once and run it again.

    Only for calls whose 401 means "not done" (TikTok checks the token before anything else).
    """
    token = await access_token(db, config, api, account)
    try:
        return await call(token)
    except TikTokApiError as exc:
        if not exc.token_invalid:
            raise
    token = await access_token(db, config, api, account, stale=token)
    try:
        return await call(token)
    except TikTokApiError as exc:
        if exc.token_invalid:
            await _lose_access(db, account, expired=False)
            raise AccountNotPublishableError(details={"reason": "access_revoked"}) from None
        raise


# ---- check and disconnect


async def check_account(
    db: AsyncSession,
    ctx: TenantContext,
    config: TikTokConfig,
    api: TikTokApi,
    account_id: UUID,
) -> TikTokAccountRead:
    """Ask TikTok for the creator's current options and the account's access (UI: post screen).

    TikTok wants creator_info read when the post screen renders; this is that call.
    """
    account = await tiktok_account(db, ctx.tenant_id, account_id)
    if account.state is AccountState.DISCONNECTED or account.token_encrypted is None:
        return to_tiktok_read(config, account, await _profile(db, account))
    granted = frozenset(account.granted_scopes)
    try:
        creator = await with_token(
            db, config, api, account, lambda token: read_creator(api, token, granted)
        )
    except AccountNotPublishableError:
        # Marked EXPIRED or REVOKED and committed: report it, do not fail the request.
        return to_tiktok_read(config, account, await _profile(db, account))
    except TikTokApiError as exc:
        if not exc.scope_missing:
            await db.rollback()
            raise DependencyUnavailableError("TikTok did not answer; try again.") from None
        granted -= {SCOPE_PUBLISH}
        creator = None
    now = _now()
    account.state, account.state_reason = derive_state(granted, config.audited)
    account.granted_scopes = sorted(granted & set(REQUESTED_SCOPES))
    account.missing_permissions = _missing(granted)
    account.capability_version = tiktok_record.RECORD.version
    account.last_checked_at = now
    account.updated_at = now
    profile = await _profile(db, account)
    await _save_profile(
        db, account, creator, refresh_expires_at=profile.refresh_expires_at if profile else None
    )
    await db.commit()
    return to_tiktok_read(config, account, await _profile(db, account))


async def disconnect(
    db: AsyncSession,
    ctx: TenantContext,
    config: TikTokConfig,
    api: TikTokApi,
    account_id: UUID,
) -> ChannelAccountRead:
    """Tell TikTok to revoke the grant (best effort), then stop publishing and wipe the tokens.

    Posts already on TikTok stay there; this does not and cannot remove them.
    """
    account = await tiktok_account(db, ctx.tenant_id, account_id)
    if account.token_encrypted is not None:
        try:
            pair = _unseal_account(config, account)
            await api.revoke(pair.access_token)
        except (TokenDecryptError, TikTokApiError) as exc:
            # The local wipe below still happens: the app can no longer use the grant.
            logger.warning(
                "tiktok revoke failed: account=%s error=%s", account.id, type(exc).__name__
            )
    return await channel_accounts.disconnect(db, ctx, account_id)


# ---- publishing (NRC-14 worker)


@dataclass(frozen=True, slots=True)
class TikTokPublishTarget:
    """A TikTok account checked as publishable right now, with what the send needs."""

    tenant_id: UUID
    account_id: UUID
    open_id: str
    access_token: SecretStr
    granted_scopes: frozenset[str]
    audited: bool
    creator: CreatorSnapshot | None


async def load_publish_target(
    db: AsyncSession,
    tenant_id: UUID,
    account_id: UUID,
    config: TikTokConfig,
    api: TikTokApi,
) -> TikTokPublishTarget:
    """The token and fresh creator options for one send, checked right before it.

    Call after dispatch_gate.check_dispatch allowed the send, on a session bound to the tenant.
    Refuses (AccountNotPublishableError, 409) an account of another tenant (404 first), one that
    is not publishable now, lacks video.publish or has lost its grant. Reads creator_info again,
    as TikTok requires before every Direct Post. Commits only the account changes it makes.

    Raises:
        NotFoundError, WrongChannelError, AccountNotPublishableError, TikTokApiError (transient).
    """
    account = await tiktok_account(db, tenant_id, account_id)
    if account.state not in PUBLISHABLE:
        raise AccountNotPublishableError(details={"reason": account.state.value})
    granted = frozenset(account.granted_scopes)
    if SCOPE_PUBLISH not in granted:
        raise AccountNotPublishableError(
            details={"reason": "permission_missing", "missing": _missing(granted)}
        )
    try:
        token, creator = await with_token(
            db, config, api, account, lambda token: _token_and_creator(api, token, granted)
        )
    except TikTokApiError as exc:
        if not exc.scope_missing:
            raise
        account.state, account.state_reason = derive_state(
            granted - {SCOPE_PUBLISH}, config.audited
        )
        account.granted_scopes = sorted(granted - {SCOPE_PUBLISH})
        account.missing_permissions = _missing(granted - {SCOPE_PUBLISH})
        await db.commit()
        raise AccountNotPublishableError(
            details={"reason": "permission_missing", "missing": [SCOPE_PUBLISH]}
        ) from None
    profile = await _profile(db, account)
    await _save_profile(
        db, account, creator, refresh_expires_at=profile.refresh_expires_at if profile else None
    )
    await db.commit()
    return TikTokPublishTarget(
        tenant_id=account.tenant_id,
        account_id=account.id,
        open_id=account.provider_account_id,
        access_token=token,
        granted_scopes=granted,
        audited=config.audited,
        creator=creator,
    )


async def _token_and_creator(
    api: TikTokApi, token: SecretStr, granted: frozenset[str]
) -> tuple[SecretStr, CreatorSnapshot | None]:
    return token, await read_creator(api, token, granted)


async def mark_access_lost(db: AsyncSession, tenant_id: UUID, account_id: UUID) -> None:
    """Record that TikTok refused the account's token during a send (reconnect_required)."""
    account = await tiktok_account(db, tenant_id, account_id, lock=True)
    if account.state is not AccountState.DISCONNECTED:
        await _lose_access(db, account, expired=False)
