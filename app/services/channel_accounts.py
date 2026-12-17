# Connecting Facebook Pages and Instagram professional accounts through Meta login (NRC-13).
# The account list, capabilities and disconnect are shared with YouTube channels (NRC-37).

import hashlib
import logging
import secrets
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from types import MappingProxyType
from typing import Final
from urllib.parse import urlencode
from uuid import UUID, uuid4

from pydantic import SecretStr
from sqlalchemy import select, tuple_, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.access import TenantContext
from app.core.config import MetaAdsAccess, Settings
from app.core.crypto import TokenCipher, TokenDecryptError
from app.core.errors import (
    AccountChannelMismatchError,
    AccountNotOfferedError,
    AccountProviderMismatchError,
    ConnectSessionClosedError,
    DependencyUnavailableError,
    FeatureNotAvailableError,
    NotFoundError,
    WrongChannelError,
)
from app.db.session import bind_tenant
from app.models import ChannelAccount, MetaConnectSession
from app.models.channel_accounts import (
    AccountChannel,
    AccountState,
    ConnectPurpose,
    ConnectStatus,
)
from app.models.enums import PostFormat
from app.schemas.channel_accounts import (
    AccountSelection,
    ChannelAccountList,
    ChannelAccountPage,
    ChannelAccountRead,
    ChannelCapabilities,
    ConnectCandidate,
    MetaBindRequest,
    MetaConnectionRead,
    MetaConnectStart,
    MetaConnectStarted,
)
from app.services import account_access, channel_capabilities
from app.services.channel_capabilities import threads as threads_record
from app.services.channel_capabilities import tiktok as tiktok_record
from app.services.channel_capabilities import x as x_record
from app.services.channel_capabilities import youtube as youtube_record
from app.services.linkedin_capabilities import CAPABILITIES as LINKEDIN_CAPABILITIES
from app.services.meta_graph import (
    ADS_REQUESTED_SCOPES,
    FACEBOOK_OPTIONAL_SCOPES,
    FACEBOOK_SCOPES,
    INSTAGRAM_OPTIONAL_SCOPES,
    INSTAGRAM_SCOPES,
    OPTIONAL_REQUESTED_SCOPES,
    PUBLISH_TASK,
    REQUESTED_SCOPES,
    MetaConnectGraph,
    MetaGraph,
    MetaGraphError,
    MetaPage,
)

logger = logging.getLogger(__name__)

# Bump whenever a value below changes; publication manifests record the version they relied on.
# Each equals its network record's version in app/services/channel_capabilities/ (checked by
# tests/test_channel_capabilities.py). CAPABILITY_VERSION is the Facebook one.
CAPABILITY_VERSION: Final = "meta-v26.0-2026-12-17"
INSTAGRAM_CAPABILITY_VERSION: Final = "instagram-v26.0-2026-12-17"
CAPABILITY_VERSIONS: Final = MappingProxyType(
    {
        AccountChannel.FACEBOOK: CAPABILITY_VERSION,
        AccountChannel.INSTAGRAM: INSTAGRAM_CAPABILITY_VERSION,
    }
)
# Sources: Meta's Graph API Page feed/photos and IG User Media references (Nov-Dec 2026). Values
# Meta does not state are null rather than guessed. Publishing is NRC-14 (Facebook) and NRC-15
# (Instagram single image and Reels).
CAPABILITIES: Final = MappingProxyType(
    {
        AccountChannel.FACEBOOK: ChannelCapabilities(
            version=CAPABILITY_VERSION,
            text_only=True,
            requires_media=False,
            image=True,
            video=True,
            formats=[
                PostFormat.FEED_IMAGE,
                PostFormat.STORY_IMAGE,
                PostFormat.SHORT_VIDEO,
                PostFormat.FEED_VIDEO,
                PostFormat.TEXT,
            ],
            image_mime_types=["image/jpeg", "image/png"],
            max_image_bytes=None,
            min_aspect_ratio=None,
            max_aspect_ratio=None,
            caption_max_chars=None,
            schedule=True,
            delete=False,
        ),
        AccountChannel.INSTAGRAM: ChannelCapabilities(
            version=INSTAGRAM_CAPABILITY_VERSION,
            text_only=False,
            requires_media=True,
            image=True,
            video=True,
            formats=[
                PostFormat.FEED_IMAGE,
                PostFormat.STORY_IMAGE,
                PostFormat.SHORT_VIDEO,
                PostFormat.FEED_VIDEO,
            ],
            image_mime_types=["image/jpeg"],
            max_image_bytes=8 * 1024 * 1024,
            min_aspect_ratio="4:5",
            max_aspect_ratio="1.91:1",
            caption_max_chars=2200,
            schedule=False,
            delete=False,
        ),
        # NRC-34. The full record (formats, limits, evidence) is channel_capabilities/threads.py.
        AccountChannel.THREADS: ChannelCapabilities(
            version=threads_record.RECORD.version,
            text_only=True,
            requires_media=False,
            image=True,
            video=True,
            # No creative post format targets Threads yet (creatives are Facebook-only today).
            formats=[],
            image_mime_types=list(threads_record.IMAGE_MIME_TYPES),
            max_image_bytes=8 * 1024 * 1024,
            min_aspect_ratio=None,
            max_aspect_ratio="10:1",
            caption_max_chars=threads_record.TEXT_MAX_CHARS,
            schedule=False,
            delete=False,
        ),
        # NRC-35. The full record is channel_capabilities/tiktok.py; per-creator options
        # (privacy levels, interactions, longest video) come from
        # POST /integrations/tiktok/accounts/{id}/check.
        AccountChannel.TIKTOK: ChannelCapabilities(
            version=tiktok_record.RECORD.version,
            text_only=False,
            requires_media=True,
            image=True,
            video=True,
            # No creative format targets TikTok yet; NRC-14 maps creatives to it.
            formats=[],
            image_mime_types=list(tiktok_record.PHOTO_MIME_TYPES),
            max_image_bytes=tiktok_record.MAX_PHOTO_BYTES,
            min_aspect_ratio=None,
            max_aspect_ratio=None,
            caption_max_chars=tiktok_record.VIDEO_TITLE_MAX_CHARS,
            schedule=False,
            delete=False,
        ),
        # NRC-36.
        **LINKEDIN_CAPABILITIES,
        # NRC-37. The full record (formats, limits, quota, evidence) is
        # channel_capabilities/youtube.py; publishing is app.services.youtube_publishing.
        AccountChannel.YOUTUBE: ChannelCapabilities(
            version=youtube_record.RECORD.version,
            text_only=False,
            requires_media=True,
            image=False,
            video=True,
            # No creative post format targets YouTube yet (creatives are Facebook-only today).
            formats=[],
            image_mime_types=[],
            max_image_bytes=None,
            min_aspect_ratio=None,
            max_aspect_ratio=None,
            # YouTube limits the description in bytes (5,000), not characters: see the record.
            caption_max_chars=None,
            # publishAt is not used; the NRC-14 scheduler decides when to upload.
            schedule=False,
            delete=False,
        ),
        # NRC-71. The full record is channel_capabilities/x.py; publishing is
        # app.services.x_publishing, and X waits for platform access (NRC-31).
        AccountChannel.X: ChannelCapabilities(
            version=x_record.RECORD.version,
            text_only=True,
            requires_media=False,
            image=True,
            video=False,
            # No creative post format targets X yet (creatives are Facebook-only today).
            formats=[],
            image_mime_types=list(x_record.UPLOAD_IMAGE_MIME_TYPES),
            max_image_bytes=x_record.IMAGE_MAX_BYTES,
            min_aspect_ratio=None,
            max_aspect_ratio=None,
            caption_max_chars=x_record.TEXT_MAX_CHARS,
            schedule=False,
            delete=False,
        ),
    }
)
META_CHANNELS: Final = frozenset({AccountChannel.FACEBOOK, AccountChannel.INSTAGRAM})
SCOPES_BY_CHANNEL: Final = MappingProxyType(
    {AccountChannel.FACEBOOK: FACEBOOK_SCOPES, AccountChannel.INSTAGRAM: INSTAGRAM_SCOPES}
)
# What an account keeps in granted_scopes: the required scopes above plus the optional insights
# ones (NRC-45), which the post insights job checks. Only SCOPES_BY_CHANNEL can be missing.
KEPT_SCOPES_BY_CHANNEL: Final = MappingProxyType(
    {
        AccountChannel.FACEBOOK: frozenset(FACEBOOK_SCOPES + FACEBOOK_OPTIONAL_SCOPES),
        AccountChannel.INSTAGRAM: frozenset(INSTAGRAM_SCOPES + INSTAGRAM_OPTIONAL_SCOPES),
    }
)
PUBLISHABLE: Final = frozenset({AccountState.CONNECTED, AccountState.TEST_ONLY})
# Runs before disconnect() forgets an account's token (YouTube revokes the Google grant).
BeforeWipe = Callable[[ChannelAccount], Awaitable[None]]
TASK_MISSING: Final = "page_task:CREATE_CONTENT"
CALLBACK_PATH: Final = "/webhooks/meta/oauth/callback"
SCOPES_BY_PURPOSE: Final = MappingProxyType(
    {ConnectPurpose.ORGANIC: REQUESTED_SCOPES, ConnectPurpose.ADS: ADS_REQUESTED_SCOPES}
)
# error_code of a reconnect closed because the account was disconnected while it waited for Meta.
ACCOUNT_DISCONNECTED: Final = "account_disconnected"


@dataclass(frozen=True, slots=True)
class MetaConfig:
    # Everything connecting needs, present only when every setting is filled in.
    app_id: str
    redirect_uri: str
    login_base_url: str
    version: str
    web_app_url: str
    ttl: timedelta
    mode: str
    cipher: TokenCipher
    # NRC-51: "standard" (app roles; enough for NRC's own ad account), "in_review" (Advanced
    # Access for ads permissions requested) or "advanced".
    ads_access: MetaAdsAccess = "standard"
    # NRC-45: the organic login also asks for the optional insights permissions.
    insights_scopes: bool = False


def meta_config(settings: Settings) -> MetaConfig | None:
    if not (
        settings.meta_app_id
        and settings.meta_app_secret
        and settings.meta_oauth_redirect_uri
        and settings.web_app_url
        and settings.token_encryption_key
    ):
        return None
    return MetaConfig(
        app_id=settings.meta_app_id,
        redirect_uri=str(settings.meta_oauth_redirect_uri),
        login_base_url=str(settings.meta_login_base_url).rstrip("/"),
        version=settings.meta_graph_version,
        web_app_url=str(settings.web_app_url).rstrip("/"),
        ttl=timedelta(seconds=settings.meta_connect_ttl_seconds),
        mode=settings.meta_app_mode,
        cipher=TokenCipher(settings.token_encryption_key),
        ads_access=settings.meta_ads_access,
        insights_scopes=settings.meta_insights_scopes_enabled,
    )


def require_config(config: MetaConfig | None) -> MetaConfig:
    if config is None:
        raise FeatureNotAvailableError("Connecting Meta accounts is not configured here yet.")
    return config


def _hash(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


def _now() -> datetime:
    return datetime.now(UTC)


def session_context(tenant_id: UUID, session_id: UUID) -> str:
    return f"meta-connect:{tenant_id}:{session_id}"


def _account_context(tenant_id: UUID, account_id: UUID) -> str:
    return f"channel-account:{tenant_id}:{account_id}"


def seal_account_token(cipher: TokenCipher, account: ChannelAccount, token: str) -> str:
    # The account's Page token encrypted at rest, bound to the tenant and account.
    return cipher.encrypt(token, context=_account_context(account.tenant_id, account.id))


def decrypt_account_token(cipher: TokenCipher, account: ChannelAccount) -> SecretStr:
    """The account's Page token, for the publishing worker (NRC-14). Never log or return it.

    Raises:
        TokenDecryptError: no token stored, or it was not sealed for this account with this key.
    """
    if account.token_encrypted is None:
        raise TokenDecryptError("the account has no stored token")
    return SecretStr(
        cipher.decrypt(
            account.token_encrypted, context=_account_context(account.tenant_id, account.id)
        )
    )


def derive_state(missing: Iterable[str], mode: str) -> tuple[AccountState, str | None]:
    missing = sorted(missing)
    if missing:
        return (
            AccountState.PERMISSION_MISSING,
            f"Meta did not grant: {', '.join(missing)}. Reconnect and allow them; a Page admin "
            "must give you the Create content task.",
        )
    if mode == "development":
        return (
            AccountState.TEST_ONLY,
            "The Meta app is in development mode: only accounts with a role on the app can "
            "publish.",
        )
    if mode == "in_review":
        return (
            AccountState.PENDING_APP_REVIEW,
            "Meta App Review for publishing permissions is pending; publishing is blocked "
            "until Meta approves it.",
        )
    return AccountState.CONNECTED, None


def _missing(channel: AccountChannel, page: MetaPage, granted: frozenset[str]) -> list[str]:
    missing = [scope for scope in SCOPES_BY_CHANNEL[channel] if scope not in granted]
    if PUBLISH_TASK not in page.tasks:
        missing.append(TASK_MISSING)
    return missing


def _candidates(pages: list[MetaPage], granted: frozenset[str]) -> list[dict[str, object]]:
    # Safe fields only: this list is stored and shown to the user.
    found: list[dict[str, object]] = []
    for page in pages:
        found.append(
            {
                "channel": AccountChannel.FACEBOOK.value,
                "provider_account_id": page.id,
                "name": page.name,
                "handle": None,
                "page_id": page.id,
                "missing_permissions": _missing(AccountChannel.FACEBOOK, page, granted),
            }
        )
        if page.instagram is not None:
            found.append(
                {
                    "channel": AccountChannel.INSTAGRAM.value,
                    "provider_account_id": page.instagram.id,
                    "name": page.instagram.name or page.instagram.username or page.name,
                    "handle": page.instagram.username,
                    "page_id": page.id,
                    "missing_permissions": _missing(AccountChannel.INSTAGRAM, page, granted),
                }
            )
    return found


def to_read(account: ChannelAccount) -> ChannelAccountRead:
    record = channel_capabilities.capability_record(account.channel)
    return ChannelAccountRead(
        id=account.id,
        channel=account.channel,
        provider_account_id=account.provider_account_id,
        name=account.name,
        handle=account.handle,
        state=account.state,
        state_reason=account.state_reason,
        can_publish=account.state in PUBLISHABLE,
        connection_state=channel_capabilities.connection_state(account.state, record),
        publishing_available=channel_capabilities.publishing_available(account.state, record),
        permissions=sorted(account.granted_scopes),
        missing_permissions=list(account.missing_permissions),
        connected_by=account.connected_by,
        connected_at=account.connected_at,
        expires_at=account.token_expires_at,
        last_checked_at=account.last_checked_at,
        disconnected_at=account.disconnected_at,
        capabilities=CAPABILITIES[account.channel],
    )


async def list_accounts(
    db: AsyncSession, ctx: TenantContext, *, after: UUID | None, limit: int
) -> ChannelAccountPage:
    order = (ChannelAccount.channel, ChannelAccount.name, ChannelAccount.id)
    query = select(ChannelAccount).where(
        ChannelAccount.tenant_id == ctx.tenant_id, account_access.visible_accounts(ctx)
    )
    if after is not None:
        # Keyset on (channel, name, id); an unknown cursor is a 404 rather than a silent restart.
        # Looked up with the visibility filter, so a cursor cannot probe other groups' accounts.
        last = await db.scalar(query.where(ChannelAccount.id == after))
        if last is None:
            raise NotFoundError("Account not found.")
        query = query.where(tuple_(*order) > tuple_(last.channel, last.name, last.id))
    rows = list(await db.scalars(query.order_by(*order).limit(limit + 1)))
    items = [to_read(row) for row in rows[:limit]]
    return ChannelAccountPage(items=items, next_cursor=items[-1].id if len(rows) > limit else None)


async def _account(
    db: AsyncSession,
    ctx: TenantContext,
    account_id: UUID,
    *,
    lock: bool = False,
    share: bool = False,
) -> ChannelAccount:
    # lock: FOR UPDATE, to change the account. share: FOR SHARE, to keep it from changing (a
    # disconnect waits) while a reconnect of it is recorded.
    query = select(ChannelAccount).where(
        ChannelAccount.tenant_id == ctx.tenant_id, ChannelAccount.id == account_id
    )
    if lock or share:
        query = query.with_for_update(read=not lock)
    account = await db.scalar(query)
    if account is None:
        raise NotFoundError("Account not found.")
    return account


def _require_meta(account: ChannelAccount, action: str) -> ChannelAccount:
    # Meta's check and reconnect would send another provider's token to Meta. Each provider
    # keeps the answer its own ticket published: Threads (NRC-34) and YouTube (NRC-37)
    # ACCOUNT_CHANNEL_MISMATCH, LinkedIn (NRC-36) ACCOUNT_PROVIDER_MISMATCH, others such as
    # TikTok (NRC-35) WRONG_CHANNEL.
    if account.channel in META_CHANNELS:
        return account
    if account.channel in (AccountChannel.THREADS, AccountChannel.YOUTUBE):
        raise AccountChannelMismatchError(details={"channel": account.channel.value})
    if account.channel is AccountChannel.LINKEDIN:
        raise AccountProviderMismatchError(
            details={
                "channel": account.channel.value,
                "use": f"/v1/marketing/integrations/linkedin/accounts/{account.id}",
            }
        )
    raise WrongChannelError(
        details={
            "channel": account.channel.value,
            "use": f"/integrations/{account.channel.value}/accounts/{account.id}/{action}",
        }
    )


async def start_connect(
    db: AsyncSession,
    ctx: TenantContext,
    config: MetaConfig,
    body: MetaConnectStart,
    *,
    reconnect_account_id: UUID | None = None,
    purpose: ConnectPurpose = ConnectPurpose.ORGANIC,
) -> MetaConnectStarted:
    # Start a Meta login. purpose ADS asks only for the opt-in ads permissions (NRC-51).
    if reconnect_account_id is not None:
        # Held until the commit: a disconnect running now either finishes first (and this
        # reconnect starts after it) or waits and then closes this session with the others.
        _require_meta(await _account(db, ctx, reconnect_account_id, share=True), "reconnect")
    secret = secrets.token_urlsafe(32)
    session = MetaConnectSession(
        tenant_id=ctx.tenant_id,
        state_hash=_hash(secret),
        initiated_by=ctx.principal.sub,
        reconnect_account_id=reconnect_account_id,
        return_path=body.return_path,
        status=ConnectStatus.WAITING_FOR_META,
        purpose=purpose,
        expires_at=_now() + config.ttl,
    )
    db.add(session)
    await db.flush()
    query = urlencode(
        {
            "client_id": config.app_id,
            "redirect_uri": config.redirect_uri,
            # The tenant travels in the state so the callback can scope its lookup; the secret
            # part is what proves the request, and only its hash is stored.
            "state": f"{ctx.tenant_id.hex}.{secret}",
            "scope": ",".join(requested_scopes(config, purpose)),
            "response_type": "code",
            # Ask again for anything declined last time (reconnect after a missing permission).
            "auth_type": "rerequest",
        }
    )
    await db.commit()
    return MetaConnectStarted(
        connection_id=session.id,
        authorization_url=f"{config.login_base_url}/{config.version}/dialog/oauth?{query}",
        expires_at=session.expires_at,
    )


def requested_scopes(config: MetaConfig, purpose: ConnectPurpose) -> tuple[str, ...]:
    # The optional insights permissions ride on the organic login only, after the required ones.
    scopes = SCOPES_BY_PURPOSE[purpose]
    if purpose is ConnectPurpose.ORGANIC and config.insights_scopes:
        return scopes + OPTIONAL_REQUESTED_SCOPES
    return scopes


def _landing(config: MetaConfig, path: str, **params: str) -> str:
    return f"{config.web_app_url}{path}?{urlencode(params)}"


async def handle_callback(
    db: AsyncSession,
    config: MetaConfig,
    graph: MetaConnectGraph,
    *,
    state: str | None,
    code: str | None,
    error: str | None,
) -> str:
    """Finish the Meta side of a login and return where to send the browser.

    The answer never carries a token, only the connection id and an outcome. A state that is
    unknown, already used or malformed gets a generic failure and changes nothing.
    """
    tenant_hex, _, secret = (state or "").partition(".")
    try:
        tenant_id = UUID(hex=tenant_hex)
    except ValueError:
        return _landing(config, "/accounts", meta_connect="failed", reason="invalid_state")
    await bind_tenant(db, tenant_id)
    by_state = select(MetaConnectSession).where(MetaConnectSession.state_hash == _hash(secret))
    session = await db.scalar(by_state)
    if session is not None and session.reconnect_account_id is not None:
        # The account before the session, in the order disconnect and reconnect take them, so
        # a callback and a disconnect of the same account can't deadlock.
        await db.execute(
            select(ChannelAccount.id)
            .where(
                ChannelAccount.tenant_id == session.tenant_id,
                ChannelAccount.id == session.reconnect_account_id,
            )
            .with_for_update()
        )
    if session is not None:
        # Re-read under the lock: a disconnect may have closed it while this waited.
        session = await db.scalar(
            by_state.with_for_update().execution_options(populate_existing=True)
        )
    if session is None or not secret or session.status is not ConnectStatus.WAITING_FOR_META:
        await db.rollback()
        return _landing(config, "/accounts", meta_connect="failed", reason="invalid_state")

    session.callback_at = _now()
    outcome = await _finish_login(db, config, graph, session, code=code, error=error)
    await db.commit()
    return _landing(
        config, session.return_path, meta_connection=str(session.id), meta_connect=outcome
    )


async def _finish_login(
    db: AsyncSession,
    config: MetaConfig,
    graph: MetaConnectGraph,
    session: MetaConnectSession,
    *,
    code: str | None,
    error: str | None,
) -> str:
    def fail(reason: str) -> str:
        session.status = ConnectStatus.FAILED
        session.error_code = reason
        return "failed"

    if session.expires_at <= _now():
        return fail("state_expired")
    if error is not None or not code:
        return fail("login_cancelled")
    ads = session.purpose is ConnectPurpose.ADS
    try:
        short = await graph.exchange_code(code, config.redirect_uri)
        user_token = (await graph.long_lived_token(short.access_token)).access_token
        session.meta_user_id = await graph.me(user_token)
        granted = await graph.granted_scopes(user_token)
        # An ads login lists ad accounts only; an organic one lists Pages only.
        ad_accounts = await graph.ad_accounts(user_token) if ads else []
        pages = [] if ads else await graph.pages(user_token)
    except MetaGraphError as exc:
        logger.warning("meta login failed: code=%s subcode=%s", exc.code, exc.subcode)
        return fail("meta_error")
    if ads and not ad_accounts:
        return fail("no_ad_accounts")
    if not ads and not pages:
        return fail("no_pages")

    session.granted_scopes = sorted(granted)
    if ads:
        session.candidates = [account.safe_fields() for account in ad_accounts]
    else:
        session.candidates = _candidates(pages, granted)
    if session.reconnect_account_id is not None:
        return await _refresh_reconnected(db, config, session, pages, granted)
    session.user_token_encrypted = config.cipher.encrypt(
        user_token.get_secret_value(), context=session_context(session.tenant_id, session.id)
    )
    session.status = ConnectStatus.AWAITING_SELECTION
    # The user picks accounts after landing back in the app: give them the full window again.
    session.expires_at = _now() + config.ttl
    return "select_accounts"


async def _refresh_reconnected(
    db: AsyncSession,
    config: MetaConfig,
    session: MetaConnectSession,
    pages: list[MetaPage],
    granted: frozenset[str],
) -> str:
    account = await db.scalar(
        select(ChannelAccount)
        .where(
            ChannelAccount.tenant_id == session.tenant_id,
            ChannelAccount.id == session.reconnect_account_id,
        )
        .with_for_update()
    )
    page = next((p for p in pages if account is not None and p.id == account.page_id), None)
    if (
        account is None
        or page is None
        or (
            account.channel is AccountChannel.INSTAGRAM
            and (page.instagram is None or page.instagram.id != account.provider_account_id)
        )
    ):
        session.status = ConnectStatus.FAILED
        session.error_code = "account_not_offered"
        return "failed"
    # NRC-31: reviving a disconnected account counts against the limit like a new one.
    if (
        account.state is AccountState.DISCONNECTED
        and await account_access.connection_overflow(
            db, account.tenant_id, [(account.channel.value, account.provider_account_id)]
        )
        is not None
    ):
        session.status = ConnectStatus.FAILED
        session.error_code = "account_limit_reached"
        return "failed"
    _apply_page(config, account, page, granted, session.initiated_by, session.meta_user_id)
    session.status = ConnectStatus.COMPLETED
    session.completed_at = _now()
    return "reconnected"


def _apply_page(
    config: MetaConfig,
    account: ChannelAccount,
    page: MetaPage,
    granted: frozenset[str],
    user_sub: str,
    meta_user_id: str | None,
) -> None:
    missing = _missing(account.channel, page, granted)
    account.state, account.state_reason = derive_state(missing, config.mode)
    account.granted_scopes = sorted(granted & KEPT_SCOPES_BY_CHANNEL[account.channel])
    account.missing_permissions = missing
    account.page_id = page.id
    if account.channel is AccountChannel.INSTAGRAM and page.instagram is not None:
        account.name = page.instagram.name or page.instagram.username or page.name
        account.handle = page.instagram.username
    else:
        account.name = page.name
    # Page tokens made from a long-lived user token have no fixed expiry; check_account() asks
    # Meta for the real status.
    account.token_encrypted = seal_account_token(
        config.cipher, account, page.access_token.get_secret_value()
    )
    account.token_expires_at = None
    account.capability_version = CAPABILITY_VERSIONS[account.channel]
    account.connected_by = user_sub
    # Whose Facebook login the Page token comes from: Meta's deauthorize and data deletion
    # callbacks name only this user (NRC-13).
    account.provider_user_id = meta_user_id
    account.connected_at = _now()
    account.last_checked_at = _now()
    account.disconnected_at = None
    account.disconnected_by = None
    account.updated_at = _now()


async def own_session(
    db: AsyncSession,
    ctx: TenantContext,
    connection_id: UUID,
    *,
    purpose: ConnectPurpose = ConnectPurpose.ORGANIC,
    lock: bool = False,
) -> MetaConnectSession:
    # Only the person who started a login may see or use what it found, and only for the
    # purpose it was started for: an ads login never binds Pages, nor the other way round.
    query = select(MetaConnectSession).where(
        MetaConnectSession.tenant_id == ctx.tenant_id,
        MetaConnectSession.id == connection_id,
        MetaConnectSession.initiated_by == ctx.principal.sub,
        MetaConnectSession.purpose == purpose,
    )
    session = await db.scalar(query.with_for_update() if lock else query)
    if session is None:
        raise NotFoundError("Connection not found.")
    return session


async def get_connection(
    db: AsyncSession, ctx: TenantContext, connection_id: UUID
) -> MetaConnectionRead:
    session = await own_session(db, ctx, connection_id)
    rows = await db.execute(
        select(ChannelAccount.channel, ChannelAccount.provider_account_id).where(
            ChannelAccount.tenant_id == ctx.tenant_id,
            ChannelAccount.state != AccountState.DISCONNECTED,
        )
    )
    connected = {(channel, account) for channel, account in rows}
    candidates = [
        ConnectCandidate.model_validate(
            {
                **item,
                "can_publish": not item["missing_permissions"],
                "already_connected": (
                    AccountChannel(str(item["channel"])),
                    item["provider_account_id"],
                )
                in connected,
            }
        )
        for item in (session.candidates or [])
    ]
    return MetaConnectionRead(
        connection_id=session.id,
        status=session.status,
        error_code=session.error_code,
        expires_at=session.expires_at,
        candidates=candidates if session.status is ConnectStatus.AWAITING_SELECTION else [],
    )


async def bind_accounts(
    db: AsyncSession,
    ctx: TenantContext,
    config: MetaConfig,
    graph: MetaGraph,
    connection_id: UUID,
    body: MetaBindRequest,
) -> ChannelAccountList:
    # Bind the accounts the user picked. Only accounts this login listed can be bound.
    session = await own_session(db, ctx, connection_id, lock=True)
    if session.status is not ConnectStatus.AWAITING_SELECTION:
        raise ConnectSessionClosedError(details={"status": session.status.value})
    if session.expires_at <= _now() or session.user_token_encrypted is None:
        raise ConnectSessionClosedError(details={"status": "expired"})
    offered = {
        (str(item["channel"]), str(item["provider_account_id"]))
        for item in (session.candidates or [])
    }
    selections = _unique(body.accounts)
    for pick in selections:
        if (pick.channel.value, pick.provider_account_id) not in offered:
            raise AccountNotOfferedError(
                details={"channel": pick.channel.value, "account": pick.provider_account_id}
            )

    try:
        user_token = SecretStr(
            config.cipher.decrypt(
                session.user_token_encrypted,
                context=session_context(session.tenant_id, session.id),
            )
        )
    except TokenDecryptError:
        raise ConnectSessionClosedError(details={"status": "expired"}) from None
    try:
        # Fresh Page tokens and permissions: nothing from the callback is trusted for binding.
        granted = await graph.granted_scopes(user_token)
        pages = {page.id: page for page in await graph.pages(user_token)}
    except MetaGraphError as exc:
        logger.warning("meta bind failed: code=%s subcode=%s", exc.code, exc.subcode)
        raise DependencyUnavailableError("Meta did not answer; try again.") from None

    # NRC-31: refuse accounts over the tenant's connected-account limit (409, nothing bound).
    await account_access.ensure_connection_capacity(
        db, ctx.tenant_id, [(pick.channel.value, pick.provider_account_id) for pick in selections]
    )
    bound: list[ChannelAccount] = []
    for pick in selections:
        page = _page_for(pages, pick)
        if page is None:
            # Listed at login but gone now (access removed in between).
            raise AccountNotOfferedError(
                details={"channel": pick.channel.value, "account": pick.provider_account_id}
            )
        account = await _claim_account(db, ctx, pick, page)
        _apply_page(config, account, page, granted, ctx.principal.sub, session.meta_user_id)
        bound.append(account)

    session.status = ConnectStatus.COMPLETED
    session.completed_at = _now()
    session.user_token_encrypted = None
    await db.commit()
    return ChannelAccountList(items=[to_read(account) for account in bound])


async def _claim_account(
    db: AsyncSession, ctx: TenantContext, pick: AccountSelection, page: MetaPage
) -> ChannelAccount:
    # Insert-if-absent, then lock: two admins binding the same account at once both end up on
    # one row instead of one of them hitting the unique constraint. The placeholder values are
    # overwritten by _apply_page() before commit.
    now = _now()
    await db.execute(
        pg_insert(ChannelAccount)
        .values(
            id=uuid4(),
            tenant_id=ctx.tenant_id,
            channel=pick.channel,
            provider_account_id=pick.provider_account_id,
            page_id=page.id,
            name=page.name,
            state=AccountState.DISCONNECTED,
            capability_version=CAPABILITY_VERSIONS[pick.channel],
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
                ChannelAccount.channel == pick.channel,
                ChannelAccount.provider_account_id == pick.provider_account_id,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).one()


def _unique(selections: list[AccountSelection]) -> list[AccountSelection]:
    seen: dict[tuple[AccountChannel, str], AccountSelection] = {}
    for pick in selections:
        seen.setdefault((pick.channel, pick.provider_account_id), pick)
    return list(seen.values())


def _page_for(pages: dict[str, MetaPage], pick: AccountSelection) -> MetaPage | None:
    if pick.channel is AccountChannel.FACEBOOK:
        return pages.get(pick.provider_account_id)
    return next(
        (
            page
            for page in pages.values()
            if page.instagram is not None and page.instagram.id == pick.provider_account_id
        ),
        None,
    )


async def disconnect(
    db: AsyncSession, ctx: TenantContext, account_id: UUID, *, before_wipe: BeforeWipe | None = None
) -> ChannelAccountRead:
    """Stop all new publishing to the account and forget its token. Idempotent.

    Posts already live stay live; this does not and cannot remove them. Publications that are
    queued but not sent will be paused by the dispatcher's state check (NRC-14). before_wipe runs
    with the row locked while the token is still stored.

    Reconnects of this account still waiting for Meta are closed, so a callback that arrives
    later cannot undo the disconnect; a reconnect started afterwards works as usual.
    """
    # The account before its sessions, as reconnect start and the callback lock them, so none
    # of the three can deadlock. Holding the account first also means a reconnect being started
    # right now has either committed its session (closed below) or waits until this commits
    # (and then starts after the disconnect). No session object is loaded here, so nothing in
    # memory needs syncing.
    account = await _account(db, ctx, account_id, lock=True)
    await db.execute(
        update(MetaConnectSession)
        .where(
            MetaConnectSession.tenant_id == ctx.tenant_id,
            MetaConnectSession.reconnect_account_id == account_id,
            MetaConnectSession.status == ConnectStatus.WAITING_FOR_META,
        )
        .values(status=ConnectStatus.FAILED, error_code=ACCOUNT_DISCONNECTED)
        .execution_options(synchronize_session=False)
    )
    if account.state is not AccountState.DISCONNECTED:
        if before_wipe is not None:
            await before_wipe(account)
        account.state = AccountState.DISCONNECTED
        account.state_reason = "Disconnected in Marketing. Connect it again to publish."
        account.token_encrypted = None
        account.token_expires_at = None
        account.disconnected_by = ctx.principal.sub
        account.disconnected_at = _now()
        account.updated_at = _now()
    await db.commit()
    return to_read(account)


async def check_account(
    db: AsyncSession, ctx: TenantContext, config: MetaConfig, graph: MetaGraph, account_id: UUID
) -> ChannelAccountRead:
    # Ask Meta whether the stored token still works and has the permissions publishing needs.
    account = _require_meta(await _account(db, ctx, account_id, lock=True), "check")
    if account.state is AccountState.DISCONNECTED or account.token_encrypted is None:
        # Read it before the rollback: rollback expires the instance, and reloading an expired
        # attribute would need I/O that an AsyncSession can't do implicitly.
        current = to_read(account)
        await db.rollback()
        return current
    try:
        token = SecretStr(
            config.cipher.decrypt(
                account.token_encrypted, context=_account_context(account.tenant_id, account.id)
            )
        )
        info = await graph.debug_token(token)
    except TokenDecryptError:
        info = None
    except MetaGraphError as exc:
        if not exc.token_invalid:
            await db.rollback()
            raise DependencyUnavailableError("Meta did not answer; try again.") from None
        info = None

    now = _now()
    if info is None or not info.is_valid:
        expired = info is not None and info.expires_at is not None and info.expires_at <= now
        account.state = AccountState.EXPIRED if expired else AccountState.REVOKED
        account.state_reason = (
            "Meta access has expired. Reconnect the account."
            if expired
            else "Meta no longer accepts this account's access (removed or password changed). "
            "Reconnect the account."
        )
    else:
        missing = [s for s in SCOPES_BY_CHANNEL[account.channel] if s not in info.scopes]
        account.state, account.state_reason = derive_state(missing, config.mode)
        account.missing_permissions = missing
        account.granted_scopes = sorted(info.scopes & KEPT_SCOPES_BY_CHANNEL[account.channel])
        account.token_expires_at = info.expires_at
    account.last_checked_at = now
    account.updated_at = now
    await db.commit()
    return to_read(account)
