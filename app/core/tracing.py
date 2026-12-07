"""OpenTelemetry tracing for the API and the connector worker (NRC-26).

Off unless OTEL_EXPORTER_OTLP_ENDPOINT is set. When on, spans cover FastAPI requests, SQLAlchemy
statements, outbound httpx calls (Higgsfield, provider output downloads, Cognito JWKS) and
botocore calls (S3, Secrets Manager, Bedrock); the outbox carries a W3C traceparent
(app.core.trace_context), so a worker step continues the trace of the request that queued it.

Every span passes through RedactingSpanExporter before it leaves the process. It drops or masks
what must never reach the collector: credentials (Authorization, cookies, tokens, keys),
prompts and captions, query strings (signed URLs carry their signature there), userinfo in URLs,
SQL literals and exception messages. Exception types stay; the full error is in the JSON logs,
which carry the same trace_id.
"""

import re
from collections.abc import Sequence
from typing import Final, override

from fastapi import FastAPI
from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.instrumentation.botocore import BotocoreInstrumentor
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor
from opentelemetry.instrumentation.sqlalchemy import SQLAlchemyInstrumentor
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import Event, ReadableSpan, SpanProcessor, TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor, SpanExporter, SpanExportResult
from opentelemetry.sdk.trace.sampling import ParentBased, TraceIdRatioBased
from opentelemetry.util.types import Attributes, AttributeValue
from sqlalchemy.ext.asyncio import AsyncEngine

from app.core.config import Settings

API_SERVICE_NAME: Final = "nrc-marketing-api"
WORKER_SERVICE_NAME: Final = "nrc-connector-worker"
# Probes run every few seconds and say nothing about a request; they would drown the traces.
EXCLUDED_URLS: Final = "livez,readyz"
TRACES_PATH: Final = "/v1/traces"

REDACTED: Final = "[redacted]"
# Attribute names containing any of these are replaced whole: credentials, and the free text a
# user or model wrote (prompts, captions, generated or embedded content).
SENSITIVE_KEY_PARTS: Final = (
    "authorization",
    "cookie",
    "token",
    "secret",
    "password",
    "api_key",
    "api-key",
    "apikey",
    "credential",
    "signature",
    "prompt",
    "caption",
    "completion",
    "gen_ai.input",
    "gen_ai.output",
    "gen_ai.content",
    "message.content",
    "url.query",
)
# Exception messages can quote anything (a URL, a value from a request). The type is kept.
EXCEPTION_TEXT_KEYS: Final = frozenset({"exception.message", "exception.stacktrace"})
SQL_KEYS: Final = frozenset({"db.statement", "db.query.text"})
# The request target without scheme or host (old HTTP semantic conventions): path and query.
TARGET_KEYS: Final = frozenset({"http.target"})
# Longer values are cut before any pattern runs, which also bounds the regex work.
MAX_VALUE_CHARS: Final = 2048
# Counts that merely contain a sensitive word (gen_ai.usage.input_tokens) are kept: they are cost.
COUNT_KEY_SUFFIXES: Final = ("_tokens",)

_URL_QUERY = re.compile(r"(?P<base>\b[a-zA-Z][a-zA-Z0-9+.-]*://[^\s?#'\"<>]+)[?#][^\s'\"<>]*")
_URL_USERINFO = re.compile(r"(?P<scheme>\b[a-zA-Z][a-zA-Z0-9+.-]*://)[^/\s@'\"<>]+@")
_AUTH_SCHEME = re.compile(r"(?i)\b(?P<scheme>bearer|basic)\s+[A-Za-z0-9._~+/=-]+")
_SQL_LITERAL = re.compile(r"'(?:[^']|'')*'")


def _sensitive_key(key: str) -> bool:
    lowered = key.lower()
    if lowered.endswith(COUNT_KEY_SUFFIXES):
        return False
    return any(part in lowered for part in SENSITIVE_KEY_PARTS)


def scrub_text(value: str) -> str:
    """Mask credentials in free text: URL query strings and userinfo, Bearer/Basic tokens."""
    value = value[:MAX_VALUE_CHARS]
    value = _URL_USERINFO.sub(r"\g<scheme>", value)
    value = _URL_QUERY.sub(r"\g<base>", value)
    return _AUTH_SCHEME.sub(rf"\g<scheme> {REDACTED}", value)


def _redact_string(key: str, value: str) -> str:
    if _sensitive_key(key) or key in EXCEPTION_TEXT_KEYS:
        return REDACTED
    if key in SQL_KEYS:
        # Statements are parameterized; a literal would be the only place a value could sit.
        return _SQL_LITERAL.sub("'?'", value[:MAX_VALUE_CHARS])
    if key in TARGET_KEYS:
        value = value.split("?", 1)[0].split("#", 1)[0]
    return scrub_text(value)


def _redact_value(key: str, value: AttributeValue) -> AttributeValue:
    if isinstance(value, str):
        return _redact_string(key, value)
    if isinstance(value, Sequence) and value and all(isinstance(item, str) for item in value):
        return tuple(_redact_string(key, str(item)) for item in value)
    if _sensitive_key(key):
        # A number or flag under a credential's name still says nothing worth keeping.
        return REDACTED
    return value


def redact_attributes(attributes: Attributes) -> dict[str, AttributeValue]:
    """A redacted copy of span, event or link attributes (never mutates the input)."""
    if not attributes:
        return {}
    return {key: _redact_value(key, value) for key, value in attributes.items()}


def redact_span(span: ReadableSpan) -> ReadableSpan:
    """A copy of a finished span with its name, attributes, events and links redacted."""
    events = tuple(
        Event(event.name, redact_attributes(event.attributes), event.timestamp)
        for event in span.events
    )
    links = tuple(
        trace.Link(link.context, redact_attributes(link.attributes)) for link in span.links
    )
    # ReadableSpan is the SDK's immutable span record; building one is how an exporter-side
    # filter hands a changed copy on without touching the span the SDK still owns.
    return ReadableSpan(
        name=scrub_text(span.name),
        context=span.context,
        parent=span.parent,
        resource=span.resource,
        attributes=redact_attributes(span.attributes),
        events=events,
        links=links,
        kind=span.kind,
        status=span.status,
        start_time=span.start_time,
        end_time=span.end_time,
        instrumentation_scope=span.instrumentation_scope,
    )


class RedactingSpanExporter(SpanExporter):
    """Wraps the real exporter: every span is redacted before it is handed on."""

    def __init__(self, inner: SpanExporter) -> None:
        self._inner = inner

    @override
    def export(self, spans: Sequence[ReadableSpan]) -> SpanExportResult:
        return self._inner.export([redact_span(span) for span in spans])

    @override
    def shutdown(self) -> None:
        self._inner.shutdown()

    @override
    def force_flush(self, timeout_millis: int = 30_000) -> bool:
        return self._inner.force_flush(timeout_millis)


def build_tracer_provider(
    settings: Settings, service_name: str, processor: SpanProcessor
) -> TracerProvider:
    """A tracer provider for one process. The processor must wrap a RedactingSpanExporter."""
    resource = Resource.create(
        {"service.name": service_name, "deployment.environment.name": settings.app_env}
    )
    sampler = ParentBased(TraceIdRatioBased(settings.otel_traces_sample_ratio))
    provider = TracerProvider(resource=resource, sampler=sampler)
    provider.add_span_processor(processor)
    return provider


def tracing_enabled(settings: Settings) -> bool:
    return settings.otel_exporter_otlp_endpoint is not None


def configure_tracing(settings: Settings, service_name: str) -> TracerProvider | None:
    """Turn tracing on for this process, once, at its entry point. None when it is off.

    Sets the global tracer provider and instruments httpx and botocore process-wide, so call it
    before any client is created (create_app, the worker's main). Shut the returned provider
    down on exit to flush the last spans.
    """
    if settings.otel_exporter_otlp_endpoint is None:
        return None
    endpoint = str(settings.otel_exporter_otlp_endpoint).rstrip("/") + TRACES_PATH
    exporter = OTLPSpanExporter(endpoint=endpoint, timeout=settings.otel_export_timeout_seconds)
    # Batching exports on the SDK's own thread: a slow collector never blocks the event loop.
    provider = build_tracer_provider(
        settings, service_name, BatchSpanProcessor(RedactingSpanExporter(exporter))
    )
    trace.set_tracer_provider(provider)
    HTTPXClientInstrumentor().instrument(tracer_provider=provider)
    # The botocore instrumentor has no type hints (opentelemetry-python-contrib).
    BotocoreInstrumentor().instrument(tracer_provider=provider)  # type: ignore[no-untyped-call]
    return provider


def instrument_app(app: FastAPI, provider: TracerProvider) -> None:
    # No request or response headers are captured (the default); probes are not traced.
    FastAPIInstrumentor.instrument_app(
        app,
        tracer_provider=provider,
        excluded_urls=EXCLUDED_URLS,
        exclude_spans=["receive", "send"],
    )


def instrument_engine(engine: AsyncEngine, provider: TracerProvider | None = None) -> None:
    """Trace the statements of one engine (the global provider unless one is given).

    No sqlcommenter: it would put trace data into the SQL text and the database logs.
    The instrumentation declares SQLAlchemy < 2.1 and would silently do nothing on our 2.1; it
    only uses engine events, which 2.1 keeps, and tests/test_tracing.py proves the spans.
    """
    SQLAlchemyInstrumentor().instrument(
        engine=engine.sync_engine,
        tracer_provider=provider,
        enable_commenter=False,
        skip_dep_check=True,
    )
