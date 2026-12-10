"""`sherlog-eval`: run an arm over scenarios, seed incident memory from their ground truth, or gate one
summary against another."""

import argparse
import asyncio
import sys
from pathlib import Path

from pydantic import ValidationError

from sherlog.config import Settings, SettingsError, load_settings
from sherlog.errors import FrameworkError
from sherlog.llm.budget import MemoryDailyBudget
from sherlog.llm.client import LLMClient
from sherlog.llm.limiter import RateLimiter
from sherlog.memory.embed import CloudflareEmbedder, Embedder, HashEmbedder
from sherlog_evals.compare import compare
from sherlog_evals.memory import leave_one_out, load_seed, seed_entries, write_seed
from sherlog_evals.report import Summary
from sherlog_evals.runner import ARMS, STALE_LLM_CASSETTE, Arm, run_arm, sherlog_arm
from sherlog_evals.scenario import select_scenarios

# Paths are relative to the repository root, where CI and the Makefile run.
DEFAULT_SCENARIO_DIR = Path("evals/scenarios")
# Untracked: committed results under evals/results/<arm>/ are refreshed only by naming them with --out.
DEFAULT_OUT = Path("evals/results/latest")
DEFAULT_CASSETTE_DIR = Path("evals/cassettes")
DEFAULT_MEMORY_DIR = Path("evals/memory")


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
    run.add_argument(
        "--memory",
        choices=["off", "hash", "cf"],
        default="off",
        help="sherlog arm: incident memory seeded leave-one-out from evals/memory/<embedder>.json "
        "(use a separate --cassette-dir: memory changes the prompts)",
    )
    run.add_argument("--memory-seed", type=Path, help="seed file (default: evals/memory/<embedder>.json)")

    seed = commands.add_parser(
        "seed-memory", help="embed every scenario's ground truth as an incident memory"
    )
    seed.add_argument("--embedder", choices=["hash", "cf"], required=True)
    seed.add_argument("--scenario-dir", type=Path, default=DEFAULT_SCENARIO_DIR)
    seed.add_argument("--out", type=Path, help="seed file (default: evals/memory/<embedder>.json)")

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


def _embedder(name: str, settings: Settings) -> Embedder:
    return HashEmbedder() if name == "hash" else CloudflareEmbedder.from_settings(settings)


def _seed_path(embedder: str, given: Path | None) -> Path:
    return given or DEFAULT_MEMORY_DIR / f"{embedder}.json"


def _run(args: argparse.Namespace) -> int:
    if args.record and args.arm != "sherlog":
        print("sherlog-eval: --record only applies to the sherlog arm", file=sys.stderr)
        return 2
    if args.memory != "off" and args.arm != "sherlog":
        print("sherlog-eval: --memory only applies to the sherlog arm", file=sys.stderr)
        return 2
    try:
        scenarios = select_scenarios(args.scenario_dir, args.scenarios)
    except (ValueError, ValidationError) as e:
        print(f"sherlog-eval: {e}", file=sys.stderr)
        return 2
    out = args.out or DEFAULT_OUT
    try:
        settings = load_settings()
    except SettingsError as e:
        print(f"sherlog-eval: {e}", file=sys.stderr)
        return 2
    memory = None
    arm_name = args.arm
    if args.memory != "off":
        try:
            embedder = _embedder(args.memory, settings)
            seed = load_seed(_seed_path(args.memory, args.memory_seed), embedder)
        except (OSError, ValueError) as e:
            print(f"sherlog-eval: {e}", file=sys.stderr)
            return 2
        try:
            # One embedding up front, so bad credentials stop the run with one line instead of failing every
            # scenario as a framework error.
            asyncio.run(embedder.embed(["category:unknown"]))
        except FrameworkError as e:
            print(f"sherlog-eval: {e}", file=sys.stderr)
            return 1
        memory = leave_one_out(seed, embedder)
        settings = settings.model_copy(update={"memory_enabled": True})
        # Named apart, so a memory run's results can never be compared as if they were the plain arm's.
        arm_name = f"{args.arm}+memory-{args.memory}"
    try:
        summary = asyncio.run(
            run_arm(
                arm_name,
                scenarios,
                args.runs,
                out,
                settings=settings,
                arm=_arm(args, settings),
                memory=memory,
            )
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


def _seed_memory(args: argparse.Namespace) -> int:
    try:
        scenarios = select_scenarios(args.scenario_dir, "all")
        embedder = _embedder(args.embedder, load_settings())
    except (ValueError, ValidationError) as e:
        print(f"sherlog-eval: {e}", file=sys.stderr)
        return 2
    try:
        entries = asyncio.run(seed_entries(scenarios, embedder))
    except FrameworkError as e:
        print(f"sherlog-eval: {e}", file=sys.stderr)
        return 1
    path = _seed_path(args.embedder, args.out)
    write_seed(path, entries)
    print(f"wrote {len(entries)} memories ({len(scenarios) - len(entries)} scenarios give none) to {path}")
    return 0


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if args.command == "run":
        return _run(args)
    if args.command == "seed-memory":
        return _seed_memory(args)
    return _compare(args)
