"""Meta and Threads deauthorize and data deletion callbacks (NRC-13). See docs/meta-accounts.md.

Meta posts a ``signed_request`` naming only the app-scoped user id: no tenant. The tenants that
hold anything for that user come from provider_user_tenants() (SECURITY DEFINER, tenant ids
only); everything else runs per tenant under RLS, one transaction per tenant.

Deauthorize: every account that user's login connected is disconnected (token wiped, so the
dispatch gate and the publishers refuse it), open logins are closed and their user tokens wiped,
and Meta ad accounts bound with that user's login are unbound. The channel_accounts trigger
records ACCOUNT_DISCONNECTED with the callback as actor.

Data deletion: the same, then the user's personal data is removed (see delete_data). Business
records (publications, approvals, ad runs, history) stay; only the user's fields are cleared.
"""

import base64
import binascii
import hashlib
import hmac
import json
import logging
import re
import secrets
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Final, NoReturn
from uuid import UUID

from pydantic import SecretStr
from sqlalchemy import ColumnElement, or_, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import InvalidSignedRequestError
from app.db.session import bind_tenant
from app.models import (
    ChannelAccount,
    MetaConnectSession,
    SocialSetAdAccount,
    ThreadsConnectSession,
)
from app.models.channel_accounts import AccountChannel, AccountState, ConnectStatus
from app.models.data_deletion import DeletionProvider, DeletionStatus
from app.models.social_access import AccessEventAction
from app.services.account_access import record_event

logger = logging.getLogger(__name__)

# Meta's documented format: "<signature>.<payload>", both base64url, the signature being the
# HMAC-SHA256 of the encoded payload keyed with the app secret.
SIGNED_REQUEST_MAX_CHARS: Final = 8192
ALGORITHM: Final = "HMAC-SHA256"
# issued_at older than this is refused, so a captured request can't be replayed for long.
# Meta's "expires" is the user token's expiry, which may be long past when someone removes
# the app, so it is not checked.
MAX_AGE: Final = timedelta(hours=24)
FUTURE_SKEW: Final = timedelta(minutes=5)
_BASE64URL: Final = re.compile(r"[A-Za-z0-9_-]+={0,2}", re.ASCII)
_USER_ID: Final = re.compile(r"[0-9]{1,64}", re.ASCII)
_MAC_BYTES: Final = 32

ACTORS: Final = {
    (DeletionProvider.META, False): "meta:deauthorize",
    (DeletionProvider.META, True): "meta:data-deletion",
    (DeletionProvider.THREADS, False): "threads:uninstall",
    (DeletionProvider.THREADS, True): "threads:data-deletion",
}
SESSION_CLOSED: Final = "access_removed"
DELETED_NAME: Final = "Deleted Threads profile"
_STATE_REASON: Final = {
    DeletionProvider.META: "Access was removed in Facebook (the app was removed, or the person "
    "asked Meta to delete their data). Connect the account again to publish.",
    DeletionProvider.THREADS: "Access was removed in Threads (the app was removed, or the "
    "person asked Meta to delete their data). Connect the account again to publish.",
}
_TENANTS: Final = text("SELECT provider_user_tenants(:provider, :user_id)")
_OPEN: Final = text("SELECT request_id, code FROM open_data_deletion_request(:p, :ref, :code)")
_COMPLETE: Final = text("SELECT complete_data_deletion_request(:id, :accounts)")
_STATUS: Final = text("SELECT data_deletion_status(:p, :code)")
_SCRUB: Final = text("SELECT scrub_account_event_details(:account, :replacement)")


@dataclass(frozen=True, slots=True)
class SignedRequest:
    user_id: str
    issued_at: datetime


@dataclass(frozen=True, slots=True)
class CallbackOutcome:
    tenants: int
    accounts: int


def _reject(reason: str) -> NoReturn:
    # The reason is one of a few fixed words; the request itself is never logged.
    logger.warning("signed_request rejected: %s", reason)
    raise InvalidSignedRequestError


def _decode(part: str) -> bytes:
    if not _BASE64URL.fullmatch(part):
        _reject("malformed")
    stripped = part.rstrip("=")
    try:
        return base64.urlsafe_b64decode(stripped + "=" * (-len(stripped) % 4))
    except binascii.Error, ValueError:
        _reject("malformed")


def _unique_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    # A signed document with a key twice is refused rather than letting the last one win.
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate key")
    return result


def _no_constants(name: str) -> NoReturn:
    raise ValueError(f"non-standard JSON constant {name}")


def _whole_number(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def parse_signed_request(raw: str | None, secret: SecretStr, *, now: datetime) -> SignedRequest:
    """Verify a Meta/Threads signed_request and return who it is about.

    The signature is checked (constant time) before the payload is read. Only HMAC-SHA256 is
    accepted, and the payload must carry a numeric user_id and a recent issued_at.

    Raises:
        InvalidSignedRequestError: missing, malformed, wrongly signed, wrong algorithm or stale.
    """
    if not raw or len(raw) > SIGNED_REQUEST_MAX_CHARS:
        _reject("missing")
    encoded_sig, dot, encoded_payload = raw.partition(".")
    if not dot or not encoded_sig or not encoded_payload or "." in encoded_payload:
        _reject("malformed")
    signature = _decode(encoded_sig)
    payload_bytes = _decode(encoded_payload)
    expected = hmac.new(
        secret.get_secret_value().encode(), encoded_payload.encode("ascii"), hashlib.sha256
    ).digest()
    if len(signature) != _MAC_BYTES or not hmac.compare_digest(signature, expected):
        _reject("bad_signature")
    try:
        payload = json.loads(
            payload_bytes.decode("utf-8"),
            object_pairs_hook=_unique_keys,
            parse_constant=_no_constants,
        )
    except ValueError:
        _reject("malformed")
    if not isinstance(payload, dict):
        _reject("malformed")
    algorithm = payload.get("algorithm")
    if not isinstance(algorithm, str) or algorithm.upper() != ALGORITHM:
        _reject("algorithm")
    user_id = payload.get("user_id")
    user_id = str(user_id) if _whole_number(user_id) is not None else user_id
    if not isinstance(user_id, str) or not _USER_ID.fullmatch(user_id):
        _reject("malformed")
    issued = _whole_number(payload.get("issued_at"))
    if issued is None:
        _reject("malformed")
    try:
        issued_at = datetime.fromtimestamp(issued, tz=UTC)
    except OverflowError, OSError, ValueError:
        _reject("malformed")
    if issued_at < now - MAX_AGE or issued_at > now + FUTURE_SKEW:
        _reject("expired")
    return SignedRequest(user_id=user_id, issued_at=issued_at)


def user_ref(secret: SecretStr, provider: DeletionProvider, user_id: str) -> str:
    """Keyed hash of a provider user id: safe for logs and the deletion requests table.

    Keyed with the app secret, so the short numeric id can't be recovered by trying them all.
    """
    message = f"{provider.value}:{user_id}".encode()
    return hmac.new(secret.get_secret_value().encode(), message, hashlib.sha256).hexdigest()


def _now() -> datetime:
    return datetime.now(UTC)


def _accounts_of(provider: DeletionProvider, user_id: str) -> ColumnElement[bool]:
    if provider is DeletionProvider.THREADS:
        # Threads accounts are the user; older rows may predate provider_user_id.
        return (ChannelAccount.channel == AccountChannel.THREADS) & or_(
            ChannelAccount.provider_user_id == user_id,
            ChannelAccount.provider_account_id == user_id,
        )
    return ChannelAccount.channel.in_((AccountChannel.FACEBOOK, AccountChannel.INSTAGRAM)) & (
        ChannelAccount.provider_user_id == user_id
    )


async def _tenants(db: AsyncSession, provider: DeletionProvider, user_id: str) -> list[UUID]:
    rows = await db.scalars(_TENANTS, {"provider": provider.value, "user_id": user_id})
    return sorted(set(rows))


async def _revoke(
    db: AsyncSession, tenant_id: UUID, provider: DeletionProvider, user_id: str, actor: str
) -> Sequence[ChannelAccount]:
    # Accounts first, in id order, then their sessions: the order disconnect and the OAuth
    # callbacks lock them in, so none of them can deadlock with this.
    accounts = (
        await db.scalars(
            select(ChannelAccount)
            .where(ChannelAccount.tenant_id == tenant_id, _accounts_of(provider, user_id))
            .order_by(ChannelAccount.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).all()
    session_model = (
        ThreadsConnectSession if provider is DeletionProvider.THREADS else MetaConnectSession
    )
    now = _now()
    for account in accounts:
        # A reconnect still waiting for the provider could otherwise bring the account back.
        await db.execute(
            update(session_model)
            .where(
                session_model.tenant_id == tenant_id,
                session_model.reconnect_account_id == account.id,
                session_model.status == ConnectStatus.WAITING_FOR_META,
            )
            .values(status=ConnectStatus.FAILED, error_code=SESSION_CLOSED)
            .execution_options(synchronize_session=False)
        )
        if account.state is not AccountState.DISCONNECTED:
            account.state = AccountState.DISCONNECTED
            account.state_reason = _STATE_REASON[provider]
            account.disconnected_by = actor
            account.disconnected_at = now
            account.updated_at = now
        account.token_encrypted = None
        account.token_expires_at = None
    await _close_sessions(db, tenant_id, provider, user_id)
    if provider is DeletionProvider.META:
        await _unbind_ad_accounts(db, tenant_id, user_id, actor, now)
    return accounts


async def _close_sessions(
    db: AsyncSession, tenant_id: UUID, provider: DeletionProvider, user_id: str
) -> None:
    if provider is DeletionProvider.THREADS:
        owned: ColumnElement[bool] = (ThreadsConnectSession.tenant_id == tenant_id) & (
            ThreadsConnectSession.threads_user_id == user_id
        )
        await db.execute(
            update(ThreadsConnectSession)
            .where(owned, ThreadsConnectSession.status == ConnectStatus.AWAITING_SELECTION)
            .values(status=ConnectStatus.FAILED, error_code=SESSION_CLOSED)
            .execution_options(synchronize_session=False)
        )
        await db.execute(
            update(ThreadsConnectSession)
            .where(owned)
            .values(user_token_encrypted=None)
            .execution_options(synchronize_session=False)
        )
        return
    owned = (MetaConnectSession.tenant_id == tenant_id) & (
        MetaConnectSession.meta_user_id == user_id
    )
    await db.execute(
        update(MetaConnectSession)
        .where(owned, MetaConnectSession.status == ConnectStatus.AWAITING_SELECTION)
        .values(status=ConnectStatus.FAILED, error_code=SESSION_CLOSED)
        .execution_options(synchronize_session=False)
    )
    await db.execute(
        update(MetaConnectSession)
        .where(owned)
        .values(user_token_encrypted=None)
        .execution_options(synchronize_session=False)
    )


async def _unbind_ad_accounts(
    db: AsyncSession, tenant_id: UUID, user_id: str, actor: str, now: datetime
) -> None:
    # NRC-51: an ad account bound with this user's login uses their user token.
    rows = (
        await db.scalars(
            select(SocialSetAdAccount)
            .where(
                SocialSetAdAccount.tenant_id == tenant_id,
                SocialSetAdAccount.meta_user_id == user_id,
            )
            .order_by(SocialSetAdAccount.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).all()
    for row in rows:
        row.token_encrypted = None
        row.token_expires_at = None
        if row.state is AccountState.DISCONNECTED:
            continue
        row.state = AccountState.DISCONNECTED
        row.state_reason = _STATE_REASON[DeletionProvider.META]
        row.disconnected_by = actor
        row.disconnected_at = now
        row.updated_at = now
        await record_event(
            db,
            tenant_id,
            AccessEventAction.AD_ACCOUNT_UNBOUND,
            actor=actor,
            social_set_id=row.social_set_id,
            details={"ad_account_id": row.ad_account_id, "reason": "provider_access_removed"},
        )


async def _forget_user(
    db: AsyncSession,
    tenant_id: UUID,
    provider: DeletionProvider,
    user_id: str,
    accounts: Sequence[ChannelAccount],
    actor: str,
) -> None:
    for account in accounts:
        account.provider_user_id = None
        if account.channel is AccountChannel.THREADS:
            # The Threads account is the person: their id, username and name go. The row stays
            # (DISCONNECTED) so publications that name it keep their history.
            replacement = f"deleted-{secrets.token_hex(8)}"
            account.provider_account_id = replacement
            account.page_id = replacement
            account.name = DELETED_NAME
            account.handle = None
            await db.flush()
            await db.execute(_SCRUB, {"account": account.id, "replacement": replacement})
        await record_event(
            db,
            tenant_id,
            AccessEventAction.ACCOUNT_DATA_DELETED,
            actor=actor,
            account_id=account.id,
            details={"channel": account.channel.value},
        )
    if provider is DeletionProvider.THREADS:
        await db.execute(
            update(ThreadsConnectSession)
            .where(
                ThreadsConnectSession.tenant_id == tenant_id,
                ThreadsConnectSession.threads_user_id == user_id,
            )
            .values(
                threads_user_id=None,
                username=None,
                profile_name=None,
                granted_scopes=None,
                user_token_encrypted=None,
                token_expires_at=None,
            )
            .execution_options(synchronize_session=False)
        )
        return
    await db.execute(
        update(MetaConnectSession)
        .where(
            MetaConnectSession.tenant_id == tenant_id, MetaConnectSession.meta_user_id == user_id
        )
        .values(meta_user_id=None, user_token_encrypted=None, granted_scopes=None, candidates=None)
        .execution_options(synchronize_session=False)
    )
    await db.execute(
        update(SocialSetAdAccount)
        .where(
            SocialSetAdAccount.tenant_id == tenant_id, SocialSetAdAccount.meta_user_id == user_id
        )
        .values(meta_user_id=None)
        .execution_options(synchronize_session=False)
    )


async def deauthorize(
    db: AsyncSession, provider: DeletionProvider, user_id: str
) -> CallbackOutcome:
    """Disconnect everything this provider user connected, in every tenant. Idempotent."""
    actor = ACTORS[(provider, False)]
    tenants = await _tenants(db, provider, user_id)
    await db.commit()
    accounts = 0
    for tenant_id in tenants:
        await bind_tenant(db, tenant_id)
        accounts += len(await _revoke(db, tenant_id, provider, user_id, actor))
        await db.commit()
    return CallbackOutcome(tenants=len(tenants), accounts=accounts)


async def delete_data(
    db: AsyncSession, provider: DeletionProvider, user_id: str, *, ref: str
) -> tuple[str, CallbackOutcome]:
    """Deauthorize, then remove the user's personal data. Returns the confirmation code.

    Removed: tokens, the provider user id everywhere, login sessions' profile fields and
    candidate lists, and for Threads the account's id, username and name (also in its history).
    Kept: Facebook Page and Instagram account names and ids (the business, not the person),
    publications, approvals, ad runs and history rows.

    The request is committed before the work starts, so a failure leaves it "received" and
    Meta's retry (same user) resumes it with the same code.
    """
    actor = ACTORS[(provider, True)]
    opened = (
        await db.execute(_OPEN, {"p": provider.value, "ref": ref, "code": secrets.token_hex(16)})
    ).one()
    request_id, code = opened.request_id, opened.code
    tenants = await _tenants(db, provider, user_id)
    await db.commit()
    accounts = 0
    for tenant_id in tenants:
        await bind_tenant(db, tenant_id)
        touched = await _revoke(db, tenant_id, provider, user_id, actor)
        await _forget_user(db, tenant_id, provider, user_id, touched, actor)
        accounts += len(touched)
        await db.commit()
    await db.execute(_COMPLETE, {"id": request_id, "accounts": accounts})
    await db.commit()
    return code, CallbackOutcome(tenants=len(tenants), accounts=accounts)


async def deletion_status(
    db: AsyncSession, provider: DeletionProvider, code: str
) -> DeletionStatus | None:
    status = await db.scalar(_STATUS, {"p": provider.value, "code": code})
    await db.rollback()
    return None if status is None else DeletionStatus(status)
