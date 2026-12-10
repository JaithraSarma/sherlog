# Loki out of memory

On the single small VM, Loki runs as one binary with a 2 GiB memory limit (`deploy/k3s-bootstrap/values/loki.yaml`).
Large or high-cardinality queries, or a label that explodes the number of streams, can get it OOM-killed.
While Loki is down, every `loki_query` fails with a `FrameworkError`. Every investigation therefore fails its
attempt, because the first sweep reads the alerted workload's logs. After three attempts the rules baseline
gives a verdict over the calls that did succeed (events, describe), with `stopped_by` =
`degraded:framework_error`; without logs it is a weaker verdict, and the Slack message says it came without
the model.

## Symptoms

- Investigations failing with `last_error` like `FrameworkError: loki request failed: ConnectError` or
  `FrameworkError: loki returned HTTP 502`; see [queue-dead-jobs.md](queue-dead-jobs.md).
- `investigations_total{outcome="retry"}` and then `{outcome="degraded"}` increasing.
- The Loki pod restarting with `OOMKilled` as its last state.

## Check

```sh
kubectl -n monitoring get pods | grep loki
kubectl -n monitoring describe pod <loki pod>          # Last State: Terminated, Reason: OOMKilled
kubectl -n monitoring logs <loki pod> --previous --tail=100
kubectl top pod -n monitoring                         # needs metrics-server; k3s ships it
```

In Prometheus, look at the pod's memory against its limit
(`container_memory_working_set_bytes{namespace="monitoring", pod="<loki pod>"}`).

## Fix

1. **Stop the cause.** Sherlog's own queries are bounded: static-label selectors only, at most 5,000 lines
   per window, one investigation at a time. If Loki fell over right after a change in what it ingests, a new
   label is the usual cause. Alloy should set only `namespace`, `app` and `container`
   (`deploy/kind/values/alloy.yaml`), and the Loki values refuse streams with more than 8 labels. Remove any
   per-pod or per-request label you added.
2. **Keep the memory settings.** The shipped values set `GOMEMLIMIT=1800MiB` under the 2 GiB limit, so Go's
   garbage collector works hard before the kernel kills the process, and they set `querier.max_concurrent: 2`.
   If you raise the limit, raise `GOMEMLIMIT` with it, at about 90% of the limit. The VM has 12 GB shared with
   Prometheus, the demo app and Sherlog.
3. **Apply value changes.** On the k3s VM the chart is managed by k3s's helm-controller. Edit
   `deploy/k3s-bootstrap/values/loki.yaml` in the checkout and re-run `deploy/k3s-bootstrap/bootstrap.sh` as
   root (it is safe to re-run), or edit the HelmChart directly:
   `k3s kubectl -n kube-system edit helmchart loki`.
4. **Investigations that died meanwhile** are not re-run. A still-firing alert comes back at Alertmanager's
   `repeat_interval` as a new investigation.

## Prevent

Keep retention on (`compactor.retention_enabled: true`, `retention_period: 168h`): it is off by default in
Loki, and logs would otherwise grow without bound on the VM's disk. Keep Loki labels static and few.
