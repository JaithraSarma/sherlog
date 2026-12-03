"""Sherlog's own telemetry (§10): Prometheus metrics, OpenTelemetry traces and redacted JSON logs.

Traces export over OTLP only when `OTEL_EXPORTER_OTLP_ENDPOINT` is set; otherwise the API's no-op tracer is
used and nothing leaves the process.
"""

import json
import logging
import sys
from collections.abc import Collection, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
from typing import IO

from opentelemetry import trace
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from prometheus_client import Counter, Histogram

from sherlog.context.redact import RedactingFilter
from sherlog.tools.recorder import Recorder, ToolCallRecord

INVESTIGATIONS = Counter("investigations_total", "Investigation attempts by how they ended.", ["outcome"])
INVESTIGATION_DURATION = Histogram(
    "investigation_duration_seconds",
    "Wall-clock time of one investigation attempt.",
    buckets=(5, 15, 30, 60, 120, 300, 600, 900, 1800),
)
LLM_TOKENS = Counter("llm_tokens_used_total", "Prompt plus completion tokens, per model.", ["model"])
TOOL_CALLS = Counter("tool_calls_total", "Recorded tool calls, per tool and ok/error.", ["tool", "status"])
RATE_LIMIT_HITS = Counter("rate_limit_hits_total", "429 responses from an LLM provider.", ["provider"])

OTLP_ENDPOINT_ENV = "OTEL_EXPORTER_OTLP_ENDPOINT"
tracer = trace.get_tracer("sherlog")

investigation_id_var: ContextVar[str | None] = ContextVar("investigation_id", default=None)


@contextmanager
def investigation_context(investigation_id: str) -> Iterator[None]:
    """Tag every log record emitted inside with `investigation_id`."""
    token = investigation_id_var.set(investigation_id)
    try:
        yield
    finally:
        investigation_id_var.reset(token)


class InstrumentedRecorder:
    """Wraps a `Recorder` to count each recorded tool call and emit a span for it, timed as the gateway
    measured it. Lives here rather than in the gateway so the gateway stays free of telemetry."""

    def __init__(self, inner: Recorder, known_tools: Collection[str], tracer: trace.Tracer = tracer) -> None:
        self.inner = inner
        self.known_tools = frozenset(known_tools)
        self._tracer = tracer

    async def record(self, rec: ToolCallRecord) -> None:
        # A refused call records the name the model asked for; labels must stay a small fixed set.
        tool = rec.tool if rec.tool in self.known_tools else "other"
        TOOL_CALLS.labels(tool=tool, status="error" if rec.is_error else "ok").inc()
        start_ns = int(rec.created_at.timestamp() * 1e9)
        span = self._tracer.start_span(
            f"tool {tool}",
            start_time=start_ns,
            attributes={
                "sherlog.investigation_id": rec.investigation_id,
                "sherlog.attempt": rec.attempt,
                "sherlog.step": rec.step,
                "sherlog.tool.is_error": rec.is_error,
                "sherlog.tool.truncated": rec.truncated,
            },
        )
        span.end(end_time=start_ns + rec.duration_ms * 1_000_000)
        await self.inner.record(rec)


def build_tracer_provider(environ: Mapping[str, str], service_name: str) -> TracerProvider | None:
    """An OTLP-exporting provider when the endpoint variable is set, else None (tracing stays a no-op)."""
    if not environ.get(OTLP_ENDPOINT_ENV):
        return None
    # Imported only when used: the exporter pulls in protobuf and an HTTP client.
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

    provider = TracerProvider(resource=Resource.create({"service.name": service_name}))
    # The exporter reads the endpoint and headers from the standard OTEL_* variables itself.
    provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
    return provider


def configure_tracing(environ: Mapping[str, str], service_name: str) -> None:
    """Install the OTLP provider globally when configured; call once per process."""
    provider = build_tracer_provider(environ, service_name)
    if provider is not None:
        trace.set_tracer_provider(provider)


class JsonFormatter(logging.Formatter):
    """One JSON object per line, with the current investigation id as the correlation id."""

    def format(self, record: logging.LogRecord) -> str:
        entry: dict[str, object] = {
            "ts": datetime.fromtimestamp(record.created, UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
            "investigation_id": investigation_id_var.get(),
        }
        # RedactingFilter has already rendered and scrubbed the traceback into exc_text; never re-render it.
        if record.exc_text:
            entry["exc"] = record.exc_text
        return json.dumps(entry)


def json_handler(stream: IO[str] | None = None) -> logging.Handler:
    """A handler writing redacted JSON lines (to stderr by default)."""
    handler = logging.StreamHandler(stream if stream is not None else sys.stderr)
    # On the handler, not a logger: logger filters do not see records propagated from child loggers.
    handler.addFilter(RedactingFilter())
    handler.setFormatter(JsonFormatter())
    return handler


def configure_logging(level: str = "INFO") -> None:
    """Route every log record (uvicorn's and libraries' included) through one redacting JSON handler."""
    root = logging.getLogger()
    root.handlers = [json_handler()]
    root.setLevel(level)
