# Observability

Sherlog instruments itself with Prometheus metrics, OpenTelemetry traces and JSON logs (blueprint §10).

## Metrics

The API serves `/metrics` on its own port. The worker runs in a separate process and serves its metrics on
`SHERLOG_WORKER_METRICS_HOST:SHERLOG_WORKER_METRICS_PORT` (default `0.0.0.0:9464`; set the port to 0 to turn it
off).

| Metric | Type | Labels | Meaning |
|---|---|---|---|
| `investigations_total` | counter | `outcome` | Attempts by how they ended: `done`, `wall_clock`, `degraded` (rules baseline without the model), `retry`, `dead`, `bug`, `lease_lost` |
| `investigation_duration_seconds` | histogram | | Wall-clock time of one attempt |
| `llm_tokens_used_total` | counter | `model` | Prompt plus completion tokens |
| `llm_cached_tokens_total` | counter | `model` | Prompt tokens the provider served from its cache (not charged to the daily breaker) |
| `tool_calls_total` | counter | `tool`, `status` | Recorded tool calls; names outside the registry are counted as `other` |
| `rate_limit_hits_total` | counter | `provider` | 429 responses from an LLM provider |
| `quarantine_fallback_total` | counter | `reason` | Log-triage batches labelled by code instead of the model: `length` (reply cut off), `parse`, `schema`, `disabled` (no model) |
| `queue_depth` | gauge | `state` | Investigations that are `ready`, `running` or `dead` |
| `queue_oldest_ready_age_seconds` | gauge | | How long the oldest ready investigation has waited |

The last two go beyond §10's list. The counters above them only show a backlog once it has already become hours
old, and these two make it visible while it builds. The worker refreshes them every 15 seconds.

## Traces

Traces are exported over OTLP only when `OTEL_EXPORTER_OTLP_ENDPOINT` is set (the standard `OTEL_*` variables
configure the exporter). Each investigation attempt is its own trace, with spans for its phases and for each tool
call. Exceptions are recorded as a type and a redacted message, never as a raw message or traceback.

## Logs

Every entrypoint writes one JSON object per line to stderr: `ts`, `level`, `logger`, `message`,
`investigation_id` and, when there is one, `exc`. Every record passes through `RedactingFilter` first.
