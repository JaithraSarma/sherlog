"""Records one benchmark live: break Online Boutique on the kind cluster, wait, fire a synthetic alert, run
the first sweep and the investigator against the live tools, and write what they saw.

    uv run --env-file .env python evals/live/record.py <benchmark-id> [--no-agent] [--keep]

Writes evals/scenarios/<id>-live.yaml (synthetic: false; the tool fixtures are the live gateway's redacted
responses, including the natural follow-up calls) and evals/cassettes/<id>-live/run-0.json (the
investigator's LLM turns), which `sherlog-eval run --arm sherlog --scenarios <id>-live` then replays offline.

Needs the cluster from scripts/dev-up.sh as the current kubectl context, SHERLOG_PROMETHEUS_URL and
SHERLOG_LOKI_URL (port-forwards), and for the agent a provider key. Loki templates are labelled by code
heuristics, as in the synthetic scenarios (no triage model), so a live run and its replay agree.

The benchmark's setup, fault and cleanup steps mutate the test cluster through kubectl and docker; Sherlog's
own tools stay read-only and never take part in them.
"""

import argparse
import asyncio
import json
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

from sherlog.config import Settings
from sherlog.integrations.alertmanager import workload_of
from sherlog.llm.budget import MemoryDailyBudget
from sherlog.llm.client import LLMClient
from sherlog.llm.limiter import RateLimiter
from sherlog.tools.gateway import ToolGateway
from sherlog.tools.kube import Kube
from sherlog.tools.recorder import MemoryRecorder
from sherlog.tools.registry import ToolContext, build_registry
from sherlog.verdict import FindingsLedger
from sherlog_evals.live import (
    ALERT_LEAD,
    CLUSTER,
    Benchmark,
    Step,
    existing_recordings,
    fill,
    fixtures,
    follow_up_calls,
    live_alert,
    load_benchmark,
    require_kind_context,
    scenario_document,
)
from sherlog_evals.runner import baseline_arm, session_id, sherlog_arm
from sherlog_evals.scenario import Scenario

ROOT = Path(__file__).resolve().parents[2]
BENCHMARKS = ROOT / "benchmarks"


def run(command: list[str], *, stdin: str | None = None) -> str:
    """Run a command against the test cluster; a failure stops the recording (nothing half-recorded)."""
    print("$", " ".join(command), flush=True)
    done = subprocess.run(command, input=stdin, capture_output=True, text=True, check=False)  # noqa: S603
    if done.returncode != 0:
        raise SystemExit(f"record: {command[0]} failed ({done.returncode}): {done.stderr.strip()}")
    return done.stdout


def kubectl(context: str, *args: str, stdin: str | None = None) -> str:
    # Every call names the context: the current one may change during a long recording.
    return run(["kubectl", "--context", context, *args], stdin=stdin)


def newest_pod(context: str, namespace: str) -> Any:
    def find(app: str) -> tuple[str, str]:
        listed = json.loads(
            kubectl(context, "get", "pods", "-n", namespace, "-l", f"app={app}", "-o", "json")
        )
        pods = sorted(listed["items"], key=lambda p: p["metadata"]["creationTimestamp"])
        if not pods:
            raise SystemExit(f"record: no pod labelled app={app} in {namespace}")
        return pods[-1]["metadata"]["name"], pods[-1]["metadata"]["uid"]

    return find


def execute(steps: list[Step], benchmark: Benchmark, directory: Path, context: str) -> None:
    resolve = newest_pod(context, benchmark.namespace)
    for step in steps:
        if step.kubectl is not None:
            kubectl(context, *[fill(a, resolve) for a in step.kubectl])
        elif step.docker is not None:
            run(["docker", *step.docker])
        elif step.sleep is not None:
            print(f"(waiting {step.sleep:.0f}s)", flush=True)
            time.sleep(step.sleep)
        else:
            verb, manifest = ("apply", step.apply) if step.apply is not None else ("delete", step.delete)
            text = fill((directory / str(manifest)).read_text(encoding="utf-8"), resolve)
            kubectl(context, verb, "-f", "-", stdin=text)


async def investigate(benchmark: Benchmark, settings: Settings, args: argparse.Namespace) -> Path:
    recorded_at = datetime.now(UTC)
    alert = live_alert(benchmark, recorded_at, newest_pod(args.context, benchmark.namespace))
    scenario = Scenario.model_validate(
        {
            "id": f"{benchmark.id}-live",
            "title": benchmark.title,
            "synthetic": False,
            "alert": alert.model_dump(by_alias=True),
            "expected": benchmark.expected.model_dump(),
            "fixtures": [],
        }
    )
    kube = Kube.from_environment(settings, context=args.context)
    tools = build_registry(settings)
    recorder = MemoryRecorder()
    gateway = ToolGateway(
        tools,
        list(tools),
        recorder,
        session_id(scenario.id, 0),
        ctx=ToolContext(settings=settings, kube=kube),
    )
    # The eval clock of the written scenario: findings are stamped as its replay will stamp them.
    now = alert.starts_at + ALERT_LEAD
    ledger = FindingsLedger(clock=lambda: now)
    if args.no_agent:
        output = await baseline_arm(scenario, 0, gateway, ledger)
    else:
        client = LLMClient(settings, daily_budget=MemoryDailyBudget(settings), limiter=RateLimiter(settings))
        arm = sherlog_arm(client, args.provider, ROOT / "evals" / "cassettes", "record")
        output = await arm(scenario, 0, gateway, ledger)
    verdict = output.verdict
    if verdict is None:
        print("no verdict")
    else:
        print(f"verdict: {verdict.primary_category} culprit={verdict.culprit} source={verdict.source}")

    workload = workload_of(alert) or benchmark.workload
    for name in [workload, *benchmark.also]:
        kind, _ = await kube.read_workload(benchmark.namespace, name)
        listed = json.loads(
            kubectl(args.context, "get", "pods", "-n", benchmark.namespace, "-l", f"app={name}", "-o", "json")
        )
        pods = [p["metadata"]["name"] for p in listed["items"]]
        for tool, call_args in follow_up_calls(benchmark.namespace, name, kind, pods):
            await gateway.call(tool, call_args)

    document = scenario_document(benchmark, alert, fixtures(recorder.records))
    header = "".join(
        f"# {line}\n"
        for line in [
            f"Live recording of benchmarks/{benchmark.id} ({benchmark.live}) at {recorded_at.isoformat()}.",
            *benchmark.notes.strip().splitlines(),
            "Fixtures are the live gateway's redacted responses; written by evals/live/record.py.",
        ]
    )
    path = ROOT / "evals" / "scenarios" / f"{scenario.id}.yaml"
    body = yaml.safe_dump(document, sort_keys=False, default_flow_style=False, width=110, allow_unicode=False)
    path.write_text(header + body, encoding="utf-8", newline="\n")
    return path


def current_context() -> str:
    return run(["kubectl", "config", "current-context"]).strip()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="record", description=__doc__.split("\n\n")[0])
    parser.add_argument("benchmark", help="a directory name under benchmarks/")
    parser.add_argument("--context", default=f"kind-{CLUSTER}", help="the kind cluster's kubectl context")
    parser.add_argument("--no-agent", action="store_true", help="record the baseline's sweep only (no LLM)")
    parser.add_argument("--provider", default="groq", help="the provider to pin (no fallback)")
    parser.add_argument("--keep", action="store_true", help="leave the fault in place (skip cleanup)")
    parser.add_argument(
        "--cleanup-only", action="store_true", help="only remove the fault: no investigation, nothing written"
    )
    parser.add_argument("--force", action="store_true", help="replace an existing <id>-live recording")
    args = parser.parse_args(argv)

    directory = BENCHMARKS / args.benchmark
    benchmark = load_benchmark(directory)
    try:
        require_kind_context(current_context(), args.context)
    except ValueError as e:
        print(f"record: {e}", file=sys.stderr)
        return 2
    if args.cleanup_only:
        execute(benchmark.cleanup, benchmark, directory, args.context)
        return 0
    existing = existing_recordings(ROOT, benchmark.id)
    if existing and not args.force:
        names = ", ".join(p.relative_to(ROOT).as_posix() for p in existing)
        print(f"record: {names} already exist; pass --force to replace them", file=sys.stderr)
        return 2
    settings = Settings()
    if settings.prometheus_url is None or settings.loki_url is None:
        print(
            "record: set SHERLOG_PROMETHEUS_URL and SHERLOG_LOKI_URL (see scripts/dev-up.sh)", file=sys.stderr
        )
        return 2
    ready = ("--for=condition=Available", "deployment", "--all", "--timeout=5m")
    kubectl(args.context, "wait", "-n", benchmark.namespace, *ready)
    try:
        # Setup is inside the try: a step that fails halfway still gets the cleanup.
        execute(benchmark.setup, benchmark, directory, args.context)
        execute(benchmark.fault, benchmark, directory, args.context)
        print(f"(fault injected; settling {benchmark.settle_s}s)", flush=True)
        time.sleep(benchmark.settle_s)
        path = asyncio.run(investigate(benchmark, settings, args))
        print(f"wrote {path}")
    finally:
        if not args.keep:
            execute(benchmark.cleanup, benchmark, directory, args.context)
    return 0


if __name__ == "__main__":
    sys.exit(main())
