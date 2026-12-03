import io
import json
import logging
from datetime import UTC, datetime

import pytest
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from prometheus_client import REGISTRY, generate_latest

from sherlog import observability
from sherlog.observability import (
    InstrumentedRecorder,
    JsonFormatter,
    build_tracer_provider,
    investigation_context,
    json_handler,
)
from sherlog.tools.recorder import MemoryRecorder, ToolCallRecord


def test_metric_names_are_exactly_the_documented_ones():
    observability.INVESTIGATIONS.labels(outcome="done")
    observability.LLM_TOKENS.labels(model="m")
    observability.TOOL_CALLS.labels(tool="kube_events", status="ok")
    observability.RATE_LIMIT_HITS.labels(provider="groq")
    observability.INVESTIGATION_DURATION.observe(1.0)
    text = generate_latest(REGISTRY).decode()
    for line in (
        'investigations_total{outcome="done"}',
        'llm_tokens_used_total{model="m"}',
        'tool_calls_total{status="ok",tool="kube_events"}',
        'rate_limit_hits_total{provider="groq"}',
        "investigation_duration_seconds_bucket{",
    ):
        assert line in text


def tool_record(tool: str, is_error: bool = False) -> ToolCallRecord:
    return ToolCallRecord(
        investigation_id="inv-1",
        attempt=1,
        step=1,
        tool=tool,
        args={},
        response={},
        is_error=is_error,
        duration_ms=12,
        truncated=False,
        created_at=datetime(2026, 12, 1, 12, 0, tzinfo=UTC),
    )


def sample(tool: str, status: str) -> float:
    return REGISTRY.get_sample_value("tool_calls_total", {"tool": tool, "status": status}) or 0.0


async def test_instrumented_recorder_counts_spans_and_delegates():
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    inner = MemoryRecorder()
    recorder = InstrumentedRecorder(inner, known_tools={"kube_events"}, tracer=provider.get_tracer("t"))
    before_ok, before_err, before_other = (
        sample("kube_events", "ok"),
        sample("kube_events", "error"),
        sample("other", "error"),
    )

    await recorder.record(tool_record("kube_events"))
    await recorder.record(tool_record("kube_events", is_error=True))
    # Rejected calls carry whatever name was asked for; it must not become a metric label.
    await recorder.record(tool_record("made up tool 123", is_error=True))

    assert sample("kube_events", "ok") == before_ok + 1
    assert sample("kube_events", "error") == before_err + 1
    assert sample("other", "error") == before_other + 1
    assert len(inner.records) == 3
    spans = exporter.get_finished_spans()
    assert [s.name for s in spans] == ["tool kube_events", "tool kube_events", "tool other"]
    assert spans[0].attributes["sherlog.investigation_id"] == "inv-1"
    assert (spans[0].end_time - spans[0].start_time) == 12_000_000


def test_no_tracer_provider_without_an_otlp_endpoint():
    assert build_tracer_provider({}, "sherlog-test") is None


def test_tracer_provider_exports_when_an_endpoint_is_set():
    provider = build_tracer_provider({"OTEL_EXPORTER_OTLP_ENDPOINT": "http://127.0.0.1:4318"}, "sherlog-test")
    try:
        assert isinstance(provider, TracerProvider)
        assert provider.resource.attributes["service.name"] == "sherlog-test"
    finally:
        provider.shutdown()


@pytest.fixture
def captured():
    stream = io.StringIO()
    handler = json_handler(stream)
    logger = logging.getLogger("sherlog.test_observability")
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    logger.propagate = False
    yield logger, stream
    logger.removeHandler(handler)


def test_json_logs_carry_the_investigation_id_and_are_redacted(captured):
    logger, stream = captured
    with investigation_context("0b5c7f9e-1111-2222-3333-444455556666"):
        logger.info("calling with password=%s", "hunter2-secret-value")
    logger.info("outside")
    first, second = (json.loads(line) for line in stream.getvalue().splitlines())
    assert first["investigation_id"] == "0b5c7f9e-1111-2222-3333-444455556666"
    assert first["level"] == "INFO" and first["logger"] == "sherlog.test_observability"
    assert "hunter2-secret-value" not in first["message"] and "REDACTED" in first["message"]
    assert second["investigation_id"] is None


def test_json_logs_include_redacted_tracebacks(captured):
    logger, stream = captured
    try:
        raise RuntimeError("token=abcdef0123456789secret")
    except RuntimeError:
        logger.exception("failed")
    entry = json.loads(stream.getvalue())
    assert "RuntimeError" in entry["exc"] and "abcdef0123456789secret" not in entry["exc"]


def test_formatter_without_exception_has_no_exc_key():
    record = logging.LogRecord("x", logging.WARNING, __file__, 1, "plain", None, None)
    assert "exc" not in json.loads(JsonFormatter().format(record))
