"""Eval scenarios: an alert, frozen tool responses, and what a correct investigation concludes."""

import fnmatch
from pathlib import Path
from typing import Annotated, Any, Self

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from sherlog.integrations.alertmanager import Alert
from sherlog.tools.recorder import CassetteEntry
from sherlog.verdict import CULPRIT
from sherlog.vocab import Category

SCENARIO_ID = r"^[a-z0-9][a-z0-9-]*$"


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class EvidenceSpec(_Strict):
    """A cited tool result shows a fact when it came from `tool`, called with `args` (a subset, e.g. one
    prom_query template), and one of its result fields contains `contains` (case-insensitive).

    Admissible pair rule: a (tool, marker) pair may stand for a fact only when the tool's result in the fault
    fixture carries the marker in a result field (never a request echo) and the same tool would not show it
    with the system healthy. A marker the tool shows either way (a pod name in a restart series) is not
    evidence of the fault. For a prom_query, `min` holds the marker to a series whose last value is at least
    `min`: the series' labels name the pod either way, its value is what differs."""

    tool: str = Field(min_length=1)
    contains: str = Field(min_length=1)
    args: dict[str, Any] = {}
    min: float | None = None

    @model_validator(mode="after")
    def _min_is_for_series(self) -> Self:
        if self.min is not None and self.tool != "prom_query":
            raise ValueError("min applies to prom_query series only")
        return self


class EvidenceFact(_Strict):
    """One fact of the fault, shown by any of several tool results."""

    fact: str = Field(min_length=1)
    any_of: list[EvidenceSpec] = Field(min_length=1)


class Expected(_Strict):
    category: Category
    # Empty means no culprit is expected (a no-fault scenario).
    culprits: list[Annotated[str, Field(pattern=CULPRIT)]] = []
    evidence: list[EvidenceFact] = []
    # Case-insensitive; any of them in the verdict's prose is a regression.
    forbidden: list[Annotated[str, Field(min_length=1)]] = []

    @field_validator("culprits", mode="before")
    @classmethod
    def _lowercase(cls, value: object) -> object:
        # Culprits match case-insensitively, and verdict culprits are lowercase by schema.
        return [v.lower() for v in value] if isinstance(value, list) else value


class Scenario(_Strict):
    id: str = Field(pattern=SCENARIO_ID)
    title: str = Field(min_length=1)
    # True when fixtures were written rather than recorded from a live fault; reported with every result.
    synthetic: bool
    tags: list[str] = []
    alert: Alert
    expected: Expected
    fixtures: list[CassetteEntry]

    @model_validator(mode="after")
    def _alert_has_namespace(self) -> Self:
        # Without one the first sweep makes no tool call, and a verdict needs evidence to cite.
        if "namespace" not in self.alert.labels:
            raise ValueError("the scenario alert needs a namespace label")
        return self


def load_scenario(path: Path) -> Scenario:
    """The scenario in a YAML file, which must be named after its id."""
    scenario = Scenario.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))
    if path.stem != scenario.id:
        raise ValueError(f"{path.name} holds scenario {scenario.id}; name the file {scenario.id}.yaml")
    return scenario


def select_scenarios(directory: Path, selector: str) -> list[Scenario]:
    """Scenarios in `directory` sorted by id: `smoke` (tagged smoke), `all`, or a glob over ids."""
    scenarios = [load_scenario(path) for path in sorted(directory.glob("*.yaml"))]
    if selector == "all":
        chosen = scenarios
    elif selector == "smoke":
        chosen = [s for s in scenarios if "smoke" in s.tags]
    else:
        chosen = [s for s in scenarios if fnmatch.fnmatchcase(s.id, selector)]
    if not chosen:
        raise ValueError(f"no scenarios match {selector!r} in {directory}")
    return sorted(chosen, key=lambda s: s.id)
