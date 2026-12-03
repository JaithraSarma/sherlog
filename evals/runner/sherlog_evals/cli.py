"""`sherlog-eval`: run an arm over scenarios, or gate one summary against another."""

import argparse
import asyncio
import sys
from pathlib import Path

from pydantic import ValidationError

from sherlog.config import Settings
from sherlog_evals.compare import compare
from sherlog_evals.report import Summary
from sherlog_evals.runner import ARMS, run_arm
from sherlog_evals.scenario import select_scenarios

# Paths are relative to the repository root, where CI and the Makefile run.
DEFAULT_SCENARIO_DIR = Path("evals/scenarios")
# Untracked: committed results under evals/results/<arm>/ are refreshed only by naming them with --out.
DEFAULT_OUT = Path("evals/results/latest")


def _positive(text: str) -> int:
    value = int(text)
    if value < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return value


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="sherlog-eval", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)

    run = commands.add_parser("run", help="run an arm over scenarios on replayed tool fixtures")
    run.add_argument("--arm", choices=["baseline", "sherlog"], required=True)
    run.add_argument("--scenarios", default="smoke", help="smoke, all, or a glob over scenario ids")
    run.add_argument("--runs", type=_positive, default=1, help="runs per scenario")
    run.add_argument("--out", type=Path, help="output directory (default: evals/results/latest)")
    run.add_argument("--scenario-dir", type=Path, default=DEFAULT_SCENARIO_DIR)

    gate = commands.add_parser("compare", help="exit non-zero if NEW regresses against BASE")
    gate.add_argument("base", type=Path)
    gate.add_argument("new", type=Path)
    return parser


def _run(args: argparse.Namespace) -> int:
    if args.arm not in ARMS:
        print(f"sherlog-eval: the {args.arm} arm is not available yet", file=sys.stderr)
        return 2
    try:
        scenarios = select_scenarios(args.scenario_dir, args.scenarios)
    except (ValueError, ValidationError) as e:
        print(f"sherlog-eval: {e}", file=sys.stderr)
        return 2
    out = args.out or DEFAULT_OUT
    asyncio.run(run_arm(args.arm, scenarios, args.runs, out, settings=Settings()))
    written = ", ".join(
        str(out / name) for name in ("runs.jsonl", "summary.json", "summary.md", "timing.json")
    )
    print(f"wrote {written}")
    return 0


def _compare(args: argparse.Namespace) -> int:
    base = Summary.model_validate_json(args.base.read_text(encoding="utf-8"))
    new = Summary.model_validate_json(args.new.read_text(encoding="utf-8"))
    problems = compare(base, new)
    for problem in problems:
        print(f"FAIL {problem}")
    if problems:
        return 1
    print("compare: ok")
    return 0


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    return _run(args) if args.command == "run" else _compare(args)
