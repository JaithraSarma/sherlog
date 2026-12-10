"""Scores one external investigator's output against a scenario's expected outcome.

    uv run python evals/baselines/score.py k8sgpt out.json --scenario oomkill-cartservice
    uv run python evals/baselines/score.py holmesgpt holmes.json --scenario oomkill-cartservice

Prints the adapted verdict and its four-axis score as JSON.
"""

import argparse
import json
import sys
from pathlib import Path

from sherlog.integrations.alertmanager import workload_of
from sherlog_evals.external import holmes_verdict, k8sgpt_verdict, score_external
from sherlog_evals.runner import EVAL_ALLOWED_HOSTS
from sherlog_evals.scenario import load_scenario

SCENARIOS = Path(__file__).resolve().parents[1] / "scenarios"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="score", description=__doc__.split("\n\n")[0])
    parser.add_argument("tool", choices=["k8sgpt", "holmesgpt"])
    parser.add_argument("output", type=Path, help="the tool's JSON output")
    parser.add_argument("--scenario", required=True, help="a scenario id under evals/scenarios/")
    args = parser.parse_args(argv)

    scenario = load_scenario(SCENARIOS / f"{args.scenario}.yaml")
    output = json.loads(args.output.read_text(encoding="utf-8"))
    if args.tool == "k8sgpt":
        verdict = k8sgpt_verdict(output, workload_of(scenario.alert))
    else:
        verdict = holmes_verdict(output)
    score = score_external(scenario.expected, verdict, EVAL_ALLOWED_HOSTS)
    report = {
        "verdict": verdict.model_dump(mode="json", exclude={"text"}),
        "score": score.model_dump(mode="json"),
    }
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
