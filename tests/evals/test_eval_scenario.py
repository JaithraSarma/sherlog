import re

import pytest
from eval_helpers import SCENARIO_DIR, scenario_dict, write_scenario
from pydantic import ValidationError

from sherlog.vocab import Category
from sherlog_evals.scenario import Scenario, load_scenario, select_scenarios


def test_committed_scenarios_load_and_are_marked_synthetic():
    scenarios = select_scenarios(SCENARIO_DIR, "all")
    assert [s.id for s in scenarios] == [
        "bad-configmap-checkout",
        "bad-image-tag-frontend",
        "oomkill-cartservice",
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
