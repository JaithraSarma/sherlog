"""Incident memory (§22, ADR 0013): past confirmed verdicts, found by category first and signature second.

A signature is built here, in code, from tokens that are enums or held to a fixed grammar (category, resource
kinds, log signals, log template ids, alert names). No prose goes in and none comes out: a search answers
with structured fields of past verdicts, never with text an attacker could have written.
"""

import math
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from enum import StrEnum
from typing import Any, Protocol

from sherlog.context.logmine import Signal
from sherlog.integrations.alertmanager import Alert, workload_of
from sherlog.memory.embed import Embedder
from sherlog.store.db import Pool, connection
from sherlog.vocab import Category


class ResourceKind(StrEnum):
    """Kinds a signature or a mechanism may name (lowercase, as in verdict culprits)."""

    POD = "pod"
    DEPLOYMENT = "deployment"
    STATEFULSET = "statefulset"
    DAEMONSET = "daemonset"
    REPLICASET = "replicaset"
    JOB = "job"
    NODE = "node"
    SERVICE = "service"
    INGRESS = "ingress"
    CONFIGMAP = "configmap"
    SECRET = "secret"  # noqa: S105 -- a kind name, not a credential
    PERSISTENTVOLUMECLAIM = "persistentvolumeclaim"
    NETWORKPOLICY = "networkpolicy"
    RESOURCEQUOTA = "resourcequota"


RESOURCE_KINDS: frozenset[str] = frozenset(k.value for k in ResourceKind)
# Alert labels that name an object of a kind.
_LABEL_KINDS = {
    "pod": "pod",
    "deployment": "deployment",
    "statefulset": "statefulset",
    "daemonset": "daemonset",
    "job": "job",
    "node": "node",
    "service": "service",
    "persistentvolumeclaim": "persistentvolumeclaim",
}
# Prometheus' rule-name grammar; alert names are operator-chosen, but label values reach us from metrics.
ALERTNAME = re.compile(r"[A-Za-z_:][A-Za-z0-9_:]{0,63}")
TEMPLATE_ID = re.compile(r"[0-9a-f]{16}")
_NAMESPACE = re.compile(r"[a-z0-9](?:[-a-z0-9]*[a-z0-9])?")
MAX_TEMPLATES = 5
MAX_ALERTNAMES = 3
DEFAULT_K = 3
DEFAULT_MAX_DISTANCE = 0.40


def signature(
    category: Category,
    *,
    kinds: Iterable[str] = (),
    signals: Iterable[Signal] = (),
    template_ids: Iterable[str] = (),
    alertnames: Iterable[str] = (),
) -> str:
    """The text that is embedded: space-separated `field:value` tokens, each group de-duplicated and sorted so
    the same incident always yields the same text. Template ids are taken in the order given (callers pass
    the most anomalous first), up to `MAX_TEMPLATES`. Anything outside the whitelists is refused."""
    category = Category(category)
    kind_set = set(kinds)
    if not kind_set <= RESOURCE_KINDS:
        raise ValueError(f"unknown resource kinds: {', '.join(sorted(kind_set - RESOURCE_KINDS))}")
    signal_set = {Signal(s) for s in signals} - {Signal.NONE}
    templates = list(dict.fromkeys(template_ids))[:MAX_TEMPLATES]
    if not all(TEMPLATE_ID.fullmatch(t) for t in templates):
        raise ValueError("template ids are 16 lowercase hex characters")
    names = set(alertnames)
    if not all(ALERTNAME.fullmatch(n) for n in names) or len(names) > MAX_ALERTNAMES:
        raise ValueError(f"alert names must be Prometheus rule names, at most {MAX_ALERTNAMES}")
    tokens = [f"category:{category.value}"]
    tokens += [f"kind:{k}" for k in sorted(kind_set)]
    tokens += [f"signal:{s.value}" for s in sorted(signal_set)]
    tokens += [f"alert:{n}" for n in sorted(names)]
    tokens += [f"template:{t}" for t in sorted(templates)]
    return " ".join(tokens)


@dataclass(frozen=True)
class Memory:
    """One incident to remember. Every field is code-built or held to a grammar."""

    investigation_id: str
    category: Category
    # The culprit's kind, or None when the verdict named no culprit.
    mechanism: str | None
    namespace: str
    service: str
    signature: str
    created_at: datetime | None = None


@dataclass(frozen=True)
class PastIncident:
    """A search hit: what the privileged loop is shown about a past incident."""

    investigation_id: str
    category: Category
    mechanism: str | None
    service: str
    date: date
    distance: float


class MemoryStore(Protocol):
    async def search(
        self,
        category: Category,
        mechanism: str | None,
        signature: str,
        *,
        k: int = DEFAULT_K,
        max_distance: float = DEFAULT_MAX_DISTANCE,
    ) -> list[PastIncident]:
        """Up to `k` memories of `category` (and `mechanism`, when given) within `max_distance` cosine
        distance of `signature`, nearest first."""
        ...


def _check_search(k: int, max_distance: float) -> None:
    if k < 1:
        raise ValueError(f"k must be at least 1, got {k}")
    if not 0 < max_distance <= 2:
        raise ValueError(f"max_distance must be in (0, 2], got {max_distance}")


def _vector_literal(vector: Sequence[float]) -> str:
    return "[" + ",".join(repr(float(x)) for x in vector) + "]"


class PgMemoryStore:
    """Memories in Postgres (`incident_memory`), embedded with `embedder`."""

    def __init__(self, pool: Pool, embedder: Embedder) -> None:
        self.pool = pool
        self.embedder = embedder

    async def remember(self, memory: Memory) -> bool:
        """Store `memory` unless its investigation is already remembered; True when stored."""
        [embedding] = await self.embedder.embed([memory.signature])
        async with connection(self.pool) as conn:
            cur = await conn.execute(
                """
                INSERT INTO incident_memory
                    (category, mechanism, namespace, service, signature, embedding, investigation_id,
                     created_at)
                VALUES (%s, %s, %s, %s, %s, %s::vector, %s, coalesce(%s, now()))
                ON CONFLICT (investigation_id) DO NOTHING
                """,
                (
                    memory.category.value,
                    memory.mechanism,
                    memory.namespace,
                    memory.service,
                    memory.signature,
                    _vector_literal(embedding),
                    memory.investigation_id,
                    memory.created_at,
                ),
            )
            return cur.rowcount == 1

    async def search(
        self,
        category: Category,
        mechanism: str | None,
        signature: str,
        *,
        k: int = DEFAULT_K,
        max_distance: float = DEFAULT_MAX_DISTANCE,
    ) -> list[PastIncident]:
        _check_search(k, max_distance)
        [query] = await self.embedder.embed([signature])
        async with connection(self.pool) as conn:
            # MATERIALIZED keeps the filter a separate step: the distance sort only ever sees rows of the
            # right category (and mechanism), so a closer vector of another category cannot crowd them out
            # the way a post-filtered approximate index scan can. Exact over one category's rows, which in a
            # single deployment are few (ADR 0013).
            cur = await conn.execute(
                """
                WITH candidates AS MATERIALIZED (
                    SELECT investigation_id, category, mechanism, service, created_at, embedding
                      FROM incident_memory
                     WHERE category = %(category)s
                       AND (%(mechanism)s::text IS NULL OR mechanism = %(mechanism)s::text)
                ), scored AS (
                    SELECT investigation_id, category, mechanism, service, created_at,
                           embedding <=> %(query)s::vector AS distance
                      FROM candidates
                )
                SELECT * FROM scored
                 WHERE distance <= %(max_distance)s
                 ORDER BY distance, investigation_id
                 LIMIT %(k)s
                """,
                {
                    "category": Category(category).value,
                    "mechanism": mechanism,
                    "query": _vector_literal(query),
                    "max_distance": max_distance,
                    "k": k,
                },
            )
            rows = await cur.fetchall()
        return [
            PastIncident(
                investigation_id=str(row["investigation_id"]),
                category=Category(row["category"]),
                mechanism=row["mechanism"],
                service=row["service"],
                date=row["created_at"].date(),
                distance=float(row["distance"]),
            )
            for row in rows
        ]


def _cosine_distance(a: Sequence[float], b: Sequence[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b, strict=True))
    return 1 - dot / (math.sqrt(sum(x * x for x in a)) * math.sqrt(sum(y * y for y in b)))


class InMemoryStore:
    """Memories held in a list, searched with the same filter-then-distance rule as `PgMemoryStore`; for
    evals, which seed a store per scenario (leave-one-out) and must replay without a database."""

    def __init__(self, embedder: Embedder, entries: Iterable[tuple[Memory, Sequence[float]]]) -> None:
        self.embedder = embedder
        self.entries = list(entries)
        if any(memory.created_at is None for memory, _ in self.entries):
            raise ValueError("in-memory entries need created_at (it is the date a search shows)")

    async def search(
        self,
        category: Category,
        mechanism: str | None,
        signature: str,
        *,
        k: int = DEFAULT_K,
        max_distance: float = DEFAULT_MAX_DISTANCE,
    ) -> list[PastIncident]:
        _check_search(k, max_distance)
        candidates = [
            (memory, vector)
            for memory, vector in self.entries
            if memory.category == category and (mechanism is None or memory.mechanism == mechanism)
        ]
        if not candidates:
            return []
        [query] = await self.embedder.embed([signature])
        scored = sorted(
            ((_cosine_distance(query, vector), memory) for memory, vector in candidates),
            key=lambda hit: (hit[0], hit[1].investigation_id),
        )
        return [
            PastIncident(
                investigation_id=memory.investigation_id,
                category=memory.category,
                mechanism=memory.mechanism,
                service=memory.service,
                date=memory.created_at.date(),  # type: ignore[union-attr]  # checked in __init__
                distance=distance,
            )
            for distance, memory in scored
            if distance <= max_distance
        ][:k]


def memory_of(
    investigation_id: str,
    *,
    alerts: Sequence[Mapping[str, Any]],
    category: Category,
    culprit: str | None,
    loki_responses: Sequence[Mapping[str, Any]],
    created_at: datetime | None = None,
) -> Memory | None:
    """The memory of one investigation from its stored data: alerts (as persisted), the verdict's category and
    culprit, and its `loki_query` results. None when it is not worth remembering: an `unknown` verdict, or no
    alert naming both a namespace and a workload (`sherlog maintain` could never check it still exists)."""
    if category is Category.UNKNOWN:
        return None
    parsed = [Alert.model_validate(a) for a in alerts]
    target = next(
        (
            (a.labels["namespace"], workload)
            for a in parsed
            # workload_of holds the workload to Kubernetes' name grammar; the namespace is checked here.
            if _NAMESPACE.fullmatch(a.labels.get("namespace", ""))
            and (workload := workload_of(a)) is not None
        ),
        None,
    )
    if target is None:
        return None
    culprit_kind = culprit.partition("/")[0] if culprit else None
    mechanism = culprit_kind if culprit_kind in RESOURCE_KINDS else None
    kinds = {_LABEL_KINDS[label] for a in parsed for label in a.labels if label in _LABEL_KINDS}
    if mechanism is not None:
        kinds.add(mechanism)
    alertnames = sorted({n for a in parsed if ALERTNAME.fullmatch(n := a.labels.get("alertname", ""))})
    templates: list[str] = []
    signals: set[Signal] = set()
    for response in loki_responses:
        for template in response.get("templates") or []:
            signal = template.get("signal")
            anomalous = template.get("is_new") is True or (signal in Signal and signal != Signal.NONE)
            if not anomalous:
                continue
            if signal in Signal:
                signals.add(Signal(signal))
            if TEMPLATE_ID.fullmatch(str(template.get("template_id", ""))):
                templates.append(template["template_id"])
    namespace, service = target
    return Memory(
        investigation_id=investigation_id,
        category=category,
        mechanism=mechanism,
        namespace=namespace,
        service=service,
        signature=signature(
            category,
            kinds=kinds,
            signals=signals,
            template_ids=templates,
            alertnames=alertnames[:MAX_ALERTNAMES],
        ),
        created_at=created_at,
    )


async def remember_confirmed(pool: Pool, store: PgMemoryStore) -> int:
    """Remember every finished investigation whose verdict more people marked Correct than Wrong in Slack and
    that is not remembered yet; returns how many were stored. Votes are the only way in: an unconfirmed
    verdict, however confident, never becomes memory."""
    async with connection(pool) as conn:
        cur = await conn.execute(
            """
            SELECT i.id, i.alerts, i.verdict, i.finished_at
              FROM investigations i
             WHERE i.state = 'done' AND i.verdict IS NOT NULL
               AND NOT EXISTS (SELECT 1 FROM incident_memory m WHERE m.investigation_id = i.id)
               AND (SELECT count(*) FILTER (WHERE f.verdict_correct)
                           - count(*) FILTER (WHERE NOT f.verdict_correct)
                      FROM feedback f WHERE f.investigation_id = i.id) > 0
             ORDER BY i.finished_at, i.id
            """
        )
        confirmed = await cur.fetchall()
    stored = 0
    for row in confirmed:
        async with connection(pool) as conn:
            cur = await conn.execute(
                "SELECT response FROM tool_calls WHERE investigation_id = %s"
                " AND tool = 'loki_query' AND NOT is_error ORDER BY attempt, step",
                (str(row["id"]),),
            )
            loki = [r["response"] for r in await cur.fetchall()]
        verdict = row["verdict"]
        memory = memory_of(
            str(row["id"]),
            alerts=row["alerts"],
            category=Category(verdict["primary_category"]),
            culprit=verdict.get("culprit"),
            loki_responses=loki,
            created_at=row["finished_at"],
        )
        if memory is not None and await store.remember(memory):
            stored += 1
    return stored
