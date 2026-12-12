# Meta and Threads deauthorize and data deletion callbacks (NRC-13). Public: Meta calls them
# without a Cognito token, so the signed_request (HMAC-SHA256 with the app secret) is the only
# credential. See docs/meta-accounts.md and docs/threads-accounts.md.

import logging
import re
from datetime import UTC, datetime
from typing import Annotated, Any, Final, NoReturn
from urllib.parse import parse_qs

from fastapi import APIRouter, Depends, Path, Request, Response, status
from pydantic import SecretStr

from app.api.deps import DbSession, SettingsDep
from app.core.config import Settings
from app.core.errors import (
    FeatureNotAvailableError,
    InvalidSignedRequestError,
    NotFoundError,
)
from app.models.data_deletion import DeletionProvider
from app.schemas.common import ErrorBody
from app.schemas.provider_callbacks import DataDeletionAccepted, DataDeletionStatusRead
from app.services import provider_callbacks
from app.services.provider_callbacks import SIGNED_REQUEST_MAX_CHARS

logger = logging.getLogger(__name__)

router = APIRouter(tags=["provider-callbacks"])

FORM: Final = "application/x-www-form-urlencoded"
# The form body is one field; anything much larger is not from Meta.
_MAX_BODY_BYTES: Final = SIGNED_REQUEST_MAX_CHARS + 64
_NO_STORE: Final = {"Cache-Control": "no-store"}
_SIGNED_FORM: Final[dict[str, Any]] = {
    "requestBody": {
        "required": True,
        "content": {
            FORM: {
                "schema": {
                    "type": "object",
                    "required": ["signed_request"],
                    "properties": {
                        "signed_request": {
                            "type": "string",
                            "maxLength": SIGNED_REQUEST_MAX_CHARS,
                            "description": "<base64url HMAC-SHA256 signature>.<base64url JSON>",
                        }
                    },
                }
            }
        },
    }
}
_REJECTED: Final[dict[int | str, dict[str, Any]]] = {
    400: {"model": ErrorBody, "description": "INVALID_SIGNED_REQUEST, whatever the cause."},
    501: {"model": ErrorBody, "description": "The app secret (or public URL) is not set here."},
}
ConfirmationCode = Annotated[str, Path(pattern=r"^[0-9a-f]{32}$")]


def _body_too_large() -> NoReturn:
    logger.warning("signed_request rejected: body too large")
    raise InvalidSignedRequestError


async def _read_bounded_body(request: Request) -> bytes:
    # Counted while it streams in, so a missing or understated Content-Length can't get a larger
    # body buffered; past the limit the request stops here, before any parsing or DB work.
    declared = request.headers.get("content-length")
    if declared is not None and not (
        re.fullmatch(r"[0-9]{1,9}", declared) and int(declared) <= _MAX_BODY_BYTES
    ):
        _body_too_large()
    chunks: list[bytes] = []
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > _MAX_BODY_BYTES:
            _body_too_large()
        chunks.append(chunk)
    return b"".join(chunks)


async def signed_request_field(request: Request) -> str | None:
    """The signed_request form field, or None when the body is not exactly that form.

    Read by hand with the standard library: the project has no multipart parser, and Meta
    sends a plain urlencoded form. The parse is bounded (size, field count) and strict.

    Raises:
        InvalidSignedRequestError: the body is larger than a signed_request form can be.
    """
    if request.headers.get("content-type", "").split(";")[0].strip().lower() != FORM:
        return None
    body = await _read_bounded_body(request)
    try:
        fields = parse_qs(body.decode("ascii"), strict_parsing=True, max_num_fields=4)
    except ValueError:
        return None
    values = fields.get("signed_request")
    return values[0] if values is not None and len(values) == 1 else None


# First parameter on every POST route: FastAPI resolves dependencies in order, so an
# oversized body is refused before the DB session dependency runs.
SignedRequestField = Annotated[str | None, Depends(signed_request_field)]


def _secret(settings: Settings, provider: DeletionProvider) -> SecretStr:
    secret = (
        settings.threads_app_secret
        if provider is DeletionProvider.THREADS
        else settings.meta_app_secret
    )
    if secret is None:
        raise FeatureNotAvailableError(f"The {provider.value} app secret is not configured here.")
    return secret


async def _deauthorize(
    provider: DeletionProvider, raw: str | None, db: DbSession, settings: Settings
) -> Response:
    secret = _secret(settings, provider)
    signed = provider_callbacks.parse_signed_request(raw, secret, now=datetime.now(UTC))
    outcome = await provider_callbacks.deauthorize(db, provider, signed.user_id)
    logger.info(
        "%s deauthorize: user_ref=%s tenants=%d accounts=%d",
        provider.value,
        provider_callbacks.user_ref(secret, provider, signed.user_id)[:16],
        outcome.tenants,
        outcome.accounts,
    )
    return Response(status_code=status.HTTP_204_NO_CONTENT, headers=_NO_STORE)


async def _delete(
    provider: DeletionProvider,
    raw: str | None,
    request: Request,
    response: Response,
    db: DbSession,
    settings: Settings,
) -> DataDeletionAccepted:
    secret = _secret(settings, provider)
    if settings.public_api_base_url is None:
        raise FeatureNotAvailableError("PUBLIC_API_BASE_URL is not configured here.")
    signed = provider_callbacks.parse_signed_request(raw, secret, now=datetime.now(UTC))
    ref = provider_callbacks.user_ref(secret, provider, signed.user_id)
    code, outcome = await provider_callbacks.delete_data(db, provider, signed.user_id, ref=ref)
    logger.info(
        "%s data deletion: user_ref=%s tenants=%d accounts=%d",
        provider.value,
        ref[:16],
        outcome.tenants,
        outcome.accounts,
    )
    # The host comes from configuration, never from the request; the path from the route.
    path = request.app.url_path_for(
        f"{provider.value}_data_deletion_status", confirmation_code=code
    )
    response.headers.update(_NO_STORE)
    return DataDeletionAccepted(
        url=f"{str(settings.public_api_base_url).rstrip('/')}{path}", confirmation_code=code
    )


async def _status(
    provider: DeletionProvider, code: str, response: Response, db: DbSession
) -> DataDeletionStatusRead:
    found = await provider_callbacks.deletion_status(db, provider, code)
    if found is None:
        raise NotFoundError("Deletion request not found.")
    response.headers.update(_NO_STORE)
    return DataDeletionStatusRead(confirmation_code=code, status=found)


@router.post(
    "/webhooks/meta/deauthorize",
    status_code=status.HTTP_204_NO_CONTENT,
    response_class=Response,
    summary="Meta Deauthorize Callback (Facebook Login)",
    description="Called by Meta when someone removes the app. Disconnects every Facebook Page "
    "and Instagram account their login connected, in every tenant, and wipes the tokens. "
    "No Cognito token: verified only by signed_request (HMAC-SHA256 with META_APP_SECRET).",
    responses=_REJECTED,
    openapi_extra=_SIGNED_FORM,
)
async def meta_deauthorize(
    signed_request: SignedRequestField, db: DbSession, settings: SettingsDep
) -> Response:
    return await _deauthorize(DeletionProvider.META, signed_request, db, settings)


@router.post(
    "/webhooks/meta/data-deletion",
    summary="Meta Data Deletion Request Callback (Facebook Login)",
    description="Called by Meta when someone asks for their data to be deleted. Does what "
    "deauthorize does, removes their personal data and answers with a status URL and a "
    "confirmation code, as Meta requires.",
    responses=_REJECTED,
    openapi_extra=_SIGNED_FORM,
)
async def meta_data_deletion(
    signed_request: SignedRequestField,
    request: Request,
    response: Response,
    db: DbSession,
    settings: SettingsDep,
) -> DataDeletionAccepted:
    return await _delete(DeletionProvider.META, signed_request, request, response, db, settings)


@router.get(
    "/webhooks/meta/data-deletion/{confirmation_code}",
    name="meta_data_deletion_status",
    summary="Status of a Meta data deletion request",
    description="Public: the code is the credential. Returns the status only.",
    responses={404: {"model": ErrorBody, "description": "Unknown confirmation code."}},
)
async def meta_data_deletion_status(
    confirmation_code: ConfirmationCode, response: Response, db: DbSession
) -> DataDeletionStatusRead:
    return await _status(DeletionProvider.META, confirmation_code, response, db)


@router.post(
    "/webhooks/threads/uninstall",
    status_code=status.HTTP_204_NO_CONTENT,
    response_class=Response,
    summary="Threads Uninstall (Deauthorize) Callback",
    description="Called by Meta when someone removes the Threads app. Disconnects their Threads "
    "account in every tenant and wipes the tokens. Verified only by signed_request "
    "(HMAC-SHA256 with THREADS_APP_SECRET).",
    responses=_REJECTED,
    openapi_extra=_SIGNED_FORM,
)
async def threads_uninstall(
    signed_request: SignedRequestField, db: DbSession, settings: SettingsDep
) -> Response:
    return await _deauthorize(DeletionProvider.THREADS, signed_request, db, settings)


@router.post(
    "/webhooks/threads/data-deletion",
    summary="Threads Data Deletion Request Callback",
    description="Like the Meta one, for Threads: disconnects the account, removes the person's "
    "Threads id, username and name, and answers with a status URL and a confirmation code.",
    responses=_REJECTED,
    openapi_extra=_SIGNED_FORM,
)
async def threads_data_deletion(
    signed_request: SignedRequestField,
    request: Request,
    response: Response,
    db: DbSession,
    settings: SettingsDep,
) -> DataDeletionAccepted:
    return await _delete(DeletionProvider.THREADS, signed_request, request, response, db, settings)


@router.get(
    "/webhooks/threads/data-deletion/{confirmation_code}",
    name="threads_data_deletion_status",
    summary="Status of a Threads data deletion request",
    description="Public: the code is the credential. Returns the status only.",
    responses={404: {"model": ErrorBody, "description": "Unknown confirmation code."}},
)
async def threads_data_deletion_status(
    confirmation_code: ConfirmationCode, response: Response, db: DbSession
) -> DataDeletionStatusRead:
    return await _status(DeletionProvider.THREADS, confirmation_code, response, db)
