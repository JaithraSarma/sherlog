"""Incident memory for evals (§22): seed memories from scenario ground truth, and give each scenario a store
holding every scenario's memory except its own (leave-one-out), so no run can retrieve its own answer.

`sherlog-eval seed-memory` embeds the seeds once and writes them to a file; `run --memory` loads that file,
so a run needs no database and the corpus embeddings never change between a recording and its replay.
"""

import json
import uuid
from collections.abc import Callable, Sequence
from datetime import datetime
from pathlib import Path

from pydantic import BaseModel, ConfigDict

from sherlog.integrations.alertmanager import stored_alert
from sherlog.memory.embed import Embedder
from sherlog.memory.store import InMemoryStore, Memory, MemoryStore, memory_of
from sherlog.vocab import Category
from sherlog_evals.scenario import Scenario

# Seeded memories get opaque ids: an id derived visibly from the scenario id ("oomkill-...") would tell the
# model the answer of whichever scenario it named.
_MEMORY_NAMESPACE = uuid.UUID("0d7c5c8e-2b6f-4a51-9f3e-6a1c2e9b7d40")


class SeedEntry(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    scenario_id: str
    embedder: str
    investigation_id: str
    category: Category
    mechanism: str | None
    namespace: str
    service: str
    workload_kind: str
    created_at: datetime
    signature: str
    embedding: list[float]

    def memory(self) -> Memory:
        return Memory(
            investigation_id=self.investigation_id,
            category=self.category,
            mechanism=self.mechanism,
            namespace=self.namespace,
            service=self.service,
            signature=self.signature,
            created_at=self.created_at,
            workload_kind=self.workload_kind,
        )


def memory_id(scenario_id: str) -> str:
    return str(uuid.uuid5(_MEMORY_NAMESPACE, scenario_id))


def ground_truth_memory(scenario: Scenario) -> Memory | None:
    """The memory a confirmed investigation of `scenario` would leave: its expected category and culprit, its
    alert, and its recorded `loki_query` results. None where production would remember nothing either."""
    culprits = scenario.expected.culprits
    return memory_of(
        memory_id(scenario.id),
        alerts=[stored_alert(scenario.alert)],
        category=scenario.expected.category,
        culprit=culprits[0] if culprits else None,
        loki_responses=[f.response for f in scenario.fixtures if f.tool == "loki_query" and not f.is_error],
        describe_responses=[
            f.response for f in scenario.fixtures if f.tool == "kube_describe" and not f.is_error
        ],
        created_at=scenario.alert.starts_at,
    )


async def seed_entries(scenarios: Sequence[Scenario], embedder: Embedder) -> list[SeedEntry]:
    """One entry per scenario that yields a memory, embedded in one batch, in scenario order."""
    memories = [(s.id, m) for s in scenarios if (m := ground_truth_memory(s)) is not None]
    vectors = await embedder.embed([m.signature for _, m in memories])
    return [
        SeedEntry(
            scenario_id=scenario_id,
            embedder=embedder.name,
            investigation_id=m.investigation_id,
            category=m.category,
            mechanism=m.mechanism,
            namespace=m.namespace,
            service=m.service,
            workload_kind=m.workload_kind,  # type: ignore[arg-type]  # memory_of always sets it
            created_at=m.created_at,  # type: ignore[arg-type]  # ground truth always dates it
            signature=m.signature,
            embedding=vector,
        )
        for (scenario_id, m), vector in zip(memories, vectors, strict=True)
    ]


def write_seed(path: Path, entries: Sequence[SeedEntry]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = [e.model_dump(mode="json") for e in entries]
    path.write_text(json.dumps(rows, indent=1) + "\n", encoding="utf-8", newline="\n")


def load_seed(path: Path, embedder: Embedder) -> list[SeedEntry]:
    """The seed file at `path`, which must have been embedded by `embedder` (vectors from two embedders are
    not comparable)."""
    entries = [SeedEntry.model_validate(row) for row in json.loads(path.read_text(encoding="utf-8"))]
    others = sorted({e.embedder for e in entries} - {embedder.name})
    if others:
        raise ValueError(f"{path} was embedded with {', '.join(others)}, not {embedder.name}")
    return entries


def leave_one_out(entries: Sequence[SeedEntry], embedder: Embedder) -> Callable[[Scenario], MemoryStore]:
    """For each scenario, a store of every other scenario's memory."""

    def store_for(scenario: Scenario) -> MemoryStore:
        kept = [(e.memory(), e.embedding) for e in entries if e.scenario_id != scenario.id]
        return InMemoryStore(embedder, kept)

    return store_for
