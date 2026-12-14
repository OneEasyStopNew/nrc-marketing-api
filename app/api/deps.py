# Request dependencies: database session, caller identity, tenant context and command headers.

from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime
from typing import Annotated
from uuid import UUID

from fastapi import Depends, Header, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.auth.access import Capability, TenantContext
from app.auth.tokens import Principal, SigningKeyProvider, verify_access_token
from app.core.config import Settings, get_settings
from app.core.errors import (
    AuthenticationError,
    DependencyUnavailableError,
    FeatureNotAvailableError,
    PermissionDeniedError,
    PolicySourceStorageUnavailableError,
)
from app.services import tenancy
from app.services.approvals import ApprovalRules
from app.services.demo_stubs import DemoStubs
from app.services.policy_context import AuroraPolicyContextProvider, PolicyContextProvider
from app.services.storage import ObjectStorage


async def get_db(request: Request) -> AsyncIterator[AsyncSession]:
    sessionmaker: async_sessionmaker[AsyncSession] = request.app.state.sessionmaker
    async with sessionmaker() as session:
        yield session


async def get_signing_keys(request: Request) -> SigningKeyProvider:
    keys: SigningKeyProvider = request.app.state.signing_keys
    return keys


async def get_demo_stubs(request: Request) -> DemoStubs | None:
    # None unless DEMO_STUBS=true: the stubbed endpoints then answer 501 as before.
    stubs: DemoStubs | None = request.app.state.demo_stubs
    return stubs


async def get_optional_storage(request: Request) -> ObjectStorage | None:
    # None without a bucket. For routes that the demo stubs can answer without storage.
    storage: ObjectStorage | None = request.app.state.storage
    return storage


async def get_storage(request: Request) -> ObjectStorage:
    return require_storage(await get_optional_storage(request))


async def get_policy_source_storage(request: Request) -> ObjectStorage:
    # The policy bucket only: without POLICY_SOURCE_BUCKET there is no fallback to the media one.
    storage: ObjectStorage | None = request.app.state.policy_source_storage
    if storage is None:
        raise PolicySourceStorageUnavailableError
    return storage


DbSession = Annotated[AsyncSession, Depends(get_db)]
DemoStubsDep = Annotated[DemoStubs | None, Depends(get_demo_stubs)]
StorageDep = Annotated[ObjectStorage, Depends(get_storage)]
OptionalStorageDep = Annotated[ObjectStorage | None, Depends(get_optional_storage)]
PolicySourceStorageDep = Annotated[ObjectStorage, Depends(get_policy_source_storage)]
SettingsDep = Annotated[Settings, Depends(get_settings)]


async def get_context_provider(settings: SettingsDep) -> PolicyContextProvider:
    # Validation-only content (NRC-40) checks its caption inside the request; POST /validations
    # gathers its context on the worker (NRC-7). No embedder: a request never calls a model
    # provider, so search is full-text only.
    return AuroraPolicyContextProvider(settings)


ContextProviderDep = Annotated[PolicyContextProvider, Depends(get_context_provider)]


async def get_context_timeout(settings: SettingsDep) -> float:
    # Its own dependency, so tests can shorten the deadline without other settings.
    return settings.policy_context_timeout_seconds


ContextTimeoutDep = Annotated[float, Depends(get_context_timeout)]


def require_storage(storage: ObjectStorage | None) -> ObjectStorage:
    if storage is None:
        raise DependencyUnavailableError("Image storage is not configured.")
    return storage


def require_stubs(stubs: DemoStubs | None, feature: str) -> DemoStubs:
    # For endpoints that only the demo stubs implement so far: 501 when DEMO_STUBS is off.
    if stubs is None:
        raise FeatureNotAvailableError(f"{feature} is not implemented yet.")
    return stubs


_bearer = HTTPBearer(auto_error=False, description="Cognito access token.")


async def get_principal(
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
    keys: Annotated[SigningKeyProvider, Depends(get_signing_keys)],
    settings: SettingsDep,
) -> Principal:
    if credentials is None:
        raise AuthenticationError("Send a Cognito access token as a Bearer token.")
    return await verify_access_token(
        credentials.credentials,
        keys,
        issuer=settings.cognito_issuer,
        client_ids=frozenset(settings.cognito_client_ids),
        required_scope=settings.required_scope,
    )


CurrentPrincipal = Annotated[Principal, Depends(get_principal)]


async def get_tenant_context(
    principal: CurrentPrincipal,
    db: DbSession,
    tenant_id: Annotated[
        UUID,
        Header(
            alias="X-Tenant-Id",
            description="Tenant to act in. Access is checked against your current membership.",
        ),
    ],
) -> TenantContext:
    return await tenancy.load_tenant_context(db, principal, tenant_id)


TenantCtx = Annotated[TenantContext, Depends(get_tenant_context)]


def require_capability(capability: Capability) -> Callable[..., Awaitable[TenantContext]]:
    async def check(ctx: TenantCtx) -> TenantContext:
        if capability not in ctx.capabilities:
            raise PermissionDeniedError(f"Your role does not allow {capability.value}.")
        return ctx

    return check


def require_any_capability(*capabilities: Capability) -> Callable[..., Awaitable[TenantContext]]:
    async def check(ctx: TenantCtx) -> TenantContext:
        if not ctx.capabilities.intersection(capabilities):
            raise PermissionDeniedError("Your role does not allow this.")
        return ctx

    return check


CreativeReader = Annotated[TenantContext, Depends(require_capability(Capability.CREATIVE_READ))]
CreativeWriter = Annotated[TenantContext, Depends(require_capability(Capability.CREATIVE_WRITE))]
PolicyManager = Annotated[TenantContext, Depends(require_capability(Capability.POLICY_MANAGE))]
# Reads policy bundles and sources. Write routes use it too and the service enforces the exact
# capability, so a role with no policy capability is refused before any lookup.
PolicyReader = Annotated[
    TenantContext,
    Depends(
        require_any_capability(
            Capability.POLICY_MANAGE, Capability.POLICY_APPROVE, Capability.POLICY_ACTIVATE
        )
    ),
]
ValidationRunner = Annotated[TenantContext, Depends(require_capability(Capability.VALIDATION_RUN))]
GenerationRunner = Annotated[TenantContext, Depends(require_capability(Capability.GENERATION_RUN))]
PublicationManager = Annotated[
    TenantContext, Depends(require_capability(Capability.PUBLICATION_MANAGE))
]
ApprovalDecider = Annotated[TenantContext, Depends(require_capability(Capability.APPROVAL_DECIDE))]
AnalyticsReader = Annotated[TenantContext, Depends(require_capability(Capability.ANALYTICS_READ))]
MediaArchiver = Annotated[TenantContext, Depends(require_capability(Capability.MEDIA_ARCHIVE))]
JobOperator = Annotated[TenantContext, Depends(require_capability(Capability.JOB_OPERATE))]


async def get_approval_rules(settings: SettingsDep) -> ApprovalRules:
    return ApprovalRules(
        validity_days=settings.approval_validity_days,
        require_separation=settings.approval_require_separation,
    )


ApprovalRulesDep = Annotated[ApprovalRules, Depends(get_approval_rules)]


async def get_request_time() -> datetime:
    # The time a request's decisions are made at (approval expiry); its own dependency so tests
    # can move the clock.
    return datetime.now(tz=UTC)


RequestTime = Annotated[datetime, Depends(get_request_time)]

IdempotencyKey = Annotated[
    str,
    Header(
        alias="Idempotency-Key",
        min_length=8,
        max_length=128,
        pattern=r"^[A-Za-z0-9_-]+$",
        description="New value per intended command; resend the same value only when retrying it.",
    ),
]
IfMatch = Annotated[
    str | None,
    Header(alias="If-Match", description='Quoted version you edited, e.g. "3".'),
]
