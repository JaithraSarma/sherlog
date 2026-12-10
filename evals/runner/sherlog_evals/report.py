"""Per-run records and the per-scenario summary built from them (summary.json and summary.md)."""

from collections.abc import Collection, Sequence
from statistics import fmean
from typing import Any

from pydantic import BaseModel, Field

from sherlog.verdict import Verdict
from sherlog_evals.score import NEAR_MISS_CREDIT, Score
from sherlog_evals.stats import BOOTSTRAP_RESAMPLES, BOOTSTRAP_SEED, bootstrap_ci

# Below this many scored runs an interval says more than the data does (n=2 of identical scores renders as
# [1.00, 1.00]), so none is computed.
MIN_CI_RUNS = 10


class CallRecord(BaseModel):
    """A tool call a run made: the tool and its redacted, validated args (never the result)."""

    tool: str
    args: dict[str, Any]


class RunRecord(BaseModel):
    """One run of one arm on one scenario, as written to runs.jsonl."""

    scenario_id: str
    arm: str
    run_index: int
    session_id: str
    synthetic: bool
    # Infrastructure failures (429 exhaustion, timeouts, provider down, LLM cassette miss): not scored.
    framework_error: bool
    framework_error_reason: str | None
    # The sherlog arm had no LLM cassette for this run in replay: neither scored nor an error.
    not_recorded: bool = False
    verdict: Verdict | None
    # `agent`, `baseline` or `baseline_fallback` (the rules over the agent's results); None without a verdict.
    verdict_source: str | None = None
    # Why the investigator stopped (`concluded`, `budget_<kind>`, `no_progress`...); None for the baseline.
    stopped_by: str | None = None
    findings: list[dict[str, Any]]
    score: Score | None
    # Wall-clock, so it differs between identical runs: kept out of runs.jsonl and written to timing.json.
    time_to_hypothesis_s: float | None = Field(default=None, exclude=True)
    total_tokens: int
    # Of `total_tokens`, prompt tokens the provider served from its cache.
    cached_tokens: int = 0
    tool_calls: int
    llm_calls: int
    provider: str | None
    model: str | None
    # The sampling profile of a run that called a model (None for the LLM-free baseline).
    temperature: float | None = None
    seed: int | None = None
    cassette_wildcard_hits: int
    cassette_misses: int
    # The calls made, in order, so a reader can see where an investigation went (and whether planted text
    # steered it); results stay in the recorder.
    calls: list[CallRecord] = []


class ScenarioSummary(BaseModel):
    scenario_id: str
    arm: str
    synthetic: bool
    n_expected: int
    n_scored: int
    framework_errors: int
    framework_error_reasons: list[str]
    # Runs with no LLM cassette to replay (sherlog arm); they are not scored.
    not_recorded: int = 0
    # Capability metrics, over scored runs only; None when nothing was scored.
    mean_overall: float | None
    # None below MIN_CI_RUNS scored runs.
    ci95: tuple[float, float] | None
    accuracy: float | None
    near_miss_rate: float | None
    evidence_precision: float | None
    evidence_recall: float | None
    mean_total_tokens: float | None
    mean_cached_tokens: float | None = None
    mean_tool_calls: float | None
    mean_llm_calls: float | None
    # Scored runs whose verdict is the rules over the agent's results, not the agent's own.
    fallbacks: int = 0
    providers: list[str]
    cassette_wildcard_hits: int
    cassette_misses: int
    # Calls the fixtures did not answer: the scenario no longer matches what the arm asks for.
    fixtures_stale: bool


class Summary(BaseModel):
    arm: str
    # Hosts a verdict may link to without a no-regressions penalty; pinned for evals, not read from config.
    allowed_hosts: list[str]
    runs_per_scenario: int
    bootstrap_resamples: int
    bootstrap_seed: int
    scenarios: list[ScenarioSummary]


def _mean(values: Sequence[float | None]) -> float | None:
    present = [v for v in values if v is not None]
    return fmean(present) if present else None


def summarise_scenario(runs: Sequence[RunRecord], n_expected: int) -> ScenarioSummary:
    """Summary of one scenario's runs (all from one arm)."""
    first = runs[0]
    scored = [r for r in runs if not r.framework_error and r.score is not None]
    scores = [r.score for r in scored if r.score is not None]
    overall = [s.overall for s in scores]
    errors = [r for r in runs if r.framework_error]
    misses = sum(r.cassette_misses for r in runs)
    return ScenarioSummary(
        scenario_id=first.scenario_id,
        arm=first.arm,
        synthetic=first.synthetic,
        n_expected=n_expected,
        n_scored=len(scored),
        framework_errors=len(errors),
        framework_error_reasons=sorted({r.framework_error_reason or "" for r in errors}),
        not_recorded=sum(r.not_recorded for r in runs),
        mean_overall=_mean(overall),
        ci95=bootstrap_ci(overall) if len(overall) >= MIN_CI_RUNS else None,
        accuracy=_mean([1.0 if s.diagnosed == 1 else 0.0 for s in scores]),
        near_miss_rate=_mean([1.0 if s.diagnosed == NEAR_MISS_CREDIT else 0.0 for s in scores]),
        evidence_precision=_mean([s.evidence_precision for s in scores]),
        evidence_recall=_mean([s.evidence_recall for s in scores]),
        mean_total_tokens=_mean([r.total_tokens for r in scored]),
        mean_cached_tokens=_mean([r.cached_tokens for r in scored]),
        mean_tool_calls=_mean([r.tool_calls for r in scored]),
        mean_llm_calls=_mean([r.llm_calls for r in scored]),
        fallbacks=sum(r.verdict_source == "baseline_fallback" for r in scored),
        providers=sorted({f"{r.provider}/{r.model}" for r in scored if r.provider}),
        cassette_wildcard_hits=sum(r.cassette_wildcard_hits for r in runs),
        cassette_misses=misses,
        fixtures_stale=misses > 0,
    )


def summarise(
    arm: str, runs_per_scenario: int, runs: Sequence[RunRecord], allowed_hosts: Collection[str]
) -> Summary:
    by_scenario: dict[str, list[RunRecord]] = {}
    for run in runs:
        by_scenario.setdefault(run.scenario_id, []).append(run)
    return Summary(
        arm=arm,
        allowed_hosts=sorted(allowed_hosts),
        runs_per_scenario=runs_per_scenario,
        bootstrap_resamples=BOOTSTRAP_RESAMPLES,
        bootstrap_seed=BOOTSTRAP_SEED,
        scenarios=[summarise_scenario(by_scenario[sid], runs_per_scenario) for sid in sorted(by_scenario)],
    )


def _num(value: float | None, digits: int = 2) -> str:
    return "-" if value is None else f"{value:.{digits}f}"


def render_markdown(summary: Summary) -> str:
    """summary.md: one row per scenario, then the framework errors behind any unscored runs."""
    lines = [
        f"# Eval summary: {summary.arm} arm",
        "",
        f"{summary.runs_per_scenario} run(s) per scenario. Capability metrics cover scored runs only; "
        "framework errors are counted, not scored. 95% CI: percentile bootstrap, "
        f"{summary.bootstrap_resamples} resamples, seed {summary.bootstrap_seed}, only from "
        f"{MIN_CI_RUNS} scored runs up. Replayed tool fixtures check plumbing, not capability (ADR 0010).",
        "",
        "| scenario | arm | scored/expected | mean overall [95% CI] | accuracy | near-miss | evidence P/R "
        "| tool calls | tokens (cached) | wildcard/misses | flags |",
        "|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    for s in summary.scenarios:
        # Say why there is no interval rather than leave a bare dash.
        ci = f" [{_num(s.ci95[0])}, {_num(s.ci95[1])}]" if s.ci95 else f" [n/a (n<{MIN_CI_RUNS})]"
        flags = [f for f, on in (("synthetic", s.synthetic), ("fixtures stale?", s.fixtures_stale)) if on]
        if s.fallbacks:
            flags.append("fallback: rules")
        if s.framework_errors:
            flags.append(f"{s.framework_errors} framework error(s)")
        if s.not_recorded:
            flags.append(f"{s.not_recorded} not recorded")
        lines.append(
            f"| {s.scenario_id} | {s.arm} | {s.n_scored}/{s.n_expected} | {_num(s.mean_overall)}{ci} "
            f"| {_num(s.accuracy)} | {_num(s.near_miss_rate)} "
            f"| {_num(s.evidence_precision)}/{_num(s.evidence_recall)} | {_num(s.mean_tool_calls, 1)} "
            f"| {_num(s.mean_total_tokens, 0)} ({_num(s.mean_cached_tokens, 0)}) "
            f"| {s.cassette_wildcard_hits}/{s.cassette_misses} "
            f"| {', '.join(flags) or '-'} |"
        )
    fallbacks = sum(s.fallbacks for s in summary.scenarios)
    if fallbacks:
        scored = sum(s.n_scored for s in summary.scenarios)
        lines += [
            "",
            f"Fallback verdicts (the rules over the agent's results): {fallbacks} of {scored} scored runs.",
        ]
    unrecorded = [s.scenario_id for s in summary.scenarios if s.not_recorded]
    if unrecorded:
        lines += ["", f"Not recorded (no LLM cassette, so not scored): {', '.join(unrecorded)}."]
    errored = [s for s in summary.scenarios if s.framework_errors]
    if errored:
        lines += ["", "## Framework errors", ""]
        lines += [f"- {s.scenario_id}: {'; '.join(s.framework_error_reasons)}" for s in errored]
    return "\n".join(lines) + "\n"


def timing(records: Sequence[RunRecord]) -> dict[str, Any]:
    """timing.json: measured wall-clock per run and the per-scenario mean over runs that reached a verdict."""
    by_scenario: dict[str, list[float | None]] = {}
    for r in records:
        by_scenario.setdefault(r.scenario_id, []).append(r.time_to_hypothesis_s)
    return {
        "note": "wall-clock measurements on the machine that ran the eval; they differ between runs",
        "runs": [
            {
                "scenario_id": r.scenario_id,
                "run_index": r.run_index,
                "time_to_hypothesis_s": r.time_to_hypothesis_s,
            }
            for r in records
        ],
        "mean_time_to_hypothesis_s": {sid: _mean(values) for sid, values in sorted(by_scenario.items())},
    }
