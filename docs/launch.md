# Launch (draft)

Not ready. This page has two parts: the launch criteria Sherlog set for itself, with where v0.1 stands, and a
draft of the launch post. The draft is written against today's results and must be rewritten from the
headline results before anything is published.

## Criteria

From the blueprint's launch discipline (SHERLOG.md §29). v0.1 meets three of six.

- [ ] **README results table with n ≥ 20 and confidence intervals.** Today the agent has one live run per
  scenario (`evals/results/sherlog/`), and no interval is computed below n = 10. At about 12,600 tokens a run,
  n = 20 × 13 scenarios is about 16 days of Groq's free 120b quota, so the headline run needs a local model
  (Ollama) on the frozen fixtures, reported as a different model.
- [ ] **Three-command quickstart that works on a fresh kind cluster.** `scripts/dev-up.sh` exists and has only
  been syntax-checked. It has never created a cluster, and installing Sherlog also needs an image, a Postgres
  database and a Secret, so it is not three commands today.
- [x] **6 to 8 scenarios in the eval suite.** 13 synthetic scenarios.
- [x] **SCOPE.md exists.**
- [x] **SECURITY.md exists.** The disclosure address is still a placeholder.
- [ ] **One honest negative result, published.** The results exist (upstream-redis-down in three runs out of
  three, dns-failure-coredns never inspecting kube-system, the suite's headroom), and BENCHMARK.md states
  them. They are not "published" until the launch post carries them.

Also missing before a launch:

- [ ] A run on a live cluster: `scripts/dev-up.sh`, the fault manifests in `benchmarks/`, `evals/live/record.py`.
  None has run end to end.
- [ ] K8sGPT and HolmesGPT on the same live faults. The adapters and scorer exist; neither tool has been run.
- [ ] Two or three pre-registered scenarios with no canonical signal (a victim service whose cause is two hops
  away, a misleading recent rollout). On the current suite the rules baseline leaves +0.146 of headroom, so the
  suite cannot show what the agent adds.
- [ ] The release image passing its own trivy gate (base-image libc6 and libssl3 CVEs).
- [ ] The Helm chart, NetworkPolicies and Pod Security settings run on a real cluster, and the workflows run on
  GitHub at least once.
- [ ] Tag v0.1.0 only after one green `ci.yml` run on GitHub (pgvector service with the `pg` tests, the coverage
  gates, eval replay and compare, Helm render tests, web lint and tests). Until then the documented gates have
  only run on the development machine.
- [ ] A real Slack screenshot for the README, from a live run.
- [ ] A disclosure address in SECURITY.md.
- [ ] Incident memory either measured (both arms, the model actually querying it) or left out of the launch
  story.

## Launch order

One week apart, watching which lands: CNCF Slack, r/kubernetes, the Groq Discord, Show HN, Lobsters. One shot
at Hacker News; do not spend it on a demo.

## Draft post

> Placeholder text. Every number below must be replaced by the headline (n ≥ 20) results and their source
> files before publishing. If the headline results contradict this draft, the results win.

**Title (working):** Sherlog: a read-only Kubernetes incident investigator, and where a rules baseline beats it

Most incidents start with a change, and most investigation tools treat change data as an afterthought.
Sherlog reads the cluster without changing it: events, workload state, a ranked timeline of recent rollouts
and ConfigMap edits, metrics from a fixed query catalogue, and logs reduced to templates. It posts one verdict,
with the evidence, to Slack.

We measured it against a set of rules that read the same first sweep of evidence with no LLM at all. The rules
are hard to beat. On faults with a textbook signal (an OOM kill, a bad image tag, a broken ConfigMap) they
match the agent. The agent did better only where the rules cannot look: a CPU limit that needs a metric, and a
code regression the rules have no category for.

And the agent has a blind spot we have not fixed: when Redis goes down, it reports the readiness probe that
fails because of it, not Redis. **[Replace with the headline result for upstream-redis-down and the other
categories where the baseline ties or wins.]**

What we would like to hear about: faults where the cause is not in the alerted workload, and whether
change-aware ranking helps on your incidents.

Method, all results and how to reproduce them: BENCHMARK.md. What it will not do: SCOPE.md.
