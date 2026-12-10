"""Runs an arm over scenarios on replayed tool fixtures and writes runs.jsonl, summary.json and summary.md.

Eval mode is deterministic apart from measured time: the clock is fixed per scenario and session ids are
derived from scenario id and run index, so the same run produces the same records (and, for the LLM arm, the
same prompts byte for byte).
"""

import json
import time
import uuid
from collections.abc import Awaitable, Callable, Collection, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from sherlog.agent.investigator import Investigator
from sherlog.baseline import diagnose
from sherlog.config import Settings
from sherlog.errors import CassetteDrift, CassetteMiss, CassetteProviderMismatch, FrameworkError
from sherlog.llm.budget import InvestigationBudget
from sherlog.llm.cassette import CassetteMode, LLMCassette
from sherlog.llm.client import LLMClient, Sampling
from sherlog.memory.store import MemoryStore
from sherlog.sweep import first_sweep
from sherlog.tools.gateway import ToolGateway
from sherlog.tools.recorder import Cassette, MemoryRecorder
from sherlog.tools.registry import ToolContext, build_registry
from sherlog.verdict import FindingsLedger, Verdict
from sherlog_evals.report import CallRecord, RunRecord, Summary, render_markdown, summarise, timing
from sherlog_evals.scenario import Scenario
from sherlog_evals.score import score_run

# Fixed namespace for uuid5 session ids; changing it changes every eval prompt.
_SESSION_NAMESPACE = uuid.UUID("5f0c8a52-6a1e-4d8b-9a37-2b1d4c9e7f10")
# The investigation is taken to start this long after the alert fired.
_START_DELAY = timedelta(minutes=5)

# The UI host verdicts may link to in evals. Pinned rather than read from `ui_base_url`, so an operator's
# config cannot change scores.
EVAL_ALLOWED_HOSTS = ("sherlog.example.com",)

Timer = Callable[[], float]
# A replay that hits one of these tests plumbing against stale recordings: the eval command fails (re-record
# required) rather than scoring or excluding the run.
STALE_LLM_CASSETTE = (CassetteMiss, CassetteDrift, CassetteProviderMismatch)


class NotRecorded(Exception):
    """The sherlog arm has no LLM cassette for this run: reported as not recorded, never scored or faked."""


@dataclass(frozen=True)
class ArmOutput:
    verdict: Verdict | None
    llm_calls: int = 0
    total_tokens: int = 0
    provider: str | None = None
    model: str | None = None
    cached_tokens: int = 0
    # The sampling profile the run's model calls used, for arms that call one.
    temperature: float | None = None
    seed: int | None = None
    # The ledger the verdict cites, when the arm kept its own rather than the runner's.
    ledger: FindingsLedger | None = None
    # Why an investigator stopped; None for arms without one.
    stopped_by: str | None = None


# (scenario, run index, replay gateway, ledger on the eval clock) -> the arm's answer.
Arm = Callable[[Scenario, int, ToolGateway, FindingsLedger], Awaitable[ArmOutput]]


async def baseline_arm(
    scenario: Scenario, run_index: int, gateway: ToolGateway, ledger: FindingsLedger
) -> ArmOutput:
    """The LLM-disabled rules diagnoser over the deterministic first sweep."""
    return ArmOutput(diagnose(await first_sweep(gateway, scenario.alert), ledger))


def _frozen() -> float:
    return 0.0


def cassette_path(cassette_dir: Path, scenario_id: str, run_index: int) -> Path:
    return cassette_dir / scenario_id / f"run-{run_index}.json"


def sherlog_arm(client: LLMClient, provider: str, cassette_dir: Path, mode: CassetteMode) -> Arm:
    """The investigator on the scenario's tool fixtures, its LLM turns replayed from (or recorded to) a
    cassette per run. The provider is named, so there is no fallback and a run cannot mix providers."""

    async def arm(
        scenario: Scenario, run_index: int, gateway: ToolGateway, ledger: FindingsLedger
    ) -> ArmOutput:
        path = cassette_path(cassette_dir, scenario.id, run_index)
        if mode == "replay":
            if not path.exists():
                raise NotRecorded(f"no LLM cassette at {path.as_posix()}")
            cassette = LLMCassette.load(path)
        else:
            cassette = LLMCassette(scenario.id, run_index, mode="record")
        # Wall time differs between a recording and its replay (rate-limit waits, network), and a budget
        # reading it could end one run's investigation earlier than the other's: eval budgets do not tick.
        budget = InvestigationBudget(client.settings, clock=_frozen)
        # The same profile in replay as in the recording, so results agree; replay sends nothing anyway.
        sampling = Sampling(client.settings.eval_temperature, client.settings.seed + run_index)
        session = await client.for_investigation(
            gateway.investigation_id,
            budget=budget,
            eval_provider=provider,
            cassette=cassette,
            sampling=sampling,
        )
        result = await Investigator(session, gateway, budget, clock=ledger.now).run(scenario.alert)
        # Saved only once the run completed: a run cut short by a framework error is not a recording.
        if mode == "record":
            cassette.save(path)
        cassette.check_finished()
        return ArmOutput(
            result.verdict,
            llm_calls=result.llm_calls,
            total_tokens=result.tokens,
            provider=result.provider,
            model=result.model,
            cached_tokens=result.cached_tokens,
            temperature=sampling.temperature,
            seed=sampling.seed,
            ledger=result.ledger,
            stopped_by=result.stopped_by,
        )

    return arm


ARMS: dict[str, Arm] = {"baseline": baseline_arm}


def session_id(scenario_id: str, run_index: int) -> str:
    return str(uuid.uuid5(_SESSION_NAMESPACE, f"{scenario_id}#{run_index}"))


def eval_clock(scenario: Scenario) -> datetime:
    return scenario.alert.starts_at + _START_DELAY


async def run_scenario(
    scenario: Scenario,
    run_index: int,
    arm_name: str,
    *,
    settings: Settings,
    arm: Arm | None = None,
    timer: Timer = time.perf_counter,
    allowed_hosts: Collection[str] = EVAL_ALLOWED_HOSTS,
    memory: Callable[[Scenario], MemoryStore] | None = None,
) -> RunRecord:
    """One run of `arm` (default: the registered arm called `arm_name`) on `scenario`. With `memory`, the
    incident memory tool searches the store it builds for this scenario (`settings.memory_enabled` registers
    the tool)."""
    if arm is None:
        if arm_name not in ARMS:
            raise ValueError(f"no arm named {arm_name!r}")
        arm = ARMS[arm_name]
    now = eval_clock(scenario)
    tools = build_registry(settings)
    # A fresh cassette per run, so wildcard hits and misses are per run.
    cassette = Cassette(scenario.fixtures)
    recorder = MemoryRecorder()
    sid = session_id(scenario.id, run_index)
    # Without memory there is no context, exactly as before memory existed: every tool replays its fixture.
    ctx = (
        None if memory is None else ToolContext(settings=settings, memory=memory(scenario), clock=lambda: now)
    )
    gateway = ToolGateway(
        tools, list(tools), recorder, sid, mode="replay", cassette=cassette, ctx=ctx, clock=lambda: now
    )
    ledger = FindingsLedger(clock=lambda: now)

    started = timer()
    not_recorded = False
    try:
        output = await arm(scenario, run_index, gateway, ledger)
        error = None
    except STALE_LLM_CASSETTE:
        raise
    except NotRecorded:
        output, error, not_recorded = ArmOutput(verdict=None), None, True
    except FrameworkError as e:
        output, error = ArmOutput(verdict=None), str(e)
    elapsed = timer() - started
    if output.ledger is not None:
        ledger = output.ledger

    failed = error is not None
    unscored = failed or not_recorded
    return RunRecord(
        scenario_id=scenario.id,
        arm=arm_name,
        run_index=run_index,
        session_id=sid,
        synthetic=scenario.synthetic,
        framework_error=failed,
        framework_error_reason=error,
        not_recorded=not_recorded,
        verdict=output.verdict,
        verdict_source=output.verdict.source if output.verdict is not None else None,
        stopped_by=output.stopped_by,
        findings=ledger.to_dict()["findings"],
        score=None
        if unscored
        else score_run(scenario.expected, output.verdict, ledger, recorder.records, allowed_hosts),
        time_to_hypothesis_s=None if unscored or output.verdict is None else elapsed,
        total_tokens=output.total_tokens,
        cached_tokens=output.cached_tokens,
        temperature=output.temperature,
        seed=output.seed,
        tool_calls=len(recorder.records),
        llm_calls=output.llm_calls,
        provider=output.provider,
        model=output.model,
        cassette_wildcard_hits=cassette.wildcard_hits,
        cassette_misses=cassette.misses,
        calls=[CallRecord(tool=r.tool, args=r.args) for r in recorder.records],
    )


async def run_arm(
    arm_name: str,
    scenarios: Sequence[Scenario],
    runs: int,
    out_dir: Path,
    *,
    settings: Settings,
    arm: Arm | None = None,
    timer: Timer = time.perf_counter,
    allowed_hosts: Collection[str] = EVAL_ALLOWED_HOSTS,
    memory: Callable[[Scenario], MemoryStore] | None = None,
) -> Summary:
    """`runs` runs per scenario, one after another (every arm shares one provider's rate limits)."""
    records = [
        await run_scenario(
            scenario,
            i,
            arm_name,
            settings=settings,
            arm=arm,
            timer=timer,
            allowed_hosts=allowed_hosts,
            memory=memory,
        )
        for scenario in scenarios
        for i in range(runs)
    ]
    summary = summarise(arm_name, runs, records, allowed_hosts)
    write_results(out_dir, records, summary)
    return summary


def write_results(out_dir: Path, records: Sequence[RunRecord], summary: Summary) -> None:
    """runs.jsonl, summary.json and summary.md, byte-stable across re-runs and written with LF endings so
    committed results diff alike everywhere; measured timings go to timing.json."""
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "runs.jsonl").write_text(
        "".join(r.model_dump_json() + "\n" for r in records), encoding="utf-8", newline="\n"
    )
    (out_dir / "summary.json").write_text(
        summary.model_dump_json(indent=2) + "\n", encoding="utf-8", newline="\n"
    )
    (out_dir / "summary.md").write_text(render_markdown(summary), encoding="utf-8", newline="\n")
    (out_dir / "timing.json").write_text(
        json.dumps(timing(records), indent=2) + "\n", encoding="utf-8", newline="\n"
    )
