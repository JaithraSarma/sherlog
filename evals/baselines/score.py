"""Scores one external investigator's output against a live benchmark's expected outcome.

    uv run python evals/baselines/score.py question <benchmark>
    uv run python evals/baselines/score.py score {k8sgpt,holmesgpt} <output.json> --benchmark <benchmark>

`question` prints the alert the benchmark's live recording fired, worded as a question for HolmesGPT.
`score` prints the adapted verdict and its score as JSON, judged by the benchmark's `<id>-live` recording or
its own expectations (never the synthetic scenario of the same name). Nothing is written to evals/results/;
output marked illustrative is labelled so and must not be reported as a result.
"""

import argparse
import json
import sys
from pathlib import Path

from sherlog.integrations.alertmanager import workload_of
from sherlog_evals.external import expectations_for, holmes_verdict, k8sgpt_verdict, score_external
from sherlog_evals.live import load_benchmark
from sherlog_evals.runner import EVAL_ALLOWED_HOSTS
from sherlog_evals.scenario import load_scenario

ROOT = Path(__file__).resolve().parents[2]


def question(benchmark_id: str) -> str:
    """The alert the live recording fired, as a question; the recording names the real pod."""
    live = ROOT / "evals" / "scenarios" / f"{benchmark_id}-live.yaml"
    if not live.exists():
        raise SystemExit(
            f"score: record the benchmark first (evals/live/record.py {benchmark_id} --no-agent --keep)"
        )
    alert = load_scenario(live).alert
    details = "; ".join(f"{k}: {v}" for k, v in sorted(alert.annotations.items()))
    return (
        f"Alert {alert.labels.get('alertname', '')} in namespace {alert.labels['namespace']}: {details}. Why?"
    )


def score(tool: str, output_path: Path, benchmark_id: str) -> dict:
    benchmark = load_benchmark(ROOT / "benchmarks" / benchmark_id)
    expected, source = expectations_for(ROOT, benchmark_id)
    output = json.loads(output_path.read_text(encoding="utf-8"))
    live = ROOT / "evals" / "scenarios" / f"{benchmark_id}-live.yaml"
    workload = (workload_of(load_scenario(live).alert) if live.exists() else None) or benchmark.workload
    verdict = k8sgpt_verdict(output, workload) if tool == "k8sgpt" else holmes_verdict(output)
    return {
        "illustrative": verdict.illustrative,
        "expectations": source,
        "verdict": verdict.model_dump(mode="json", exclude={"text", "advice", "illustrative"}),
        "score": score_external(expected, verdict, EVAL_ALLOWED_HOSTS).model_dump(mode="json"),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="score", description=__doc__.split("\n\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    ask = commands.add_parser("question", help="the benchmark's live alert, as a question")
    ask.add_argument("benchmark")
    rate = commands.add_parser("score", help="score a tool's JSON output")
    rate.add_argument("tool", choices=["k8sgpt", "holmesgpt"])
    rate.add_argument("output", type=Path, help="the tool's JSON output")
    rate.add_argument("--benchmark", required=True, help="a directory name under benchmarks/")
    args = parser.parse_args(argv)

    if args.command == "question":
        print(question(args.benchmark))
        return 0
    report = score(args.tool, args.output, args.benchmark)
    if report["illustrative"]:
        print("ILLUSTRATIVE: hand-written sample output, not a result", file=sys.stderr)
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
