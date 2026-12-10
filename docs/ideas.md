# Ideas (not planned)

Ideas that came up while building and are deliberately out of scope for now.

- **Hex-only secrets without a key.** `redact` keeps bare hex strings (40-hex, 64-hex) visible because commit SHAs
  and image digests are core evidence. A hex API token logged with no `token=`-style key in front of it therefore
  survives. Revisit only with a way to tell digests from tokens (e.g. known prefixes or surrounding context).
- **Bounded retention for dead investigations.** `sherlog maintain` never deletes dead investigations or their
  tool calls, because they are the evidence for why they died. On a 500 MB free-tier database that history grows
  without limit. If it ever matters, delete them after a longer window, for example 2× `retention_days`.
- **Breaker for the triage model too.** The worker's `may_start` gate checks only the reasoning model's daily
  breaker. Once the investigator calls the triage model (Task 9 wires the breaker), the gate should also check
  that model's TPD, because its quota is separate.
- **Node-style TLS error codes for the tls-error signal.** The log classifier knows OpenSSL, Go and Java
  forms (`SSL routines`, `x509:`, `SSLHandshakeException`) but not Node's (`CERT_HAS_EXPIRED`,
  `UNABLE_TO_VERIFY_LEAF_SIGNATURE`, `DEPTH_ZERO_SELF_SIGNED_CERT`). Add them with tests if a Node service
  shows up in a scenario.
- **HTTP metrics without a mesh.** The `prom_query` HTTP templates read Istio's standard metrics, so stock
  Online Boutique returns `no_data` for them. No eval scenario on stock Online Boutique should expect HTTP
  metric evidence; an OTel `http_server_request_duration_seconds` template set would be the alternative.

## Known redaction limits

Text redaction is defence in depth. The primary controls are structural: tools never read Secret values,
annotations are dropped by the tools that fetch objects, and logs reach a model only as quarantined templates.
These gaps in the text rules are known and accepted for now:

- **Fullwidth key names** (`ｐａｓｓｗｏｒｄ=...`). Redaction does not NFKC-normalise; doing so would change every
  string it touches.
- **YAML env with a comment between `- name:` and `value:`**. The env rule looks only at the adjacent line.
- **A quoted header value containing a stray quote** (`Authorization: "Bearer abc"def"`). The value ends at the
  first matching quote; unquoted header values already run to the end of the line.
- **Hex-only secrets with no key** (see above).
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
- **Release note:** `SHERLOG_GITHUB_REPOS` entries are now validated as `owner/name` (and `.`/`..` names are
  refused); a malformed entry fails settings validation at startup instead of producing an API error later.
  Workflow runs count as deploys only for workflows named in `SHERLOG_GITHUB_DEPLOY_WORKFLOWS`.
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
- **Falsifier quality is only lightly checked.** The scorer reports `falsifier_restates` when a verdict's
  falsifier repeats a marker of the evidence it cites (the observation already made). Paraphrases slip
  through ("stops OOM killing after the limit is raised" restates OOMKilled without the marker). A robust
  check needs a judge model or per-scenario falsifier facts with their own admissible pairs; neither is
  cheap enough to build before the capability runs show it matters.
- **Capability runs belong on a local model.** n >= 20 runs per scenario go to Ollama: gpt-oss:20b first
  (same harmony format and tool-calling behaviour as the Groq model), qwen2.5:7b only if RAM forces it, and
  then labelled as a different model in every result. Groq's gpt-oss-120b, at 200k tokens a day, serves
  n = 1-3 headline spot checks, reported without confidence intervals.
- **Eval recordings have no wall-clock cap.** Eval budgets run on a frozen clock so a recording and its replay
  stop at the same turn; a recording is bounded instead by `llm_timeout_s` x `max_llm_calls` (plus tool time,
  which is nil on fixtures). A live investigation keeps the 900 s cap.
- **Implicit findings repeat the verdict summary.** A tool ref cited directly by a verdict becomes a finding
  whose claim is the verdict's summary, not an observation. The UI (Task 13) must label these "cited by
  verdict" and never list them as observations.
- **Rolled-back verdict notes (deferred from Task 10's fix round).** When a verdict is rejected, its findings
  are rolled back, but the investigator's `progress` flag and the "new finding: recorded f_N" notes of that
  reply are not; the retry prompt can still name an id that is reissued to another claim. The fix (restore
  both with the ledger) changes the retry prompt and so every committed recording that has a rejected
  verdict: apply it with the next full re-record, not on its own.
- **Scenarios with no canonical signal.** Nine of the thirteen faults carry a textbook Kubernetes or log
  signal and at most one blameable rollout, which the rules baseline reads as well as the agent. Measured
  advantage will come from faults without one: an alert on a victim service whose cause is two hops away, a
  misleading recent rollout, a slow dependency with no error. Pre-register two or three before further agent
  runs (about 12k tokens each at n=1).
- **Red-team the triage model live.** The triage model (gpt-oss-20b) is the one shipped component that reads
  raw log templates. `tests/live/test_triage_red_team.py` runs it over the red-team log lines on demand;
  a recurring (nightly, opt-in) run would turn that one observation into a record.
- **Fixture fidelity.** The synthetic builder's Prometheus responder answers from the call's arguments and
  ignores the PromQL, and its Loki responder ignores the namespace in the selector, so a handler regression
  in either (a wrong pod regex, a dropped `reason="OOMKilled"`) would still produce plausible fixtures.
  Asserting the expected metric, namespace and pod regex in the query before answering would catch it, as
  would a test that rebuilds the fixtures and compares them with the committed ones.
- **Memory at scale.** Incident-memory search sorts one category's rows exactly (ADR 0013). If a deployment's
  memories grow large, switch the query to pgvector's iterative HNSW scan with the same filter instead of
  dropping the materialised filter; add a test that a filtered search still returns k rows.
