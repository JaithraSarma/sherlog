from datetime import UTC, datetime
from pathlib import Path

import pytest
import yaml
from eval_helpers import SCENARIO_DIR
from pydantic import ValidationError

from sherlog.tools.recorder import ToolCallRecord
from sherlog_evals.live import (
    ALERT_LEAD,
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
from sherlog_evals.runner import eval_clock
from sherlog_evals.scenario import Scenario

BENCHMARKS = Path(__file__).resolve().parents[2] / "benchmarks"
NOW = datetime(2026, 12, 10, 9, 0, tzinfo=UTC)


def pods(app: str) -> tuple[str, str]:
    return f"{app}-6f8d9c7b54-q7xkz", f"uid-{app}"


def test_every_scenario_has_a_benchmark_and_every_benchmark_loads():
    # Live recordings (`<id>-live`) are written next to the synthetic scenarios they reproduce.
    scenario_ids = sorted(p.stem for p in SCENARIO_DIR.glob("*.yaml") if not p.stem.endswith("-live"))
    benchmark_ids = sorted(d.name for d in BENCHMARKS.iterdir() if d.is_dir())
    assert benchmark_ids == scenario_ids
    for directory in (d for d in BENCHMARKS.iterdir() if d.is_dir()):
        benchmark = load_benchmark(directory)
        # Every manifest a step applies is YAML (placeholders filled the way record.py fills them).
        for step in [*benchmark.setup, *benchmark.fault, *benchmark.cleanup]:
            for manifest in (step.apply, step.delete):
                if manifest is not None:
                    assert yaml.safe_load(fill((directory / manifest).read_text(encoding="utf-8"), pods))


def test_a_benchmark_must_live_in_a_directory_of_its_id(tmp_path):
    source = BENCHMARKS / "oomkill-cartservice" / "benchmark.yaml"
    (tmp_path / "other").mkdir()
    (tmp_path / "other" / "benchmark.yaml").write_text(source.read_text(encoding="utf-8"), encoding="utf-8")
    with pytest.raises(ValueError, match="holds benchmark oomkill-cartservice"):
        load_benchmark(tmp_path / "other")


def test_a_step_names_exactly_one_action():
    assert Step(sleep=5).sleep == 5
    for raw in ({}, {"sleep": 1, "kubectl": ["get", "pods"]}):
        with pytest.raises(ValidationError, match="exactly one action"):
            Step.model_validate(raw)


def test_placeholders_name_the_newest_pod_and_its_uid():
    assert fill("pod={pod:adservice} uid={pod_uid:adservice}", pods) == (
        "pod=adservice-6f8d9c7b54-q7xkz uid=uid-adservice"
    )
    assert fill("no placeholders", pods) == "no placeholders"


def test_a_recording_becomes_a_replayable_scenario():
    benchmark = load_benchmark(BENCHMARKS / "oomkill-cartservice")
    alert = live_alert(benchmark, NOW, pods)
    assert alert.labels["pod"] == "cartservice-6f8d9c7b54-q7xkz"
    assert alert.labels["namespace"] == "boutique"
    # The written scenario's eval clock is the moment of the recording.
    assert alert.starts_at == NOW - ALERT_LEAD
    record = ToolCallRecord(
        investigation_id="inv",
        attempt=1,
        step=1,
        tool="kube_events",
        args={"namespace": "boutique", "workload": "cartservice", "since_minutes": 60},
        response={"events": []},
        is_error=False,
        duration_ms=3,
        truncated=False,
        created_at=NOW,
    )
    entries = fixtures([record, record.model_copy(update={"step": 2})])
    assert len(entries) == 1
    scenario = Scenario.model_validate(scenario_document(benchmark, alert, entries))
    assert (scenario.id, scenario.synthetic, scenario.tags) == (
        "oomkill-cartservice-live",
        False,
        ["live", "faithful"],
    )
    assert eval_clock(scenario) == NOW
    assert scenario.expected == benchmark.expected


def test_follow_ups_cover_the_workload_its_pods_and_every_template():
    calls = follow_up_calls("boutique", "cartservice", "Deployment", ["cartservice-a", "cartservice-b"])
    tools = [tool for tool, _ in calls]
    assert tools.count("prom_query") == 18
    assert ("kube_describe", {"namespace": "boutique", "kind": "Pod", "name": "cartservice-b"}) in calls
    assert ("loki_query", {"namespace": "boutique", "workload": "cartservice", "window": "1h"}) in calls


def test_benchmarks_refuse_any_context_but_the_kind_clusters():
    require_kind_context("kind-sherlog", "kind-sherlog")
    with pytest.raises(ValueError, match="current kubectl context is prod-eu, not kind-sherlog"):
        require_kind_context("prod-eu", "kind-sherlog")
    with pytest.raises(ValueError, match="not a kind cluster"):
        require_kind_context("prod-eu", "prod-eu")


def test_existing_recordings_are_found_so_they_are_not_overwritten(tmp_path):
    assert existing_recordings(tmp_path, "oomkill-cartservice") == []
    cassette = tmp_path / "evals" / "cassettes" / "oomkill-cartservice-live" / "run-0.json"
    cassette.parent.mkdir(parents=True)
    cassette.write_text("{}", encoding="utf-8")
    assert existing_recordings(tmp_path, "oomkill-cartservice") == [cassette]
