# Scope

Link here when closing an out-of-scope issue.

## What Sherlog does

Incident investigation for Kubernetes clusters monitored with Prometheus and Loki. When an alert fires,
Sherlog gathers evidence with read-only tools, correlates it with recent changes, and posts one root-cause
verdict, with the evidence it rests on, to a Slack channel the operator chose. It runs on free tiers (Groq,
Supabase, an Always Free VM) or fully local, and it publishes how well it does, including where a rules
baseline does as well or better ([BENCHMARK.md](BENCHMARK.md)).

## What Sherlog will never do

- **Remediate.** No restarts, rollbacks, scaling, patches, pull requests or `kubectl` writes, with or without
  approval. Every tool is read-only (`src/sherlog/tools/registry.py` lists them all), and a successful prompt
  injection must not be able to become an outage.
- **Run arbitrary queries or requests.** No free-form PromQL or LogQL (ADR 0006), no `kubectl exec`, no
  generic HTTP tool.
- **Be a hosted service.** Each team runs its own deployment with its own keys and database (ADR 0004). There
  is no SaaS version, and Sherlog does not take other people's production data onto shared infrastructure.
- **Target anything other than Kubernetes.** No VMs, serverless or bare-metal hosts as investigation targets.
- **Span clouds or clusters.** One deployment investigates one cluster.
- **Grow other front ends.** No voice, no mobile app. Slack and the read-only web viewer are the interfaces.
- **Support Windows as a deployment target.** Development works on Windows; Sherlog runs on Linux.

## How to ask for a new tool

Open an eval scenario first: an alert, the fault behind it, the evidence a correct investigation would cite,
and why no existing tool can show that evidence. Tools follow scenarios, never the reverse. See
[CONTRIBUTING.md](CONTRIBUTING.md).

## Not now (maybe later)

Ideas that are not rejected but not planned live in [docs/ideas.md](docs/ideas.md).
