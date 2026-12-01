# Traces and logs (NRC-26)

## Logs

Every process writes one JSON object per line to stdout (`app/core/logging.py`): time, level,
logger, message, `request_id` and, when tracing is on and the line is written inside a span,
`trace_id` and `span_id`. Messages carry ids and codes only, never prompts, keys or signed URLs.
httpx, botocore and boto3 are held at WARNING because they log request URLs and response bodies.

## Traces

Off unless `OTEL_EXPORTER_OTLP_ENDPOINT` is set (the collector's OTLP/HTTP base URL, for example
`http://otel-collector.observability:4318`). Staging leaves it unset until a collector exists
(infra: an ADOT or OpenTelemetry Collector forwarding to X-Ray or another backend).

| Setting | Default | Meaning |
|---|---|---|
| `OTEL_EXPORTER_OTLP_ENDPOINT` | unset (off) | collector base URL; spans go to `<base>/v1/traces` |
| `OTEL_TRACES_SAMPLE_RATIO` | `1.0` | share of new traces kept; a worker step follows its request's decision |
| `OTEL_EXPORT_TIMEOUT_SECONDS` | `10` | one export call; exports run on the SDK's own thread |

What is traced, with tracing on:

- API: every request except `/livez` and `/readyz`, the SQL it runs, and its outbound calls
  (Cognito JWKS, S3).
- Outbox: each event written through the ORM gets the writer's W3C `traceparent` in its payload
  (`app/core/trace_context.py`). A traceparent is ids only, so the payload rule still holds.
- Worker: each event step is a `process <event type>` consumer span, a child of the span that
  wrote the event. Its SQL, Higgsfield calls, output download, S3 and Secrets Manager calls sit
  under it. An `asset.generated` event written by that step carries the step's traceparent, so
  validation (NRC-7) continues the same trace. Idle lease polls and the per-job advisory lock are
  not traced (one trace per poll would bury everything else).

A job's trace therefore reads: `POST /v1/marketing/creative-jobs` -> `process job.run` (one per
step: estimate and submit, each poll, fetch and store) -> `process asset.generated`.

### Redaction

Every span passes through `RedactingSpanExporter` before it leaves the process:

| Removed | How |
|---|---|
| Authorization, cookies, tokens, keys, secrets, signatures | attribute names containing them are replaced with `[redacted]` (captured headers included) |
| Prompts, captions, generated or embedded content | same, for `prompt`, `caption`, `completion` and `gen_ai` content names |
| Query strings (signed URLs carry their signature there) | cut from every URL in any value, and from `http.target`; `url.query` is dropped |
| Credentials in URLs | `user:password@` removed |
| SQL values | string literals in `db.statement` become `'?'` (statements are parameterized anyway) |
| Exception messages and stack traces | replaced; `exception.type` stays, and the full error is in the logs under the same `trace_id` |

Token counts (`gen_ai.usage.*_tokens`) are kept: they are cost, not content. Request and response
headers are not captured by default; the rules above hold even if someone turns capture on with
`OTEL_INSTRUMENTATION_HTTP_CAPTURE_HEADERS_*`. `tests/test_tracing.py` checks each rule, plus the
API -> outbox -> worker chain, with an in-memory exporter.

### Dependencies added for this

All from the OpenTelemetry project (Apache-2.0, CNCF), locked in `uv.lock`, pip-audit clean on
1 Dec 2026:

| Package | Why |
|---|---|
| `opentelemetry-api`, `opentelemetry-sdk` | spans, context propagation, sampling, batching |
| `opentelemetry-exporter-otlp-proto-http` | OTLP over HTTP; chosen over the gRPC exporter to avoid `grpcio`. Brings `protobuf` and `requests`, which run only on the exporter thread |
| `opentelemetry-instrumentation-fastapi`, `-sqlalchemy`, `-httpx`, `-botocore` | request, SQL, Higgsfield/download and AWS spans without hand-written wrappers |
| `opentelemetry-instrumentation` | their shared base; the worker imports `suppress_instrumentation` from it, so it is declared directly |

The SQLAlchemy instrumentation declares SQLAlchemy < 2.1; we run 2.1, so it is enabled with
`skip_dep_check` (it only uses engine events, which 2.1 keeps). The test above fails if it ever
stops producing SQL spans.

## Not built yet

Metrics (Prometheus or CloudWatch) and dashboards. The alert definitions in
`deploy/monitoring/alerts.yaml` say for each alert which signal exists today and what still has
to emit it.
