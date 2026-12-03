# Application factory. Run with: uvicorn app.main:create_app --factory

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
    assets,
    channel_accounts,
    creatives,
    demo_files,
    health,
    jobs,
    me,
    policies,
    policy_admin,
    policy_uploads,
    social_access,
    workflows,
    youtube,
)
from app.auth.tokens import JwksClient, LocalJwks, SigningKeyProvider
from app.core.config import get_settings
from app.core.logging import configure_logging
from app.core.request_context import REQUEST_ID_HEADER, RequestContextMiddleware
from app.db.session import create_engine, create_sessionmaker
from app.services.channel_accounts import meta_config
from app.services.demo_stubs import DemoStubs
from app.services.media import configure_pillow
from app.services.meta_graph import HttpMetaGraph
from app.services.storage import ObjectStorage
from app.services.youtube_accounts import youtube_config
from app.services.youtube_api import HttpYouTubeApi

API_PREFIX = "/v1/marketing"
API_VERSION = "0.1.0"

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings = get_settings()
    configure_pillow(settings)
    engine = create_engine(settings)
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
            app.state.meta_config = meta_config(settings)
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
            yield
    finally:
        await engine.dispose()


def _operation_id(route: APIRoute) -> str:
    # Function names become the generated TypeScript client's method names.
    return route.name


def create_app() -> FastAPI:
    settings = get_settings()
    configure_logging(settings.log_level)
    app = FastAPI(
        title="NRC Marketing API",
        version=API_VERSION,
        lifespan=lifespan,
        docs_url="/docs" if settings.enable_docs else None,
        redoc_url=None,
        openapi_url="/openapi.json" if settings.enable_docs else None,
        generate_unique_id_function=_operation_id,
    )
    register_exception_handlers(app)
    for router in (
        me.router,
        creatives.router,
        policies.router,
        workflows.router,
        jobs.router,
        assets.router,
        policy_uploads.router,
        policy_admin.router,
        channel_accounts.router,
        social_access.router,
        youtube.router,
    ):
        app.include_router(router, prefix=API_PREFIX, responses=COMMON_ERROR_RESPONSES)
    app.include_router(health.router)
    app.include_router(channel_accounts.callback_router)
    app.include_router(youtube.callback_router)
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
    return app
