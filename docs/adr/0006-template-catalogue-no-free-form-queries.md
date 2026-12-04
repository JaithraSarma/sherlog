# 0006 — Template catalogue, no free-form PromQL/LogQL

**Context.** Models write wrong PromQL often (25–45% in the GROUND evaluation, §19), and a query is also an
attack and cost surface: a steered model could run an unbounded `{namespace="x"}` LogQL over hours, a
high-cardinality regex, or a query that reads metrics for workloads unrelated to the alert. Accepting
free-form queries would need a PromQL/LogQL parser, a metric-name allowlist checked against
`/api/v1/label/__name__/values`, dry runs and a retry loop (§5.2), all to make safe something the
investigation does not need. **Decision.** `prom_query` takes a template name from a fixed catalogue in
`tools/prom.py` (restarts, OOM kills, memory and CPU against limits, CPU throttling, HTTP 5xx ratio, p99
latency, request rate, pod readiness) plus a namespace, a workload and a window from an enum. The names are
validated as DNS-1123 by the args model before anything is templated, then checked against the cluster with
one namespaced read (the workload is a real Deployment, StatefulSet or DaemonSet, which also proves the
namespace exists without a cluster-scoped permission), and pods are matched by the names their controller
generates (a Deployment's through its ReplicaSets, following the 58-character generateName cut). The step is forced (window/60, at least 30 s) and the query times out at
10 s. `loki_query` has no query argument at all: its selector is always `{namespace="<ns>", <app
label>="<workload>"}` from static labels, with Loki's 5,000-line limit, and its output is quarantined
templates (ADR 0008).

**Consequences.** There is no PromQL or LogQL parser to maintain, and a model cannot hallucinate a query,
only pick a template that returns `no_data`, which is reported distinctly from zero together with what the
template needs to be scraped. The catalogue is also a limit: metrics it does not cover are invisible to the
agent until a template is added in code and reviewed. The HTTP templates read Istio's standard metrics, so
workloads outside a mesh, stock Online Boutique included, get `no_data` for them; other conventions (OTel
`http_server_request_duration_seconds`) would be extra templates. Logs from workloads whose pods do not carry
the configured app label (`loki_app_label`) cannot be read at all, by design.
