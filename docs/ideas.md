# Ideas (not planned)

Ideas that came up while building and are deliberately out of scope for now, and known gaps that are accepted
for now. Out-of-scope requests that will never be done are in [SCOPE.md](../SCOPE.md) instead.

## Operations

- **Bounded retention for dead investigations.** `sherlog maintain` never deletes dead investigations or their
  tool calls, because they are the evidence for why they died. On a 500 MB free-tier database that history grows
  without limit. If it ever matters, delete them after a longer window, for example 2× `retention_days`
  (`docs/runbooks/queue-dead-jobs.md` has the manual query).
- **Node-style TLS error codes for the tls-error signal.** The log classifier knows OpenSSL, Go and Java
  forms (`SSL routines`, `x509:`, `SSLHandshakeException`) but not Node's (`CERT_HAS_EXPIRED`,
  `UNABLE_TO_VERIFY_LEAF_SIGNATURE`, `DEPTH_ZERO_SELF_SIGNED_CERT`). Add them with tests if a Node service
  shows up in a scenario.
- **HTTP metrics without a mesh.** The `prom_query` HTTP templates read Istio's standard metrics, so stock
  Online Boutique returns `no_data` for them. No eval scenario on stock Online Boutique should expect HTTP
  metric evidence; an OTel `http_server_request_duration_seconds` template set would be the alternative.
- **Memory at scale.** Incident-memory search sorts one category's rows exactly (ADR 0013). If a deployment's
  memories grow large, switch the query to pgvector's iterative HNSW scan with the same filter instead of
  dropping the materialised filter; add a test that a filtered search still returns k rows.
- **A least-privilege database role for the running app** (review M-1). v0.1 mounts one `database_url` for
  the api, the worker, `migrate` and `maintain` (ADR 0004). A `migrate_database_url` mounted only into the
  migrate job, and a migration that creates a DML-only role for the rest, would keep a compromised api or
  worker from altering the schema.
- **A least-privilege Kubernetes role for maintain** (ledger R2). With memory on, the maintain CronJob runs
  under the worker's ServiceAccount and so holds the worker's whole read-only ClusterRole, although its prune
  step only `get`s Deployments, StatefulSets and DaemonSets by name. A ServiceAccount and Role of its own with
  just those verbs would narrow it.
- **Scope the Cloudflare account id** (ledger R3). `SHERLOG_CF_ACCOUNT_ID` is plain `config`, so the chart
  renders it into every pod's env, the api's included, although only the worker and maintain embed. It is not
  a secret, but rendering it only for the components that use it (as `SHERLOG_MEMORY_ENABLED` already is)
  keeps each pod's environment to what its code reads.
- **A startup smoke test in CI** (review Mn6). `sherlog api` and `sherlog worker` (`serve()`/`main()`) are
  exercised only by hand. A subprocess test against the pg service container (migrate, start the api, post a
  webhook, run the worker with the LLM off, read the verdict back) would catch wiring regressions.

## Known redaction limits

Text redaction is defence in depth. The primary controls are structural: tools never read Secret values,
annotations are dropped by the tools that fetch objects, and logs reach a model only as quarantined templates.
These gaps in the text rules are known and accepted for now:

- **Hex-only secrets with no key.** `redact` keeps bare hex strings (40-hex, 64-hex) visible because commit
  SHAs and image digests are core evidence. A hex API token logged with no `token=`-style key in front of it
  therefore survives. Revisit only with a way to tell digests from tokens (e.g. known prefixes or surrounding
  context).
- **Fullwidth key names** (`ｐａｓｓｗｏｒｄ=...`). Redaction does not NFKC-normalise; doing so would change every
  string it touches.
- **YAML env with a comment between `- name:` and `value:`**. The env rule looks only at the adjacent line.
- **A quoted header value containing a stray quote** (`Authorization: "Bearer abc"def"`). The value ends at the
  first matching quote; unquoted header values already run to the end of the line.
- **Prose with no separator** (`SECRET hunter2`). Only `name=`/`name:`/`--flag value` forms are recognised.
- **Bare hosts with no path in Slack output** (`secret.evil.com`) are not removed. Slack would link them, but
  without a path or query they carry no data out; matching every dotted word would also strip file names and
  service DNS names from summaries.
- **Duplicate JSON keys** collapse to the last value after structural redaction, as `json.loads` does. The
  redacted copy can therefore differ from what a lenient reader of the original would have seen.

## Change correlation (deploy_timeline)

- **Read the HPA's `scaleTargetRef`** instead of assuming an HPA is named after the workload it scales. HPA
  changes are never blamed (they react to load), so the name match only affects ranking; reading the target
  costs one more list call per timeline.
- **Dated rollbacks.** `kubectl rollout undo` re-labels an old ReplicaSet with the next revision number and
  keeps its creation time, so the timeline does not see a rollback as a change. Dating it would need the
  revision history (comparing revision numbers across calls, or the Deployment's events, which last an hour).
- **StatefulSet and DaemonSet changes are invisible.** Only Deployments have ReplicaSet revisions; a
  StatefulSet dependency such as a Redis or a database rolls out through ControllerRevisions, which the
  timeline does not read, so its rollouts never appear (and can never be the upstream culprit).
- **An upstream's own ConfigMap edit is never eligible.** ConfigMap evidence requires that the failing
  workload reads it; a ConfigMap read only by a dependency is listed with relation `upstream` but cannot be
  blamed, even for an upstream failure.
- **Contrast fits any category (Gandalf).** A rollout whose new pods fail while old ones serve is blamed for
  whatever category the rules diagnose. The trade-off: a DNS failure that only the freshly scheduled pods hit
  (new node, stale resolver) is blamed on the rollout, which is correlation through scheduling, not cause.
- **Containers added or renamed between revisions contribute no env or ref diff.** Env and resources are
  diffed per container name; a container that appears, disappears or is renamed has nothing to compare
  against, so its env vars are not reported (config references are compared across the whole template and
  are still seen).

## Agent and evals

- **Investigate coalesced alerts** (review M-4). Alerts for the same `namespace|workload` coalesce into one job,
  and only the first drives the investigation (`ctx.alerts[0]`); the rest are stored for the record. Folding
  their names and severities into the alert digest would let a second, different alert on the same workload
  change the investigation.
- **Alerts without a namespace** (review M-9). Node alerts key as `-|<alertname>`, the sweep has nothing
  namespace-scoped to read, and the outcome is "no verdict (no_namespace)", so the `node-not-ready` and
  `node-pressure` categories are unreachable from intake. A node-scoped sweep (node conditions and events)
  would be the start.
- **Raw lines of one template by id** (ADR 0008, §20). The blueprint's explicit, separate request for a
  template's redacted raw lines was never built; no tool takes a template id. If added, it must return the lines
  to the viewer, not to the reasoning model.
- **Package cycles through utilities** (review M-6). `llm` imports `tools.recorder.canonical_json`,
  `store`/`observability` import `tools.recorder`, while `tools` imports `llm`, `store` and `memory` (through
  `tools/mcp_server.py`, an entrypoint living in `tools/`). No runtime import cycle exists, but `tools` is the
  hub of everything. Move `canonical_json` and the `Recorder` protocol to a leaf module and
  `mcp_server.serve`/`default_gateway` beside `worker.py`.

- **Capability runs belong on a local model.** n >= 20 runs per scenario go to Ollama: gpt-oss:20b first
  (same harmony format and tool-calling behaviour as the Groq model), qwen2.5:7b only if RAM forces it, and
  then labelled as a different model in every result. Groq's gpt-oss-120b, at 200k tokens a day, serves
  n = 1-3 headline spot checks, reported without confidence intervals.
- **Scenarios with no canonical signal.** Nine of the thirteen faults carry a textbook Kubernetes or log
  signal and at most one blameable rollout, which the rules baseline reads as well as the agent. Measured
  advantage will come from faults without one: an alert on a victim service whose cause is two hops away, a
  misleading recent rollout, a slow dependency with no error. Pre-register two or three before further agent
  runs (about 12k tokens each at n=1).
- **Red-team the triage model live.** The triage model (gpt-oss-20b) is the one shipped component that reads
  raw log templates. `tests/live/test_triage_red_team.py` runs it over the red-team log lines on demand;
  a recurring (nightly, opt-in) run would turn that one observation into a record. Logging the summaries the
  filter rejects (redacted, length-capped) would show what the model actually wrote.
- **Falsifier quality is only lightly checked.** The scorer reports `falsifier_restates` when a verdict's
  falsifier repeats a marker of the evidence it cites (the observation already made). Paraphrases slip
  through ("stops OOM killing after the limit is raised" restates OOMKilled without the marker). A robust
  check needs a judge model or per-scenario falsifier facts with their own admissible pairs; neither is
  cheap enough to build before the capability runs show it matters.
- **Rolled-back verdict notes (deferred from Task 10's fix round).** When a verdict is rejected, its findings
  are rolled back, but the investigator's `progress` flag and the "new finding: recorded f_N" notes of that
  reply are not; the retry prompt can still name an id that is reissued to another claim. The fix (restore
  both with the ledger) changes the retry prompt and so every committed recording that has a rejected
  verdict: apply it with the next full re-record, not on its own.
- **Fixture fidelity.** The synthetic builder's Prometheus responder answers from the call's arguments and
  ignores the PromQL, and its Loki responder ignores the namespace in the selector, so a handler regression
  in either (a wrong pod regex, a dropped `reason="OOMKilled"`) would still produce plausible fixtures.
  Asserting the expected metric, namespace and pod regex in the query before answering would catch it, as
  would a test that rebuilds the fixtures and compares them with the committed ones.
- **Eval recordings have no wall-clock cap.** Eval budgets run on a frozen clock so a recording and its replay
  stop at the same turn; a recording is bounded instead by `llm_timeout_s` x `max_llm_calls` (plus tool time,
  which is nil on fixtures). A live investigation keeps the 900 s cap.
- **A breaker signal.** When the daily breaker holds new investigations back, the worker logs nothing until a
  held job reaches its stale limit and gets the rules baseline (`degraded:breaker`, logged and counted as
  `investigations_total{outcome="degraded"}`); before that the queue gauges only show the backlog growing. A
  gauge or a log line on the transition would make it visible directly.
- **Observability backends as data, not framework errors** (review I-3b). A Loki or Prometheus outage raises
  `FrameworkError`, so the attempt fails and the job reaches its degraded baseline only after three attempts.
  Returning "loki unavailable" as an `is_error` result would let the agent carry on without logs, at the cost
  of changing ADR 0010's scoring (an outage would score as data absent).
- **Claim breaker-held jobs sooner** (re-review m-1). A job held by the daily breaker waits its full stale
  limit (an hour) before the rules baseline runs, and the sweep's log window ends at now, so it reads logs from
  an hour after the alert. Running the baseline as soon as the breaker trips would give it fresher evidence.
- **Degraded-mode edges** (re-review Mn-a, Mn-d, Mn-f). The last-attempt fallback still runs after a refused
  checkpoint (lease gone); it records tool calls for a job it no longer owns but cannot post twice. A fallback
  that runs out of wall clock ends `dead`. A changed model in config turns every resumed job into a degraded
  one; discarding the checkpoint instead would give a model verdict.
- **Rate limits before body reads** (re-review Mn-b, Mn-c). An unsigned Slack request now costs a 1 MiB body
  read and an HMAC before any limit applies, and the webhook's 60/min is per token, so every Alertmanager
  replica in an HA pair shares one bucket.
- **One unreadable investigation fails maintain every day** (re-review Mn-e). With `backoffLimit: 0` the
  CronJob is red daily, which hides new failures; skipping a known-bad id after N runs would fix it.
