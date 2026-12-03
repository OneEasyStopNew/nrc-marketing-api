# OpenTelemetry tracing (NRC-26): spans for requests, SQL, outbound HTTP and AWS calls, a trace that
# runs API -> outbox -> worker, and redaction before export. Spans go to an in-memory exporter
# behind the same RedactingSpanExporter production uses; nothing leaves the process.

import io
import json
import logging
from collections.abc import AsyncIterator, Iterator, Sequence
from typing import Any
from uuid import UUID

import boto3
import httpx
import pytest
from asgi_lifespan import LifespanManager
from botocore.response import StreamingBody
from botocore.stub import Stubber
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPrivateKey
from opentelemetry import trace
from opentelemetry.instrumentation.botocore import BotocoreInstrumentor
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor
from opentelemetry.instrumentation.sqlalchemy import SQLAlchemyInstrumentor
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import SpanKind
from pydantic import ValidationError
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession

from app.api.deps import get_db, get_signing_keys
from app.core import tracing
from app.core.config import Settings, get_settings
from app.core.logging import JsonFormatter
from app.core.trace_context import (
    TRACEPARENT_KEY,
    current_trace_fields,
    parent_context,
    with_trace_context,
)
from app.core.tracing import (
    REDACTED,
    RedactingSpanExporter,
    build_tracer_provider,
    configure_tracing,
    instrument_app,
    instrument_engine,
)
from app.db.session import bind_tenant
from app.main import create_app
from app.services.assets import ASSET_GENERATED_EVENT
from app.workers.connector import run_once
from tests.conftest import (
    AuthHeaders,
    FakeSink,
    ScriptedProvider,
    Sessions,
    StaticKeys,
    World,
    _creative,
    _post_job,
    app_session,
)

# Stand-ins for what must never reach the collector. Each is unique, so a leak is unambiguous.
SIGNATURE = "SIGNATUREa1b2c3"
PROVIDER_KEY = "PROVIDERKEYd4e5f6"
PROMPT = "PROMPTg7h8i9 adults with hypertension"
CURSOR = "CURSORj1k2l3"
SECRET_VALUE = "SECRETVALUEm4n5o6"  # noqa: S105 - a marker string, not a credential
SECRETS = (SIGNATURE, PROVIDER_KEY, "g7h8i9", CURSOR, SECRET_VALUE)


class Traces:
    def __init__(self) -> None:
        self.exporter = InMemorySpanExporter()
        self.provider = build_tracer_provider(
            get_settings(),
            "nrc-test",
            SimpleSpanProcessor(RedactingSpanExporter(self.exporter)),
        )
        self.tracer = self.provider.get_tracer("tests.test_tracing")

    def spans(self) -> Sequence[ReadableSpan]:
        return self.exporter.get_finished_spans()

    def text(self) -> str:
        # Everything a collector would receive besides ids and timings.
        parts: list[str] = []
        for span in self.spans():
            parts.append(span.name)
            parts.extend(_values(span.attributes))
            for event in span.events:
                parts.append(event.name)
                parts.extend(_values(event.attributes))
            for link in span.links:
                parts.extend(_values(link.attributes))
        return "\n".join(parts)


def _values(attributes: Any) -> list[str]:
    return [f"{key}={value}" for key, value in (attributes or {}).items()]


def _assert_no_secrets(text_out: str) -> None:
    leaked = [secret for secret in SECRETS if secret in text_out]
    assert not leaked, leaked


@pytest.fixture
def traces() -> Iterator[Traces]:
    collected = Traces()
    yield collected
    collected.provider.shutdown()


@pytest.fixture
def traced_sql(connection: AsyncConnection, traces: Traces) -> Iterator[None]:
    # Statements on the test connection (API request sessions and worker sessions) are traced.
    instrument_engine(connection.engine, traces.provider)
    yield
    SQLAlchemyInstrumentor().uninstrument()


@pytest.fixture
async def traced_client(
    connection: AsyncConnection,
    world: World,
    signing_key: RSAPrivateKey,
    traces: Traces,
    traced_sql: None,
) -> AsyncIterator[httpx.AsyncClient]:
    # The conftest client, with the request and SQL instrumentation production adds.
    async def request_session() -> AsyncIterator[AsyncSession]:
        async with app_session(connection) as session:
            yield session

    app = create_app()
    app.dependency_overrides[get_db] = request_session
    app.dependency_overrides[get_signing_keys] = lambda: StaticKeys(signing_key)
    instrument_app(app, traces.provider)
    try:
        async with (
            LifespanManager(app),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as http,
        ):
            yield http
    finally:
        app.dependency_overrides.clear()
        FastAPIInstrumentor.uninstrument_app(app)


async def _payload(sessions: Sessions, tenant_id: UUID, event_type: str) -> dict[str, object]:
    async with sessions() as db:
        await bind_tenant(db, tenant_id)
        payload: dict[str, object] = (
            await db.execute(
                text("SELECT payload FROM outbox_events WHERE event_type = :t"), {"t": event_type}
            )
        ).scalar_one()
    return payload


def _traceparent_ids(payload: dict[str, object]) -> tuple[int, int]:
    # (trace id, parent span id) from "00-<trace>-<span>-<flags>".
    value = payload[TRACEPARENT_KEY]
    assert isinstance(value, str)
    _, trace_id, span_id, _ = value.split("-")
    return int(trace_id, 16), int(span_id, 16)


async def test_a_job_trace_runs_from_the_request_through_the_outbox_to_the_worker(
    traced_client: httpx.AsyncClient,
    auth: AuthHeaders,
    world: World,
    sessions: Sessions,
    traces: Traces,
) -> None:
    creative_id = await _creative(traced_client, auth, world.a, sessions)
    response = await _post_job(traced_client, auth, world, creative_id)
    assert response.status_code == 202

    [request] = [
        span
        for span in traces.spans()
        if span.kind is SpanKind.SERVER and span.name == "POST /v1/marketing/creative-jobs"
    ]
    assert request.context is not None
    run_payload = await _payload(sessions, world.a.tenant_id, "job.run")
    assert _traceparent_ids(run_payload)[0] == request.context.trace_id

    await run_once(
        sessions,
        {"simulator": ScriptedProvider()},
        FakeSink(),
        get_settings(),
        tracer=traces.tracer,
    )

    [process] = [span for span in traces.spans() if span.name == "process job.run"]
    assert process.kind is SpanKind.CONSUMER
    assert process.context is not None
    assert process.parent is not None
    # The worker step is a child of the span that wrote the event, in the request's trace.
    assert (process.context.trace_id, process.parent.span_id) == _traceparent_ids(run_payload)
    assert process.attributes is not None
    assert process.attributes["nrc.job.id"] == response.json()["job_id"]
    # SQL inside the step is traced under it.
    sql = [
        span
        for span in traces.spans()
        if span.parent is not None and span.parent.span_id == process.context.span_id
    ]
    assert any((span.attributes or {}).get("db.system") == "postgresql" for span in sql)
    # The hand-off to validation carries the worker step on, so the trace continues there.
    handoff = await _payload(sessions, world.a.tenant_id, ASSET_GENERATED_EVENT)
    assert _traceparent_ids(handoff) == (process.context.trace_id, process.context.span_id)


async def test_idle_worker_polls_leave_no_traces(
    sessions: Sessions, traces: Traces, traced_sql: None
) -> None:
    assert await run_once(sessions, {}, None, get_settings(), tracer=traces.tracer) == 0

    assert traces.spans() == ()


async def test_request_spans_keep_no_token_query_or_captured_header(
    connection: AsyncConnection,
    world: World,
    signing_key: RSAPrivateKey,
    auth: AuthHeaders,
    traces: Traces,
) -> None:
    # Worst case: someone turns on header capture with OTEL_INSTRUMENTATION_HTTP_CAPTURE_*.
    app = create_app()
    app.dependency_overrides[get_signing_keys] = lambda: StaticKeys(signing_key)
    FastAPIInstrumentor.instrument_app(
        app,
        tracer_provider=traces.provider,
        http_capture_headers_server_request=[".*"],
        http_capture_headers_server_response=[".*"],
    )
    headers = auth("creator-a", world.a.tenant_id)
    token = headers["Authorization"].removeprefix("Bearer ")
    try:
        async with (
            LifespanManager(app),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as http,
        ):
            await http.get(f"/v1/marketing/me?cursor={CURSOR}", headers=headers)
    finally:
        FastAPIInstrumentor.uninstrument_app(app)

    exported = traces.text()
    assert traces.spans()
    assert token not in exported
    assert token.split(".")[2] not in exported
    _assert_no_secrets(exported)
    assert "/v1/marketing/me" in exported
    [request] = [span for span in traces.spans() if span.kind is SpanKind.SERVER]
    assert request.attributes is not None
    # The header was captured, and masked on the way out.
    assert request.attributes["http.request.header.authorization"] == (REDACTED,)


async def test_provider_http_spans_drop_signed_url_queries_and_keys(traces: Traces) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"id": "req-1"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        HTTPXClientInstrumentor.instrument_client(client, tracer_provider=traces.provider)
        with traces.tracer.start_as_current_span("process job.run", kind=SpanKind.CONSUMER):
            await client.post(
                "https://api.higgsfield.ai/v1/generations",
                headers={"Authorization": f"Key {PROVIDER_KEY}"},
                json={"prompt": PROMPT},
            )
            await client.get(
                "https://d3u0tzju9qaucj.cloudfront.net/out/1.png"
                f"?Expires=1&Signature={SIGNATURE}&Key-Pair-Id=K1"
            )

    clients = [span for span in traces.spans() if span.kind is SpanKind.CLIENT]
    assert len(clients) == 2
    urls = {
        (span.attributes or {}).get("url.full") or (span.attributes or {}).get("http.url")
        for span in clients
    }
    assert "https://d3u0tzju9qaucj.cloudfront.net/out/1.png" in urls
    _assert_no_secrets(traces.text())


def test_aws_spans_keep_no_secret_value_or_bedrock_input(
    traces: Traces, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Worst case again: Bedrock message capture switched on in the environment.
    monkeypatch.setenv("OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT", "true")
    BotocoreInstrumentor().instrument(tracer_provider=traces.provider)  # type: ignore[no-untyped-call]  # contrib has no hints
    try:
        secrets_client = boto3.Session().client("secretsmanager", region_name="us-east-1")
        with Stubber(secrets_client) as stubber:
            stubber.add_response(
                "get_secret_value",
                {"Name": "nrc/stg/higgsfield", "SecretString": SECRET_VALUE},
                {"SecretId": "nrc/stg/higgsfield"},
            )
            secrets_client.get_secret_value(SecretId="nrc/stg/higgsfield")
        bedrock = boto3.Session().client("bedrock-runtime", region_name="us-east-1")
        body = json.dumps({"embedding": [0.1], "inputTextTokenCount": 1}).encode()
        with Stubber(bedrock) as stubber:
            stubber.add_response(
                "invoke_model",
                {"body": StreamingBody(io.BytesIO(body), len(body)), "contentType": "json"},
            )
            bedrock.invoke_model(
                modelId="amazon.titan-embed-text-v2:0", body=json.dumps({"inputText": PROMPT})
            )
    finally:
        BotocoreInstrumentor().uninstrument()  # type: ignore[no-untyped-call]  # contrib has no hints

    methods = {(span.attributes or {}).get("rpc.method") for span in traces.spans()}
    assert {"GetSecretValue", "InvokeModel"} <= methods
    # Token counts (cost) are numbers, not credentials: kept.
    counts = [(span.attributes or {}).get("gen_ai.usage.input_tokens") for span in traces.spans()]
    assert 1 in counts
    _assert_no_secrets(traces.text())


@pytest.mark.parametrize(
    ("key", "value", "kept"),
    [
        ("http.request.header.authorization", ("Bearer abc.def.ghi",), None),
        ("http.request.header.cookie", ("session=abc",), None),
        ("http.request.header.x-api-key", ("abc",), None),
        ("gen_ai.prompt", PROMPT, None),
        ("nrc.caption", "a caption", None),
        ("url.query", f"cursor={CURSOR}", None),
        (
            "url.full",
            f"https://cdn.example/x.png?Signature={SIGNATURE}",
            "https://cdn.example/x.png",
        ),
        ("http.url", f"https://u:{SECRET_VALUE}@db.example/x", "https://db.example/x"),
        ("http.target", f"/v1/marketing/media?cursor={CURSOR}", "/v1/marketing/media"),
        (
            "db.statement",
            # Built as a string on purpose: the literal is what redaction must remove.
            f"SELECT 1 FROM t WHERE p = '{PROMPT}' AND id = $1",  # noqa: S608
            "SELECT 1 FROM t WHERE p = '?' AND id = $1",
        ),
        ("nrc.note", f"failed with Bearer {PROVIDER_KEY}", f"failed with Bearer {REDACTED}"),
        (
            "nrc.job.id",
            "8b0c6a0e-35a4-4c1f-9d0e-1c2b3a4d5e6f",
            "8b0c6a0e-35a4-4c1f-9d0e-1c2b3a4d5e6f",
        ),
        ("http.status_code", 200, 200),
    ],
)
def test_span_attributes_are_redacted_before_export(
    traces: Traces, key: str, value: Any, kept: Any
) -> None:
    with traces.tracer.start_as_current_span("step", attributes={key: value}):
        pass

    [span] = traces.spans()
    exported = (span.attributes or {})[key]
    if kept is None:
        assert exported in (REDACTED, (REDACTED,))
    else:
        assert exported == kept
    _assert_no_secrets(traces.text())


def test_exception_messages_and_span_names_are_redacted(traces: Traces) -> None:
    with (
        pytest.raises(ValueError, match="could not render"),
        traces.tracer.start_as_current_span(f"GET https://cdn.example/x.png?Signature={SIGNATURE}"),
    ):
        raise ValueError(f"could not render {PROMPT}")

    [span] = traces.spans()
    [event] = span.events
    assert event.name == "exception"
    assert event.attributes is not None
    assert event.attributes["exception.type"] == "ValueError"
    assert event.attributes["exception.message"] == REDACTED
    assert span.name == "GET https://cdn.example/x.png"
    _assert_no_secrets(traces.text())


def test_redaction_never_changes_the_live_span(traces: Traces) -> None:
    attributes = {"url.full": f"https://cdn.example/x.png?Signature={SIGNATURE}"}
    with traces.tracer.start_as_current_span("step", attributes=attributes) as live:
        pass

    assert isinstance(live, ReadableSpan)
    assert live.attributes == attributes
    assert attributes["url.full"].endswith(SIGNATURE)


def test_outbox_payload_gets_the_current_traceparent_only_inside_a_span(traces: Traces) -> None:
    payload = {"job_id": "8b0c6a0e-35a4-4c1f-9d0e-1c2b3a4d5e6f"}

    assert with_trace_context(payload) == payload
    assert current_trace_fields() == {}
    with traces.tracer.start_as_current_span("request") as span:
        traced = with_trace_context(payload)
        context = span.get_span_context()

    assert set(traced) == {"job_id", TRACEPARENT_KEY}
    assert traced[TRACEPARENT_KEY] == (
        f"00-{trace.format_trace_id(context.trace_id)}-{trace.format_span_id(context.span_id)}"
        f"-{context.trace_flags:02x}"
    )
    # Never overwritten: a replayed or copied payload keeps the trace it was written with.
    assert with_trace_context({TRACEPARENT_KEY: "kept"}) == {TRACEPARENT_KEY: "kept"}


@pytest.mark.parametrize(
    "payload",
    [{}, {TRACEPARENT_KEY: 42}, {TRACEPARENT_KEY: "not-a-traceparent"}, {TRACEPARENT_KEY: ""}],
)
def test_missing_or_malformed_traceparent_starts_a_new_trace(payload: dict[str, object]) -> None:
    span = trace.get_current_span(parent_context(payload))

    assert not span.get_span_context().is_valid


def test_log_lines_carry_the_trace_id_inside_a_span(traces: Traces) -> None:
    formatter = JsonFormatter()
    record = logging.LogRecord("app.test", logging.INFO, __file__, 1, "hello", None, None)

    outside = json.loads(formatter.format(record))
    with traces.tracer.start_as_current_span("step") as span:
        inside = json.loads(formatter.format(record))

    assert "trace_id" not in outside
    assert inside["trace_id"] == trace.format_trace_id(span.get_span_context().trace_id)
    assert inside["span_id"] == trace.format_span_id(span.get_span_context().span_id)


def test_tracing_is_off_without_an_endpoint() -> None:
    settings = get_settings()

    assert settings.otel_exporter_otlp_endpoint is None
    assert configure_tracing(settings, tracing.API_SERVICE_NAME) is None


def test_tracing_with_an_endpoint_sets_the_provider_and_instruments_clients(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    installed: list[object] = []
    instrumented: list[str] = []

    class FakeInstrumentor:
        def __init__(self, name: str) -> None:
            self.name = name

        def instrument(self, **kwargs: object) -> None:
            assert isinstance(kwargs["tracer_provider"], TracerProvider)
            instrumented.append(self.name)

    monkeypatch.setattr(trace, "set_tracer_provider", installed.append)
    monkeypatch.setattr(tracing, "HTTPXClientInstrumentor", lambda: FakeInstrumentor("httpx"))
    monkeypatch.setattr(tracing, "BotocoreInstrumentor", lambda: FakeInstrumentor("botocore"))
    settings = get_settings().model_copy(
        update={"otel_exporter_otlp_endpoint": "http://otel-collector.observability:4318"}
    )

    provider = configure_tracing(settings, tracing.WORKER_SERVICE_NAME)

    assert provider is not None
    assert installed == [provider]
    assert instrumented == ["httpx", "botocore"]
    assert provider.resource.attributes["service.name"] == tracing.WORKER_SERVICE_NAME
    provider.shutdown()


@pytest.mark.parametrize(("value", "expected"), [("", None), ("  ", None)])
def test_blank_otlp_endpoint_means_off(
    monkeypatch: pytest.MonkeyPatch, value: str, expected: None
) -> None:
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", value)

    assert Settings().otel_exporter_otlp_endpoint is expected


def test_otlp_endpoint_must_be_http(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "ftp://collector:4318")

    with pytest.raises(ValidationError, match="otel_exporter_otlp_endpoint"):
        Settings()
