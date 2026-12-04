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
    configure_logging,
    investigation_context,
    json_handler,
    record_error,
    span,
)
from sherlog.tools.recorder import MemoryRecorder, ToolCallRecord


def test_metric_names_are_exactly_the_documented_ones():
    observability.INVESTIGATIONS.labels(outcome="done")
    observability.LLM_TOKENS.labels(model="m")
    observability.TOOL_CALLS.labels(tool="kube_events", status="ok")
    observability.RATE_LIMIT_HITS.labels(provider="groq")
    observability.QUARANTINE_FALLBACK.labels(reason="parse")
    observability.INVESTIGATION_DURATION.observe(1.0)
    text = generate_latest(REGISTRY).decode()
    for line in (
        'investigations_total{outcome="done"}',
        'llm_tokens_used_total{model="m"}',
        'tool_calls_total{status="ok",tool="kube_events"}',
        'rate_limit_hits_total{provider="groq"}',
        'quarantine_fallback_total{reason="parse"}',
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


def memory_tracer():
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    return provider.get_tracer("t"), exporter


def test_span_records_exceptions_only_redacted():
    tracer, exporter = memory_tracer()
    with pytest.raises(RuntimeError), span("phase", {"k": "v"}, tracer=tracer):
        raise RuntimeError("upstream said password=hunter2-not-a-token")
    [finished] = exporter.get_finished_spans()
    [event] = finished.events
    assert event.name == "exception" and event.attributes["exception.type"] == "RuntimeError"
    assert "hunter2" not in event.attributes["exception.message"]
    assert "exception.stacktrace" not in event.attributes
    assert finished.status.status_code.name == "ERROR" and "hunter2" not in finished.status.description
    assert finished.attributes["k"] == "v"


def test_root_span_starts_a_new_trace():
    tracer, exporter = memory_tracer()
    with span("outer", tracer=tracer), span("inner", root=True, tracer=tracer):
        pass
    inner, outer = exporter.get_finished_spans()
    assert inner.parent is None and inner.context.trace_id != outer.context.trace_id


def test_record_error_marks_a_span_without_the_raw_message():
    tracer, exporter = memory_tracer()
    with tracer.start_as_current_span("s") as current:
        record_error(current, ValueError("token=abcdef0123456789secret"))
    [finished] = exporter.get_finished_spans()
    assert "abcdef0123456789secret" not in finished.events[0].attributes["exception.message"]


def test_configure_logging_writes_redacted_json_to_stderr(capsys):
    root = logging.getLogger()
    saved_handlers, saved_level = root.handlers[:], root.level
    try:
        configure_logging("INFO")
        logging.getLogger("sherlog.anything").warning("dsn postgres://u:hunter22@db/x")
        [line] = capsys.readouterr().err.splitlines()
    finally:
        root.handlers, root.level = saved_handlers, saved_level
    entry = json.loads(line)
    assert entry["level"] == "WARNING" and "hunter22" not in entry["message"]
