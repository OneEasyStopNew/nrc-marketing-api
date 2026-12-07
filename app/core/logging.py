# JSON logging, configured once by the application factory.

import json
import logging
import logging.config
from datetime import UTC, datetime
from typing import override

from opentelemetry import trace

from app.core.request_context import request_id_var

MAX_MESSAGE_CHARS = 4000
# httpx logs every request URL at INFO (provider output URLs carry signatures); botocore logs
# whole responses at DEBUG, including the Secrets Manager value.
QUIET_LOGGERS = ("httpx", "httpcore", "botocore", "boto3", "urllib3")


class JsonFormatter(logging.Formatter):
    # One JSON object per line; json.dumps escapes CR/LF, so logged values cannot forge entries.

    @override
    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, object] = {
            "time": datetime.fromtimestamp(record.created, tz=UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage()[:MAX_MESSAGE_CHARS],
            "request_id": request_id_var.get(),
        }
        # With tracing on, the trace this line belongs to, so a span and its logs can be joined.
        span = trace.get_current_span().get_span_context()
        if span.is_valid:
            payload["trace_id"] = trace.format_trace_id(span.trace_id)
            payload["span_id"] = trace.format_span_id(span.span_id)
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False)


def configure_logging(level: str) -> None:
    logging.config.dictConfig(
        {
            "version": 1,
            "disable_existing_loggers": False,
            "formatters": {"json": {"()": JsonFormatter}},
            "handlers": {
                "stdout": {
                    "class": "logging.StreamHandler",
                    "formatter": "json",
                    "stream": "ext://sys.stdout",
                }
            },
            "root": {"level": level, "handlers": ["stdout"]},
            "loggers": {name: {"level": "WARNING"} for name in QUIET_LOGGERS},
        }
    )
