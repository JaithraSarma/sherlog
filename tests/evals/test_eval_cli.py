import json
from pathlib import Path
from typing import Any

import pytest
from eval_helpers import SCENARIO_DIR, scenario_dict, write_scenario

from sherlog_evals.cli import main
from sherlog_evals.compare import compare
from sherlog_evals.report import Summary


def scenario_summary(scenario_id: str, accuracy: float | None, n_scored: int, n_expected: int = 20) -> dict:
    return {
        "scenario_id": scenario_id,
        "arm": "baseline",
        "synthetic": True,
        "n_expected": n_expected,
        "n_scored": n_scored,
        "framework_errors": n_expected - n_scored,
        "framework_error_reasons": [],
        "mean_overall": accuracy,
        "ci95": None if accuracy is None else [accuracy, accuracy],
        "accuracy": accuracy,
        "near_miss_rate": None if accuracy is None else 0.0,
        "evidence_precision": None,
        "evidence_recall": None,
        "mean_total_tokens": None,
        "mean_tool_calls": None,
        "mean_llm_calls": None,
        "providers": [],
        "cassette_wildcard_hits": 0,
        "cassette_misses": 0,
        "fixtures_stale": False,
    }


def summary(*scenarios: dict[str, Any], arm: str = "baseline") -> dict[str, Any]:
    return {
        "arm": arm,
        "allowed_hosts": ["sherlog.example.com"],
        "runs_per_scenario": 20,
        "bootstrap_resamples": 10000,
        "bootstrap_seed": 7,
        "scenarios": list(scenarios),
    }


def write(path: Path, data: dict[str, Any]) -> str:
    path.write_text(json.dumps(data), encoding="utf-8")
    return str(path)


def gate(tmp_path: Path, base: dict[str, Any], new: dict[str, Any]) -> int:
    return main(["compare", write(tmp_path / "base.json", base), write(tmp_path / "new.json", new)])


def test_compare_passes_when_accuracy_holds_or_improves(tmp_path, capsys):
    base = summary(scenario_summary("a", 0.5, 20), scenario_summary("b", 1.0, 20))
    new = summary(scenario_summary("a", 0.6, 20), scenario_summary("b", 1.0, 20))
    assert gate(tmp_path, base, new) == 0
    assert "compare: ok" in capsys.readouterr().out


def test_compare_fails_on_any_accuracy_drop(tmp_path, capsys):
    base = summary(scenario_summary("a", 0.5, 20), scenario_summary("b", 1.0, 20))
    new = summary(scenario_summary("a", 0.9, 20), scenario_summary("b", 0.95, 20))
    assert gate(tmp_path, base, new) == 1
    assert "b: root-cause accuracy dropped 1.00 -> 0.95" in capsys.readouterr().out


def test_compare_fails_when_scored_n_is_below_expected(tmp_path, capsys):
    # Framework-errored runs are excluded from scoring, so a run that errored out cannot pass the gate.
    base = summary(scenario_summary("a", 1.0, 20))
    new = summary(scenario_summary("a", 1.0, 19))
    assert gate(tmp_path, base, new) == 1
    assert "a: new scored n=19 < expected n=20" in capsys.readouterr().out


def test_new_is_held_to_the_base_planned_n(tmp_path, capsys):
    # A one-run "new" must not pass against a 20-run base just because it met its own plan.
    base = summary(scenario_summary("a", 0.95, 20))
    new = summary(scenario_summary("a", 1.0, 1, n_expected=1))
    assert gate(tmp_path, base, new) == 1
    assert "a: new scored n=1 < expected n=20" in capsys.readouterr().out


def test_new_is_held_to_its_own_planned_n_when_larger(tmp_path, capsys):
    # The larger of the two plans wins: a new run that planned 30 and scored 25 is short even though 25 >= 20.
    base = summary(scenario_summary("a", 1.0, 20))
    new = summary(scenario_summary("a", 1.0, 25, n_expected=30))
    assert gate(tmp_path, base, new) == 1
    assert "a: new scored n=25 < expected n=30" in capsys.readouterr().out


def test_compare_fails_across_arms(tmp_path, capsys):
    base = summary(scenario_summary("a", 1.0, 20))
    new = summary(scenario_summary("a", 1.0, 20), arm="sherlog")
    assert gate(tmp_path, base, new) == 1
    assert "arm differs: base baseline, new sherlog" in capsys.readouterr().out


def test_compare_fails_on_an_empty_base(tmp_path, capsys):
    assert gate(tmp_path, summary(), summary(scenario_summary("a", 1.0, 20))) == 1
    assert "base has no scenarios" in capsys.readouterr().out


def test_compare_fails_when_a_new_only_scenario_is_short(tmp_path, capsys):
    base = summary(scenario_summary("a", 1.0, 20))
    new = summary(scenario_summary("a", 1.0, 20), scenario_summary("z", 1.0, 3))
    assert gate(tmp_path, base, new) == 1
    assert "z: new scored n=3 < expected n=20" in capsys.readouterr().out


def test_compare_fails_without_accuracy_on_either_side(tmp_path, capsys):
    base = summary(scenario_summary("a", None, 0, n_expected=0))
    new = summary(scenario_summary("a", None, 0, n_expected=0))
    assert gate(tmp_path, base, new) == 1
    assert "a: no scored runs to compare" in capsys.readouterr().out


def test_compare_fails_when_nothing_was_scored(tmp_path):
    base = summary(scenario_summary("a", 1.0, 20))
    assert gate(tmp_path, base, summary(scenario_summary("a", None, 0))) == 1
    assert gate(tmp_path, base, summary()) == 1


def test_compare_checks_the_base_too():
    base = summary(scenario_summary("a", 1.0, 3))
    new = summary(scenario_summary("a", 1.0, 20))
    problems = compare(Summary.model_validate(base), Summary.model_validate(new))
    assert problems == ["a: base scored n=3 < expected n=20"]


def test_compare_fails_when_a_scenario_disappears(tmp_path, capsys):
    base = summary(scenario_summary("a", 1.0, 20), scenario_summary("b", 1.0, 20))
    new = summary(scenario_summary("a", 1.0, 20))
    assert gate(tmp_path, base, new) == 1
    assert "b: missing from new results" in capsys.readouterr().out


def test_run_baseline_end_to_end(tmp_path, capsys):
    out = tmp_path / "out"
    code = main(
        ["run", "--arm", "baseline", "--scenarios", "all", "--runs", "2", "--out", str(out),
         "--scenario-dir", str(SCENARIO_DIR)]
    )  # fmt: skip
    assert code == 0
    data = json.loads((out / "summary.json").read_text(encoding="utf-8"))
    assert [s["scenario_id"] for s in data["scenarios"]] == [
        "bad-configmap-checkout",
        "bad-image-tag-frontend",
        "oomkill-cartservice",
        "upstream-redis-down",
    ]
    assert all(s["n_scored"] == 2 for s in data["scenarios"])
    assert len((out / "runs.jsonl").read_text(encoding="utf-8").splitlines()) == 8
    assert str(out / "summary.md") in capsys.readouterr().out
    # The run's own summary passes the gate against itself.
    assert main(["compare", str(out / "summary.json"), str(out / "summary.json")]) == 0


def test_run_smoke_selects_by_tag(tmp_path):
    scenarios = tmp_path / "scenarios"
    write_scenario(scenarios, scenario_dict(id="one", tags=["smoke"]))
    write_scenario(scenarios, scenario_dict(id="two", tags=[]))
    out = tmp_path / "out"
    args = ["run", "--arm", "baseline", "--scenarios", "smoke", "--runs", "1", "--out", str(out)]
    assert main([*args, "--scenario-dir", str(scenarios)]) == 0
    data = json.loads((out / "summary.json").read_text(encoding="utf-8"))
    assert [s["scenario_id"] for s in data["scenarios"]] == ["one"]


def test_run_rejects_the_unbuilt_llm_arm(tmp_path, capsys):
    args = ["run", "--arm", "sherlog", "--scenarios", "all", "--out", str(tmp_path)]
    assert main([*args, "--scenario-dir", str(SCENARIO_DIR)]) == 2
    assert "sherlog arm is not available yet" in capsys.readouterr().err


def test_run_reports_an_empty_selection(tmp_path, capsys):
    args = ["run", "--arm", "baseline", "--scenarios", "nothing-*", "--out", str(tmp_path)]
    assert main([*args, "--scenario-dir", str(SCENARIO_DIR)]) == 2
    assert "no scenarios match 'nothing-*'" in capsys.readouterr().err


def test_run_needs_at_least_one_run(tmp_path, capsys):
    with pytest.raises(SystemExit) as exit_info:
        main(["run", "--arm", "baseline", "--runs", "0", "--out", str(tmp_path)])
    assert exit_info.value.code == 2
    assert "must be at least 1" in capsys.readouterr().err


def test_run_writes_timing_apart_from_byte_stable_results(tmp_path):
    outputs = []
    for name in ("one", "two"):
        out = tmp_path / name
        args = ["run", "--arm", "baseline", "--scenarios", "all", "--runs", "1", "--out", str(out)]
        assert main([*args, "--scenario-dir", str(SCENARIO_DIR)]) == 0
        outputs.append(out)
    for file in ("runs.jsonl", "summary.json", "summary.md"):
        assert (outputs[0] / file).read_bytes() == (outputs[1] / file).read_bytes(), file
        assert "time_to_hypothesis" not in (outputs[0] / file).read_text(encoding="utf-8")
    timing = json.loads((outputs[0] / "timing.json").read_text(encoding="utf-8"))
    assert [r["scenario_id"] for r in timing["runs"]] == [
        "bad-configmap-checkout",
        "bad-image-tag-frontend",
        "oomkill-cartservice",
        "upstream-redis-down",
    ]
    assert all(r["time_to_hypothesis_s"] >= 0 for r in timing["runs"])
    assert sorted(timing["mean_time_to_hypothesis_s"]) == [
        "bad-configmap-checkout",
        "bad-image-tag-frontend",
        "oomkill-cartservice",
        "upstream-redis-down",
    ]


def test_run_defaults_to_the_untracked_latest_dir(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    args = ["run", "--arm", "baseline", "--scenarios", "all", "--scenario-dir", str(SCENARIO_DIR)]
    assert main(args) == 0
    assert (tmp_path / "evals" / "results" / "latest" / "summary.json").exists()
