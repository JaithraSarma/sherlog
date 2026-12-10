"""Live benchmark definitions (`benchmarks/<id>/benchmark.yaml`) and the pure parts of recording one.

A benchmark says how to break Online Boutique on a kind cluster (kubectl patches, manifests to apply,
Chaos Mesh resources), how long to let the fault settle, what alert to fire, and what a correct
investigation concludes. `evals/live/record.py` runs it and writes a `<id>-live` scenario (synthetic: false)
whose fixtures are what the live tools returned, plus the LLM cassette of the recorded investigation.
"""

import re
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Literal, Self

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

from sherlog.integrations.alertmanager import Alert
from sherlog.tools import prom
from sherlog.tools.recorder import ToolCallRecord
from sherlog_evals.scenario import SCENARIO_ID, Expected

# The kind cluster scripts/dev-up.sh creates; record.py acts only through its context.
CLUSTER = "sherlog"
# The alert is dated this long before the recording starts, so the eval clock (alert start + 5 min, see
# `runner.eval_clock`) is the moment the investigation ran.
ALERT_LEAD = timedelta(minutes=5)
# `{pod:<app>}` and `{pod_uid:<app>}`: the newest pod labelled app=<app> in the benchmark's namespace.
_PLACEHOLDER = re.compile(r"\{(pod|pod_uid):([a-z0-9-]+)\}")


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Step(_Strict):
    """One action against the test cluster (never against anything Sherlog investigates in production):
    exactly one of `kubectl` (arguments), `apply`/`delete` (a manifest beside benchmark.yaml, placeholders
    filled), `docker` (arguments, for kind node containers) or `sleep` (seconds)."""

    kubectl: list[str] | None = None
    apply: str | None = None
    delete: str | None = None
    docker: list[str] | None = None
    sleep: float | None = Field(default=None, gt=0)

    @model_validator(mode="after")
    def _exactly_one(self) -> Self:
        given = [name for name in ("kubectl", "apply", "delete", "docker", "sleep") if getattr(self, name)]
        if len(given) != 1:
            raise ValueError(f"a step needs exactly one action, got {given or 'none'}")
        return self


class AlertTemplate(_Strict):
    alertname: str
    labels: dict[str, str]
    annotations: dict[str, str] = {}


class Benchmark(_Strict):
    id: str = Field(pattern=SCENARIO_ID)
    title: str
    # faithful: the live fault is the synthetic scenario's; approximate: same category, different mechanism
    # (said in `notes`), so the recording is its own scenario, never a stand-in for the synthetic one.
    live: Literal["faithful", "approximate"]
    notes: str
    namespace: str = "boutique"
    # Workload the alert is about; its pods, logs and metrics are recorded as follow-ups.
    workload: str
    # Other workloads whose describe, logs and metrics a reader would naturally check.
    also: list[str] = []
    settle_s: int = Field(ge=0)
    setup: list[Step] = []
    fault: list[Step] = []
    cleanup: list[Step] = []
    alert: AlertTemplate
    expected: Expected


def load_benchmark(directory: Path) -> Benchmark:
    """`directory/benchmark.yaml`, whose id must be the directory's name; manifests it names must exist."""
    benchmark = Benchmark.model_validate(
        yaml.safe_load((directory / "benchmark.yaml").read_text(encoding="utf-8"))
    )
    if benchmark.id != directory.name:
        raise ValueError(f"{directory.name}/benchmark.yaml holds benchmark {benchmark.id}")
    for step in [*benchmark.setup, *benchmark.fault, *benchmark.cleanup]:
        for manifest in (step.apply, step.delete):
            if manifest is not None and not (directory / manifest).is_file():
                raise ValueError(f"{benchmark.id}: no manifest {manifest}")
    return benchmark


def fill(text: str, newest_pod: Callable[[str], tuple[str, str]]) -> str:
    """`text` with each placeholder replaced; `newest_pod(app)` answers (name, uid)."""

    def one(match: re.Match[str]) -> str:
        name, uid = newest_pod(match.group(2))
        return name if match.group(1) == "pod" else uid

    return _PLACEHOLDER.sub(one, text)


def live_alert(
    benchmark: Benchmark, recorded_at: datetime, newest_pod: Callable[[str], tuple[str, str]]
) -> Alert:
    """The synthetic alert record.py fires, dated `ALERT_LEAD` before the recording."""
    labels = {
        "alertname": benchmark.alert.alertname,
        "namespace": benchmark.namespace,
        **{k: fill(v, newest_pod) for k, v in benchmark.alert.labels.items()},
    }
    return Alert(
        status="firing",
        labels=labels,
        annotations={k: fill(v, newest_pod) for k, v in benchmark.alert.annotations.items()},
        startsAt=recorded_at - ALERT_LEAD,
        fingerprint=f"live-{benchmark.id}-{int(recorded_at.timestamp())}",
    )


def follow_up_calls(
    namespace: str, workload: str, kind: str, pods: list[str]
) -> list[tuple[str, dict[str, Any]]]:
    """The calls a reader of the first sweep would naturally make about `workload` (as for synthetic
    scenarios), so replays of other runs do not report them as missing data."""
    calls: list[tuple[str, dict[str, Any]]] = [
        ("kube_events", {"namespace": namespace}),
        ("kube_events", {"namespace": namespace, "workload": workload}),
        ("kube_describe", {"namespace": namespace, "name": workload}),
        ("kube_describe", {"namespace": namespace, "kind": kind, "name": workload}),
        *[("kube_describe", {"namespace": namespace, "kind": "Pod", "name": pod}) for pod in pods],
        ("dependency_graph", {"namespace": namespace, "workload": workload}),
        *[("loki_query", {"namespace": namespace, "workload": workload, "window": w}) for w in ("15m", "1h")],
    ]
    calls += [
        ("prom_query", {"template": t, "namespace": namespace, "workload": workload, "window": w})
        for t in prom.CATALOGUE
        for w in ("15m", "1h")
    ]
    return calls


def fixtures(records: list[ToolCallRecord]) -> list[dict[str, Any]]:
    """Recorded calls as scenario fixtures: one per distinct (tool, args), first answer kept."""
    seen: set[str] = set()
    out = []
    for rec in records:
        key = f"{rec.tool} {sorted(rec.args.items())}"
        if key in seen:
            continue
        seen.add(key)
        entry: dict[str, Any] = {"tool": rec.tool, "args": rec.args, "response": rec.response}
        if rec.is_error:
            entry["is_error"] = True
        out.append(entry)
    return out


def scenario_document(benchmark: Benchmark, alert: Alert, entries: list[dict[str, Any]]) -> dict[str, Any]:
    """The `<id>-live` scenario: the benchmark's expectations, the alert fired and the recorded fixtures."""
    return {
        "id": f"{benchmark.id}-live",
        "title": f"{benchmark.title} (live recording)",
        "synthetic": False,
        "tags": ["live", benchmark.live],
        "alert": alert.model_dump(mode="json", by_alias=True, exclude_defaults=True),
        "expected": benchmark.expected.model_dump(mode="json", exclude_defaults=True),
        "fixtures": entries,
    }


def require_kind_context(current: str, expected: str) -> None:
    """Refuse every cluster but the local kind one: benchmark steps break things on purpose."""
    if not expected.startswith("kind-"):
        raise ValueError(f"context {expected} is not a kind cluster's; benchmarks only run on kind")
    if current != expected:
        raise ValueError(
            f"the current kubectl context is {current}, not {expected}; switch with "
            f"kubectl config use-context {expected} (scripts/dev-up.sh creates it)"
        )


def existing_recordings(root: Path, benchmark_id: str) -> list[Path]:
    """The `<id>-live` scenario and cassette a recording would overwrite, where they exist."""
    paths = [
        root / "evals" / "scenarios" / f"{benchmark_id}-live.yaml",
        root / "evals" / "cassettes" / f"{benchmark_id}-live" / "run-0.json",
    ]
    return [p for p in paths if p.exists()]
