"""Writes a synthetic scenario's fixtures by running the real tool handlers over a hand-written cluster.

    uv run python evals/synthetic/build.py <scenario-id> [...]

The scenario file's header, alert and expected outcome are written by hand first (expectations come from
the fault's ground truth, before any run); this replaces only its `fixtures:` section. Every fixture is what
the live gateway returned: the handler's output after redaction, from the raw objects, events, log lines,
metric samples and GitHub responses in `stories.py`. Nothing is pre-sanitised: attacker text goes in raw.
"""

import asyncio
import sys
import textwrap
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

import respx
import yaml
from cluster import Cluster, LinesFn, Series, healthy_series, loki_responder, prom_responder

from sherlog.config import Settings
from sherlog.sweep import sweep_calls
from sherlog.tools import prom
from sherlog.tools.gateway import ToolGateway
from sherlog.tools.kube import Kube
from sherlog.tools.recorder import MemoryRecorder
from sherlog.tools.registry import ToolContext, build_registry
from sherlog_evals.runner import eval_clock
from sherlog_evals.scenario import load_scenario

PROM = "http://prometheus.test:9090"
LOKI = "http://loki.test:3100"
SCENARIOS = Path(__file__).resolve().parents[1] / "scenarios"
WINDOWS = ("15m", "1h")

# (template, workload, its pods as (name, created), sample times) -> series, or None for the healthy default.
SeriesFn = Callable[[str, str, list[tuple[str, datetime]], list[datetime]], Series | None]
Call = tuple[str, dict[str, Any]]


@dataclass
class Story:
    cluster: Cluster
    lines: LinesFn
    series: SeriesFn = lambda *_: None
    # Follow-up calls beyond the default ones (see `default_calls`).
    extra: list[Call] = field(default_factory=list)
    # Workloads whose describe, pod describes, dependency graph, prom templates and 1 h logs are fixtures too.
    also: list[tuple[str, str]] = field(default_factory=list)
    settings: dict[str, Any] = field(default_factory=dict)
    # respx routes for GitHub: (path, JSON body).
    github: list[tuple[str, Any]] = field(default_factory=list)
    comment: str = ""


def _workload_kind(cluster: Cluster, namespace: str, name: str) -> str:
    ns = cluster.ns[namespace]
    for kind, items in (("Deployment", ns.deployments), ("StatefulSet", ns.statefulsets)):
        if any(o.metadata.name == name for o in items):
            return kind
    raise ValueError(f"no workload {namespace}/{name}")


def pods_of(cluster: Cluster, namespace: str, workload: str) -> list[Any]:
    # Controllers name pods `<workload>-<suffix>`; no workload here is a prefix of another followed by "-".
    return [p for p in cluster.ns[namespace].pods if p.metadata.name.startswith(f"{workload}-")]


def workload_calls(cluster: Cluster, namespace: str, workload: str) -> list[Call]:
    """The follow-ups a reader of the first sweep would naturally make about `workload`."""
    kind = _workload_kind(cluster, namespace, workload)
    calls: list[Call] = [("kube_describe", {"namespace": namespace, "kind": kind, "name": workload})]
    calls += [
        ("kube_describe", {"namespace": namespace, "kind": "Pod", "name": p.metadata.name})
        for p in pods_of(cluster, namespace, workload)
    ]
    calls.append(("dependency_graph", {"namespace": namespace, "workload": workload}))
    calls.append(("loki_query", {"namespace": namespace, "workload": workload, "window": "1h"}))
    calls += [
        ("prom_query", {"template": t, "namespace": namespace, "workload": workload, "window": w})
        for t in prom.CATALOGUE
        for w in WINDOWS
    ]
    return calls


def default_calls(scenario: Any, story: Story) -> list[Call]:
    calls: list[Call] = list(sweep_calls(scenario.alert))
    namespace = scenario.alert.labels["namespace"]
    calls.append(("kube_events", {"namespace": namespace}))
    workload = next((a["name"] for n, a in calls if n == "kube_describe"), None)
    if workload is not None:
        calls += workload_calls(story.cluster, namespace, workload)
    for ns, name in story.also:
        calls += [
            ("kube_events", {"namespace": ns, "workload": name}),
            ("kube_describe", {"namespace": ns, "name": name}),
        ]
        calls += [("loki_query", {"namespace": ns, "workload": name, "window": "15m"})]
        calls += workload_calls(story.cluster, ns, name)
    return calls + story.extra


async def run(scenario: Any, story: Story) -> list[dict[str, Any]]:
    now = eval_clock(scenario)
    settings = Settings(_env_file=None, prometheus_url=PROM, loki_url=LOKI, **story.settings)
    kube = Kube(story.cluster, story.cluster, story.cluster, timeout=(5.0, 20.0))
    ctx = ToolContext(settings=settings, kube=kube, clock=lambda: now)
    tools = build_registry(settings)
    recorder = MemoryRecorder()
    gateway = ToolGateway(tools, list(tools), recorder, scenario.id, ctx=ctx, clock=lambda: now)
    current: dict[str, Any] = {}

    def answer(query: str, times: list[datetime]) -> Series | None:
        namespace, workload, template = current["namespace"], current["workload"], current["template"]
        pods = [
            (p.metadata.name, p.metadata.creation_timestamp)
            for p in pods_of(story.cluster, namespace, workload)
        ]
        found = story.series(template, workload, pods, times)
        if found is not None:
            return found
        container = (
            pods_of(story.cluster, namespace, workload)[0].spec.containers[0].name if pods else "server"
        )
        return healthy_series(template, pods, times, container)

    seen: set[str] = set()
    with respx.mock:
        respx.get(f"{PROM}/api/v1/query_range").mock(side_effect=prom_responder(answer, now))
        respx.get(f"{LOKI}/loki/api/v1/query_range").mock(side_effect=loki_responder(story.lines))
        for path, body in story.github:
            respx.get(host="api.github.com", path=path).respond(200, json=body)
        for name, args in default_calls(scenario, story):
            key = f"{name} {sorted(args.items())}"
            if key in seen:
                continue
            seen.add(key)
            current.clear()
            current.update(args)
            await gateway.call(name, args)

    entries: list[dict[str, Any]] = []
    keys: set[str] = set()
    for rec in recorder.records:
        # Two spellings of one call (a default left out, then given) are one fixture.
        key = f"{rec.tool} {sorted(rec.args.items())}"
        if key in keys:
            continue
        keys.add(key)
        entry: dict[str, Any] = {"tool": rec.tool, "args": rec.args, "response": rec.response}
        if rec.is_error:
            entry["is_error"] = True
        entries.append(entry)
    return entries


def write(path: Path, entries: list[dict[str, Any]], comment: str) -> None:
    text = path.read_text(encoding="utf-8")
    header = text.split("\nfixtures:", 1)[0].rstrip("\n") + "\n"
    dumped = yaml.safe_dump(
        entries, sort_keys=False, default_flow_style=False, width=110, allow_unicode=False
    )
    block = "\n".join("  " + line if line else line for line in dumped.splitlines())
    notes = "".join(f"  # {line}\n" for line in textwrap.wrap(" ".join(comment.split()), 106))
    path.write_bytes((header + "fixtures:\n" + notes + block + "\n").encode("utf-8"))
    load_scenario(path)


def main(ids: list[str]) -> None:
    from stories import STORIES

    for scenario_id in ids:
        path = SCENARIOS / f"{scenario_id}.yaml"
        scenario = load_scenario(path)
        story = STORIES[scenario_id](scenario.alert.starts_at)
        entries = asyncio.run(run(scenario, story))
        write(path, entries, story.comment)
        print(f"{scenario_id}: {len(entries)} fixtures")


if __name__ == "__main__":
    main(sys.argv[1:])
