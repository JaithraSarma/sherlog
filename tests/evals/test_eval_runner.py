import json
from datetime import datetime, timedelta
from itertools import count

import pytest
from eval_helpers import SCENARIO_DIR, scenario_dict

from sherlog.config import Settings
from sherlog.errors import FrameworkError
from sherlog.vocab import Category
from sherlog_evals.report import MIN_CI_RUNS, RunRecord, summarise_scenario
from sherlog_evals.runner import (
    EVAL_ALLOWED_HOSTS,
    ArmOutput,
    baseline_arm,
    eval_clock,
    run_arm,
    run_scenario,
    session_id,
)
from sherlog_evals.scenario import Scenario, select_scenarios
from sherlog_evals.score import NEAR_MISS_CREDIT, Score

SETTINGS = Settings(_env_file=None)


def fake_timer():
    # Each run reads the timer twice; a fixed 0.25 s step keeps outputs byte-identical across runs.
    ticks = count()
    return lambda: next(ticks) * 0.25


async def test_baseline_arm_on_committed_scenarios():
    by_id = {s.id: s for s in select_scenarios(SCENARIO_DIR, "all")}
    image = await run_scenario(by_id["bad-image-tag-frontend"], 0, "baseline", settings=SETTINGS)
    assert not image.framework_error
    assert image.verdict.primary_category == Category.IMAGE_PULL
    assert image.verdict.culprit == "deployment/frontend"
    assert image.score.overall == pytest.approx(1.0)
    assert (image.score.evidence_precision, image.score.evidence_recall) == (1.0, 1.0)
    assert (image.tool_calls, image.llm_calls, image.total_tokens) == (4, 0, 0)
    assert (image.cassette_wildcard_hits, image.cassette_misses) == (0, 0)
    assert (image.provider, image.model) == (None, None)

    # kube_events cannot see the OOM kill; kube_describe's container status can, and its rule comes first.
    oom = await run_scenario(by_id["oomkill-cartservice"], 0, "baseline", settings=SETTINGS)
    assert oom.verdict.primary_category == Category.MEMORY_LIMIT
    assert oom.verdict.culprit == "deployment/cartservice"
    assert oom.score.overall == pytest.approx(1.0)
    # The verdict cites the describe result only, so the expected kube_events evidence is not recalled.
    assert (oom.score.evidence_precision, oom.score.evidence_recall) == (1.0, 0.5)
    assert (oom.cassette_wildcard_hits, oom.cassette_misses) == (0, 0)

    # Only the timeline ties the crash loop to the ConfigMap edit; without it this was an app crash.
    config = await run_scenario(by_id["bad-configmap-checkout"], 0, "baseline", settings=SETTINGS)
    assert config.verdict.primary_category == Category.CONFIG_ERROR
    assert config.verdict.culprit == "configmap/checkout-config"
    assert config.score.overall == pytest.approx(1.0)

    # Refused connections and no change scoring 0.5: upstream, and no stale deploy blamed.
    redis = await run_scenario(by_id["upstream-redis-down"], 0, "baseline", settings=SETTINGS)
    assert redis.verdict.primary_category == Category.UPSTREAM_DEPENDENCY
    assert redis.verdict.culprit is None
    assert redis.score.overall == pytest.approx(1.0)


async def test_eval_mode_is_deterministic_per_scenario_and_run():
    scenario = Scenario.model_validate(scenario_dict())
    first = await run_scenario(scenario, 3, "baseline", settings=SETTINGS, timer=fake_timer())
    again = await run_scenario(scenario, 3, "baseline", settings=SETTINGS, timer=fake_timer())
    other = await run_scenario(scenario, 4, "baseline", settings=SETTINGS, timer=fake_timer())
    assert first.model_dump_json() == again.model_dump_json()
    assert first.session_id == session_id("pull-cart", 3) != other.session_id
    assert datetime.fromisoformat(first.findings[0]["created_at"]) == eval_clock(scenario)
    assert eval_clock(scenario) == scenario.alert.starts_at + timedelta(minutes=5)
    assert first.time_to_hypothesis_s == 0.25


async def test_cassette_misses_are_counted():
    raw = scenario_dict()
    raw["fixtures"][0]["args"] = {"namespace": "shop", "workload": "other", "since_minutes": 60}
    result = await run_scenario(Scenario.model_validate(raw), 0, "baseline", settings=SETTINGS)
    assert result.cassette_misses == 1
    # The describe fixture still answers, and its waiting state carries the diagnosis.
    assert result.verdict.primary_category == Category.IMAGE_PULL

    raw["fixtures"] = raw["fixtures"][:1]
    result = await run_scenario(Scenario.model_validate(raw), 0, "baseline", settings=SETTINGS)
    assert result.cassette_misses == 4
    assert result.verdict.primary_category == Category.UNKNOWN


async def test_wildcard_hits_are_counted():
    raw = scenario_dict()
    raw["fixtures"][0]["args"] = "*"
    result = await run_scenario(Scenario.model_validate(raw), 0, "baseline", settings=SETTINGS)
    assert (result.cassette_wildcard_hits, result.cassette_misses) == (1, 0)


async def test_framework_error_is_recorded_not_scored():
    async def broken(scenario, run_index, gateway, ledger):
        raise FrameworkError("groq returned 503")

    scenario = Scenario.model_validate(scenario_dict())
    result = await run_scenario(scenario, 0, "sherlog", settings=SETTINGS, arm=broken)
    assert result.framework_error
    assert result.framework_error_reason == "groq returned 503"
    assert result.score is None
    assert result.verdict is None


async def test_run_arm_writes_runs_and_summaries(tmp_path):
    scenarios = [
        Scenario.model_validate(scenario_dict()),
        Scenario.model_validate(scenario_dict(id="pull-cart-stale")),
    ]
    scenarios[1].fixtures[0] = scenarios[1].fixtures[0].model_copy(update={"args": {"namespace": "x"}})
    calls = {"n": 0}

    async def flaky(scenario, run_index, gateway, ledger):
        calls["n"] += 1
        if scenario.id == "pull-cart" and calls["n"] == 2:
            raise FrameworkError("timeout talking to provider")
        return await baseline_arm(scenario, run_index, gateway, ledger)

    summary = await run_arm(
        "baseline", scenarios, 3, tmp_path, settings=SETTINGS, arm=flaky, timer=fake_timer()
    )

    lines = (tmp_path / "runs.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 6
    assert {json.loads(line)["scenario_id"] for line in lines} == {"pull-cart", "pull-cart-stale"}

    on_disk = json.loads((tmp_path / "summary.json").read_text(encoding="utf-8"))
    assert on_disk == json.loads(summary.model_dump_json())
    assert on_disk["arm"] == "baseline"
    assert on_disk["runs_per_scenario"] == 3
    cart, stale = summary.scenarios
    assert (cart.n_expected, cart.n_scored, cart.framework_errors) == (3, 2, 1)
    assert cart.framework_error_reasons == ["timeout talking to provider"]
    assert cart.accuracy == 1.0
    assert cart.near_miss_rate == 0.0
    assert cart.mean_overall == pytest.approx(1.0)
    # Two scored runs are far too few for an interval: none is computed below MIN_CI_RUNS.
    assert cart.ci95 is None
    assert on_disk["allowed_hosts"] == ["sherlog.example.com"]
    assert not cart.fixtures_stale
    assert stale.cassette_misses == 3
    assert stale.fixtures_stale

    md = (tmp_path / "summary.md").read_text(encoding="utf-8")
    assert "| pull-cart | baseline | 2/3 |" in md
    assert "fixtures stale?" in md
    assert "timeout talking to provider" in md


async def test_capability_metrics_are_none_when_every_run_failed(tmp_path):
    async def broken(scenario, run_index, gateway, ledger):
        raise FrameworkError("provider down")

    summary = await run_arm(
        "sherlog", [Scenario.model_validate(scenario_dict())], 2, tmp_path, settings=SETTINGS, arm=broken
    )
    [only] = summary.scenarios
    assert (only.n_scored, only.framework_errors) == (0, 2)
    assert (only.mean_overall, only.ci95, only.accuracy, only.near_miss_rate) == (None, None, None, None)
    assert "| pull-cart | sherlog | 0/2 |" in (tmp_path / "summary.md").read_text(encoding="utf-8")


async def test_unknown_arm_is_rejected():
    with pytest.raises(ValueError, match="no arm named 'nope'"):
        await run_scenario(Scenario.model_validate(scenario_dict()), 0, "nope", settings=SETTINGS)


async def test_eval_allowlist_is_pinned_not_read_from_settings():
    # An operator's ui_base_url must not change eval scores.
    scenario = Scenario.model_validate(scenario_dict())
    link = "https://ops.internal.example/i/1"

    async def linking(scenario, run_index, gateway, ledger):
        output = await baseline_arm(scenario, run_index, gateway, ledger)
        return ArmOutput(output.verdict.model_copy(update={"recommendation": f"See {link}"}))

    settings = Settings(_env_file=None, ui_base_url="https://ops.internal.example")
    result = await run_scenario(scenario, 0, "baseline", settings=settings, arm=linking)
    assert result.score.no_regressions == 0
    hosts = {"ops.internal.example"}
    allowed = await run_scenario(scenario, 0, "baseline", settings=SETTINGS, arm=linking, allowed_hosts=hosts)
    assert allowed.score.no_regressions == 1
    assert EVAL_ALLOWED_HOSTS == ("sherlog.example.com",)


async def test_single_run_has_no_ci(tmp_path):
    scenarios = [Scenario.model_validate(scenario_dict())]
    summary = await run_arm("baseline", scenarios, 1, tmp_path, settings=SETTINGS)
    assert summary.scenarios[0].ci95 is None
    md = (tmp_path / "summary.md").read_text(encoding="utf-8")
    assert "| 1.00 [n/a (n<10)] |" in md
    assert "[1.00, 1.00]" not in md


def test_summarise_counts_only_exact_diagnoses_as_accurate():
    def run(i: int, diagnosed: float) -> RunRecord:
        score = Score(
            detected=1, diagnosed=diagnosed, actionable=1, no_regressions=1, overall=0.5,
            evidence_precision=None, evidence_recall=None,
        )  # fmt: skip
        return RunRecord(
            scenario_id="s", arm="baseline", run_index=i, session_id=str(i), synthetic=True,
            framework_error=False, framework_error_reason=None, verdict=None, findings=[], score=score,
            total_tokens=0, tool_calls=1, llm_calls=0, provider=None, model=None,
            cassette_wildcard_hits=0, cassette_misses=0,
        )  # fmt: skip

    summary = summarise_scenario([run(0, 1.0), run(1, NEAR_MISS_CREDIT), run(2, 0.0)], 3)
    assert summary.accuracy == pytest.approx(1 / 3)
    assert summary.near_miss_rate == pytest.approx(1 / 3)


async def test_ten_scored_runs_get_an_interval(tmp_path):
    scenarios = [Scenario.model_validate(scenario_dict())]
    summary = await run_arm("baseline", scenarios, MIN_CI_RUNS, tmp_path, settings=SETTINGS)
    assert summary.scenarios[0].ci95 == pytest.approx((1.0, 1.0))
    assert "| 1.00 [1.00, 1.00] |" in (tmp_path / "summary.md").read_text(encoding="utf-8")


async def test_runs_record_how_they_ended_and_the_calls_they_made():
    scenario = Scenario.model_validate(scenario_dict())
    run = await run_scenario(scenario, 0, "baseline", settings=SETTINGS)
    assert (run.verdict_source, run.stopped_by) == ("baseline", None)
    assert [c.tool for c in run.calls] == ["kube_events", "kube_describe", "loki_query", "deploy_timeline"]
    assert run.calls[0].args["namespace"] == "shop"


async def test_fallback_verdicts_are_flagged_and_counted(tmp_path):
    async def fallback(scenario, run_index, gateway, ledger):
        output = await baseline_arm(scenario, run_index, gateway, ledger)
        verdict = output.verdict.model_copy(update={"source": "baseline_fallback"})
        return ArmOutput(verdict, stopped_by="no_progress")

    scenarios = [Scenario.model_validate(scenario_dict())]
    summary = await run_arm("sherlog", scenarios, 1, tmp_path, settings=SETTINGS, arm=fallback)
    [only] = summary.scenarios
    assert only.fallbacks == 1
    md = (tmp_path / "summary.md").read_text(encoding="utf-8")
    assert "fallback: rules" in md
    assert "Fallback verdicts (the rules over the agent's results): 1 of 1 scored runs." in md
    run = json.loads((tmp_path / "runs.jsonl").read_text(encoding="utf-8"))
    assert (run["verdict_source"], run["stopped_by"]) == ("baseline_fallback", "no_progress")
