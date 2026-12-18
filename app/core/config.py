# Application settings, loaded from the environment (see .env.example).

import re
from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Final, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    HttpUrl,
    SecretStr,
    UrlConstraints,
    ValidationInfo,
    field_validator,
)
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

from app.core.email_address import normalize_email_address
from app.core.media_types import IMAGE_EXTENSIONS, VIDEO_EXTENSIONS
from app.models.enums import PolicyLanguage

AppEnv = Literal["local", "demo", "staging", "production"]
# NRC-51: how far Meta has granted the ads permissions (see Settings.meta_ads_access).
MetaAdsAccess = Literal["standard", "in_review", "advanced"]
# Environments where simulated data and locally signed tokens are allowed.
NON_PRODUCTION_ENVS: Final[frozenset[str]] = frozenset({"local", "demo"})
# A DNS host name, lower case (ADS_APPLY_HOSTS).
_HOSTNAME: Final = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}", re.ASCII)
_WHOLE_WORD_TERM: Final = re.compile(r"\w(?:.*\w)?", re.DOTALL)
# NRC-52: off (default, nothing is sent), simulator (labelled, never production) or live.
AdsMode = Literal["off", "simulator", "live"]


class AdSitePreset(BaseModel):
    # A study site an ad may target by radius. The label must equal a site name of the study.

    model_config = ConfigDict(extra="forbid", frozen=True)

    label: str = Field(min_length=1, max_length=120)
    latitude: Decimal = Field(ge=-90, le=90, max_digits=9, decimal_places=6)
    longitude: Decimal = Field(ge=-180, le=180, max_digits=10, decimal_places=6)


HttpsUrl = Annotated[HttpUrl, UrlConstraints(max_length=2048, allowed_schemes=["https"])]
MAX_POLICY_REVIEW_LINKS: Final = 10


class PolicyReviewLinkSetting(BaseModel):
    # A page of Meta's rules the weekly review reminder points people to (NRC-70).

    model_config = ConfigDict(extra="forbid", frozen=True)

    label: str = Field(min_length=1, max_length=120)
    url: HttpsUrl


# lease_outbox_events() clamps its lease to the same range in SQL; keep the two in sync.
LEASE_MIN_SECONDS = 5
LEASE_MAX_SECONDS = 600
# The types app.services.media can decode (app.core.media_types).
SUPPORTED_UPLOAD_IMAGE_TYPES: Final[frozenset[str]] = frozenset(IMAGE_EXTENSIONS)
SUPPORTED_UPLOAD_VIDEO_TYPES: Final[frozenset[str]] = frozenset(VIDEO_EXTENSIONS)
# A folder prefix in S3 (1 to 200 characters): safe-character segments, each followed by "/".
_S3_FOLDER_PREFIX: Final = re.compile(r"(?=.{1,200}\Z)[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)*/")
# YouTube's resumable upload takes chunks in multiples of 256 KiB (all but the last).
YOUTUBE_CHUNK_UNIT: Final = 262_144


_SIMULATOR_SWITCHES: Final = frozenset(
    {
        "malware_scan_mode",
        "publishing_mode",
        "ads_mode",
        "validation_model_mode",
        "image_validation_mode",
        "video_validation_mode",
    }
)


def refuse_outside_development(switch: str, info: ValidationInfo) -> None:
    # A field check, not a model_validator: pydantic echoes a model validator's whole input in its
    # error, which would print HIGGSFIELD_API_KEY at start-up. APP_ENV is declared before every
    # switch, so it is already validated (and absent from info.data if it failed).
    app_env = info.data.get("app_env")
    if app_env is not None and app_env not in NON_PRODUCTION_ENVS:
        raise ValueError(
            f"{switch} cannot be used when APP_ENV={app_env!r}; "
            "set APP_ENV=local (or demo) for development"
        )


class EmbeddingSettings(BaseSettings):
    # What policy embeddings need, on its own so owner scripts (seed, index build) can load it
    # without the API's settings (Cognito, DATABASE_URL). Settings inherits every field here.

    # .env.local (git-ignored, local only) overrides .env; it holds provider keys such as
    # HIGGSFIELD_API_KEY.
    model_config = SettingsConfigDict(
        env_file=(".env", ".env.local"), env_file_encoding="utf-8", extra="ignore", frozen=True
    )

    # Defaults to the strictest value: a deployment that forgets it gets no dev shortcuts.
    app_env: AppEnv = "production"
    aws_region: str = "us-east-1"
    # Policy embeddings (NRC-5). "off" builds and uses no vectors (retrieval is lexical only), so
    # staging and production start unchanged until Bedrock access exists. "live" never falls back
    # to the simulator and refuses to start without BEDROCK_EMBEDDING_MODEL_ID. The simulator's
    # vectors carry no meaning: local and demo only.
    embedding_mode: Literal["off", "simulator", "live"] = "off"
    # One of the pinned models in app.services.providers.bedrock_embeddings.PINNED_MODELS.
    bedrock_embedding_model_id: str | None = None
    # Bedrock client: connect and read timeout per request, and botocore's retries after the
    # first attempt (standard mode). The region is AWS_REGION; access comes from the IAM role.
    bedrock_timeout_seconds: float = Field(default=10, gt=0, le=60)
    bedrock_max_retries: int = Field(default=3, ge=0, le=10)

    @field_validator("embedding_mode")
    @classmethod
    def _simulated_embeddings_only_outside_production(cls, value: str, info: ValidationInfo) -> str:
        if value == "simulator":
            refuse_outside_development("EMBEDDING_MODE=simulator", info)
        return value


class RetrievalSettings(EmbeddingSettings):
    # What policy retrieval needs (its bounds plus the embedding settings), on its own so the
    # retrieval evaluation script runs without the API's settings. Settings inherits it.

    # Policy retrieval (NRC-5): bounds on the graph walk from the selected rules: hops per rule,
    # and evidence nodes plus exception entries per manifest. Hitting either is recorded in the
    # context manifest (TRAVERSAL_TRUNCATED), never silently dropped.
    policy_retrieval_max_hops: int = Field(default=3, ge=1, le=10)
    policy_retrieval_max_nodes: int = Field(default=200, ge=10, le=2000)
    # Search: matches kept per statement (per search, and after fusing them), and statements
    # searched per request (more are recorded as STATEMENTS_TRUNCATED, not silently dropped).
    policy_retrieval_top_k: int = Field(default=5, ge=1, le=50)
    policy_retrieval_max_statements: int = Field(default=50, ge=1, le=200)
    # Limit on each database statement (Postgres statement_timeout) while building the policy
    # context inside a validation request; a run that hits it is stored as NEEDS_REVIEW (never
    # PASS) with a coverage gap. Per statement, so a build's worst case is a few times this.
    # Must be below DB_TIMEOUT_SECONDS (checked in Settings).
    # At least 1 ms: statement_timeout is in whole milliseconds and 0 would mean no limit.
    policy_context_timeout_seconds: float = Field(default=5, ge=0.001, le=30)


class Settings(RetrievalSettings):
    # Typed configuration. Required values have no default, so a missing one fails at startup.
    # app_env, aws_region, the embedding settings and the retrieval bounds come from
    # RetrievalSettings.

    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    enable_docs: bool = False
    max_request_body_bytes: int = Field(default=1_048_576, ge=1024)

    # OpenTelemetry traces (NRC-26), off unless this is set: the OTLP/HTTP collector's base URL
    # (e.g. http://otel-collector.observability:4318); spans go to <base>/v1/traces. Spans are
    # redacted before export (app.core.tracing).
    otel_exporter_otlp_endpoint: HttpUrl | None = None
    # Share of new traces kept (parent-based: a worker step follows its API request's choice).
    otel_traces_sample_ratio: float = Field(default=1.0, ge=0, le=1)
    # One export call to the collector; exports run on a background thread, never a request.
    otel_export_timeout_seconds: float = Field(default=10, gt=0, le=60)

    database_url: SecretStr
    db_pool_size: int = Field(default=5, ge=1, le=50)
    db_max_overflow: int = Field(default=5, ge=0, le=50)
    db_timeout_seconds: float = Field(default=10, gt=0, le=60)

    cognito_region: str = Field(pattern=r"^[a-z]{2}(-[a-z]+)+-[0-9]$")
    cognito_user_pool_id: str = Field(pattern=r"^[a-z]{2}(-[a-z]+)+-[0-9]_[A-Za-z0-9]+$")
    cognito_client_ids: Annotated[tuple[str, ...], NoDecode] = Field(min_length=1)
    required_scope: str = Field(min_length=1)
    jwks_cache_ttl_seconds: float = Field(default=3600, gt=0)
    http_timeout_seconds: float = Field(default=5, gt=0, le=30)

    cors_origins: Annotated[tuple[str, ...], NoDecode] = ()

    # Simulated validation, generation, asset and export responses so the frontend can integrate
    # before D2-D5 ship. Local and demo environments only; never in staging or production.
    demo_stubs: bool = False
    # Absolute base URL the frontend reaches this API on, used for placeholder image links.
    demo_public_base_url: HttpUrl = HttpUrl("http://127.0.0.1:8000")
    # Local JWKS file (from `python -m scripts.dev_token init`) used instead of Cognito's keys.
    # Development only, until Cognito exists. Never set in staging or production.
    dev_jwks_file: Path | None = None

    # Image generation (NRC-6, NRC-10). Live mode never falls back to the simulator.
    generation_mode: Literal["simulator", "live"] = "simulator"
    generation_max_active_jobs_per_tenant: int = Field(default=2, ge=1, le=50)
    # Upper bounds on spend limits stop a typo (an extra zero) from lifting the cap entirely.
    generation_daily_credit_ceiling_per_tenant: int = Field(default=20, ge=0, le=1000)
    generation_credits_per_image: int = Field(default=1, ge=1, le=100)
    # A job whose provider estimate is above this fails before anything is submitted. $0.09 is
    # the agreed image budget per generation (17 Nov 2026; images only, video has none yet). One
    # dollar bounds a typo; a still image costing more is a misconfiguration.
    generation_max_cost_usd_per_image: Decimal = Field(default=Decimal("0.09"), ge=0, le=1)
    # Reserved for a token-priced model (price_is_fixed False) whose /estimate answers with a
    # pricing description and no price (Marketing Studio since 7 Dec 2026). The job is priced at
    # this worst case; it is checked against the cap above. Remove when Higgsfield quotes a
    # dollar price again: delete this setting and the fallback in connector._estimate_usd_micros.
    generation_unpriced_reserve_usd_per_image: Decimal = Field(default=Decimal("0.05"), gt=0, le=1)
    # Rollout switch (Firoz, NRC-10): wraps the brief in the model's approved style template
    # (app.services.providers.prompt_templates): one template for a draft without image text, one
    # for a draft with it, every model. Off sends the brief as typed; the chart values of staging
    # and production set it on (Firoz, 16 Dec: every generation gets a style prompt).
    # Read by the API (a draft with image text is admitted only while it is on) and by the worker
    # (what is sent): both must get the same value, from the same chart env, or text jobs are
    # accepted and then fail PROMPT_TEMPLATE_UNAVAILABLE. Remove once Vishnu has the repeat-run
    # results and has decided the default: delete this setting, the gate in
    # connector._template_version and the check in jobs._check_request_fits, and keep the tests
    # of the off path.
    generation_prompt_templates_enabled: bool = False
    # Cap on provider spend across all tenants (reserved estimates plus committed costs), kept per
    # provider in provider_spend. A job that would pass it fails BUDGET_EXHAUSTED before submit.
    # 250 times the default: room to grow, but a typo cannot remove the cap.
    generation_global_budget_usd: Decimal = Field(default=Decimal(40), ge=0, le=10_000)
    # Failed processing attempts per outbox event (a crash, an expired lease, no handler) before
    # the worker gives up. Polls and retryable provider errors don't count: the job deadline
    # bounds those (the agreed retry policy) until the provider accepts the job. After that, the
    # grace window below bounds an unfinished job and output expiry bounds a completed one.
    # Stored on each job when it is accepted, so a change applies to new jobs only.
    generation_max_attempts: int = Field(default=3, ge=1, le=10)
    generation_deadline_seconds: int = Field(default=900, ge=60, le=86_400)
    # How long past its deadline an accepted job may stay queued or in progress at the provider
    # before it is parked as UNKNOWN for review. Does not apply once the provider has completed.
    generation_accepted_grace_seconds: int = Field(default=3600, ge=60, le=86_400)
    # Generations one provider may run at once, across all tenants and workers; a job past the
    # cap waits in the state it was in (QUEUED, RUNNING in retry_wait, or UNKNOWN for a resend).
    # Kept low until the provider's concurrency quota is confirmed (NRC-6, follow-ups Q7, owner
    # Prabhu/Vishnu).
    generation_max_in_flight_per_provider: int = Field(default=4, ge=1, le=100)
    # Circuit breaker per provider in each worker: after this many transient estimate or submit
    # failures in a row, new requests to it pause for the open period.
    provider_circuit_failure_threshold: int = Field(default=5, ge=1, le=100)
    provider_circuit_open_seconds: float = Field(default=60, gt=0, le=3600)
    # How long a cancel request waits for the job's row (another transaction holds it) before it
    # answers a retryable 503 instead of hanging the request. It becomes lock_timeout in whole
    # milliseconds, where 0 means no timeout at all, so the floor is 1 ms.
    job_cancel_lock_timeout_seconds: float = Field(default=2.0, ge=0.001, le=30)
    # The same for an operator replay or settle (POST /jobs/{id}/replay, /settle).
    job_operation_lock_timeout_seconds: float = Field(default=2.0, ge=0.001, le=30)
    worker_poll_interval_seconds: float = Field(default=1.0, gt=0, le=60)
    # Retry and poll backoff per event: doubles from the base up to the max, with jitter.
    worker_backoff_base_seconds: float = Field(default=2.0, gt=0, le=60)
    worker_backoff_max_seconds: float = Field(default=60.0, gt=0, le=3600)
    worker_lease_seconds: int = Field(default=60, ge=LEASE_MIN_SECONDS, le=LEASE_MAX_SECONDS)
    # Events one worker leases and runs, one at a time, before it polls again.
    worker_max_events_per_run: int = Field(default=10, ge=1, le=100)
    # How many events of one job class may hold a live lease at once, across every connector
    # worker (NRC-6). Placeholders until the provider quotas are known (Vishnu; Higgsfield Q7):
    # generation matches GENERATION_MAX_IN_FLIGHT_PER_PROVIDER.
    generation_max_concurrent_events: int = Field(default=4, ge=1, le=100)
    validation_max_concurrent_events: int = Field(default=8, ge=1, le=100)
    publication_max_concurrent_events: int = Field(default=4, ge=1, le=100)
    # Analytics exports (NRC-45) only read the database and write one small file.
    analytics_export_max_concurrent_events: int = Field(default=2, ge=1, le=100)
    # Retry delay for an event whose job has no handler (e.g. a kind deployed before its worker).
    worker_no_handler_retry_seconds: float = Field(default=60, gt=0, le=3600)
    # Failed runs of an event that has no job (analytics exports) before it is given up.
    worker_event_max_attempts: int = Field(default=5, ge=1, le=20)
    # Analytics exports (NRC-45). Files are kept this long after they are built (default 7 days,
    # at most 30), then the sweep deletes them. A tenant may have this many queued or running.
    analytics_export_retention_seconds: int = Field(default=604_800, ge=3600, le=2_592_000)
    analytics_export_max_active_per_tenant: int = Field(default=3, ge=1, le=20)
    # Download links share the 15-minute S3 cap; exports expired per sweep run.
    analytics_export_url_ttl_seconds: int = Field(default=300, ge=60, le=900)
    analytics_export_sweep_batch_size: int = Field(default=100, ge=1, le=100)
    # Video generation (NRC-10) has its own settings, apart from the image ones above: only
    # GENERATION_GLOBAL_BUDGET_USD is shared, during development, so testing can't exhaust it
    # (Firoz, 9 Dec 2026). Remove that sharing when staging has its own video budget.
    # The default video model, used when a job names none.
    video_model: str | None = None
    # Video models a caller may choose, each pinned in PINNED_VIDEO_MODELS, in this order. Empty
    # means only VIDEO_MODEL (none when that is unset); otherwise it must include VIDEO_MODEL.
    video_models: Annotated[tuple[str, ...], NoDecode] = ()
    # Active jobs and daily credits per tenant, and the credits one clip takes. Recommended values
    # (Firoz, 10 Dec; Vishnu owns the production figures): a clip costs $0.30 to $2.50 against $0.09
    # at most for an image, so it takes 10 credits and a tenant gets 3 clips a day.
    video_max_active_jobs_per_tenant: int = Field(default=1, ge=1, le=20)
    video_daily_credit_ceiling_per_tenant: int = Field(default=30, ge=0, le=1000)
    video_credits_per_clip: int = Field(default=10, ge=1, le=100)
    # Clips one provider may run at once, across tenants and workers (like the image setting). A
    # clip takes minutes and costs up to $2.50, so the default is low until Higgsfield's
    # concurrency quota is confirmed (follow-ups Q7, owner Prabhu).
    video_max_in_flight_per_provider: int = Field(default=2, ge=1, le=100)
    # How long past its deadline an accepted clip may stay queued or in progress at the provider
    # before it is parked as UNKNOWN for review (the image setting's counterpart).
    video_accepted_grace_seconds: int = Field(default=3600, ge=60, le=86_400)
    # A clip is streamed to a temp file (and from it to S3), not held in memory; the worker needs
    # this much temp disk per clip in flight. 100 MiB is the upload limit.
    video_max_output_bytes: int = Field(default=104_857_600, ge=1_048_576, le=524_288_000)
    # Like generation_max_attempts and generation_deadline_seconds, stored on each job when it is
    # accepted. A clip takes minutes to generate, so the deadline is longer than an image's.
    video_max_attempts: int = Field(default=3, ge=1, le=10)
    video_deadline_seconds: int = Field(default=1800, ge=60, le=86_400)
    # Rollout switch (Firoz, NRC-10): wraps a video brief in video-audio-v1 or video-silent-v1
    # (app.services.providers.prompt_templates). Off sends the brief as typed. The API and the
    # worker must get the same value, from the same chart env. Remove once Vishnu has reviewed the
    # wording in the PR: delete this setting and the gate where the video prompt is built, and keep
    # the tests of the off path.
    video_prompt_templates_enabled: bool = False
    # Per-clip cost cap in USD ($2.50, Firoz, 9 Dec 2026). Admission refuses a clip above it
    # (COST_ABOVE_LIMIT) from the catalogue rates, and GET /video-models offers only the lengths
    # that fit. The video job path also checks the live estimate against it before submitting.
    # Ten dollars bounds a typo.
    video_max_cost_usd_per_clip: Decimal = Field(default=Decimal("2.50"), gt=0, le=10)
    higgsfield_base_url: str = "https://api.higgsfield.ai"
    # The default image model, used when a job names none.
    higgsfield_model: str | None = None
    # Models a job may choose, each with approved settings in PINNED_MODELS, in this order. Empty
    # means only HIGGSFIELD_MODEL; otherwise it must include HIGGSFIELD_MODEL, each model once.
    higgsfield_models: Annotated[tuple[str, ...], NoDecode] = ()
    # Sent only to models without pinned settings (the smoke script's estimate probes); a pinned
    # model always sends its own resolution.
    higgsfield_resolution: Literal["720p", "1080p"] = "1080p"
    # "<key-id>:<key-secret>", the Higgsfield SDK's format. Parsed by
    # app.services.providers.higgsfield.higgsfield_credentials.
    higgsfield_api_key: SecretStr | None = None
    # Staging/production: AWS Secrets Manager secret holding the key (e.g. nrc/stg/higgsfield).
    # The worker reads it at startup when HIGGSFIELD_API_KEY is not set.
    higgsfield_secret_id: str | None = None
    higgsfield_output_hosts: Annotated[tuple[str, ...], NoDecode] = ()
    # Downloading one provider output; the worker also caps it at half its lease.
    provider_output_fetch_timeout_seconds: float = Field(default=30, gt=0, le=300)
    # How long a completed output is assumed to stay downloadable when the provider's status
    # gives no expiry, counted from when the worker first saw it completed. Default: 7 days,
    # Higgsfield's documented minimum retention.
    provider_output_retention_fallback_seconds: int = Field(default=604_800, ge=3600, le=1_209_600)
    # Usage page (NRC-42, NRC-62). The provider has no balance API, so the balance is the last
    # figure an administrator recorded from its console less the generations recorded since; below
    # this the page warns that funds are low.
    usage_low_balance_usd: Decimal = Field(default=Decimal(5), ge=0, le=10_000)
    # The provider console's billing page, where an administrator adds funds. Shown as the Top up
    # link; funds are never added from the module. None hides the link.
    usage_recharge_url: HttpUrl | None = None
    # A recorded console figure older than this is shown as stale (NRC-43): the balance and what
    # is available to spend still come from it, but the page must say it may be out of date.
    usage_snapshot_max_age_hours: int = Field(default=24, ge=1, le=24 * 31)
    # Kept back from available-to-spend so a forecast never promises the last dollars (NRC-43).
    # 0 means none: the product owner sets the amount.
    usage_safety_reserve_usd: Decimal = Field(default=Decimal(0), ge=0, le=10_000)
    # Hourly usage reconciliation (NRC-42), `python -m app.workers.usage_reconcile` as a CronJob.
    # Off unless true; live generation mode only (the simulator bills nothing).
    usage_reconcile_enabled: bool = False
    # True only when the Higgsfield key is used by this environment's connector worker alone (no
    # other environment, laptop or tool). The report counts per key, so on a shared key an
    # outside request can stand in for one of ours: then nothing is confirmed, the report is kept
    # as evidence and jobs stay estimated (app.services.usage_reconciliation.match).
    usage_reconcile_dedicated_key: bool = False
    # Hours younger than this are not read yet: the provider's usage report lags.
    usage_reconcile_lag_minutes: int = Field(default=90, ge=0, le=1440)
    # How far back each run reads (the report allows 31 days per call). Hours confirmed earlier
    # are skipped, so a longer window only costs a bigger report.
    usage_reconcile_lookback_hours: int = Field(default=48, ge=2, le=24 * 31)
    # One run's whole report fetch must end within this.
    usage_reconcile_timeout_seconds: float = Field(default=120, ge=1, le=1800)
    # Report pages per run (100 hours a page). A longer report fails the run, never half-reads it.
    usage_reconcile_max_pages: int = Field(default=10, ge=1, le=100)
    # A billed generation still unconfirmed after this many hours opens an UNCONFIRMED_USAGE
    # alert for its tenant. Above the lag, so a normal delay alerts nobody.
    usage_unconfirmed_alert_hours: int = Field(default=6, ge=2, le=24 * 31)
    # Forecasts (NRC-43) price a model from the tenant's generations the usage report confirmed
    # at most this long ago (app.services.forecasts.unit_price), else at its pinned estimate.
    usage_price_max_age_days: int = Field(default=14, ge=1, le=366)
    # Extra attempts a forecast expects per usable image (0.5: one regeneration in two). 0 means
    # none: the product owner sets it.
    usage_regeneration_allowance: Decimal = Field(default=Decimal(0), ge=0, le=10)
    # Items one forecast request may list.
    usage_forecast_max_items: int = Field(default=20, ge=1, le=100)

    # Media storage (NRC-3). The bucket comes only from configuration, never from code. The
    # region (AWS_REGION) is in EmbeddingSettings.
    aws_s3_bucket: str | None = None
    # Local SeaweedFS only; never set on servers, where the IAM role gives access.
    aws_endpoint_url_s3: str | None = None
    s3_force_path_style: bool = False
    aws_profile: str | None = None
    # S3 client: timeouts per request, and botocore's retries after the first attempt (standard
    # mode).
    s3_connect_timeout_seconds: float = Field(default=5, gt=0, le=60)
    s3_read_timeout_seconds: float = Field(default=30, gt=0, le=300)
    s3_max_retries: int = Field(default=3, ge=0, le=10)
    # The whole image is held in memory while it is checked and stored: 50 MiB at most.
    max_generated_image_bytes: int = Field(default=10_485_760, ge=1024, le=52_428_800)
    # Decoding allocates about 4 bytes per pixel, so 100 megapixels bounds it near 400 MB.
    max_image_pixels: int = Field(default=25_000_000, ge=1, le=100_000_000)
    # The S3 standard caps presigned links at 15 minutes.
    asset_url_ttl_seconds: int = Field(default=900, ge=60, le=900)

    # Meta (Facebook Pages and Instagram professional accounts, NRC-13). Connecting accounts
    # answers 501 until the app id, secret, callback URL, web URL and token key are all set.
    meta_app_id: str | None = Field(default=None, pattern=r"^[0-9]{5,32}$")
    meta_app_secret: SecretStr | None = None
    # Pinned Graph API version; bump it only after checking Meta's changelog.
    meta_graph_version: str = Field(default="v26.0", pattern=r"^v[0-9]{2}\.[0-9]$")
    meta_graph_base_url: HttpUrl = HttpUrl("https://graph.facebook.com")
    meta_login_base_url: HttpUrl = HttpUrl("https://www.facebook.com")
    # Where Meta sends the browser back: this API's /webhooks/meta/oauth/callback, as registered
    # in the Meta app's "Valid OAuth Redirect URIs". https only outside local.
    meta_oauth_redirect_uri: HttpUrl | None = None
    # development: only people with a role on the Meta app can connect and publish (TEST_ONLY).
    # in_review: permissions are submitted for App Review, publishing stays blocked.
    # live: Advanced Access granted.
    meta_app_mode: Literal["development", "in_review", "live"] = "development"
    meta_connect_ttl_seconds: int = Field(default=600, ge=60, le=1800)
    # This API's public base URL as Meta reaches it, with any API Gateway stage path. The data
    # deletion callbacks (NRC-13) answer with a status URL built from it and answer 501 while it
    # is unset. Deauthorize needs only the app secret.
    public_api_base_url: HttpUrl | None = None
    # Post insights permissions (NRC-45): when on, the organic login also asks for read_insights
    # and instagram_manage_insights. Optional: an account connects without them, and the post
    # insights job records PERMISSION_MISSING. Turn on only once the Meta app has them.
    meta_insights_scopes_enabled: bool = False
    # Ads permissions (NRC-51). standard: people with a role on the Meta app can use their own
    # ad accounts, which is all NRC's own ad account needs. in_review: Advanced Access for
    # ads_read/ads_management is submitted (ad accounts show PENDING_APP_REVIEW). advanced:
    # granted. META_APP_MODE=development still makes every ad account TEST_ONLY.
    meta_ads_access: MetaAdsAccess = "standard"
    # Ad spend sync (NRC-54). Off unless set: the scheduled job (python -m app.workers.ad_spend)
    # then exits without calling Meta, and asking for a sync (POST .../ad-spend/sync) answers 501.
    ad_spend_sync_enabled: bool = False
    # Manual recruitment results import (NRC-54). Off unless set: NRC Connect's recruitment module
    # is the system of record and writes the totals itself. While off, the import endpoints
    # answer 501 RECRUITMENT_IMPORT_DISABLED; reading the totals is not affected.
    recruitment_import_enabled: bool = False
    # A set's ad account is synced again this long after its last successful sync.
    ad_spend_sync_interval_seconds: int = Field(default=3600, ge=300, le=86_400)
    # Days read again on every sync (Meta revises recent days as attribution settles), and days
    # read on the first sync of an ad account.
    ad_spend_sync_lookback_days: int = Field(default=28, ge=1, le=90)
    ad_spend_sync_backfill_days: int = Field(default=90, ge=1, le=1095)
    # Ad accounts one scheduled run syncs, one after another.
    ad_spend_sync_batch_size: int = Field(default=50, ge=1, le=500)
    # A sync stops (THROTTLED) when Meta's usage headers report this share of a limit used.
    ad_spend_usage_ceiling_pct: int = Field(default=75, ge=10, le=100)
    # Backoff after a failed sync: doubles from the base up to the max, with jitter.
    ad_spend_retry_base_seconds: int = Field(default=300, ge=30, le=3600)
    ad_spend_retry_max_seconds: int = Field(default=21_600, ge=60, le=86_400)
    # Figures older than this are flagged stale in the API.
    ad_spend_stale_after_seconds: int = Field(default=10_800, ge=600, le=604_800)
    # The least time between two syncs an admin asks for, per set (each costs Meta rate limit).
    ad_spend_manual_min_interval_seconds: int = Field(default=300, ge=0, le=86_400)
    # On SIGTERM the job lets the running sync finish this long, then cancels it (the cancelled
    # sync frees its set). Keep it well under the pod's terminationGracePeriodSeconds.
    ad_spend_stop_grace_seconds: float = Field(default=20, ge=0, le=300)
    # Pacing alert: spend at least this many percent above the prorated budget.
    ad_pacing_tolerance_pct: int = Field(default=20, ge=0, le=500)
    # Post insights (NRC-45): engagement of published Facebook Page posts and Instagram media.
    # Off unless set: the scheduled job (python -m app.workers.post_insights) then exits at once.
    post_insights_enabled: bool = False
    # Posts published within this many days are collected; older ones keep their last figures.
    post_insights_backfill_days: int = Field(default=28, ge=1, le=90)
    # A post is collected again this long after its last collection (Meta refreshes most post
    # metrics about once a day).
    post_insights_interval_seconds: int = Field(default=21_600, ge=900, le=86_400)
    # Posts one scheduled run collects, one after another.
    post_insights_batch_size: int = Field(default=200, ge=1, le=1000)
    # Graph calls one run may make for one connected account; the rest wait for the next run.
    post_insights_account_call_budget: int = Field(default=60, ge=1, le=1000)
    # Backoff after a failed collection: doubles from the base up to the max.
    post_insights_retry_base_seconds: int = Field(default=900, ge=60, le=86_400)
    post_insights_retry_max_seconds: int = Field(default=86_400, ge=60, le=604_800)
    # The web app's address; after the callback the browser lands on its accounts page.
    web_app_url: HttpUrl | None = None
    # Alert emails (NRC-100), sent by the connector worker through Amazon SES with its IAM role.
    # The sender must be a verified SES identity; the API never needs it. Declared in this order
    # because each check reads the fields above it from info.data.
    alert_email_from_address: str | None = None
    # Total time for one SES call (one attempt; the event's backoff owns retries). Live mode needs
    # it below WORKER_LEASE_SECONDS: the call has no lease renewal inside it.
    alert_email_timeout_seconds: float = Field(default=10, gt=0, le=60)
    # Alert emails are small and SES's send rate is per account: one at a time by default.
    alert_email_max_concurrent_events: int = Field(default=1, ge=1, le=100)
    # "off" sends nothing (the worker drops the event with a log line); "live" calls SES, never
    # falls back, and needs ALERT_EMAIL_FROM_ADDRESS and WEB_APP_URL (the emails link to it).
    alert_email_mode: Literal["off", "live"] = Field(default="off", validate_default=True)
    # 32-byte AES key, base64, prefixed with a key id: "<key-id>:<base64>". Encrypts provider
    # tokens at rest. Staging and production read it from Secrets Manager into the env.
    token_encryption_key: SecretStr | None = None

    # LinkedIn organization Pages and member profiles (NRC-36). Connecting answers 501 until the
    # client id, secret, callback URL, web URL and token key are all set.
    linkedin_client_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9]{6,64}$")
    linkedin_client_secret: SecretStr | None = None
    # Pinned Marketing API version (Linkedin-Version header, YYYYMM). LinkedIn supports each
    # version for at least a year; bump it only after reading the Marketing changelog.
    linkedin_api_version: str = Field(default="202611", pattern=r"^20[0-9]{2}(0[1-9]|1[0-2])$")
    linkedin_api_base_url: HttpUrl = HttpUrl("https://api.linkedin.com")
    linkedin_oauth_base_url: HttpUrl = HttpUrl("https://www.linkedin.com")
    # This API's /webhooks/linkedin/oauth/callback, exactly as in the LinkedIn app's Auth tab.
    linkedin_oauth_redirect_uri: HttpUrl | None = None
    # development: Community Management Development tier, designated test Pages only.
    # in_review: Standard tier requested, publishing blocked until LinkedIn approves it.
    # standard: Standard tier granted.
    linkedin_app_mode: Literal["development", "in_review", "standard"] = "development"
    # Member (personal profile) posting is off until the approved product includes it and the
    # product owner turns it on; only then are member permissions requested.
    linkedin_member_posting: bool = False
    linkedin_connect_ttl_seconds: int = Field(default=600, ge=60, le=1800)

    # TikTok (NRC-35). Connecting answers 501 until the client key, secret, callback URL, web URL
    # and token key are all set.
    tiktok_client_key: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_-]{4,64}$")
    tiktok_client_secret: SecretStr | None = None
    tiktok_auth_base_url: HttpUrl = HttpUrl("https://www.tiktok.com")
    tiktok_api_base_url: HttpUrl = HttpUrl("https://open.tiktokapis.com")
    # This API's /webhooks/tiktok/oauth/callback, exactly as registered in the TikTok app's Login
    # Kit redirect URIs (https, no query string).
    tiktok_oauth_redirect_uri: HttpUrl | None = None
    # unaudited: TikTok keeps every post private (SELF_ONLY) and only private accounts can post.
    # Switch to audited only after TikTok's Direct Post audit has passed.
    tiktok_app_audit: Literal["unaudited", "audited"] = "unaudited"
    tiktok_connect_ttl_seconds: int = Field(default=600, ge=60, le=1800)
    # HTTPS URL prefixes verified in the TikTok developer portal, comma-separated, each ending
    # in "/". TikTok pulls media only from these; empty means file upload only (no photos).
    tiktok_verified_url_prefixes: Annotated[tuple[str, ...], NoDecode] = ()

    # Publishing to Facebook Pages (NRC-14). See docs/publications.md.
    # off: nothing is sent; a due publication is BLOCKED (PUBLISHING_DISABLED). simulator: a
    # labelled simulated Meta, local and demo only (the demo fallback). live: the Graph API, the
    # operational enablement; the worker refuses it without the approval guard (NRC-12) or the
    # Meta and storage settings.
    publishing_mode: Literal["off", "simulator", "live"] = "off"
    # Global emergency pause: due publications wait (nothing is sent) while it is true. Set it
    # before workers start after a database restore (restore-time pause): an environment value
    # survives the restore, a pause stored in the database may not.
    publishing_paused: bool = False
    # A scheduled time must be at least this far ahead and at most this many days ahead.
    publication_min_lead_seconds: int = Field(default=120, ge=0, le=3600)
    publication_max_schedule_days: int = Field(default=90, ge=1, le=365)
    # A dispatch this late (worker down, restore, long pause) is BLOCKED (SCHEDULE_MISSED) for a
    # person to retry, instead of posting at an unexpected time.
    publication_missed_window_seconds: int = Field(default=3600, ge=60, le=86_400)
    # Posts submitted per channel account in a rolling 24 hours; more wait. Meta allows 30 API
    # reels per Page per 24 hours; the default keeps room for posts made by hand.
    publication_max_per_account_per_day: int = Field(default=25, ge=1, le=1000)
    # Per-account backoff after throttling or a transient refusal: doubles from base to max.
    publication_account_backoff_base_seconds: float = Field(default=60, gt=0, le=3600)
    publication_account_backoff_max_seconds: float = Field(default=3600, gt=0, le=86_400)
    # Submits refused before acceptance (throttling, connect errors) before the attempt FAILS.
    publication_max_submit_tries: int = Field(default=5, ge=1, le=20)
    # Expired leases (worker crashes) per dispatch event before it is given up.
    publication_max_failed_leases: int = Field(default=3, ge=1, le=10)
    # Accepted but unconfirmed (video still processing) this long: UNKNOWN, for review.
    publication_processing_timeout_seconds: int = Field(default=3600, ge=60, le=86_400)
    # How often a paused or over-quota dispatch looks again, and the status poll while
    # PROCESSING.
    publication_pause_recheck_seconds: float = Field(default=30, gt=0, le=3600)
    publication_poll_seconds: float = Field(default=10, gt=0, le=600)
    # Read timeout of a Graph call that creates or uploads (photo, reel steps). Meta fetches the
    # image from the signed URL and processes it before it answers, which can take well over
    # HTTP_TIMEOUT_SECONDS; a timeout there is an unknown outcome, never a resend. Must stay
    # below WORKER_LEASE_SECONDS (checked at worker start).
    publication_submit_timeout_seconds: float = Field(default=45, gt=0, le=600)
    # How often the worker's schedule reconciler repairs lost dispatch events.
    publication_reconcile_interval_seconds: float = Field(default=30, gt=0, le=3600)
    # YouTube (NRC-37). Connecting channels answers 501 until the Google OAuth client id, secret,
    # callback URL, WEB_APP_URL and TOKEN_ENCRYPTION_KEY are all set. See docs/youtube.md.
    google_oauth_client_id: str | None = Field(
        default=None, pattern=r"^[0-9]{6,32}-[a-z0-9]{8,64}\.apps\.googleusercontent\.com$"
    )
    google_oauth_client_secret: SecretStr | None = None
    google_accounts_base_url: HttpUrl = HttpUrl("https://accounts.google.com")
    google_oauth_base_url: HttpUrl = HttpUrl("https://oauth2.googleapis.com")
    youtube_api_base_url: HttpUrl = HttpUrl("https://www.googleapis.com")
    # This API's /webhooks/youtube/oauth/callback, exactly as in the OAuth client's "Authorized
    # redirect URIs".
    youtube_oauth_redirect_uri: HttpUrl | None = None
    # testing: OAuth consent screen in Testing (listed test users only, Google expires refresh
    # tokens after 7 days). unaudited: consent screen verified, YouTube API compliance audit not
    # passed. audited: both done. Uploads stay private-only until audited (our rule).
    youtube_app_mode: Literal["testing", "unaudited", "audited"] = "testing"
    youtube_connect_ttl_seconds: int = Field(default=600, ge=60, le=1800)
    # Resumable upload chunk; YouTube needs a multiple of 256 KiB (checked below). 8 MiB default.
    youtube_upload_chunk_bytes: int = Field(default=8_388_608, ge=262_144, le=268_435_456)
    # Read/write timeout for one chunk PUT (the shared HTTP timeout is too short for 8 MiB).
    youtube_upload_chunk_timeout_seconds: float = Field(default=120, gt=0, le=600)

    # Threads (NRC-34). Its own app id and secret (App Dashboard > Threads use case > Settings),
    # not the Meta ones. Connecting answers 501 until id, secret, callback URL, WEB_APP_URL and
    # TOKEN_ENCRYPTION_KEY are all set.
    threads_app_id: str | None = Field(default=None, pattern=r"^[0-9]{5,32}$")
    threads_app_secret: SecretStr | None = None
    # Pinned API version; graph.threads.com and graph.threads.net serve the same API.
    threads_api_version: str = Field(default="v1.0", pattern=r"^v[0-9]{1,2}\.[0-9]$")
    threads_api_base_url: HttpUrl = HttpUrl("https://graph.threads.com")
    threads_authorize_url: HttpUrl = HttpUrl("https://threads.com/oauth/authorize")
    # This API's /webhooks/threads/oauth/callback, exactly as in the app's redirect URIs.
    threads_oauth_redirect_uri: HttpUrl | None = None
    # development: only Threads testers of the app can connect and publish (TEST_ONLY).
    # in_review: threads_content_publish is in App Review, publishing stays blocked.
    # live: Advanced Access granted.
    threads_app_mode: Literal["development", "in_review", "live"] = "development"
    threads_connect_ttl_seconds: int = Field(default=600, ge=60, le=1800)

    # X (NRC-71). OAuth 2.0 client id and secret of NRC's X app (console.x.com, "Web App"
    # type, a confidential client). Connecting answers 501 until id, secret, callback URL,
    # WEB_APP_URL and TOKEN_ENCRYPTION_KEY are all set. See docs/x-accounts.md.
    x_client_id: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_-]{8,128}$")
    x_client_secret: SecretStr | None = None
    x_api_base_url: HttpUrl = HttpUrl("https://api.x.com")
    x_authorize_url: HttpUrl = HttpUrl("https://x.com/i/oauth2/authorize")
    # This API's /webhooks/x/oauth/callback, exactly as in the X app's callback URLs.
    x_oauth_redirect_uri: HttpUrl | None = None
    # waiting: no X platform access yet, accounts show waiting_for_platform_approval and nothing
    # is published. test_only (staging): only the X accounts in X_TEST_USER_IDS publish. live is
    # not enabled yet and behaves as waiting until NRC's own X app and release evidence exist.
    x_access_mode: Literal["waiting", "test_only", "live"] = "waiting"
    # X user ids (numeric, as X returns them) of the test accounts, comma separated. Only read in
    # test_only; any other account that connects stays waiting.
    x_test_user_ids: Annotated[tuple[str, ...], NoDecode] = ()
    x_connect_ttl_seconds: int = Field(default=600, ge=60, le=1800)

    # Running a published Page post as a Meta ad (NRC-52). See docs/ads.md.
    # off: creating and changing ads answers 501 and nothing is sent. simulator: a labelled fake
    # Marketing API in memory (local, demo and staging; never production). live: the Marketing
    # API on the social set's bound ad account.
    ads_mode: AdsMode = "off"
    # Site presets by key (JSON object): {"doral": {"label": "...", "latitude": .., "longitude":
    # ..}}. Empty means no ad can be targeted. A preset's label must equal a site name in the
    # study's facts, or the preset is refused for that study (NRC-53).
    ads_site_presets: dict[str, AdSitePreset] = Field(default_factory=dict)
    # Audience bounds (NRC-53). Ages: Meta's range is 13..65 (65 means 65+); NRC allows adults
    # only. Radius: Meta takes 0.63..50 miles, whole miles here. The database checks `ages` (18..65)
    # and `radius` (1..50) on ad_runs, so a setting cannot go outside them.
    ads_audience_min_age: int = Field(default=18, ge=18, le=65)
    ads_audience_max_age: int = Field(default=65, ge=18, le=65)
    ads_audience_min_radius_miles: int = Field(default=1, ge=1, le=50)
    ads_audience_max_radius_miles: int = Field(default=50, ge=1, le=50)
    # Interest targeting is closed: no interest is accepted until Vishnu supplies the deny list.
    # When opened, a request interest matching one of the deny terms (whole words, lower case,
    # comma separated) is still refused.
    ads_interests_allowed: bool = False
    ads_interest_deny_terms: Annotated[tuple[str, ...], NoDecode] = ()
    # Hosts an ad's apply link may point to (NRC-63 seam), comma separated, e.g.
    # apply.example.org. Empty: no apply link and no campaign code is accepted.
    ads_apply_hosts: Annotated[tuple[str, ...], NoDecode] = ()
    # Query parameter that carries the campaign code on clicks (Meta url_tags). Agree it with
    # the apply page (NRC-63) before changing.
    ads_campaign_code_param: str = Field(default="nrc_cc", pattern=r"^[a-z][a-z0-9_]{0,31}$")
    # Budget bounds in the ad account currency's basic unit (cents for USD), and run length.
    ads_min_daily_budget: int = Field(default=500, ge=100, le=1_000_000)
    ads_max_daily_budget: int = Field(default=50_000, ge=100, le=10_000_000)
    ads_max_lifetime_budget: int = Field(default=500_000, ge=100, le=100_000_000)
    ads_max_run_days: int = Field(default=92, ge=2, le=366)
    # A Meta call recorded as in flight this recently may still be running: reconciling waits.
    ads_in_flight_grace_seconds: int = Field(default=120, ge=10, le=3600)
    # How often the connector worker pauses ads of studies that stopped recruiting, and ads
    # still running in a tenant that pressed the emergency stop.
    ads_sweep_interval_seconds: float = Field(default=300, gt=0, le=86_400)

    # Meta's rule pages the weekly "review Meta's ad rules" reminder links to (JSON list of
    # {"label", "url"}), and how many days pass before a login that dismissed it is asked again
    # (NRC-70).
    meta_policy_review_links: tuple[PolicyReviewLinkSetting, ...] = Field(
        default=(
            PolicyReviewLinkSetting(
                label="Meta's advertising standards",
                url=HttpUrl("https://transparency.meta.com/policies/ad-standards/"),
            ),
            PolicyReviewLinkSetting(
                label="Meta's community standards",
                url=HttpUrl("https://transparency.meta.com/policies/community-standards/"),
            ),
        ),
        min_length=1,
        max_length=MAX_POLICY_REVIEW_LINKS,
    )
    policy_review_reminder_interval_days: int = Field(default=7, ge=1, le=90)

    # Text judge for policy validation (NRC-7). "off" uses no model judge, "simulator" returns
    # labelled SIMULATED answers (local and demo only), "live" calls Amazon Bedrock and never
    # falls back to the simulator. The Bedrock region is AWS_REGION and the client retries are
    # BEDROCK_MAX_RETRIES.
    validation_model_mode: Literal["off", "simulator", "live"] = "off"
    # One of app.services.providers.text_judge.SUPPORTED_BEDROCK_JUDGE_MODEL_IDS.
    bedrock_validation_model_id: str | None = None
    # A second model for the text judge, tried only when the first is retired, refused (access
    # denied, bad request) or keeps giving answers that fail verification; throttling and timeouts
    # are retried on the first model. Must differ from it. Its id is part of the reuse key.
    bedrock_validation_fallback_model_id: str | None = None
    # The rewrite-suggestion step's own model (NRC-7); unset uses the text judge's, so one model
    # change doesn't have to move every step. Same fallback rule.
    bedrock_suggestion_model_id: str | None = None
    bedrock_suggestion_fallback_model_id: str | None = None
    # Image validation (NRC-8): Amazon Textract reads the text, the text judge checks it, and this
    # vision model judges the imagery rules. "off" answers 501; "simulator" (labelled SIMULATED
    # OCR and judge, local and demo only) and "live" queue a job the connector worker runs. Live
    # needs VALIDATION_MODEL_MODE=live and AWS_S3_BUCKET.
    image_validation_mode: Literal["off", "simulator", "live"] = "off"
    bedrock_image_model_id: str | None = None
    bedrock_image_fallback_model_id: str | None = None
    # Amazon Textract call timeout (connect and read, one attempt: the job retries), and the lowest
    # word confidence (0-100) the run accepts without a person looking: a run with a word below it
    # can't pass. A diagnostic, not a compliance claim.
    ocr_timeout_seconds: float = Field(default=30, gt=0, le=120)
    ocr_min_word_confidence: float = Field(default=80, ge=0, le=100)
    # Overall time the worker waits for the stored image to download (an image is up to 20 MB, and
    # the storage client's own read timeout applies per socket read, not to the whole download). A
    # slower read is retried by the job; in live mode it must be below WORKER_LEASE_SECONDS.
    image_read_timeout_seconds: float = Field(default=20, gt=0, le=120)
    # Image validations queued or running at once per tenant (separate from the text limit: each
    # one costs an OCR page and two model calls).
    image_validation_max_active_jobs_per_tenant: int = Field(default=5, ge=1, le=50)
    # Image validations a tenant may queue in 24 hours (reused results don't count): each pays for
    # an OCR page and up to two model calls, and the active-jobs cap only bounds concurrency.
    # The default is a placeholder until the product owner sets the real figure.
    image_validation_max_jobs_per_tenant_per_day: int = Field(default=200, ge=1, le=100000)
    # Video validation (NRC-9): "off" answers 501; "simulator" (labelled SIMULATED, local and demo
    # only) and "live" (Amazon Transcribe, Textract and a Bedrock video model, never falling back
    # to the simulator) admit the request and queue a job. Live needs AWS_S3_BUCKET,
    # VALIDATION_MODEL_MODE=live and BEDROCK_VIDEO_MODEL_ID (app.services.providers.video).
    video_validation_mode: Literal["off", "simulator", "live"] = "off"
    # One of app.services.providers.video.SUPPORTED_BEDROCK_VIDEO_MODEL_IDS.
    bedrock_video_model_id: str | None = None
    # Where Amazon Transcribe writes its result JSON, in AWS_S3_BUCKET. Ends with "/".
    video_transcript_s3_prefix: str = "video-transcripts/"
    # How long one transcription may take, polling included. A job still running at the deadline
    # fails retryably, and the retry finds the same Transcribe job by its name.
    video_transcribe_timeout_seconds: int = Field(default=240, ge=30, le=1800)
    # The language floor (Vishnu, 10 Dec): Transcribe is offered only English and Spanish, so
    # speech in another language can come back as English words. The speech counts as clearly in a
    # supported language only when it has at least this many words, their mean confidence is at
    # least the second value, and no more than the fourth share of them is below the third. Else a
    # second Transcribe job with no language restriction names the languages, and the run says
    # UNABLE_TO_ASSESS when that job names an unsupported one or fails. The defaults are strict on
    # purpose: they are a first guess until measured on the staging clips (unsupported, mixed,
    # silent and accented speech). Owner Firoz; each one decides a result, so each is in the
    # video reuse key and the transcript checkpoint's tool version.
    video_language_min_words: int = Field(default=5, ge=1, le=1000)
    video_language_min_mean_confidence: float = Field(default=0.90, gt=0, le=1)
    video_language_low_word_confidence: float = Field(default=0.50, gt=0, le=1)
    video_language_max_low_word_share: float = Field(default=0.0, ge=0, lt=1)
    # Connect and read timeout per video model call (one attempt: the job retries), and the cap on
    # the answer's tokens. The job renews its lease before the call, so in live mode the timeout
    # must be below WORKER_LEASE_SECONDS (default 60) or the worker refuses to start; 45 fits.
    video_model_timeout_seconds: float = Field(default=45, gt=0, le=300)
    video_model_max_output_tokens: int = Field(default=4000, ge=256, le=8000)
    # Go-live cost cap (Prabhu's cost check, 10 Dec 2026): a video whose estimated cost per video
    # minute (model, Textract on every sampled frame, Transcribe) is above this fails the job
    # before any paid call, with VIDEO_COST_ABOVE_LIMIT and no retry. A clip under a minute is
    # priced as a whole minute. Production sets it in values-production.
    video_max_cost_usd_per_minute: Decimal = Field(default=Decimal("0.50"), gt=0, le=100)
    # Prices the estimate uses for the two services whose adapters report no cost (the model's own
    # price is in providers.pegasus.PEGASUS_PRICES). On-demand, us-east-1, from the AWS price list
    # read on 2 Dec 2026 (scripts/data/video_eval_prices.json); Transcribe bills at least 15 s.
    # Re-check before relying on them for a budget.
    video_textract_usd_per_page: Decimal = Field(default=Decimal("0.0015"), ge=0, le=1)
    video_transcribe_usd_per_second: Decimal = Field(default=Decimal("0.0001"), ge=0, le=1)
    # Video validations queued or running at once per tenant (separate from the image limit: a
    # video runs ffmpeg, transcription and several model calls, so it is far heavier).
    # The default is a pilot placeholder until the product owner (Vishnu) sets the real quota.
    video_validation_max_active_jobs_per_tenant: int = Field(default=2, ge=1, le=20)
    # Video validations a tenant may queue in 24 hours: each pays for transcription and model
    # calls, and the active-jobs cap only bounds concurrency. Also a pilot placeholder until
    # Vishnu sets the real per-tenant quota.
    video_validation_max_jobs_per_tenant_per_day: int = Field(default=20, ge=1, le=10000)
    # Connect and read timeout per judge call (one attempt: BEDROCK_MAX_RETRIES doesn't apply,
    # the job retries), and the cap on the answer's tokens.
    validation_model_timeout_seconds: float = Field(default=30, gt=0, le=120)
    validation_model_max_output_tokens: int = Field(default=2000, ge=256, le=8000)
    # Judge calls per validation when the answer fails verification (provider errors are retried
    # by the job, not here).
    validation_model_max_attempts: int = Field(default=2, ge=1, le=3)
    # "Check IRB" (NRC-67): one more judge call per checked text, asking for names the IRB lists
    # miss. Needs VALIDATION_MODEL_MODE on; its result only suggests, never changes an outcome.
    # Temporary switch: owner Firoz; off until the labelled cases pass, removed after the go-live
    # review of NRC-67. To undo: delete this setting, the "irb_model" part of reuse_key, the
    # branch in the validation and image jobs and its tests (the off-path tests stay until then).
    irb_model_check: bool = False
    # A validation job's tries after throttling or timeouts, and how long it may take in all;
    # after either, the run is stored as needing review (never PASS).
    validation_job_max_attempts: int = Field(default=5, ge=1, le=20)
    validation_job_deadline_seconds: int = Field(default=600, ge=60, le=86_400)
    # Brief and caption validations queued or running at once per tenant; each may call the model.
    validation_max_active_jobs_per_tenant: int = Field(default=20, ge=1, le=200)
    # Spend caps on policy validation (Prabhu's go-live figures, 10 Dec 2026). A model or OCR
    # call whose worst-case estimate is above the per-check cap is never made (the run needs
    # review, VALIDATION_COST_LIMIT). Upper bounds stop a typo (an extra zero) lifting a cap.
    validation_max_cost_usd_per_check: Decimal = Field(default=Decimal("0.05"), ge=0, le=1)
    # Recorded validation spend per tenant in the last 24 hours (the generation credit window)
    # plus the new jobs' worst case; past it a request gets 429 VALIDATION_DAILY_BUDGET_REACHED.
    validation_daily_budget_usd_per_tenant: Decimal = Field(default=Decimal(15), ge=0, le=1000)
    # Video validation cap per minute of video. Validated only: nothing enforces it until video
    # validation (Firoz's #57) is merged and wired to it.
    video_validation_max_cost_usd_per_minute: Decimal = Field(default=Decimal("0.50"), ge=0, le=10)
    # Client uploads (NRC-3). Final limits come from the product owner; these are the defaults.
    # Presigned upload URLs share the 15-minute S3 cap above.
    upload_url_ttl_seconds: int = Field(default=600, ge=60, le=900)
    # The worker holds the whole file in memory while inspecting it: 50 MiB at most.
    upload_image_max_bytes: int = Field(default=20_971_520, ge=1024, le=52_428_800)
    # Accepted MIME types, comma-separated in the environment.
    upload_image_types: Annotated[tuple[str, ...], NoDecode] = ("image/png", "image/jpeg")
    # Client videos. The file goes to a temp file on the worker (never into memory), so the
    # ceiling is disk, not RAM. The defaults are the pilot limits Vishnu agreed on 2 Dec 2026 for
    # the first NRC-9 demo and staging candidate: configurable, not a production decision.
    # Temporary (owner Firoz): when NRC confirms the production limits, set the defaults to them
    # and drop "pilot" from this comment, .env.example and contracts/examples/uploads.md; the
    # boundary tests in tests/test_video_probe.py then move to the new numbers.
    upload_video_max_bytes: int = Field(default=104_857_600, ge=1024, le=524_288_000)
    upload_video_types: Annotated[tuple[str, ...], NoDecode] = ("video/mp4",)
    # Longest accepted clip, and the guards against files that are small but expand into a
    # lot of work: picture size, frames per second and frames in total. The picture size is
    # checked as it is displayed (rotation applied): the long edge up to 1920 and the short edge
    # up to 1080 accept landscape 1920x1080 and portrait 1080x1920 alike.
    upload_video_max_seconds: int = Field(default=90, ge=1, le=600)
    upload_video_max_long_edge: int = Field(default=1920, ge=1, le=7680)
    upload_video_max_short_edge: int = Field(default=1080, ge=1, le=4320)
    upload_video_max_fps: int = Field(default=60, ge=1, le=120)
    upload_video_max_frames: int = Field(default=5_400, ge=1, le=100_000)
    # The probe runs in a child process that is killed when this runs out.
    video_inspect_timeout_seconds: int = Field(default=30, ge=5, le=300)
    # The probe tool the worker runs (ffprobe). A path or a name on PATH.
    video_probe_binary: str = Field(default="ffprobe", min_length=1, max_length=255)
    # After the headers pass, the whole clip is decoded once (ffmpeg, to nowhere) so damaged
    # picture or sound data is refused here and not in a later step. A clip within the limits
    # above is at most 5,400 frames, so this bounds a normal run; killed at the timeout.
    video_decode_binary: str = Field(default="ffmpeg", min_length=1, max_length=255)
    video_decode_timeout_seconds: int = Field(default=120, ge=10, le=900)
    # Address-space limit for each probe or decode child (POSIX workers; ignored on Windows,
    # where local development runs). The pod's own limit stays the outer bound.
    video_tool_memory_bytes: int = Field(default=2_147_483_648, ge=268_435_456, le=17_179_869_184)
    # Video validation (NRC-9) reads the on-screen text of one frame every this many milliseconds.
    # 1000 means a disclosure shown for 3 s is seen in about 3 samples; a coarser interval makes
    # the disclosure-duration check say it cannot tell (never PASS). Every setting here that
    # decides a result belongs in the video job's reuse key.
    video_keyframe_interval_ms: int = Field(default=1000, ge=250, le=10_000)
    # Most frames sampled from one clip. OCR costs one page per frame, so this caps a clip's OCR
    # spend; a clip longer than count x interval is sampled only up to there, and the sampling
    # reports that it was cut (the coverage manifest says so).
    video_keyframe_max_count: int = Field(default=120, ge=1, le=600)
    # The disclosure rule's values for video (NRC-9). The defaults are DEMO values for the pilot,
    # not an approved policy: 3 s is the synthetic value of the NRC-9 evaluation and 4.5:1 is the
    # WCAG AA level for normal text. Below them a result is NEEDS_REVIEW, never FAIL, until the
    # approved policy bundle carries the value and VIDEO_RULE_VALUE_SOURCE is set to "approved".
    # Temporary (owner Firoz): drop the demo defaults once the approved bundle carries the values.
    # Every one of these decides a PASS, so each is in the video job's reuse key
    # (validations.reuse_key), with VIDEO_RULE_VALUE_SOURCE.
    video_disclosure_min_visible_ms: int = Field(default=3000, ge=250, le=60_000)
    video_disclosure_min_contrast: float = Field(default=4.5, ge=1.0, le=21.0)
    # Smallest text height as a fraction of the frame height; unset (blank) means not checked.
    video_disclosure_min_height_fraction: float | None = Field(default=None, gt=0, le=1)
    video_rule_value_source: Literal["demo", "approved"] = "demo"
    # Streaming one object to the worker's temp file must finish within this, so a stalled or
    # trickling connection cannot hold the worker (the upload is retried like any outage).
    media_download_timeout_seconds: int = Field(default=300, ge=10, le=3_600)
    # Uploads one tenant may have in progress: waiting in quarantine or inspection, or awaiting
    # their file while the upload URL is still valid. Bounds storage growth until the cleanup job
    # (NRC-3 item 8) exists.
    upload_max_pending_per_tenant: int = Field(default=20, ge=1, le=1000)
    # Defaults to the strict value: a deployment that forgets it gets no simulator. The simulator
    # marks its verdicts as simulated; live reads GuardDuty Malware Protection for S3 verdicts
    # from the object version tags (app.services.scanning.GuardDutyScanner). "simulator" stays for
    # local and demo use.
    malware_scan_mode: Literal["simulator", "live"] = "live"
    # Longest one malware scan may take before the upload waits and is retried
    # (SCAN_UNAVAILABLE). Bounds a scanner that never answers.
    malware_scan_timeout_seconds: int = Field(default=300, ge=10, le=3600)
    # An upload still without a scan tag after this long is logged at WARNING, so a missing
    # GuardDuty setup is not a silent retry loop. It keeps waiting until the retry window ends.
    malware_scan_stale_after_seconds: int = Field(default=900, ge=60, le=86_400)
    # Failed inspection attempts (a crash, an expired lease) before an upload is rejected as
    # INSPECTION_FAILED. Retryable scanner and storage outages are bounded separately.
    media_inspection_max_attempts: int = Field(default=3, ge=1, le=10)
    # How long after completion temporary scanner or storage outages may keep an upload waiting
    # before it is rejected as INSPECTION_FAILED (the uploader can then upload again).
    media_inspection_retry_window_seconds: int = Field(default=86_400, ge=600, le=604_800)

    # Human approvals (NRC-12): days an approval stays valid and whether authors may approve
    # their own creative. false is refused outside local and demo; a real one-person team uses
    # the tenant's one-person mode (NRC-65, scripts/set_one_person_mode.py) instead.
    approval_validity_days: int = Field(default=30, ge=1, le=365)
    approval_require_separation: bool = True

    # Upload cleanup job (NRC-3, app.workers.cleanup). Defaults are the development and staging
    # retention agreed on 25 Nov 2026, not an approved production records policy.
    # dry_run reports what it would delete and changes nothing; delete removes bytes.
    # Temporary (owner Firoz, NRC-3): delete is refused in production until NRC confirms the
    # retention policy and the staging deletion and race tests pass. Then remove
    # _cleanup_dry_run_in_production and test_upload_cleanup_delete_mode_is_refused_in_production.
    upload_cleanup_mode: Literal["dry_run", "delete"] = "dry_run"
    # An unfinished upload expires this long after its latest upload URL expired.
    upload_pending_retention_seconds: int = Field(default=86_400, ge=3_600, le=2_592_000)
    # How long the bytes of an upload rejected for malware are kept (0: as soon as possible).
    upload_malware_retention_seconds: int = Field(default=0, ge=0, le=604_800)
    # How long the bytes of an upload rejected for any other reason are kept.
    upload_rejected_retention_seconds: int = Field(default=604_800, ge=3_600, le=7_776_000)
    # An object with no upload or asset is deleted only once it is at least this old: younger
    # ones may still get their row (a URL lives 15 minutes at most; a job finishes long before).
    stray_object_min_age_seconds: int = Field(default=604_800, ge=86_400, le=7_776_000)
    # Uploads per batch, and keys per delete call (S3 DeleteObjects takes at most 1,000).
    upload_cleanup_batch_size: int = Field(default=100, ge=1, le=1_000)
    # Listing pages (up to 1,000 versions each) one run reads per stray prefix; the next run
    # continues where it stopped.
    upload_cleanup_max_pages: int = Field(default=10, ge=1, le=100)
    # Failed cleanups of one upload before it is logged as an error (it keeps being retried).
    upload_cleanup_max_attempts: int = Field(default=5, ge=1, le=20)

    # Policy source files (NRC-4) go to their own bucket, never the media bucket. Unset: the policy
    # upload endpoints answer 503 and the media worker defers policy uploads (no fallback).
    policy_source_bucket: str | None = None
    # The worker holds the whole file in memory while inspecting it.
    policy_source_max_bytes: int = Field(default=52_428_800, ge=1024, le=104_857_600)
    # Text extraction from policy sources (NRC-4), run by the policy worker. A source over either
    # cap fails with a typed code instead of exhausting memory or the database.
    policy_source_max_pages: int = Field(default=500, ge=1, le=5000)
    policy_extraction_max_clauses: int = Field(default=5000, ge=1, le=100_000)
    # Characters of extracted text, checked as each page arrives. 5,000 clauses of 1,000
    # characters each.
    policy_extraction_max_chars: int = Field(default=5_000_000, ge=1000, le=50_000_000)
    # Reading and extracting one source. It must stay under WORKER_LEASE_SECONDS (the policy worker
    # refuses to start otherwise), so a source is never extracted while another worker holds it.
    policy_extraction_timeout_seconds: float = Field(default=30, ge=1, le=300)
    # Leases that end in a transient failure (storage, timeout) or a crash before a source is
    # marked FAILED. Polling and lease length are the shared WORKER_* settings.
    policy_worker_max_attempts: int = Field(default=3, ge=1, le=10)
    # Bounds on what policy:manage requests can create: bundles still being written (DRAFT or
    # REVIEW) per tenant, and nodes, edges and wordings per bundle. The synthetic bundle has 22
    # nodes and 16 edges.
    policy_max_open_bundles_per_tenant: int = Field(default=10, ge=1, le=100)
    policy_max_items_per_bundle: int = Field(default=2000, ge=10, le=20_000)
    # Languages a policy bundle may contain before it can be approved (NRC-4). Spanish waits for
    # the product decision on languages (Q6).
    policy_supported_languages: Annotated[tuple[PolicyLanguage, ...], NoDecode] = Field(
        default=(PolicyLanguage.EN,), min_length=1
    )

    @field_validator(
        "cognito_client_ids",
        "cors_origins",
        "ads_apply_hosts",
        "ads_interest_deny_terms",
        "higgsfield_output_hosts",
        "higgsfield_models",
        "video_models",
        "upload_image_types",
        "upload_video_types",
        "tiktok_verified_url_prefixes",
        "policy_supported_languages",
        "x_test_user_ids",
        mode="before",
    )
    @classmethod
    def _split_comma_separated(cls, value: object) -> object:
        if isinstance(value, str):
            return tuple(item.strip() for item in value.split(",") if item.strip())
        return value

    @field_validator("higgsfield_models")
    @classmethod
    def _enabled_models_are_consistent(
        cls, value: tuple[str, ...], info: ValidationInfo
    ) -> tuple[str, ...]:
        # A field check, not a model_validator: pydantic echoes a model validator's whole input in
        # its error, which would print HIGGSFIELD_API_KEY at start-up. HIGGSFIELD_MODEL is declared
        # above, so it is already validated (and absent if it failed).
        if not value:
            return value
        if len(set(value)) != len(value):
            raise ValueError("HIGGSFIELD_MODELS lists a model twice")
        if "higgsfield_model" in info.data and info.data["higgsfield_model"] not in value:
            raise ValueError("HIGGSFIELD_MODELS must include HIGGSFIELD_MODEL (the default model)")
        return value

    @field_validator("video_models")
    @classmethod
    def _video_models_are_consistent(
        cls, value: tuple[str, ...], info: ValidationInfo
    ) -> tuple[str, ...]:
        # A field check, not a model_validator (it would echo HIGGSFIELD_API_KEY in its error).
        if len(set(value)) != len(value):
            raise ValueError("VIDEO_MODELS lists a model twice")
        if value and "video_model" in info.data and info.data["video_model"] not in (*value, None):
            raise ValueError("VIDEO_MODELS must include VIDEO_MODEL (the default model)")
        return value

    @field_validator("meta_policy_review_links")
    @classmethod
    def _review_links_are_distinct(
        cls, value: tuple[PolicyReviewLinkSetting, ...]
    ) -> tuple[PolicyReviewLinkSetting, ...]:
        # A field validator, not a model validator, so an error never echoes other settings.
        urls = [str(link.url) for link in value]
        if len(set(urls)) != len(urls):
            raise ValueError("META_POLICY_REVIEW_LINKS lists a URL twice")
        return value

    @field_validator("upload_image_types")
    @classmethod
    def _upload_types_are_decodable(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        types = tuple(item.strip().lower() for item in value)
        if not types:
            raise ValueError("upload_image_types must list at least one MIME type")
        unsupported = sorted(set(types) - SUPPORTED_UPLOAD_IMAGE_TYPES)
        if unsupported:
            raise ValueError(
                f"upload_image_types has unsupported type(s): {', '.join(unsupported)}; "
                f"supported: {', '.join(sorted(SUPPORTED_UPLOAD_IMAGE_TYPES))}"
            )
        return types

    @field_validator("tiktok_verified_url_prefixes")
    @classmethod
    def _tiktok_prefixes_are_https_paths(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        # Ending in "/" stops "https://cdn.example.org" from also matching
        # "https://cdn.example.org.attacker.test/...".
        for prefix in value:
            if not prefix.startswith("https://") or not prefix.endswith("/"):
                raise ValueError(
                    f"tiktok_verified_url_prefixes entry {prefix!r} must start with https:// "
                    "and end with /"
                )
        return value

    @field_validator("upload_video_types")
    @classmethod
    def _upload_video_types_are_inspectable(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        types = tuple(item.strip().lower() for item in value)
        if not types:
            raise ValueError("upload_video_types must list at least one MIME type")
        unsupported = sorted(set(types) - SUPPORTED_UPLOAD_VIDEO_TYPES)
        if unsupported:
            raise ValueError(
                f"upload_video_types has unsupported type(s): {', '.join(unsupported)}; "
                f"supported: {', '.join(sorted(SUPPORTED_UPLOAD_VIDEO_TYPES))}"
            )
        return types

    @field_validator("upload_video_max_short_edge")
    @classmethod
    def _short_edge_is_not_above_the_long_edge(cls, value: int, info: ValidationInfo) -> int:
        # A field validator, not a model validator: pydantic echoes a model validator's whole
        # input in its error, which would put secrets in start-up logs.
        long_edge = info.data.get("upload_video_max_long_edge")
        if long_edge is not None and value > long_edge:
            raise ValueError("upload_video_max_short_edge must not be above the long edge")
        return value

    @field_validator("validation_job_deadline_seconds")
    @classmethod
    def _deadline_leaves_time_after_the_transcript(cls, value: int, info: ValidationInfo) -> int:
        # Video jobs share this deadline. A transcription that takes its whole timeout, then one
        # video model call, must still fit, or the run is stored as "past its deadline" after the
        # transcript and OCR were paid. (A field validator on the later field, as above.)
        transcribe = info.data.get("video_transcribe_timeout_seconds")
        model = info.data.get("video_model_timeout_seconds")
        if info.data.get("video_validation_mode") == "off" or transcribe is None or model is None:
            return value
        # Twice the transcription: the language check can start a second Transcribe job.
        if value < 2 * transcribe + model:
            raise ValueError(
                "validation_job_deadline_seconds must be at least twice "
                "video_transcribe_timeout_seconds plus video_model_timeout_seconds while video "
                "validation is on"
            )
        return value

    @field_validator("policy_source_bucket", mode="before")
    @classmethod
    def _blank_bucket_means_unset(cls, value: object) -> object:
        # `POLICY_SOURCE_BUCKET=` (as in .env.example) means "not configured".
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @field_validator(
        "dev_jwks_file",
        "higgsfield_model",
        "bedrock_video_model_id",
        "video_disclosure_min_height_fraction",
        "video_model",
        "otel_exporter_otlp_endpoint",
        "meta_app_id",
        "meta_app_secret",
        "meta_oauth_redirect_uri",
        "public_api_base_url",
        "web_app_url",
        "alert_email_from_address",
        "token_encryption_key",
        "threads_app_id",
        "threads_app_secret",
        "threads_oauth_redirect_uri",
        "tiktok_client_key",
        "tiktok_client_secret",
        "tiktok_oauth_redirect_uri",
        "linkedin_client_id",
        "linkedin_client_secret",
        "linkedin_oauth_redirect_uri",
        "google_oauth_client_id",
        "google_oauth_client_secret",
        "youtube_oauth_redirect_uri",
        "x_client_id",
        "x_client_secret",
        "x_oauth_redirect_uri",
        mode="before",
    )
    @classmethod
    def _blank_means_unset(cls, value: object) -> object:
        # `DEV_JWKS_FILE=` (as in .env.example) means "use Cognito", not the current directory;
        # `HIGGSFIELD_MODEL=` means no default model, not a model named ""; an empty Meta or
        # Threads or TikTok value means "not configured", not an invalid one;
        # `OTEL_EXPORTER_OTLP_ENDPOINT=` means tracing off.
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @field_validator("alert_email_from_address")
    @classmethod
    def _alert_sender_is_a_plain_address(cls, value: str | None) -> str | None:
        # normalize_email_address never echoes the address; the check runs in every mode so a
        # bad value is found before anyone turns email on.
        return None if value is None else normalize_email_address(value)

    @field_validator("alert_email_mode")
    @classmethod
    def _live_alert_email_has_what_it_needs(cls, value: str, info: ValidationInfo) -> str:
        # A field check on the last alert field, not a model validator (see
        # _context_timeout_below_db_timeout). Only live mode needs these, so a process with email
        # off starts without them. Names the variables, never the values.
        if value != "live":
            return value
        problems = []
        if info.data.get("alert_email_from_address") is None:
            problems.append("ALERT_EMAIL_FROM_ADDRESS is not set")
        if info.data.get("web_app_url") is None:
            problems.append("WEB_APP_URL is not set (the emails link to it)")
        timeout = info.data.get("alert_email_timeout_seconds")
        lease = info.data.get("worker_lease_seconds")
        if timeout is not None and lease is not None and timeout >= lease:
            problems.append("ALERT_EMAIL_TIMEOUT_SECONDS must be below WORKER_LEASE_SECONDS")
        if problems:
            raise ValueError(f"ALERT_EMAIL_MODE=live refused: {'; '.join(problems)}")
        return value

    @field_validator("video_transcript_s3_prefix")
    @classmethod
    def _transcript_prefix_is_a_folder(cls, value: str) -> str:
        # The prefix is joined to a Transcribe job name to make the output key, so it must be a
        # folder: no leading slash, no empty or dot segments, a trailing slash, safe characters.
        if not _S3_FOLDER_PREFIX.fullmatch(value) or any(
            part in {".", ".."} for part in value.split("/")
        ):
            raise ValueError(
                "video_transcript_s3_prefix must be a folder such as 'video-transcripts/': "
                "letters, digits, '.', '_' and '-', separated by '/', ending with '/'"
            )
        return value

    @field_validator("youtube_upload_chunk_bytes")
    @classmethod
    def _chunk_is_a_multiple_of_256_kib(cls, value: int) -> int:
        if value % YOUTUBE_CHUNK_UNIT:
            raise ValueError(
                f"youtube_upload_chunk_bytes must be a multiple of 262144, not {value}"
            )
        return value

    @field_validator("media_inspection_retry_window_seconds")
    @classmethod
    def _scan_stale_threshold_is_inside_the_retry_window(
        cls, value: int, info: ValidationInfo
    ) -> int:
        # A threshold at or past the window would never log before the upload is rejected.
        stale = info.data.get("malware_scan_stale_after_seconds")
        if stale is not None and stale >= value:
            raise ValueError(
                "MALWARE_SCAN_STALE_AFTER_SECONDS must be below "
                f"MEDIA_INSPECTION_RETRY_WINDOW_SECONDS ({stale} >= {value})"
            )
        return value

    @field_validator("db_timeout_seconds")
    @classmethod
    def _context_timeout_below_db_timeout(cls, value: float, info: ValidationInfo) -> float:
        # Postgres's statement_timeout must fire first: asyncpg's own timeout (DB_TIMEOUT_SECONDS)
        # raises outside SQLAlchemy and would fail the request instead of recording NEEDS_REVIEW.
        # A field check, not a model_validator: pydantic echoes a model validator's whole input in
        # its error, which would print HIGGSFIELD_API_KEY at start-up. The context timeout is
        # declared above, so it is already validated (and absent if it failed).
        context_timeout = info.data.get("policy_context_timeout_seconds")
        if context_timeout is not None and context_timeout >= value:
            raise ValueError(
                "POLICY_CONTEXT_TIMEOUT_SECONDS must be below DB_TIMEOUT_SECONDS "
                f"({context_timeout} >= {value})"
            )
        return value

    @field_validator(
        "demo_stubs",
        "dev_jwks_file",
        "malware_scan_mode",
        "publishing_mode",
        "ads_mode",
        "approval_require_separation",
        "validation_model_mode",
        "image_validation_mode",
        "video_validation_mode",
    )
    @classmethod
    def _shortcut_only_outside_production(cls, value: object, info: ValidationInfo) -> object:
        # One check per switch, so several set together are all reported. Their defaults are the
        # safe value, so a default never needs checking. EMBEDDING_MODE=simulator is checked in
        # EmbeddingSettings the same way.
        name = str(info.field_name).upper()
        if info.field_name == "approval_require_separation":
            if not value:
                refuse_outside_development(f"{name}=false", info)
        elif info.field_name == "ads_mode":
            # Staging may simulate ads (Prabhu, 10 Dec, for NRC-65's evidence): nothing reaches Meta
            # and every run is labelled simulated. Production never does.
            if value == "simulator" and info.data.get("app_env") == "production":
                raise ValueError(
                    f"{name}=simulator cannot be used when APP_ENV='production'; "
                    "set APP_ENV=local (or demo) for development"
                )
        elif info.field_name in _SIMULATOR_SWITCHES:
            if value == "simulator":
                refuse_outside_development(f"{name}=simulator", info)
        elif value:
            refuse_outside_development(name, info)
        return value

    @field_validator("x_test_user_ids")
    @classmethod
    def _x_test_users_are_ids(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        for user_id in value:
            if not user_id.isascii() or not user_id.isdigit():
                raise ValueError(f"X_TEST_USER_IDS: {user_id!r} is not an X user id")
        return value

    @field_validator("ads_apply_hosts")
    @classmethod
    def _apply_hosts_are_hostnames(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        hosts = tuple(host.lower() for host in value)
        for host in hosts:
            if not _HOSTNAME.fullmatch(host):
                raise ValueError(f"ADS_APPLY_HOSTS: {host!r} is not a host name")
        return hosts

    # Field checks reading the earlier field from info.data, not model validators: pydantic echoes
    # a model validator's whole input in its error (see _enabled_models_are_consistent).
    @field_validator("ads_audience_max_age")
    @classmethod
    def _audience_ages_in_order(cls, value: int, info: ValidationInfo) -> int:
        if "ads_audience_min_age" in info.data and info.data["ads_audience_min_age"] > value:
            raise ValueError("ADS_AUDIENCE_MIN_AGE must not exceed ADS_AUDIENCE_MAX_AGE")
        return value

    @field_validator("ads_audience_max_radius_miles")
    @classmethod
    def _audience_radii_in_order(cls, value: int, info: ValidationInfo) -> int:
        if (
            "ads_audience_min_radius_miles" in info.data
            and info.data["ads_audience_min_radius_miles"] > value
        ):
            raise ValueError(
                "ADS_AUDIENCE_MIN_RADIUS_MILES must not exceed ADS_AUDIENCE_MAX_RADIUS_MILES"
            )
        return value

    @field_validator("ads_interest_deny_terms")
    @classmethod
    def _interest_deny_terms_are_clean(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        terms = tuple(term.strip().lower() for term in value)
        if any(not term for term in terms):
            raise ValueError("ADS_INTEREST_DENY_TERMS has a blank term")
        if len(set(terms)) != len(terms):
            raise ValueError("ADS_INTEREST_DENY_TERMS lists a term twice")
        # Matched as whole words (\b): a term that starts or ends with a symbol could never match.
        for term in terms:
            if not _WHOLE_WORD_TERM.fullmatch(term):
                raise ValueError(
                    "ADS_INTEREST_DENY_TERMS: each term must start and end with a letter or digit"
                )
        return terms

    @field_validator("ads_max_daily_budget")
    @classmethod
    def _ad_budget_bounds_in_order(cls, value: int, info: ValidationInfo) -> int:
        low = info.data.get("ads_min_daily_budget")
        if low is not None and low > value:
            raise ValueError("ADS_MIN_DAILY_BUDGET must not exceed ADS_MAX_DAILY_BUDGET")
        return value

    @field_validator("upload_cleanup_mode")
    @classmethod
    def _cleanup_dry_run_in_production(cls, value: str, info: ValidationInfo) -> str:
        # Temporary: see upload_cleanup_mode.
        if info.data.get("app_env") == "production" and value == "delete":
            raise ValueError(
                "UPLOAD_CLEANUP_MODE=delete cannot be used when APP_ENV='production' until NRC "
                "confirms the retention policy; leave it unset (dry_run)"
            )
        return value

    # Field validators reading the earlier field, not a model validator: pydantic puts a model
    # validator's whole input (HIGGSFIELD_API_KEY included) in its error.
    @field_validator("usage_reconcile_lookback_hours")
    @classmethod
    def _usage_window_past_the_lag(cls, hours: int, info: ValidationInfo) -> int:
        # The window must reach past the lag by an hour plus its neighbour, or a run reads nothing.
        lag = info.data.get("usage_reconcile_lag_minutes")
        if lag is not None and hours * 60 < lag + 120:
            raise ValueError(
                "USAGE_RECONCILE_LOOKBACK_HOURS must cover USAGE_RECONCILE_LAG_MINUTES plus two "
                "hours"
            )
        return hours

    @field_validator("usage_unconfirmed_alert_hours")
    @classmethod
    def _unconfirmed_alert_past_the_lag(cls, hours: int, info: ValidationInfo) -> int:
        # An alert must not fire before the usage report could have confirmed the generation.
        lag = info.data.get("usage_reconcile_lag_minutes")
        if lag is not None and hours * 60 <= lag + 60:
            raise ValueError(
                "USAGE_UNCONFIRMED_ALERT_HOURS must be over USAGE_RECONCILE_LAG_MINUTES plus an "
                "hour"
            )
        return hours

    @field_validator("ad_spend_retry_max_seconds")
    @classmethod
    def _ad_spend_retry_max_not_below_base(cls, value: int, info: ValidationInfo) -> int:
        base = info.data.get("ad_spend_retry_base_seconds")
        if base is not None and value < base:
            raise ValueError("AD_SPEND_RETRY_MAX_SECONDS must not be below the base")
        return value

    @field_validator("ad_spend_stale_after_seconds")
    @classmethod
    def _ad_spend_stale_not_below_sync_interval(cls, value: int, info: ValidationInfo) -> int:
        interval = info.data.get("ad_spend_sync_interval_seconds")
        if interval is not None and value < interval:
            # Otherwise every set would show stale between two on-time syncs.
            raise ValueError(
                "AD_SPEND_STALE_AFTER_SECONDS must not be below AD_SPEND_SYNC_INTERVAL_SECONDS"
            )
        return value

    @field_validator("post_insights_retry_max_seconds")
    @classmethod
    def _post_insights_retry_max_not_below_base(cls, value: int, info: ValidationInfo) -> int:
        base = info.data.get("post_insights_retry_base_seconds")
        if base is not None and value < base:
            raise ValueError("POST_INSIGHTS_RETRY_MAX_SECONDS must not be below the base")
        return value

    @property
    def enabled_video_models(self) -> tuple[str, ...]:
        # The video models jobs may use, in the configured order (the default is marked, not moved).
        if self.video_models:
            return self.video_models
        return (self.video_model,) if self.video_model else ()

    @property
    def enabled_image_models(self) -> tuple[str, ...]:
        # The models jobs may use, in the configured order (the default is marked, not moved).
        if self.higgsfield_models:
            return self.higgsfield_models
        return (self.higgsfield_model,) if self.higgsfield_model else ()

    @property
    def cognito_issuer(self) -> str:
        return (
            f"https://cognito-idp.{self.cognito_region}.amazonaws.com/{self.cognito_user_pool_id}"
        )

    @property
    def cognito_jwks_url(self) -> str:
        return f"{self.cognito_issuer}/.well-known/jwks.json"


class WorkerDatabaseSettings(BaseSettings):
    # The connector worker's connection, as marketing_worker. Required: the worker refuses to
    # start without it; the API never uses it.

    model_config = SettingsConfigDict(
        env_file=(".env", ".env.local"), env_file_encoding="utf-8", extra="ignore"
    )

    worker_database_url: SecretStr


class OwnerDatabaseSettings(BaseSettings):
    # Database-owner connection for migrations and seeding. The API never uses it.

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    migration_database_url: SecretStr


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    # Return the process-wide settings (frozen, so the cached instance cannot be mutated).
    return Settings()
