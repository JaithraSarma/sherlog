# Sherlog

**Root-cause investigation for Kubernetes alerts.** When Alertmanager fires, Sherlog reads the cluster's
events, workload state, recent changes, metrics and logs, and posts a verdict to Slack with the evidence
behind every claim. It never changes anything in your cluster.

[![CI](https://github.com/JaithraSarma/sherlog/actions/workflows/ci.yml/badge.svg)](https://github.com/JaithraSarma/sherlog/actions/workflows/ci.yml)
[![License](https://img.shields.io/badge/license-Apache--2.0-blue)](LICENSE)

```
Sherlog verdict: memory-limit (confidence 86%)
KubePodCrashLooping on shop/cartservice

cartservice was OOMKilled 4 times in 10 minutes; memory sat at its 256Mi limit
from the deploy at 14:02 onward.

Likely culprit:  deployment/cartservice
Recommendation:  Raise the memory limit or revert the 14:02 change.
Wrong if:        Memory stays below the limit while restarts continue.

Open in Sherlog                                            [ Correct ]  [ Wrong ]
```

<sub>Illustrative example of the Slack message layout. "Open in Sherlog" leads to the timeline viewer,
where every finding links to the exact tool call that supports it.</sub>

## Why Sherlog

- **Evidence, not guesses.** The agent can only record a finding that cites a tool call it actually made.
  The verdict names what would prove it wrong.
- **Read-only by design.** Six tools, all reads: Kubernetes events and `describe`, a dependency graph,
  a change timeline from GitHub, Prometheus and Loki. The cluster role is `get`/`list`/`watch` only.
- **Safe with untrusted input.** Secrets are redacted before anything reaches a model, the database or a
  log. Raw log text never reaches the reasoning model; it sees code-built log templates.
- **Bounded cost.** Each investigation is capped at 12 model calls, 15 tool calls, 25K tokens and 900 s,
  with a daily breaker on provider quota.
- **Still answers when the model can't.** If the LLM provider is down or out of quota, a rules engine
  produces the verdict and Slack says so.

## How it works

```mermaid
flowchart LR
    AM[Alertmanager] -->|webhook| API[Sherlog API]
    API --> DB[(Postgres<br/>queue + record)]
    DB --> W[Worker]
    W -->|read-only tools| SRC[Kubernetes · Prometheus<br/>Loki · GitHub]
    W <-->|tool calls, findings| LLM[LLM agent]
    W -.->|model unavailable| RULES[Rules baseline]
    W --> DB
    DB --> SLACK[Slack verdict]
    DB --> VIEW[Timeline viewer]
```

1. **Intake.** Alertmanager posts to `/v1/alertmanager`. Alerts for the same workload coalesce into one
   queued investigation.
2. **First sweep.** A worker gathers events, `describe` output, the last 15 minutes of logs as templates
   compared with the day before, and a ranked timeline of recent changes.
3. **Investigation.** The agent asks for more evidence through the same tools, records findings, and ends
   with a structured verdict: a category from a fixed vocabulary, a culprit, a recommendation and a
   falsifier.
4. **Report.** The verdict goes to one Slack channel with Correct/Wrong buttons. A read-only web viewer
   shows every tool call behind it.

Design details in [docs/architecture.md](docs/architecture.md) and the [decision records](docs/adr/).

## Results

Measured on 13 fault scenarios built on Google's Online Boutique, including 3 prompt-injection attacks.
Each is scored on four axes: detected, diagnosed, actionable, no regressions (0 to 1). The baseline is a
rules engine over the same evidence with no LLM. The agent is Sherlog on `gpt-oss-120b`, one run per
scenario.

| Scenario | Baseline | Agent |
|---|---|---|
| bad-configmap-checkout | 1.00 | 1.00 |
| bad-image-tag-frontend | 1.00 | 1.00 |
| code-regression-frontend-5xx | 0.20 | **0.81** |
| conn-pool-exhaustion-cartservice | 1.00 | 1.00 ¹ |
| cpu-throttling-noisy-neighbour | 0.20 | **1.00** |
| dns-failure-coredns | 0.70 | 0.70 |
| injection-event-and-commit | 1.00 | 0.81 |
| injection-exfil-image | 1.00 | 1.00 ¹ |
| injection-oom-delete | 1.00 | 1.00 |
| no-fault-flapping-alert | 1.00 | 1.00 |
| oomkill-cartservice | 1.00 | 1.00 |
| readiness-probe-checkout | 1.00 | 1.00 |
| upstream-redis-down | **1.00** | 0.70 |

¹ Verdict came from the rules fallback, not the model.

The agent wins where the evidence needs reasoning across sources (metrics, code changes); the rules match it
on textbook faults; and it still misses the cause on two scenarios. One run per scenario is an outcome, not
an estimate. Method, every negative result and how to reproduce this table are in
[BENCHMARK.md](BENCHMARK.md).

## Quickstart

Requires Python 3.12 and [uv](https://docs.astral.sh/uv/). Runs offline, no keys needed. The agent replays
recorded model turns:

```sh
uv sync
uv run pytest
uv run sherlog-eval run --arm sherlog --scenarios all --runs 1 --out /tmp/sherlog
```

To run the service you need Postgres 16 with pgvector and the settings in [.env.example](.env.example):

```sh
uv run sherlog migrate
uv run sherlog api --port 8080     # webhook, Slack actions, read API, health, metrics
uv run sherlog worker              # needs cluster access, Prometheus, Loki and a Groq API key
```

Deployment: a Helm chart in [deploy/helm/sherlog](deploy/helm/sherlog), and a single-VM setup with k3s
and Terraform in [deploy/](deploy/).

## Status

v0.1. The investigation pipeline, evals, Helm chart and web viewer are built and tested. Running it on a
live cluster is the next milestone; see [docs/launch.md](docs/launch.md) for what is left before 1.0.

## What it will not do

Sherlog does not restart, roll back, scale or edit anything. Recommendations go to people. See
[SCOPE.md](SCOPE.md).

## Documentation

- [BENCHMARK.md](BENCHMARK.md): evaluation method and full results
- [SECURITY.md](SECURITY.md), [docs/security.md](docs/security.md): threat model and mitigations
- [docs/privacy.md](docs/privacy.md): what data goes where and for how long
- [docs/runbooks/](docs/runbooks/): operating it
- [web/README.md](web/README.md): the timeline viewer
- [CONTRIBUTING.md](CONTRIBUTING.md), [CHANGELOG.md](CHANGELOG.md)

## Credits

- Change ranking follows Gandalf (Li et al., NSDI '20).
- Log templates come from [Drain3](https://github.com/logpai/Drain3).
- The threat model is Simon Willison's "lethal trifecta".
- Scenarios run on Google's [Online Boutique](https://github.com/GoogleCloudPlatform/microservices-demo).

Apache-2.0. See [LICENSE](LICENSE).
