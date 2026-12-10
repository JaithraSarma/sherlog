# Changelog

## 0.1.0 (unreleased)

First version. Not launched: see [docs/launch.md](docs/launch.md) for what is still missing.

### Added

- **Service.** One package and one image with entrypoints `sherlog api`, `sherlog worker`, `sherlog migrate`,
  `sherlog maintain`, `sherlog mcp` and `sherlog-eval`.
- **Intake.** Alertmanager webhook with bearer-token auth; alerts for the same workload coalesce into one
  investigation; re-fires are noted in the verdict's Slack thread.
- **Queue.** Postgres `FOR UPDATE SKIP LOCKED` with renewable leases, retries with exponential backoff, dead
  jobs after three attempts, stale jobs closed after an hour, a Slack outbox.
- **Degraded mode.** When the last attempt fails on an infrastructure error (provider down, 429s past the cap,
  a tool backend down) or the daily breaker holds a job past its stale limit, the rules baseline still produces
  the verdict (`stopped_by=degraded:<reason>`), and the Slack message says it came without the model.
- **Tools** (all read-only, all through `ToolGateway`): `kube_events`, `kube_describe`, `dependency_graph`,
  `deploy_timeline` (ReplicaSet revisions, ConfigMap metadata, HPA and node events, GitHub deployments and
  deploy workflow runs, ranked and blamed only on evidence), `prom_query` (fixed template catalogue),
  `loki_query` (Drain3 templates compared with 24 hours earlier, quarantined), and `incident_memory_search`
  when memory is on.
- **Agent.** A hand-written state machine with a findings ledger instead of chat history, prompts capped at
  4,500 estimated tokens, per-investigation budgets, a structured verdict checked against the evidence, and
  the rules baseline as the fallback verdict.
- **LLM client.** OpenAI-compatible, provider pinned per investigation across retried attempts (the checkpoint
  carries the provider and models; Groq, then OpenRouter, then Ollama at the start), per-model token-bucket
  limiter, retry-after handling, and a daily breaker at 80% of each model's daily quota. The 900 s wall-clock
  cap carries across resumed attempts: time saved at each checkpoint counts against it.
- **Security.** One redaction function applied before anything reaches a model, the database or a log;
  quarantined log triage; whitelisted, length-capped event and commit text; Slack output with links removed
  and unfurling off. See [docs/security.md](docs/security.md).
- **Slack** verdict messages with Correct/Wrong feedback; a read-only **web viewer** (Next.js) showing each
  investigation's verdict, findings and every tool call.
- **Evals.** 13 synthetic scenarios, a four-axis scorer, an LLM-free rules baseline, LLM cassettes with replay
  in CI, a pre-registered decision matrix, n=1 live Groq recordings of all 13 scenarios, adapters for K8sGPT and
  HolmesGPT (not run), live benchmark tooling for kind (not run). See [BENCHMARK.md](BENCHMARK.md).
- **Incident memory**, off by default: code-built signatures, category filter before vector search,
  Workers AI or feature-hash embeddings. An experiment with no measured effect yet.
- **Deployment.** Distroless image, Helm chart (restricted Pod Security, NetworkPolicies, secrets as files),
  k3s bootstrap and Terraform for an OCI Always Free VM, CI, image signing and SBOM workflows, nightly
  encrypted database backups. All of it has been checked statically only.
- **Configuration** from `SHERLOG_*` variables or files (`*_FILE`) for every secret. `SHERLOG_GITHUB_REPOS`
  entries must be `owner/name` (`.` and `..` refused), so a malformed entry fails at startup; workflow runs
  count as deploys only for workflows named in `SHERLOG_GITHUB_DEPLOY_WORKFLOWS`.
- **Observability.** Prometheus metrics, OTLP traces when configured, JSON logs through the redacting filter.

### Fixed before release (final review)

- A NUL or other non-text control character in an alert, a model reply or tool arguments no longer fails the
  write to Postgres (it failed the webhook for the whole alert group, or the investigation on every retry).
- The reasoning model no longer sees the triage model's log summaries, only the code-built one; a spent
  budget or an unavailable provider at the triage call labels templates by code instead of failing the attempt.
- An incident-memory outage (Workers AI down, out of quota, token refused) is a tool error the model sees, not
  a failed investigation; one unreadable confirmed investigation no longer stops `maintain` from remembering
  the rest.
- A checkpoint from another version is discarded instead of failing every remaining attempt.
- Rate limits: authenticated requests count against their credential, so anonymous traffic behind the ingress
  cannot lock out Alertmanager, Slack buttons or the viewer; `SHERLOG_FORWARDED_ALLOW_IPS` (Helm
  `api.forwardedAllowIps`) sets which proxies' `X-Forwarded-For` is believed.
- The api starts with the database down and reports not ready (503) until it connects, instead of crash-looping.
- Invalid settings print field names and problems only, never a value.
- The maintain CronJob no longer retries (retention has already run when memory upkeep fails).
- The nightly live eval runs on manual dispatch only: a night's 13 scenarios spend about 164k of the 200k daily
  120b tokens, and Groq quotas are shared per organisation.

### Known limitations

- Results are n=1 spot checks on synthetic fixtures; the decision matrix needs n ≥ 20.
- Nothing has run on a live cluster, and no workflow has run on GitHub. Tag v0.1.0 only after a green `ci.yml`
  run there ([docs/launch.md](docs/launch.md)).
- The web viewer has no login of its own; it must sit behind the operator's access control (ADR 0009).
- v0.1 uses one database role for every component, migrations included (ADR 0004).
- The release image's trivy gate currently fails on HIGH CVEs in the distroless base image's libc6 and
  libssl3 packages.
- See [BENCHMARK.md](BENCHMARK.md) for the negative results and [docs/ideas.md](docs/ideas.md) for known gaps.
