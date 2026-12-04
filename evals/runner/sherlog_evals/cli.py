"""`sherlog-eval`: run an arm over scenarios, or gate one summary against another."""

import argparse
import asyncio
import sys
from pathlib import Path

from pydantic import ValidationError

from sherlog.config import Settings
from sherlog.llm.budget import MemoryDailyBudget
from sherlog.llm.client import LLMClient
from sherlog.llm.limiter import RateLimiter
from sherlog_evals.compare import compare
from sherlog_evals.report import Summary
from sherlog_evals.runner import ARMS, STALE_LLM_CASSETTE, Arm, run_arm, sherlog_arm
from sherlog_evals.scenario import select_scenarios

# Paths are relative to the repository root, where CI and the Makefile run.
DEFAULT_SCENARIO_DIR = Path("evals/scenarios")
# Untracked: committed results under evals/results/<arm>/ are refreshed only by naming them with --out.
DEFAULT_OUT = Path("evals/results/latest")
DEFAULT_CASSETTE_DIR = Path("evals/cassettes")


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
    run.add_argument(
        "--record",
        action="store_true",
        help="sherlog arm: call the provider live and save its turns as LLM cassettes (default: replay)",
    )
    run.add_argument("--provider", default="groq", help="sherlog arm: the provider to pin (no fallback)")
    run.add_argument("--cassette-dir", type=Path, default=DEFAULT_CASSETTE_DIR)

    gate = commands.add_parser("compare", help="exit non-zero if NEW regresses against BASE")
    gate.add_argument("base", type=Path)
    gate.add_argument("new", type=Path)
    return parser


def _arm(args: argparse.Namespace, settings: Settings) -> Arm:
    if args.arm != "sherlog":
        return ARMS[args.arm]
    # A fresh daily budget and limiter: an eval process is the only user of the quota while it runs.
    client = LLMClient(settings, daily_budget=MemoryDailyBudget(settings), limiter=RateLimiter(settings))
    return sherlog_arm(client, args.provider, args.cassette_dir, "record" if args.record else "replay")


def _run(args: argparse.Namespace) -> int:
    if args.record and args.arm != "sherlog":
        print("sherlog-eval: --record only applies to the sherlog arm", file=sys.stderr)
        return 2
    try:
        scenarios = select_scenarios(args.scenario_dir, args.scenarios)
    except (ValueError, ValidationError) as e:
        print(f"sherlog-eval: {e}", file=sys.stderr)
        return 2
    out = args.out or DEFAULT_OUT
    settings = Settings()
    try:
        summary = asyncio.run(
            run_arm(args.arm, scenarios, args.runs, out, settings=settings, arm=_arm(args, settings))
        )
    except STALE_LLM_CASSETTE as e:
        print(f"sherlog-eval: re-record required: {e}", file=sys.stderr)
        return 1
    unrecorded = [s.scenario_id for s in summary.scenarios if s.not_recorded]
    if unrecorded:
        print(f"not recorded (not scored): {', '.join(unrecorded)}")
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
