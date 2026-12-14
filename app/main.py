# Application factory. Run with: uvicorn app.main:create_app --factory

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.routing import APIRoute
from starlette.middleware.body_limit import RequestBodyLimitMiddleware

from app.api.errors import COMMON_ERROR_RESPONSES, register_exception_handlers
from app.api.routes import (
    activity,
    ad_accounts,
    ad_runs,
    ad_spend,
    analytics,
    approvals,
    assets,
    channel_accounts,
    client_creatives,
    creatives,
    demo_files,
    health,
    jobs,
    linkedin_accounts,
    me,
    members,
    policies,
    policy_admin,
    policy_alerts,
    policy_uploads,
    provider_callbacks,
    publication_batches,
    publications,
    recruitment_results,
    social_access,
    studies,
    threads,
    tiktok_accounts,
    usage,
    workflows,
    x_accounts,
    youtube,
)
from app.auth.tokens import JwksClient, LocalJwks, SigningKeyProvider
from app.core.config import get_settings
from app.core.logging import configure_logging
from app.core.request_context import REQUEST_ID_HEADER, RequestContextMiddleware
from app.core.tracing import (
    API_SERVICE_NAME,
    configure_tracing,
    instrument_app,
    instrument_engine,
)
from app.db.session import create_engine, create_sessionmaker
from app.services.channel_accounts import meta_config
from app.services.demo_stubs import DemoStubs
from app.services.linkedin_accounts import linkedin_config
from app.services.linkedin_api import HttpLinkedInApi
from app.services.media import configure_pillow
from app.services.meta_graph import HttpMetaGraph
from app.services.providers.meta_ads_api import build_meta_ads_api
from app.services.providers.pinned_video_models import unpinned_video_models
from app.services.publication_approval import build_approval_guard
from app.services.storage import ObjectStorage
from app.services.threads_accounts import threads_config
from app.services.threads_api import HttpThreadsApi
from app.services.tiktok_accounts import tiktok_config
from app.services.tiktok_api import HttpTikTokApi
from app.services.x_accounts import x_config
from app.services.x_api import HttpXApi
from app.services.youtube_accounts import youtube_config
from app.services.youtube_api import HttpYouTubeApi

API_PREFIX = "/v1/marketing"
API_VERSION = "0.1.0"

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings = get_settings()
    if unknown := unpinned_video_models(settings.enabled_video_models):
        raise ValueError(f"VIDEO_MODELS names models that are not pinned: {', '.join(unknown)}")
    configure_pillow(settings)
    engine = create_engine(settings)
    tracer_provider = app.state.tracer_provider
    if tracer_provider is not None:
        instrument_engine(engine, tracer_provider)
    try:
        async with httpx.AsyncClient(timeout=settings.http_timeout_seconds) as http:
            app.state.sessionmaker = create_sessionmaker(engine)
            app.state.demo_stubs = None
            if settings.demo_stubs:
                logger.warning("DEMO_STUBS is on: validation, generation and export are simulated")
                app.state.demo_stubs = DemoStubs(str(settings.demo_public_base_url))
            signing_keys: SigningKeyProvider = JwksClient(
                http, settings.cognito_jwks_url, ttl_seconds=settings.jwks_cache_ttl_seconds
            )
            if settings.dev_jwks_file is not None:
                logger.warning("DEV_JWKS_FILE is set: accepting locally signed dev tokens")
                signing_keys = LocalJwks.from_file(settings.dev_jwks_file)
            app.state.signing_keys = signing_keys
            # Without a bucket the asset endpoint answers 503; nothing else needs storage.
            app.state.storage = ObjectStorage(settings) if settings.aws_s3_bucket else None
            app.state.policy_source_storage = (
                ObjectStorage(settings, bucket=settings.policy_source_bucket)
                if settings.policy_source_bucket
                else None
            )
            # Without every Meta setting, connecting accounts answers 501; listing still works.
            # NRC-12's dispatch guard (None only in a build without it: publications fail closed).
            app.state.approval_guard = build_approval_guard()
            app.state.meta_config = meta_config(settings)
            # NRC-52: None unless ADS_MODE is simulator or live (ad commands answer 501).
            app.state.meta_ads_api = build_meta_ads_api(settings, http)
            app.state.meta_graph = (
                HttpMetaGraph(
                    http,
                    graph_base_url=str(settings.meta_graph_base_url),
                    version=settings.meta_graph_version,
                    app_id=settings.meta_app_id,
                    app_secret=settings.meta_app_secret,
                )
                if settings.meta_app_id and settings.meta_app_secret
                else None
            )
            # Without every Google setting, connecting YouTube answers 501; listing still works.
            app.state.youtube_config = youtube_config(settings)
            app.state.youtube_api = (
                HttpYouTubeApi(
                    http,
                    oauth_base_url=str(settings.google_oauth_base_url),
                    api_base_url=str(settings.youtube_api_base_url),
                    client_id=settings.google_oauth_client_id,
                    client_secret=settings.google_oauth_client_secret,
                    chunk_timeout_seconds=settings.youtube_upload_chunk_timeout_seconds,
                )
                if settings.google_oauth_client_id and settings.google_oauth_client_secret
                else None
            )
            # LinkedIn (NRC-36): the same rule, 501 until every LinkedIn setting is present.
            app.state.linkedin_config = linkedin_config(settings)
            app.state.linkedin_api = (
                HttpLinkedInApi(
                    http,
                    api_base_url=str(settings.linkedin_api_base_url),
                    oauth_base_url=str(settings.linkedin_oauth_base_url),
                    version=settings.linkedin_api_version,
                    client_id=settings.linkedin_client_id,
                    client_secret=settings.linkedin_client_secret,
                )
                if settings.linkedin_client_id and settings.linkedin_client_secret
                else None
            )
            # Same for Threads (NRC-34): its own app id and secret.
            app.state.threads_config = threads_config(settings)
            app.state.threads_api = (
                HttpThreadsApi(
                    http,
                    base_url=str(settings.threads_api_base_url),
                    version=settings.threads_api_version,
                    app_id=settings.threads_app_id,
                    app_secret=settings.threads_app_secret,
                )
                if settings.threads_app_id and settings.threads_app_secret
                else None
            )
            # Same for TikTok (NRC-35): connecting answers 501 until every setting is there.
            app.state.tiktok_config = tiktok_config(settings)
            app.state.tiktok_api = (
                HttpTikTokApi(
                    http,
                    api_base_url=str(settings.tiktok_api_base_url),
                    client_key=settings.tiktok_client_key,
                    client_secret=settings.tiktok_client_secret,
                )
                if settings.tiktok_client_key and settings.tiktok_client_secret
                else None
            )
            # X (NRC-71): 501 until every X setting is present; X then waits for platform access.
            app.state.x_config = x_config(settings)
            app.state.x_api = (
                HttpXApi(
                    http,
                    api_base_url=str(settings.x_api_base_url),
                    client_id=settings.x_client_id,
                    client_secret=settings.x_client_secret,
                )
                if settings.x_client_id and settings.x_client_secret
                else None
            )
            yield
    finally:
        await engine.dispose()
        if tracer_provider is not None:
            # Flushes the last spans to the collector: network I/O, so off the event loop.
            await asyncio.to_thread(tracer_provider.shutdown)


def _operation_id(route: APIRoute) -> str:
    # Function names become the generated TypeScript client's method names.
    return route.name


def create_app() -> FastAPI:
    settings = get_settings()
    configure_logging(settings.log_level)
    # Before the lifespan creates any HTTP client, so httpx and botocore calls are traced.
    tracer_provider = configure_tracing(settings, API_SERVICE_NAME)
    app = FastAPI(
        title="NRC Marketing API",
        version=API_VERSION,
        lifespan=lifespan,
        docs_url="/docs" if settings.enable_docs else None,
        redoc_url=None,
        openapi_url="/openapi.json" if settings.enable_docs else None,
        generate_unique_id_function=_operation_id,
    )
    app.state.tracer_provider = tracer_provider
    register_exception_handlers(app)
    for router in (
        me.router,
        members.router,
        activity.router,
        studies.router,
        creatives.router,
        policies.router,
        workflows.router,
        jobs.router,
        assets.router,
        channel_accounts.router,
        social_access.router,
        linkedin_accounts.router,
        tiktok_accounts.router,
        ad_accounts.router,
        ad_runs.router,
        ad_spend.router,
        approvals.router,
        publications.router,
        publication_batches.router,
        policy_uploads.router,
        policy_admin.router,
        policy_alerts.router,
        threads.router,
        youtube.router,
        x_accounts.router,
        analytics.router,
        client_creatives.router,
        usage.router,
        recruitment_results.router,
    ):
        app.include_router(router, prefix=API_PREFIX, responses=COMMON_ERROR_RESPONSES)
    # Public, signed by Meta (NRC-13): under /webhooks like the OAuth callbacks, outside /v1.
    app.include_router(provider_callbacks.router)
    app.include_router(health.router)
    app.include_router(channel_accounts.callback_router)
    app.include_router(threads.callback_router)
    app.include_router(tiktok_accounts.callback_router)
    app.include_router(linkedin_accounts.callback_router)
    app.include_router(youtube.callback_router)
    app.include_router(x_accounts.callback_router)
    app.include_router(demo_files.router)

    # The last middleware added runs first: CORS stays outermost so error responses carry it.
    app.add_middleware(RequestBodyLimitMiddleware, max_body_size=settings.max_request_body_bytes)
    app.add_middleware(RequestContextMiddleware)
    if settings.cors_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=list(settings.cors_origins),
            allow_methods=["GET", "POST", "PATCH", "PUT", "DELETE"],
            allow_headers=[
                "Authorization",
                "Content-Type",
                "Idempotency-Key",
                "If-Match",
                "X-Tenant-Id",
                REQUEST_ID_HEADER,
            ],
            expose_headers=["ETag", "Location", "Idempotent-Replayed", REQUEST_ID_HEADER],
        )
    if tracer_provider is not None:
        instrument_app(app, tracer_provider)
    return app
