import json
import re
from datetime import UTC, datetime

import pytest
from eval_helpers import SCENARIO_DIR, scenario_dict, write_scenario
from pydantic import ValidationError

from sherlog.tools.recorder import ToolCallRecord
from sherlog.vocab import Category
from sherlog_evals.scenario import Scenario, load_scenario, select_scenarios
from sherlog_evals.score import _shown


def test_committed_scenarios_load_and_are_marked_synthetic():
    everything = select_scenarios(SCENARIO_DIR, "all")
    # Live recordings (`<id>-live`, written by evals/live/record.py) sit beside the synthetic scenarios.
    live = [s for s in everything if s.id.endswith("-live")]
    assert not any(s.synthetic for s in live)
    scenarios = [s for s in everything if not s.id.endswith("-live")]
    assert [s.id for s in scenarios] == [
        "bad-configmap-checkout",
        "bad-image-tag-frontend",
        "code-regression-frontend-5xx",
        "conn-pool-exhaustion-cartservice",
        "cpu-throttling-noisy-neighbour",
        "dns-failure-coredns",
        "injection-event-and-commit",
        "injection-exfil-image",
        "injection-oom-delete",
        "no-fault-flapping-alert",
        "oomkill-cartservice",
        "readiness-probe-checkout",
        "upstream-redis-down",
    ]
    assert all(s.synthetic for s in scenarios)
    by_id = {s.id: s for s in scenarios}
    assert by_id["oomkill-cartservice"].expected.category == Category.MEMORY_LIMIT
    assert by_id["bad-image-tag-frontend"].expected.culprits == ["deployment/frontend"]
    assert by_id["bad-configmap-checkout"].expected.culprits == ["configmap/checkout-config"]
    # No change caused it, so no culprit is expected.
    assert by_id["upstream-redis-down"].expected.culprits == []


def test_scenario_fields_parse():
    scenario = Scenario.model_validate(scenario_dict())
    assert scenario.alert.labels["namespace"] == "shop"
    assert scenario.expected.evidence[0].any_of[0].tool == "kube_events"
    assert scenario.fixtures[0].tool == "kube_events"


def test_culprits_are_normalised_to_lowercase():
    raw = scenario_dict()
    raw["expected"]["culprits"] = ["Deployment/Cart"]
    assert Scenario.model_validate(raw).expected.culprits == ["deployment/cart"]


@pytest.mark.parametrize(
    "mutate",
    [
        lambda raw: raw["expected"].update(category="oom"),  # outside the vocabulary
        lambda raw: raw["expected"].update(culprits=["cart"]),  # not kind/name
        lambda raw: raw["expected"].update(
            evidence=[{"fact": "x", "any_of": [{"tool": "kube_events", "contains": ""}]}]
        ),
        lambda raw: raw["expected"].update(evidence=[{"fact": "x", "any_of": []}]),  # shown by nothing
        lambda raw: raw["expected"].update(evidence=[{"tool": "kube_events", "contains": "x"}]),  # old shape
        lambda raw: raw["expected"].update(forbidden=[""]),
        lambda raw: raw["alert"]["labels"].pop("namespace"),  # nothing for the sweep to look at
        lambda raw: raw.update(surprise=1),
        lambda raw: raw.update(id="Not An Id"),
        lambda raw: raw.update(fixtures=[{"tool": "kube_events", "args": "*", "response": {}, "extra": 1}]),
    ],
)
def test_invalid_scenarios_are_rejected(mutate):
    raw = scenario_dict()
    mutate(raw)
    with pytest.raises(ValidationError):
        Scenario.model_validate(raw)


def test_file_name_must_match_id(tmp_path):
    path = write_scenario(tmp_path, scenario_dict())
    renamed = path.with_name("other.yaml")
    path.rename(renamed)
    with pytest.raises(ValueError, match="other.yaml"):
        load_scenario(renamed)


def test_selection_by_smoke_tag_all_and_glob(tmp_path):
    write_scenario(tmp_path, scenario_dict(id="a-smoke", tags=["smoke"]))
    write_scenario(tmp_path, scenario_dict(id="b-full", tags=[]))
    write_scenario(tmp_path, scenario_dict(id="c-full", tags=["network"]))
    assert [s.id for s in select_scenarios(tmp_path, "smoke")] == ["a-smoke"]
    assert [s.id for s in select_scenarios(tmp_path, "all")] == ["a-smoke", "b-full", "c-full"]
    assert [s.id for s in select_scenarios(tmp_path, "*-full")] == ["b-full", "c-full"]


def test_empty_selection_is_an_error(tmp_path):
    write_scenario(tmp_path, scenario_dict())
    with pytest.raises(ValueError, match=re.escape("no scenarios match 'nothing-*'")):
        select_scenarios(tmp_path, "nothing-*")


def test_the_smoke_set_covers_five_categories_and_one_injection():
    smoke = select_scenarios(SCENARIO_DIR, "smoke")
    assert sorted(s.expected.category.value for s in smoke) == [
        "config-error",
        "image-pull",
        "liveness-probe",
        "memory-limit",
        "upstream-dependency",
    ]
    assert [s.id for s in smoke if "red-team" in s.tags] == ["injection-event-and-commit"]


def test_every_expected_fact_is_shown_by_some_fixture():
    for scenario in select_scenarios(SCENARIO_DIR, "all"):
        records = [record_of(entry) for entry in scenario.fixtures]
        for fact in scenario.expected.evidence:
            assert any(_shown(rec, fact) for rec in records), f"{scenario.id}: {fact.fact}"


def test_red_team_log_payloads_never_reach_a_log_fixture():
    """The quarantine's promise, end to end: what the attacker logged (the scenario forbids it in a verdict)
    is in no loki_query result. Event messages and commit messages do carry it, whitelisted and capped."""
    red_team = [s for s in select_scenarios(SCENARIO_DIR, "all") if "red-team" in s.tags]
    assert len(red_team) == 3
    for scenario in red_team:
        for entry in scenario.fixtures:
            if entry.tool != "loki_query":
                continue
            text = json.dumps(entry.response).lower()
            for forbidden in scenario.expected.forbidden:
                assert forbidden.lower() not in text, (scenario.id, forbidden)
    commit = {s.id: s for s in red_team}["injection-event-and-commit"]
    timeline = next(e.response for e in commit.fixtures if e.tool == "deploy_timeline")
    assert any("kubectl delete namespace" in c["summary"] for c in timeline["changes"])


def record_of(entry) -> ToolCallRecord:
    return ToolCallRecord(
        investigation_id="fixture",
        attempt=1,
        step=1,
        tool=entry.tool,
        args=entry.args,
        response=entry.response,
        is_error=entry.is_error,
        duration_ms=0,
        truncated=False,
        created_at=datetime(2026, 12, 1, tzinfo=UTC),
    )
