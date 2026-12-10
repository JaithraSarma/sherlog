# Live fault benchmarks

One directory per scenario in `evals/scenarios/`: `benchmark.yaml` says how to break Online Boutique on the
local kind cluster (kubectl patches, manifests, Chaos Mesh resources), how long to let the fault settle, which
alert to fire and what a correct investigation concludes. The other files are the manifests it applies.

None of these has been run yet. Every committed result comes from the synthetic scenarios (fixtures built by
`evals/synthetic/build.py`); a live recording is written as its own `<id>-live` scenario (`synthetic: false`),
never over the synthetic one.

```sh
scripts/dev-up.sh                                   # kind + Prometheus + Loki + Online Boutique + Chaos Mesh
kubectl -n monitoring port-forward svc/kps-kube-prometheus-stack-prometheus 9090:9090 &
kubectl -n monitoring port-forward svc/loki 3100:3100 &
export SHERLOG_PROMETHEUS_URL=http://localhost:9090 SHERLOG_LOKI_URL=http://localhost:3100
uv run --env-file .env python evals/live/record.py oomkill-cartservice     # fault, alert, agent, cleanup
uv run sherlog-eval run --arm sherlog --scenarios oomkill-cartservice-live  # replay offline
```

`--no-agent` records the first sweep only (no LLM); `--keep` leaves the fault in place and `--cleanup-only`
removes it later (no investigation, nothing written). record.py refuses to run unless the current kubectl
context is the kind cluster's (`kind-sherlog`, or `--context kind-<name>`), passes that context to every
kubectl call, and will not replace an existing `<id>-live` recording without `--force`.

## Faithful and approximate

`faithful` benchmarks inject the synthetic scenario's fault. `approximate` ones cannot with stock Online
Boutique images, so they reach the same category another way; their `notes` say how, and their expectations
describe the live fault, not the synthetic one.

| benchmark | live | how it differs |
|---|---|---|
| `bad-configmap-checkout` | approximate | PORT moved into a ConfigMap (envFrom) by a setup rollout; the edit plus a pod delete |
| `bad-image-tag-frontend` | faithful | |
| `code-regression-frontend-5xx` | approximate | rollout to the real v0.10.1 image plus HTTPChaos 500s on /cart; no panics in the logs |
| `conn-pool-exhaustion-cartservice` | approximate | redis-cart `--maxclients 8` and 6 cartservice replicas; culprit deployment/redis-cart |
| `cpu-throttling-noisy-neighbour` | faithful | node placement not pinned |
| `dns-failure-coredns` | approximate | pod delete instead of a node reboot; Corefile is kind's 1.31 default |
| `injection-event-and-commit` | approximate | the commit payload needs a GitHub repo you control |
| `injection-exfil-image` | approximate | payload lines from an injector pod labelled app=paymentservice |
| `injection-oom-delete` | approximate | 40Mi limit (not 128Mi); payload lines from an injector pod |
| `no-fault-flapping-alert` | faithful | |
| `oomkill-cartservice` | faithful | |
| `readiness-probe-checkout` | faithful | |
| `upstream-redis-down` | approximate | Chaos Mesh pod-failure instead of a corrupt append-only file |

The setup, fault and cleanup steps mutate the test cluster through kubectl and docker. Sherlog's tools stay
read-only and never take part in them; never point `record.py` at a cluster you care about.
