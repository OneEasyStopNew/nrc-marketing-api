# W3C trace context carried through the outbox, so a worker step continues its API request's trace.
# Uses only the OpenTelemetry API: with tracing off there is no current span and nothing is added.

from collections.abc import Mapping
from typing import Final

from opentelemetry.context import Context
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

# The one key tracing adds to an outbox payload. A traceparent holds ids only (version, trace id,
# parent span id, flags), so the payload rule "ids only" still holds.
TRACEPARENT_KEY: Final = "traceparent"
_PROPAGATOR: Final = TraceContextTextMapPropagator()


def current_trace_fields() -> dict[str, str]:
    """The current span's traceparent as {"traceparent": ...}, or {} when no span is active.

    tracestate is left out on purpose: it is free-form vendor data, not ids.
    """
    carrier: dict[str, str] = {}
    _PROPAGATOR.inject(carrier)
    value = carrier.get(TRACEPARENT_KEY)
    return {TRACEPARENT_KEY: value} if value is not None else {}


def with_trace_context(payload: Mapping[str, object]) -> dict[str, object]:
    """A copy of an outbox payload with the current traceparent added (if any and not set yet)."""
    fields = current_trace_fields()
    if not fields or TRACEPARENT_KEY in payload:
        return dict(payload)
    return {**payload, **fields}


def parent_context(payload: Mapping[str, object]) -> Context:
    """The trace context an outbox payload carries; an empty context if none or malformed.

    The propagator validates the header format, so a malformed value starts a new trace instead
    of failing the event.
    """
    value = payload.get(TRACEPARENT_KEY)
    if not isinstance(value, str):
        return Context()
    return _PROPAGATOR.extract({TRACEPARENT_KEY: value})
