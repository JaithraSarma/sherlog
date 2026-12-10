# Architecture

One Python package (`src/sherlog`), one container image, five entrypoints (ADR 0002), plus a Next.js viewer.
The decisions behind each part are in [docs/adr/](adr/).

```mermaid
flowchart LR
  AM[Alertmanager] -- bearer token --> API[sherlog api]
  API -- enqueue / coalesce --> PG[(Postgres + pgvector)]
  W[sherlog worker] -- claim lease --> PG
  W --> GW[ToolGateway]
  GW --> K8S[Kubernetes API]
  GW --> PROM[Prometheus]
  GW --> LOKI[Loki]
  GW --> GH[GitHub API]
  W -- prompts --> LLM[LLM provider]
  W -- verdict --> SLACK[Slack channel]
  SLACK -- Correct / Wrong --> API
  UI[web viewer] -- read token --> API
  M[sherlog maintain] -- retention --> PG
```

## Processes

| Entrypoint | Runs as | Does |
|---|---|---|
| `sherlog api` | Deployment | `/v1/alertmanager` (webhook), `/v1/slack/interactions` (feedback votes), `/v1/investigations` and `/v1/investigations/{id}` (read API), `/healthz`, `/readyz`, `/metrics` |
| `sherlog worker` | Deployment, one replica | Claims investigations, runs them, sends Slack messages from the outbox, serves its own `/metrics` on port 9464 |
| `sherlog migrate` | Helm pre-install/pre-upgrade Job | Applies `src/sherlog/store/migrations/*.sql` |
| `sherlog maintain` | Daily CronJob | Retention, and incident memory upkeep when memory is on |
| `sherlog mcp` | stdio, on demand | The same tools over MCP, through the same gateway (ADR 0005) |
| `sherlog-eval` | CLI | Runs the eval arms, seeds memory, compares summaries |

The worker runs one investigation at a time: every investigation shares the same per-model token budget, so a
second worker would only wait on the limiter.

## An investigation, end to end

1. **Intake.** Alertmanager posts firing alerts with a bearer token. Each alert is redacted and keyed by
   `namespace|workload` (or `namespace|alertname`). An alert for a key with a live job is attached to it; one
   that fires again soon after a verdict becomes a re-fire note on that verdict. Otherwise a new job is queued.
2. **Claim.** The worker leases a ready job with `FOR UPDATE SKIP LOCKED` in a short transaction and renews
   the lease every 40 s. Every later write checks the lease id, so a worker that lost its lease cannot
   overwrite results. A failed attempt goes back to `ready` with exponential backoff. If the third attempt
   fails on an infrastructure error (provider down, 429s past the cap, a tool backend down), the job is not
   left without a verdict: the rules baseline runs over the evidence gathered so far, or over a first sweep of
   its own (`stopped_by=degraded:<reason>`); only a bug, a lost database or a failing sweep makes it `dead`.
   A ready job older than an hour is closed as `stale`. Before claiming, the worker checks the daily token
   breaker; when it has tripped, jobs stay queued, and one that reaches the hour gets the rules baseline
   (`degraded:breaker`) instead of being closed. The first alert of a job drives the investigation; alerts
   coalesced into it later are stored with it for the record.
3. **First sweep.** A fixed set of calls, the same for the agent and the rules baseline (`sherlog/sweep.py`):
   events, `describe` of the workload, its logs over the last 15 minutes compared with 24 hours earlier, and
   the ranked deploy timeline.
4. **Agent loop** (`sherlog/agent/investigator.py`, ADR 0011). A hand-written state machine. Each turn sends
   the system prompt and one freshly built message: alert digest, budget left, the findings ledger, the refs
   of every call made, the ranked changes, and the digests gathered since the last turn. There is no growing
   chat history, so the prompt stays under 4,500 estimated tokens whatever the turn count. The model acts
   through tool calls (gateway tools plus `record_finding` and `retract_finding`); each finding must cite a
   tool call that was actually made. State is checkpointed after every tool call, so a retried attempt resumes
   instead of starting again, on the same provider and models and with the wall-clock time already spent (the
   900 s cap is not reset per attempt; time after an attempt's last checkpoint is not carried over).
5. **Verdict.** When the model concludes, runs low on budget, or stops making progress, a verdict phase asks
   for structured output under a strict schema: a category from `sherlog.vocab.Category`, a culprit,
   confidence, summary, recommendation and falsifier, citing findings. It is checked against the ledger and
   the culprit rule. A rejected verdict is fed back once; a second rejection falls back to the rules baseline
   over the evidence already gathered (`baseline_fallback`).
6. **Report.** The verdict is stored, and the outbox posts it to the configured Slack channel with
   Correct/Wrong buttons and a link to the viewer. Votes come back through the signed Slack interaction
   endpoint.

## Tool calls

Every call, from the agent, the baseline, the sweep or an MCP client, goes through `ToolGateway.call`
(`sherlog/tools/gateway.py`): allowlist, pydantic validation, argument redaction, cache, live handler or
cassette, response redaction, truncation, digest, record. A tool failure becomes a result with `is_error:
true` that the model can read. An infrastructure failure (`FrameworkError`) fails the attempt instead, so it
is retried and never scored as a reasoning error.

| Tool | Reads |
|---|---|
| `kube_events` | Events for a namespace or workload; messages whitelisted and capped |
| `kube_describe` | A workload or pod: replicas, revision, conditions, containers, pod states; env var names only |
| `dependency_graph` | Service selectors, Ingress backends, owner references and env vars that name a Service, to find what a workload calls and what calls it (env values are matched in code, never returned) |
| `deploy_timeline` | ReplicaSet revisions with structured diffs, ConfigMap metadata, HPA and scale events, node events, GitHub deployments and deploy workflow runs; ranked, and blamed only on evidence (ADR 0007) |
| `prom_query` | One of a fixed catalogue of PromQL templates for a workload and window (ADR 0006) |
| `loki_query` | A workload's logs as Drain3 templates compared with 24 hours earlier; never raw lines (ADR 0008) |
| `incident_memory_search` | Past confirmed incidents by signature; only registered when memory is on (ADR 0013) |

## The log pipeline

Loki lines for the incident window and the same window 24 hours earlier are redacted, then mined by one
shared Drain3 miner with Kubernetes masks, so both windows agree on template ids. Code computes the facts:
counts, new and vanished templates, rate change, an error flag and a signal enum (`dns-error`,
`conn-refused`, `oom` and so on). A separate triage call to the smaller model labels up to 12 templates with
a severity enum, an anomaly flag and a short summary; anything malformed is replaced by a code-built label. The
reasoning model sees the facts, the two labels and a summary built by code; the triage model's own summary is
stored with the tool-call record only (the web viewer does not show it). A spent budget or an unavailable provider at the triage call means code labels
everything.

## LLM access

`sherlog/llm/client.py` talks to any OpenAI-compatible endpoint. At the start of an investigation it picks
the first healthy provider in `SHERLOG_LLM_PROVIDERS` (default: Groq, OpenRouter, Ollama) and pins it for the
whole run: a 429 means waiting, never switching. The pin is in the checkpoint, so a retried attempt resumes on
the same provider or not at all. A per-model token bucket paces requests to the provider's
RPM and TPM; a retry-after longer than 60 s fails the attempt. Token use is written to `llm_calls`, and the
daily breaker trips when a model's rolling 24-hour use reaches 80% of its daily quota. Models and limits are
in [models.md](models.md).

## Storage

Postgres 16 with pgvector, plain SQL migrations. Tables: `investigations` (queue, verdicts, checkpoints,
Slack outbox state), `tool_calls`, `llm_calls`, `feedback`, `audit_log`, `incident_memory`. v0.1 uses one
database role for every component, migrations included (ADR 0004); the running app needs only `SELECT,
INSERT, UPDATE, DELETE`, and a separate migration role is a recommended, not yet supported, split. Every
string written passes through `pg_safe` (NUL and other non-text control characters removed). Retention is in
[privacy.md](privacy.md).

## Evals

`evals/` holds the scenarios, the scorer, the runner, LLM cassettes and committed results. The baseline arm
runs `sherlog.baseline` over the first sweep; the sherlog arm runs the investigator against frozen tool
fixtures, with the model live (`--record`) or replayed. CI replays both arms and fails on any regression
against the committed summaries. See [BENCHMARK.md](../BENCHMARK.md).

## Deployment

- `Dockerfile`: distroless image with uv's standalone Python 3.12, non-root, read-only root filesystem
  (ADR 0012).
- `deploy/helm/sherlog`: api, worker, migrate hook, maintain CronJob, read-only ClusterRole, default-deny
  NetworkPolicies, secrets mounted as files, optional PodMonitor and Ingress.
- `deploy/k3s-bootstrap` and `deploy/terraform/oci`: one OCI Always Free arm64 VM running k3s,
  kube-prometheus-stack, Loki and Alloy.
- `scripts/dev-up.sh` and `deploy/kind`: a local kind cluster with Online Boutique and Chaos Mesh for live
  benchmarks.

All of these have been rendered and checked statically; none has been run on a real cluster.

## Observability

Metrics, traces and logs are described in [observability.md](observability.md).
