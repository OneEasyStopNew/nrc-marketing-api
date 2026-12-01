# Connecting LinkedIn organization Pages and member profiles (NRC-36). Same shape as the Meta
# connect flow (app/services/channel_accounts.py): one-time state, the starting admin picks
# accounts, only accounts LinkedIn listed for that login can be bound, tokens encrypted.

import hashlib
import json
import logging
import secrets
from collections.abc import Iterable
from dataclasses import dataclass, field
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
    ConnectSessionClosedError,
    DependencyUnavailableError,
    FeatureNotAvailableError,
    NotFoundError,
)
from app.db.session import bind_tenant
from app.models import ChannelAccount, LinkedInConnectSession
from app.models.channel_accounts import AccountChannel, AccountState
from app.models.linkedin import LinkedInConnectStatus
from app.schemas.channel_accounts import ChannelAccountList, ChannelAccountRead
from app.schemas.linkedin import (
    LinkedInAccountKind,
    LinkedInAccountRead,
    LinkedInBindRequest,
    LinkedInCandidate,
    LinkedInConnectionRead,
    LinkedInConnectStart,
    LinkedInConnectStarted,
    LinkedInMetrics,
    LinkedInSelection,
)
from app.services import account_access
from app.services.channel_accounts import to_read
from app.services.channel_capabilities.linkedin import (
    MEMBER_SCOPES,
    ORGANIZATION_SCOPES,
    RECORD,
)
from app.services.linkedin_api import (
    PUBLISH_ROLES,
    LinkedInApi,
    LinkedInError,
    Member,
    OrganizationRole,
    TokenGrant,
    organization_urn,
    person_urn,
)

logger = logging.getLogger(__name__)

CALLBACK_PATH: Final = "/webhooks/linkedin/oauth/callback"
ROLE_MISSING: Final = "org_role:ADMINISTRATOR_OR_CONTENT_ADMINISTRATOR"
# Access tokens last 60 days; refresh this long before they run out.
REFRESH_MARGIN: Final = timedelta(days=7)
_ROLE_RANK: Final = {"ADMINISTRATOR": 0, "CONTENT_ADMINISTRATOR": 1}
_REQUIRED_SCOPES: Final = {
    LinkedInAccountKind.ORGANIZATION: ORGANIZATION_SCOPES,
    LinkedInAccountKind.MEMBER: MEMBER_SCOPES,
}
LINKEDIN: Final = AccountChannel.LINKEDIN


@dataclass(frozen=True, slots=True)
class LinkedInConfig:
    # Everything connecting needs, present only when every setting is filled in.
    client_id: str
    redirect_uri: str
    web_app_url: str
    api_version: str
    ttl: timedelta
    mode: str
    member_posting: bool
    cipher: TokenCipher = field(repr=False)

    @property
    def scopes(self) -> tuple[str, ...]:
        # Member permissions only when member posting is switched on (LINKEDIN_MEMBER_POSTING).
        return ORGANIZATION_SCOPES + (MEMBER_SCOPES if self.member_posting else ())


def linkedin_config(settings: Settings) -> LinkedInConfig | None:
    if not (
        settings.linkedin_client_id
        and settings.linkedin_client_secret
        and settings.linkedin_oauth_redirect_uri
        and settings.web_app_url
        and settings.token_encryption_key
    ):
        return None
    return LinkedInConfig(
        client_id=settings.linkedin_client_id,
        redirect_uri=str(settings.linkedin_oauth_redirect_uri),
        web_app_url=str(settings.web_app_url).rstrip("/"),
        api_version=settings.linkedin_api_version,
        ttl=timedelta(seconds=settings.linkedin_connect_ttl_seconds),
        mode=settings.linkedin_app_mode,
        member_posting=settings.linkedin_member_posting,
        cipher=TokenCipher(settings.token_encryption_key),
    )


def require_config(config: LinkedInConfig | None) -> LinkedInConfig:
    if config is None:
        raise FeatureNotAvailableError("Connecting LinkedIn accounts is not configured here yet.")
    return config


# ---- tokens at rest


@dataclass(frozen=True, slots=True)
class StoredTokens:
    """A member's LinkedIn tokens. Stored only as one encrypted value, bound to its row."""

    access_token: SecretStr
    access_expires_at: datetime
    refresh_token: SecretStr | None
    refresh_expires_at: datetime | None

    @classmethod
    def from_grant(cls, grant: TokenGrant, previous: StoredTokens | None = None) -> StoredTokens:
        # A refresh answer may leave the refresh token out; keep the one we have then.
        keep = previous is not None and grant.refresh_token is None
        return cls(
            access_token=grant.access_token,
            access_expires_at=grant.expires_at,
            refresh_token=previous.refresh_token if keep and previous else grant.refresh_token,
            refresh_expires_at=(
                previous.refresh_expires_at if keep and previous else grant.refresh_expires_at
            ),
        )

    @property
    def usable_until(self) -> datetime:
        # When the connection stops working without a new login.
        if self.refresh_token is not None and self.refresh_expires_at is not None:
            return max(self.refresh_expires_at, self.access_expires_at)
        return self.access_expires_at

    def seal(self, cipher: TokenCipher, *, context: str) -> str:
        payload = {
            "access_token": self.access_token.get_secret_value(),
            "access_expires_at": self.access_expires_at.isoformat(),
            "refresh_token": (
                self.refresh_token.get_secret_value() if self.refresh_token is not None else None
            ),
            "refresh_expires_at": (
                self.refresh_expires_at.isoformat() if self.refresh_expires_at else None
            ),
        }
        return cipher.encrypt(json.dumps(payload, allow_nan=False), context=context)

    @classmethod
    def unseal(cls, cipher: TokenCipher, stored: str, *, context: str) -> StoredTokens:
        """Raises TokenDecryptError when the value does not belong to this record."""
        try:
            payload = json.loads(cipher.decrypt(stored, context=context))
            refresh = payload["refresh_token"]
            refresh_at = payload["refresh_expires_at"]
            return cls(
                access_token=SecretStr(payload["access_token"]),
                access_expires_at=datetime.fromisoformat(payload["access_expires_at"]),
                refresh_token=SecretStr(refresh) if refresh is not None else None,
                refresh_expires_at=datetime.fromisoformat(refresh_at) if refresh_at else None,
            )
        except ValueError, KeyError, TypeError:
            # Never echo the decrypted payload.
            raise TokenDecryptError("stored LinkedIn tokens are malformed") from None


def session_context(tenant_id: UUID, session_id: UUID) -> str:
    return f"linkedin-connect:{tenant_id}:{session_id}"


def account_context(tenant_id: UUID, account_id: UUID) -> str:
    # Same binding as Meta tokens (NRC-13): a value copied onto another row does not decrypt.
    return f"channel-account:{tenant_id}:{account_id}"


class AccessLostError(Exception):
    """LinkedIn will not accept this member's tokens any more; a new login is needed."""

    def __init__(self, state: AccountState) -> None:
        super().__init__(state.value)
        self.state = state


async def fresh_tokens(
    api: LinkedInApi, tokens: StoredTokens, now: datetime
) -> tuple[StoredTokens, bool]:
    """Refresh the access token when it is close to running out.

    Returns the tokens to use and whether they changed (the caller stores them). Raises
    AccessLostError when neither token works any more, LinkedInError when LinkedIn is down.
    """
    if tokens.access_expires_at - now > REFRESH_MARGIN:
        return tokens, False
    can_refresh = tokens.refresh_token is not None and (
        tokens.refresh_expires_at is None or tokens.refresh_expires_at > now
    )
    if not can_refresh or tokens.refresh_token is None:
        if tokens.access_expires_at <= now:
            raise AccessLostError(AccountState.EXPIRED)
        return tokens, False
    try:
        grant = await api.refresh(tokens.refresh_token)
    except LinkedInError as exc:
        if exc.transient:
            if tokens.access_expires_at > now:
                # Still valid for a while: use it and refresh next time.
                return tokens, False
            raise
        # 400/401: "invalid, expired or revoked" refresh token.
        raise AccessLostError(AccountState.REVOKED) from None
    return StoredTokens.from_grant(grant, previous=tokens), True


# ---- state


def derive_state(missing: Iterable[str], mode: str) -> tuple[AccountState, str | None]:
    missing = sorted(missing)
    if missing:
        return (
            AccountState.PERMISSION_MISSING,
            f"LinkedIn did not grant: {', '.join(missing)}. A Page super admin must make you "
            "an Administrator or Content admin, then reconnect.",
        )
    if mode == "development":
        return (
            AccountState.TEST_ONLY,
            "The LinkedIn app has Community Management Development tier only: publish to the "
            "designated test Pages, within LinkedIn's development call limits.",
        )
    if mode == "in_review":
        return (
            AccountState.PENDING_APP_REVIEW,
            "LinkedIn's Standard tier review is pending; publishing is blocked until LinkedIn "
            "approves it.",
        )
    return AccountState.CONNECTED, None


def lost_reason(state: AccountState) -> str:
    if state is AccountState.EXPIRED:
        return "LinkedIn access has expired. Reconnect the account."
    return (
        "LinkedIn no longer accepts this account's access (access removed, password changed "
        "or the app was revoked). Reconnect the account."
    )


def mark_lost(account: ChannelAccount, state: AccountState) -> None:
    now = datetime.now(UTC)
    account.state = state
    account.state_reason = lost_reason(state)
    account.last_checked_at = now
    account.updated_at = now


def best_role(roles: Iterable[str]) -> str | None:
    ranked = sorted(roles, key=lambda role: (_ROLE_RANK.get(role, 99), role))
    return ranked[0] if ranked else None


def required_missing(
    kind: LinkedInAccountKind, granted: Iterable[str], role: str | None
) -> list[str]:
    have = set(granted)
    missing = [scope for scope in _REQUIRED_SCOPES[kind] if scope not in have]
    if kind is LinkedInAccountKind.ORGANIZATION and role not in PUBLISH_ROLES:
        missing.append(ROLE_MISSING)
    return missing


def account_kind(author_urn: str) -> LinkedInAccountKind:
    # A LinkedIn account's provider_account_id is the URN it posts as.
    if author_urn.startswith("urn:li:organization:"):
        return LinkedInAccountKind.ORGANIZATION
    if author_urn.startswith("urn:li:person:"):
        return LinkedInAccountKind.MEMBER
    raise ValueError(f"not a LinkedIn author URN: {author_urn!r}")


def organization_id(author_urn: str) -> str:
    return author_urn.removeprefix("urn:li:organization:")


def _roles_by_org(roles: list[OrganizationRole]) -> dict[str, set[str]]:
    found: dict[str, set[str]] = {}
    for role in roles:
        found.setdefault(role.organization_id, set()).add(role.role)
    return found


def _member_id(member: Member | None, roles: list[OrganizationRole]) -> str | None:
    if member is not None:
        return member.id
    urn = next((role.member_urn for role in roles if role.member_urn), None)
    return urn.rpartition(":")[2] if urn else None


@dataclass(frozen=True, slots=True)
class _Discovery:
    member: Member | None
    roles: list[OrganizationRole]
    candidates: list[dict[str, object]]


async def _discover(
    api: LinkedInApi, config: LinkedInConfig, token: SecretStr, granted: frozenset[str]
) -> _Discovery:
    # Only what LinkedIn lists for this member: approved Page roles, and the member themself.
    roles = await api.organization_roles(token)
    by_org = _roles_by_org(roles)
    names = await api.organizations(token, list(by_org)) if by_org else {}
    member = None
    if config.member_posting and "r_basicprofile" in granted:
        member = await api.me(token)
    candidates: list[dict[str, object]] = []
    for org_id in sorted(by_org, key=lambda key: (names[key].name if key in names else "", key)):
        org = names.get(org_id)
        role = best_role(by_org[org_id])
        candidates.append(
            {
                "kind": LinkedInAccountKind.ORGANIZATION.value,
                "provider_account_id": organization_urn(org_id),
                "name": org.name if org else f"LinkedIn organization {org_id}",
                "handle": org.vanity_name if org else None,
                "role": role,
                "missing_permissions": required_missing(
                    LinkedInAccountKind.ORGANIZATION, granted, role
                ),
            }
        )
    if member is not None:
        candidates.append(
            {
                "kind": LinkedInAccountKind.MEMBER.value,
                "provider_account_id": person_urn(member.id),
                "name": member.name,
                "handle": None,
                "role": None,
                "missing_permissions": required_missing(LinkedInAccountKind.MEMBER, granted, None),
            }
        )
    return _Discovery(member=member, roles=roles, candidates=candidates)


# ---- connect flow


def _hash(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


def _now() -> datetime:
    return datetime.now(UTC)


def _landing(config: LinkedInConfig, path: str, **params: str) -> str:
    return f"{config.web_app_url}{path}?{urlencode(params)}"


async def _linkedin_account(
    db: AsyncSession, ctx: TenantContext, account_id: UUID, *, lock: bool = False
) -> ChannelAccount:
    query = select(ChannelAccount).where(
        ChannelAccount.tenant_id == ctx.tenant_id,
        ChannelAccount.id == account_id,
        ChannelAccount.channel == LINKEDIN,
        # NRC-31: accounts of sets the caller has no group on answer 404 like other tenants'.
        account_access.visible_accounts(ctx),
    )
    account = await db.scalar(query.with_for_update() if lock else query)
    if account is None:
        raise NotFoundError("Account not found.")
    return account


async def start_connect(
    db: AsyncSession,
    ctx: TenantContext,
    config: LinkedInConfig,
    api: LinkedInApi,
    body: LinkedInConnectStart,
    *,
    reconnect_account_id: UUID | None = None,
) -> LinkedInConnectStarted:
    if reconnect_account_id is not None:
        await _linkedin_account(db, ctx, reconnect_account_id)
    secret = secrets.token_urlsafe(32)
    session = LinkedInConnectSession(
        tenant_id=ctx.tenant_id,
        state_hash=_hash(secret),
        initiated_by=ctx.principal.sub,
        reconnect_account_id=reconnect_account_id,
        return_path=body.return_path,
        status=LinkedInConnectStatus.WAITING_FOR_LINKEDIN,
        expires_at=_now() + config.ttl,
    )
    db.add(session)
    await db.flush()
    url = api.authorization_url(
        redirect_uri=config.redirect_uri,
        # The tenant travels in the state so the callback can scope its lookup; the secret part
        # proves the request, and only its hash is stored.
        state=f"{ctx.tenant_id.hex}.{secret}",
        scopes=config.scopes,
    )
    await db.commit()
    return LinkedInConnectStarted(
        connection_id=session.id, authorization_url=url, expires_at=session.expires_at
    )


async def handle_callback(
    db: AsyncSession,
    config: LinkedInConfig,
    api: LinkedInApi,
    *,
    state: str | None,
    code: str | None,
    error: str | None,
) -> str:
    """Finish the LinkedIn side of a login and return where to send the browser.

    The answer never carries a token. A state that is unknown, already used or malformed gets a
    generic failure and changes nothing.
    """
    tenant_hex, _, secret = (state or "").partition(".")
    try:
        tenant_id = UUID(hex=tenant_hex)
    except ValueError:
        return _landing(config, "/accounts", linkedin_connect="failed", reason="invalid_state")
    await bind_tenant(db, tenant_id)
    session = await db.scalar(
        select(LinkedInConnectSession)
        .where(LinkedInConnectSession.state_hash == _hash(secret))
        .with_for_update()
    )
    if (
        session is None
        or not secret
        or session.status is not LinkedInConnectStatus.WAITING_FOR_LINKEDIN
    ):
        await db.rollback()
        return _landing(config, "/accounts", linkedin_connect="failed", reason="invalid_state")

    session.callback_at = _now()
    outcome = await _finish_login(db, config, api, session, code=code, error=error)
    await db.commit()
    return _landing(
        config, session.return_path, linkedin_connection=str(session.id), linkedin_connect=outcome
    )


def _fail(session: LinkedInConnectSession, reason: str) -> str:
    session.status = LinkedInConnectStatus.FAILED
    session.error_code = reason
    return "failed"


async def _finish_login(
    db: AsyncSession,
    config: LinkedInConfig,
    api: LinkedInApi,
    session: LinkedInConnectSession,
    *,
    code: str | None,
    error: str | None,
) -> str:
    if session.expires_at <= _now():
        return _fail(session, "state_expired")
    if error is not None or not code:
        # user_cancelled_login, user_cancelled_authorize, or anything else LinkedIn reports.
        return _fail(session, "login_cancelled")
    try:
        grant = await api.exchange_code(code, config.redirect_uri)
        found = await _discover(api, config, grant.access_token, grant.scopes)
    except LinkedInError as exc:
        logger.warning("linkedin login failed: status=%s code=%r", exc.status, exc.code)
        return _fail(session, "linkedin_error")
    if not found.candidates:
        return _fail(session, "no_accounts")

    tokens = StoredTokens.from_grant(grant)
    session.member_id = _member_id(found.member, found.roles)
    session.granted_scopes = sorted(grant.scopes)
    session.candidates = found.candidates
    if session.reconnect_account_id is not None:
        return await _refresh_reconnected(db, config, session, tokens, grant.scopes)
    session.tokens_encrypted = tokens.seal(
        config.cipher, context=session_context(session.tenant_id, session.id)
    )
    session.status = LinkedInConnectStatus.AWAITING_SELECTION
    # The user picks accounts after landing back in the app: give them the full window again.
    session.expires_at = _now() + config.ttl
    return "select_accounts"


def _candidate(
    candidates: list[dict[str, object]] | None, provider_account_id: str
) -> dict[str, object] | None:
    return next(
        (item for item in candidates or [] if item["provider_account_id"] == provider_account_id),
        None,
    )


async def _refresh_reconnected(
    db: AsyncSession,
    config: LinkedInConfig,
    session: LinkedInConnectSession,
    tokens: StoredTokens,
    granted: frozenset[str],
) -> str:
    account = await db.scalar(
        select(ChannelAccount)
        .where(
            ChannelAccount.tenant_id == session.tenant_id,
            ChannelAccount.id == session.reconnect_account_id,
            ChannelAccount.channel == LINKEDIN,
        )
        .with_for_update()
    )
    item = _candidate(session.candidates, account.provider_account_id) if account else None
    if account is None or item is None:
        # Another member logged in, or this member lost the Page role.
        return _fail(session, "account_not_offered")
    # NRC-31: reviving a disconnected account counts against the limit like a new one.
    if (
        account.state is AccountState.DISCONNECTED
        and await account_access.connection_overflow(
            db, account.tenant_id, [(LINKEDIN.value, account.provider_account_id)]
        )
        is not None
    ):
        return _fail(session, "account_limit_reached")
    _apply(
        config,
        account,
        name=str(item["name"]),
        handle=_str_or_none(item["handle"]),
        role=_str_or_none(item["role"]),
        granted=granted,
        tokens=tokens,
        user_sub=session.initiated_by,
    )
    session.status = LinkedInConnectStatus.COMPLETED
    session.completed_at = _now()
    return "reconnected"


def _str_or_none(value: object) -> str | None:
    return value if isinstance(value, str) else None


def _apply(
    config: LinkedInConfig,
    account: ChannelAccount,
    *,
    name: str,
    handle: str | None,
    role: str | None,
    granted: Iterable[str],
    tokens: StoredTokens,
    user_sub: str,
) -> None:
    granted = frozenset(granted)
    kind = account_kind(account.provider_account_id)
    missing = required_missing(kind, granted, role)
    now = _now()
    account.state, account.state_reason = derive_state(missing, config.mode)
    account.granted_scopes = sorted(granted & set(_REQUIRED_SCOPES[kind]))
    account.missing_permissions = missing
    account.page_id = account.provider_account_id
    account.name = name[:300]
    account.handle = handle
    account.token_encrypted = tokens.seal(
        config.cipher, context=account_context(account.tenant_id, account.id)
    )
    account.token_expires_at = tokens.usable_until
    account.capability_version = RECORD.version
    account.connected_by = user_sub
    account.connected_at = now
    account.last_checked_at = now
    account.disconnected_at = None
    account.disconnected_by = None
    account.updated_at = now


async def _own_session(
    db: AsyncSession, ctx: TenantContext, connection_id: UUID, *, lock: bool = False
) -> LinkedInConnectSession:
    # Only the person who started a login may see or use what it found.
    query = select(LinkedInConnectSession).where(
        LinkedInConnectSession.tenant_id == ctx.tenant_id,
        LinkedInConnectSession.id == connection_id,
        LinkedInConnectSession.initiated_by == ctx.principal.sub,
    )
    session = await db.scalar(query.with_for_update() if lock else query)
    if session is None:
        raise NotFoundError("Connection not found.")
    return session


async def get_connection(
    db: AsyncSession, ctx: TenantContext, connection_id: UUID
) -> LinkedInConnectionRead:
    session = await _own_session(db, ctx, connection_id)
    rows = await db.execute(
        select(ChannelAccount.channel, ChannelAccount.provider_account_id).where(
            ChannelAccount.tenant_id == ctx.tenant_id,
            ChannelAccount.channel == LINKEDIN,
            ChannelAccount.state != AccountState.DISCONNECTED,
        )
    )
    connected = {account for _, account in rows}
    candidates = [
        LinkedInCandidate.model_validate(
            {
                **item,
                "can_publish": not item["missing_permissions"],
                "already_connected": item["provider_account_id"] in connected,
            }
        )
        for item in (session.candidates or [])
    ]
    return LinkedInConnectionRead(
        connection_id=session.id,
        status=session.status,
        error_code=session.error_code,
        expires_at=session.expires_at,
        candidates=(
            candidates if session.status is LinkedInConnectStatus.AWAITING_SELECTION else []
        ),
    )


def _not_offered(pick: LinkedInSelection) -> AccountNotOfferedError:
    return AccountNotOfferedError(
        "That account was not offered by this LinkedIn login.",
        details={"channel": LINKEDIN.value, "account": pick.provider_account_id},
    )


def _closed(status: str) -> ConnectSessionClosedError:
    return ConnectSessionClosedError(
        "This LinkedIn login can no longer bind accounts; start a new one.",
        details={"status": status},
    )


async def bind_accounts(
    db: AsyncSession,
    ctx: TenantContext,
    config: LinkedInConfig,
    api: LinkedInApi,
    connection_id: UUID,
    body: LinkedInBindRequest,
) -> ChannelAccountList:
    """Bind the accounts the user picked. Only accounts this login listed can be bound, and the
    member's Page role is read from LinkedIn again first."""
    session = await _own_session(db, ctx, connection_id, lock=True)
    if session.status is not LinkedInConnectStatus.AWAITING_SELECTION:
        raise _closed(session.status.value)
    if session.expires_at <= _now() or session.tokens_encrypted is None:
        raise _closed("expired")
    picks = list({p.provider_account_id: p for p in body.accounts}.values())
    offered: list[tuple[LinkedInSelection, dict[str, object]]] = []
    for pick in picks:
        item = _candidate(session.candidates, pick.provider_account_id)
        if item is None:
            raise _not_offered(pick)
        offered.append((pick, item))
    try:
        tokens = StoredTokens.unseal(
            config.cipher,
            session.tokens_encrypted,
            context=session_context(session.tenant_id, session.id),
        )
    except TokenDecryptError:
        raise _closed("expired") from None

    want_member = any(
        account_kind(p.provider_account_id) is LinkedInAccountKind.MEMBER for p in picks
    )
    try:
        # Fresh roles and identity: nothing from the callback is trusted for binding.
        status = await api.introspect(tokens.access_token)
        roles = _roles_by_org(await api.organization_roles(tokens.access_token))
        member = await api.me(tokens.access_token) if want_member else None
    except LinkedInError as exc:
        logger.warning("linkedin bind failed: status=%s code=%r", exc.status, exc.code)
        raise DependencyUnavailableError("LinkedIn did not answer; try again.") from None
    if not status.active:
        raise _closed(status.status)

    granted = status.scopes or frozenset(session.granted_scopes or ())
    picked: list[tuple[LinkedInSelection, dict[str, object], str | None]] = []
    for pick, item in offered:
        role: str | None = None
        if account_kind(pick.provider_account_id) is LinkedInAccountKind.ORGANIZATION:
            org_id = organization_id(pick.provider_account_id)
            if org_id not in roles:
                # Listed at login but the role is gone now (removed in between).
                raise _not_offered(pick)
            role = best_role(roles[org_id])
        elif member is None or person_urn(member.id) != pick.provider_account_id:
            raise _not_offered(pick)
        picked.append((pick, item, role))

    # NRC-31: refuse accounts over the tenant's connected-account limit (409, nothing bound).
    await account_access.ensure_connection_capacity(
        db, ctx.tenant_id, [(LINKEDIN.value, pick.provider_account_id) for pick in picks]
    )
    bound: list[ChannelAccount] = []
    for pick, item, role in picked:
        account = await _claim_account(db, ctx, pick, str(item["name"]))
        _apply(
            config,
            account,
            name=str(item["name"]),
            handle=_str_or_none(item["handle"]),
            role=role,
            granted=granted,
            tokens=tokens,
            user_sub=ctx.principal.sub,
        )
        bound.append(account)

    session.status = LinkedInConnectStatus.COMPLETED
    session.completed_at = _now()
    session.tokens_encrypted = None
    await db.commit()
    return ChannelAccountList(items=[to_read(account) for account in bound])


async def _claim_account(
    db: AsyncSession, ctx: TenantContext, pick: LinkedInSelection, name: str
) -> ChannelAccount:
    # Insert-if-absent, then lock, as NRC-13 does: two admins binding the same account at once
    # end up on one row. The placeholder values are overwritten by _apply() before commit.
    await db.execute(
        pg_insert(ChannelAccount)
        .values(
            id=uuid4(),
            tenant_id=ctx.tenant_id,
            channel=LINKEDIN,
            provider_account_id=pick.provider_account_id,
            page_id=pick.provider_account_id,
            name=name[:300],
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
                ChannelAccount.channel == LINKEDIN,
                ChannelAccount.provider_account_id == pick.provider_account_id,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).one()


# ---- after connecting


def account_detail(config: LinkedInConfig, account: ChannelAccount) -> LinkedInAccountRead:
    kind = account_kind(account.provider_account_id)
    organization = kind is LinkedInAccountKind.ORGANIZATION
    return LinkedInAccountRead(
        account=to_read(account),
        kind=kind,
        author_urn=account.provider_account_id,
        api_version=config.api_version,
        metrics=LinkedInMetrics(
            # create_post returns the post URN; publication records keep it (NRC-14).
            post_ids_available=True,
            # Page statistics need the Page admin permission this login asks for. Member
            # statistics need r_member_postAnalytics, which is not requested: unknown, not zero.
            organization_statistics=organization
            and "rw_organization_admin" in account.granted_scopes,
            member_statistics=False,
        ),
        reconcilable=organization and "r_organization_social" in account.granted_scopes,
    )


async def get_account(
    db: AsyncSession, ctx: TenantContext, config: LinkedInConfig, account_id: UUID
) -> LinkedInAccountRead:
    return account_detail(config, await _linkedin_account(db, ctx, account_id))


async def check_account(
    db: AsyncSession, ctx: TenantContext, config: LinkedInConfig, api: LinkedInApi, account_id: UUID
) -> ChannelAccountRead:
    """Ask LinkedIn whether the account's access still works: refresh the access token when it
    is close to expiry, read its status and permissions, and re-read the member's Page role."""
    account = await _linkedin_account(db, ctx, account_id, lock=True)
    if account.state is AccountState.DISCONNECTED or account.token_encrypted is None:
        await db.rollback()
        return to_read(account)
    now = _now()
    context = account_context(account.tenant_id, account.id)
    kind = account_kind(account.provider_account_id)
    try:
        tokens = StoredTokens.unseal(config.cipher, account.token_encrypted, context=context)
        tokens, changed = await fresh_tokens(api, tokens, now)
        status = await api.introspect(tokens.access_token)
        roles = (
            _roles_by_org(await api.organization_roles(tokens.access_token))
            if status.active and kind is LinkedInAccountKind.ORGANIZATION
            else {}
        )
    except (TokenDecryptError, AccessLostError) as exc:
        mark_lost(account, exc.state if isinstance(exc, AccessLostError) else AccountState.REVOKED)
        await db.commit()
        return to_read(account)
    except LinkedInError as exc:
        await db.rollback()
        if not exc.token_invalid:
            raise DependencyUnavailableError("LinkedIn did not answer; try again.") from None
        account = await _linkedin_account(db, ctx, account_id, lock=True)
        mark_lost(account, AccountState.REVOKED)
        await db.commit()
        return to_read(account)

    if changed:
        account.token_encrypted = tokens.seal(config.cipher, context=context)
        account.token_expires_at = tokens.usable_until
    if not status.active:
        mark_lost(
            account,
            AccountState.EXPIRED if status.status == "expired" else AccountState.REVOKED,
        )
    else:
        role = best_role(roles.get(organization_id(account.provider_account_id), set()))
        missing = required_missing(kind, status.scopes, role)
        account.state, account.state_reason = derive_state(missing, config.mode)
        account.missing_permissions = missing
        account.granted_scopes = sorted(status.scopes & set(_REQUIRED_SCOPES[kind]))
        account.capability_version = RECORD.version
        account.last_checked_at = now
        account.updated_at = now
    await db.commit()
    return to_read(account)
