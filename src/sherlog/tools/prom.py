"""`prom_query`: Prometheus through a fixed catalogue of query templates (ADR 0006).

The model picks a template and fills validated slots; it never writes PromQL, so there is nothing to parse
or dry-run. Slots are DNS-1123 names (checked by the args model before anything is templated) that must also
exist in the cluster (one namespaced read of the workload). Pods are matched by the names their controller
generates, so `cart` never picks up `cart-db`'s pods. Results are summarised per series; raw samples are not
returned.
"""

import math
import re
import statistics
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import timedelta
from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from sherlog.context.digest import digest_fields, digest_rows
from sherlog.context.sanitize import untrusted_field
from sherlog.errors import FrameworkError, ToolError
from sherlog.k8s_names import OBJECT_NAME, Namespace, ObjectName
from sherlog.tools.http_api import get_json

if TYPE_CHECKING:
    from sherlog.tools.registry import ToolContext

TIMEOUT_S = 10.0
MAX_SERIES = 10
_WINDOW_S = {"15m": 900, "1h": 3600, "6h": 21600}
# About 60 points per window, never finer than the 30 s scrape interval.
_MIN_STEP_S = 30
_POINTS = 60
# Relative change between first and last sample below which a series counts as flat.
_TREND_THRESHOLD = 0.1
_LABEL_MAX_CHARS = 64
_K8S_HASH = "[bcdfghjklmnpqrstvwxz2456789]"
# Generated names are at most 63 characters: a prefix of up to 58, then 5 random ones.
_GENERATE_NAME_MAX = 58
_CONTAINER = re.compile(r"[a-z0-9](?:[-a-z0-9]*[a-z0-9])?")

# Slots are filled by `render` only, after validation. `$pods` is a regex of the workload's pod names.
_POD = 'namespace="$ns", pod=~"$pods"'
_CONTAINERS = f'{_POD}, container!="", container!="POD"'
_ISTIO = 'reporter="destination", destination_workload_namespace="$ns", destination_workload="$workload"'
_KUBE_STATE = "kube-state-metrics series for the workload's pods"
_CADVISOR = "cAdvisor container metrics (kubelet scrape)"
_ISTIO_NEEDS = (
    "Istio standard metrics (istio_requests_total, istio_request_duration_milliseconds); workloads outside a "
    "mesh, such as stock Online Boutique, expose no HTTP metrics"
)


@dataclass(frozen=True)
class QueryTemplate:
    promql: str
    unit: str
    # Which series labels are kept in the result.
    labels: tuple[str, ...]
    # What must be scraped for the query to return series; said when none come back.
    needs: str


CATALOGUE: dict[str, QueryTemplate] = {
    "restarts": QueryTemplate(
        f"sum by (pod, container) (increase(kube_pod_container_status_restarts_total{{{_POD}}}[5m]))",
        "count",
        ("pod", "container"),
        _KUBE_STATE,
    ),
    "oom_kills": QueryTemplate(
        # 1 while a container's last termination was an OOM kill.
        "sum by (pod, container) "
        f'(kube_pod_container_status_last_terminated_reason{{{_POD}, reason="OOMKilled"}})',
        "count",
        ("pod", "container"),
        f"{_KUBE_STATE}, and a container whose last termination was OOMKilled",
    ),
    "memory_working_set_vs_limit": QueryTemplate(
        f"sum by (pod, container) (container_memory_working_set_bytes{{{_CONTAINERS}}}) / "
        f'sum by (pod, container) (kube_pod_container_resource_limits{{{_POD}, resource="memory"}})',
        "ratio",
        ("pod", "container"),
        f"{_CADVISOR} and {_KUBE_STATE}, and a memory limit on the container",
    ),
    "cpu_usage_vs_limit": QueryTemplate(
        f"sum by (pod, container) (rate(container_cpu_usage_seconds_total{{{_CONTAINERS}}}[5m])) / "
        f'sum by (pod, container) (kube_pod_container_resource_limits{{{_POD}, resource="cpu"}})',
        "ratio",
        ("pod", "container"),
        f"{_CADVISOR} and {_KUBE_STATE}, and a CPU limit on the container",
    ),
    "cpu_throttling_ratio": QueryTemplate(
        f"sum by (pod, container) (rate(container_cpu_cfs_throttled_periods_total{{{_CONTAINERS}}}[5m])) / "
        f"sum by (pod, container) (rate(container_cpu_cfs_periods_total{{{_CONTAINERS}}}[5m]))",
        "ratio",
        ("pod", "container"),
        f"{_CADVISOR}, and a CPU limit on the container (CFS periods exist only under a quota)",
    ),
    "http_5xx_rate": QueryTemplate(
        # `or ... * 0` keeps the ratio at 0 rather than empty when requests arrive but none failed, so "no
        # data" means no HTTP metrics at all.
        f'sum(rate(istio_requests_total{{{_ISTIO}, response_code=~"5.."}}[5m]) '
        f"or rate(istio_requests_total{{{_ISTIO}}}[5m]) * 0) / "
        f"sum(rate(istio_requests_total{{{_ISTIO}}}[5m]))",
        "ratio",
        (),
        _ISTIO_NEEDS,
    ),
    "http_p99_latency": QueryTemplate(
        "histogram_quantile(0.99, sum by (le) "
        f"(rate(istio_request_duration_milliseconds_bucket{{{_ISTIO}}}[5m])))",
        "ms",
        (),
        _ISTIO_NEEDS,
    ),
    "http_request_rate": QueryTemplate(
        f"sum(rate(istio_requests_total{{{_ISTIO}}}[5m]))",
        "per_s",
        (),
        _ISTIO_NEEDS,
    ),
    "pod_ready_ratio": QueryTemplate(
        f'sum(kube_pod_status_ready{{{_POD}, condition="true"}}) / '
        f'count(kube_pod_status_ready{{{_POD}, condition="true"}})',
        "ratio",
        (),
        _KUBE_STATE,
    ),
}

TemplateName = Literal[
    "restarts",
    "oom_kills",
    "memory_working_set_vs_limit",
    "cpu_usage_vs_limit",
    "cpu_throttling_ratio",
    "http_5xx_rate",
    "http_p99_latency",
    "http_request_rate",
    "pod_ready_ratio",
]

DESCRIPTION = (
    "Prometheus metrics for a workload from a fixed template catalogue (no free-form PromQL): restarts, "
    "oom_kills, memory_working_set_vs_limit, cpu_usage_vs_limit, cpu_throttling_ratio, http_5xx_rate, "
    "http_p99_latency (ms), http_request_rate, pod_ready_ratio. Returns min/max/last/mean/trend per series "
    "(at most 10); `no_data` (with a reason) means no series, which is not the same as zero."
)


class PromQueryArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    template: TemplateName = Field(description="Query template from the catalogue.")
    namespace: Namespace = Field(description="Namespace of the workload.")
    workload: ObjectName = Field(description="Deployment, StatefulSet or DaemonSet name.")
    window: Literal["15m", "1h", "6h"] = Field(description="How far back from now to query.")


def _literal(name: str) -> str:
    # A dot is a regex metacharacter; doubled backslash because the regex sits in a PromQL string literal.
    return name.replace(".", "\\\\.")


def _generated(prefix: str) -> str:
    """The API server's generateName prefix: cut to 58 characters, before 5 random ones are added."""
    return prefix[:_GENERATE_NAME_MAX]


def _pod_regex(workload: str, kind: str, replicasets: Sequence[str]) -> str:
    if kind == "StatefulSet":
        return f"{_literal(workload)}-[0-9]+"
    if kind == "DaemonSet":
        return f"{_literal(_generated(workload + '-'))}{_K8S_HASH}{{5}}"
    # Names come from the API; held to the object-name grammar again before going into a PromQL regex.
    valid = [rs for rs in replicasets if len(rs) <= 253 and OBJECT_NAME.fullmatch(rs)]
    if valid:
        # Pods of every ReplicaSet the Deployment still owns, old revisions included.
        prefixes = "|".join(_literal(_generated(rs + "-")) for rs in valid)
        return f"(?:{prefixes}){_K8S_HASH}{{5}}"
    # No ReplicaSet means no pods; the generic shape keeps the query valid and matches no other workload's.
    return f"{_literal(workload)}-{_K8S_HASH}{{6,10}}-{_K8S_HASH}{{5}}"


def render(template: str, namespace: str, workload: str, kind: str, replicasets: Sequence[str] = ()) -> str:
    """The PromQL for `template` with its slots filled. Callers pass validated names only; `replicasets` are
    a Deployment's ReplicaSet names as the API returned them."""
    return (
        CATALOGUE[template]
        .promql.replace("$pods", _pod_regex(workload, kind, replicasets))
        .replace("$ns", namespace)
        .replace("$workload", workload)
    )


def trend(values: list[float]) -> Literal["rising", "falling", "flat"]:
    """Direction from the first to the last sample, relative to the larger of the two."""
    first, last = values[0], values[-1]
    scale = max(abs(first), abs(last))
    if scale == 0 or abs(last - first) / scale < _TREND_THRESHOLD:
        return "flat"
    return "rising" if last > first else "falling"


def summarise_values(
    values: list[float],
) -> tuple[float, float, float, float, Literal["rising", "falling", "flat"], int] | None:
    """(min, max, last, mean, trend, points) over the finite samples, or None when there are none."""
    finite = [v for v in values if math.isfinite(v)]
    if not finite:
        return None
    return (
        round(min(finite), 6),
        round(max(finite), 6),
        round(finite[-1], 6),
        round(statistics.fmean(finite), 6),
        trend(finite),
        len(finite),
    )


def _label(name: str, value: object) -> str:
    text = str(value)
    pattern = OBJECT_NAME if name == "pod" else _CONTAINER
    return text if len(text) <= 253 and pattern.fullmatch(text) else untrusted_field(text, _LABEL_MAX_CHARS)


def _series(result: list[Any], keep: tuple[str, ...]) -> list[dict[str, Any]]:
    rows = []
    for item in result:
        try:
            values = [float(v) for _, v in item["values"]]
            metric = item["metric"]
        except (KeyError, TypeError, ValueError):
            raise FrameworkError("prometheus returned an unexpected series") from None
        stats = summarise_values(values)
        if stats is None:
            continue
        low, high, last, mean, direction, points = stats
        labels = {name: _label(name, metric[name]) for name in keep if name in metric}
        rows.append(
            {
                "labels": labels,
                "min": low,
                "max": high,
                "last": last,
                "mean": mean,
                "trend": direction,
                "points": points,
            }
        )
    return sorted(rows, key=lambda r: (-r["max"], sorted(r["labels"].items())))


async def handle(args: PromQueryArgs, ctx: "ToolContext") -> dict[str, Any]:
    """Validate the slots against the cluster, run the template over the window and summarise each series."""
    if ctx.settings.prometheus_url is None:
        raise ToolError("prom_query: Prometheus is not configured (SHERLOG_PROMETHEUS_URL)")
    if ctx.kube is None:
        raise FrameworkError("prom_query needs Kubernetes access to check its slots and none is configured")
    # A namespaced read of the workload also proves the namespace exists (404 otherwise), so no
    # cluster-scoped permission on namespaces is needed.
    kind, obj = await ctx.kube.read_workload(args.namespace, args.workload)
    replicasets: list[str] = []
    if kind == "Deployment":
        owned, _ = await ctx.kube.owned(kind, obj, args.namespace)
        replicasets = sorted(rs.metadata.name for rs in owned)

    template = CATALOGUE[args.template]
    query = render(args.template, args.namespace, args.workload, kind, replicasets)
    seconds = _WINDOW_S[args.window]
    step = max(_MIN_STEP_S, seconds // _POINTS)
    end = ctx.clock()
    start = end - timedelta(seconds=seconds)
    body = await get_json(
        "prometheus",
        ctx.settings.prometheus_url.rstrip("/") + "/api/v1/query_range",
        {
            "query": query,
            "start": str(start.timestamp()),
            "end": str(end.timestamp()),
            "step": f"{step}s",
            "timeout": f"{TIMEOUT_S:.0f}s",
        },
        TIMEOUT_S,
    )
    data = body.get("data")
    if body.get("status") != "success" or not isinstance(data, dict) or data.get("resultType") != "matrix":
        raise FrameworkError("prometheus returned an unexpected response")
    result = data.get("result")
    if not isinstance(result, list):
        raise FrameworkError("prometheus returned an unexpected response")

    rows = _series(result, template.labels)
    if not result:
        reason: str | None = f"no series matched; needs {template.needs}"
    elif not rows:
        reason = "every sample was NaN or Inf (for a ratio: nothing to divide by, e.g. no requests)"
    else:
        reason = None
    return {
        "template": args.template,
        "namespace": args.namespace,
        "workload": args.workload,
        "workload_kind": kind,
        "window": args.window,
        "step_s": step,
        "unit": template.unit,
        "query": query,
        "no_data": reason is not None,
        "no_data_reason": reason,
        "series_total": len(rows),
        "truncated": len(rows) > MAX_SERIES,
        "series": rows[:MAX_SERIES],
    }


def digest(data: dict[str, Any]) -> str:
    """Header with template, workload, window and unit, then one line of stats per series."""
    header = (
        f"prom_query {data['template']} {data['namespace']}/{data['workload']} ({data['workload_kind']}) "
        f"last {data['window']} step {data['step_s']}s unit={data['unit']}: "
    )
    if data["no_data"]:
        return digest_rows(header + f"no_data ({data['no_data_reason']})", [])
    header += f"{data['series_total']} series"
    rows = [
        (" ".join(f"{k}={v}" for k, v in s["labels"].items()) or "all")
        + " "
        + digest_fields(min=s["min"], max=s["max"], last=s["last"], mean=s["mean"], trend=s["trend"])
        for s in data["series"]
    ]
    return digest_rows(header, rows)
