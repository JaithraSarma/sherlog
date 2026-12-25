"""incident_memory against Postgres + pgvector: filter before vector ordering, the distance threshold, and
remembering only confirmed verdicts."""

import math
import uuid
from datetime import UTC, datetime

import pytest
from psycopg.types.json import Jsonb

from sherlog.memory.embed import EMBEDDING_DIMS
from sherlog.memory.store import (
    Memory,
    PgMemoryStore,
    _vector_literal,
    forget_disconfirmed,
    remember_confirmed,
)
from sherlog.store.db import open_pool
from sherlog.vocab import Category

pytestmark = pytest.mark.pg

T0 = datetime(2026, 11, 24, 14, 35, tzinfo=UTC)


def unit(angle: float) -> list[float]:
    """A unit vector at `angle` radians from the first axis, in the plane of the first two: its cosine
    distance to `unit(0)` is 1 - cos(angle), so tests can place memories at chosen distances."""
    return [math.cos(angle), math.sin(angle)] + [0.0] * (EMBEDDING_DIMS - 2)


def at_distance(distance: float) -> list[float]:
    return unit(math.acos(1 - distance))


class FakeEmbedder:
    """Signature text -> a chosen vector, so distances are exact."""

    name = "fake"

    def __init__(self, vectors: dict[str, list[float]]) -> None:
        self.vectors = vectors
        self.calls: list[list[str]] = []

    async def embed(self, texts):
        self.calls.append(list(texts))
        return [self.vectors[t] for t in texts]


def memory(sig: str, category: Category, mechanism: str | None = "deployment", **kw) -> Memory:
    return Memory(
        investigation_id=kw.get("iid", str(uuid.uuid4())),
        category=category,
        mechanism=mechanism,
        namespace="shop",
        service=kw.get("service", "cart"),
        signature=sig,
        created_at=kw.get("created_at", T0),
    )


NAIVE = (
    "SELECT investigation_id FROM incident_memory WHERE category = %s"
    " ORDER BY embedding <=> %s::vector LIMIT 3"
)


async def test_filter_runs_before_the_vector_ordering(pg_pool, pg_url):
    vectors = {"query": unit(0), "cpu": at_distance(0.30)}
    vectors |= {f"oom-{i}": at_distance(0.001 * i) for i in range(60)}
    # Sixty memory-limit memories nearer the query than the one cpu-throttling memory: more than an HNSW
    # scan's 40 candidates (hnsw.ef_search), so a query filtering after an index scan finds no such row.
    for i in range(60):
        assert await PgMemoryStore(pg_pool, FakeEmbedder(vectors)).remember(
            memory(f"oom-{i}", Category.MEMORY_LIMIT)
        )
    cpu = memory("cpu", Category.CPU_THROTTLING)
    assert await PgMemoryStore(pg_pool, FakeEmbedder(vectors)).remember(cpu)

    [row] = await execute(pg_pool, "SELECT current_schema() AS schema")
    # Sequential scans priced out and the category btree gone (this test's schema only), so the planner takes
    # the HNSW index wherever it can: on 61 rows it would otherwise sort exactly, and a naive post-filtering
    # query would pass this test too. Iterative index scans (on by default from pgvector 1.0) would also
    # rescue the naive query, so they are off.
    await execute(pg_pool, "DROP INDEX incident_memory_filter")
    indexed = await open_pool(
        pg_url,
        options=f"-c search_path={row['schema']},public -c enable_seqscan=off -c hnsw.iterative_scan=off",
    )
    try:
        query = _vector_literal(unit(0))
        plan = await execute(indexed, "EXPLAIN " + NAIVE, ("cpu-throttling", query))
        assert "incident_memory_embedding" in " ".join(r["QUERY PLAN"] for r in plan)
        # The naive query, on the index, loses the row: this is the failure the filter-first query prevents.
        assert await execute(indexed, NAIVE, ("cpu-throttling", query)) == []

        store = PgMemoryStore(indexed, FakeEmbedder(vectors))
        hits = await store.search(Category.CPU_THROTTLING, None, "query")
        assert [(h.investigation_id, h.category) for h in hits] == [
            (cpu.investigation_id, Category.CPU_THROTTLING)
        ]
        assert hits[0].distance == pytest.approx(0.30, abs=1e-6)
        assert hits[0].date == T0.date() and hits[0].service == "cart" and hits[0].mechanism == "deployment"
        # A closer vector of the wrong category is never returned, at any threshold.
        assert await store.search(Category.CPU_THROTTLING, None, "query", max_distance=2, k=100) == hits
    finally:
        await indexed.close()


async def test_mechanism_filters_too_and_none_means_any(pg_pool):
    vectors = {"query": unit(0), "dep": at_distance(0.1), "cm": at_distance(0.05), "none": at_distance(0.2)}
    store = PgMemoryStore(pg_pool, FakeEmbedder(vectors))
    dep = memory("dep", Category.CONFIG_ERROR, "deployment")
    cm = memory("cm", Category.CONFIG_ERROR, "configmap")
    none = memory("none", Category.CONFIG_ERROR, None)
    for m in (dep, cm, none):
        await store.remember(m)
    assert [h.investigation_id for h in await store.search(Category.CONFIG_ERROR, "deployment", "query")] == [
        dep.investigation_id
    ]
    ids = [h.investigation_id for h in await store.search(Category.CONFIG_ERROR, None, "query")]
    assert ids == [cm.investigation_id, dep.investigation_id, none.investigation_id]


async def test_threshold_and_k_nearest_first(pg_pool):
    distances = {"d10": 0.10, "d39": 0.39, "d41": 0.41, "d05": 0.05}
    vectors = {"query": unit(0)} | {name: at_distance(d) for name, d in distances.items()}
    store = PgMemoryStore(pg_pool, FakeEmbedder(vectors))
    ids = {name: str(uuid.uuid4()) for name in distances}
    for name in distances:
        await store.remember(memory(name, Category.APP_CRASH, iid=ids[name]))

    hits = await store.search(Category.APP_CRASH, None, "query", k=10)
    # 0.41 is past the default 0.40 threshold.
    assert [h.investigation_id for h in hits] == [ids["d05"], ids["d10"], ids["d39"]]
    assert [round(h.distance, 4) for h in hits] == [0.05, 0.10, 0.39]
    assert [h.investigation_id for h in await store.search(Category.APP_CRASH, None, "query", k=2)] == [
        ids["d05"],
        ids["d10"],
    ]
    tight = await store.search(Category.APP_CRASH, None, "query", max_distance=0.07)
    assert [h.investigation_id for h in tight] == [ids["d05"]]


async def test_an_investigation_is_remembered_once(pg_pool):
    store = PgMemoryStore(pg_pool, FakeEmbedder({"s": unit(0)}))
    m = memory("s", Category.APP_CRASH)
    assert await store.remember(m)
    assert not await store.remember(m)


async def test_search_bounds_are_checked_before_embedding(pg_pool):
    embedder = FakeEmbedder({})
    with pytest.raises(ValueError, match="k must be"):
        await PgMemoryStore(pg_pool, embedder).search(Category.APP_CRASH, None, "q", k=0)
    assert embedder.calls == []


async def execute(pool, sql, params=()):
    async with pool.connection() as conn:
        cur = await conn.execute(sql, params)
        return await cur.fetchall() if cur.description else None


async def investigation(pool, verdict: dict | None, *, state="done", votes=(), loki=()) -> uuid.UUID:
    alerts = [
        {
            "status": "firing",
            "labels": {
                "alertname": "KubePodCrashLooping",
                "namespace": "boutique",
                "pod": "cart-6f8d9c7b54-q7xkz",
            },
            "startsAt": T0.isoformat(),
        }
    ]
    [row] = await execute(
        pool,
        "INSERT INTO investigations (dedup_key, alerts, state, verdict, finished_at)"
        " VALUES (%s, %s, %s, %s, %s) RETURNING id",
        (
            f"boutique|{uuid.uuid4().hex[:6]}",
            Jsonb(alerts),
            state,
            None if verdict is None else Jsonb(verdict),
            T0,
        ),
    )
    for i, correct in enumerate(votes):
        await execute(
            pool,
            "INSERT INTO feedback (investigation_id, slack_user_hash, verdict_correct) VALUES (%s, %s, %s)",
            (row["id"], f"user-{i}", correct),
        )
    for step, response in enumerate(loki, start=1):
        await execute(
            pool,
            "INSERT INTO tool_calls (investigation_id, attempt, step, tool, args, response, is_error,"
            " duration_ms, truncated, created_at)"
            " VALUES (%s, 1, %s, 'loki_query', '{}', %s, false, 1, false, %s)",
            (str(row["id"]), step, Jsonb(response), T0),
        )
    return row["id"]


class SignatureEmbedder:
    """Any signature -> one vector; records what it was asked to embed."""

    name = "fake"

    def __init__(self) -> None:
        self.texts: list[str] = []

    async def embed(self, texts):
        self.texts.extend(texts)
        return [unit(0) for _ in texts]


async def test_only_verdicts_confirmed_in_slack_are_remembered(pg_pool):
    oom = {"primary_category": "memory-limit", "culprit": "deployment/cart"}
    loki = [{"templates": [{"template_id": "1111111111111111", "signal": "oom", "is_new": True}]}]
    confirmed = await investigation(pg_pool, oom, votes=[True, True, False], loki=loki)
    await investigation(pg_pool, oom, votes=[True, False])  # tied
    await investigation(pg_pool, oom, votes=[False])
    await investigation(pg_pool, oom)  # no votes
    await investigation(pg_pool, {"primary_category": "unknown", "culprit": None}, votes=[True])
    await investigation(pg_pool, oom, state="dead", votes=[True])
    await investigation(pg_pool, None, votes=[True])

    embedder = SignatureEmbedder()
    store = PgMemoryStore(pg_pool, embedder)
    assert await remember_confirmed(pg_pool, store) == 1
    assert await remember_confirmed(pg_pool, store) == 0  # already remembered
    rows = await execute(pg_pool, "SELECT * FROM incident_memory")
    assert [
        (
            r["investigation_id"],
            r["category"],
            r["mechanism"],
            r["namespace"],
            r["service"],
            r["workload_kind"],
        )
        for r in rows
    ] == [(confirmed, "memory-limit", "deployment", "boutique", "cart", "deployment")]
    assert rows[0]["created_at"] == T0
    assert embedder.texts == [
        "category:memory-limit kind:deployment kind:pod signal:oom alert:KubePodCrashLooping "
        "template:1111111111111111"
    ]


async def test_memories_whose_votes_turned_are_forgotten(pg_pool):
    oom = {"primary_category": "memory-limit", "culprit": "deployment/cart"}
    kept = await investigation(pg_pool, oom, votes=[True, True, False])
    turned = await investigation(pg_pool, oom, votes=[True])
    store = PgMemoryStore(pg_pool, SignatureEmbedder())
    assert await remember_confirmed(pg_pool, store) == 2
    # A second voter marks `turned` Wrong: 1 Correct, 1 Wrong is no longer confirmed.
    await execute(
        pg_pool,
        "INSERT INTO feedback (investigation_id, slack_user_hash, verdict_correct)"
        " VALUES (%s, 'late', false)",
        (turned,),
    )
    # A memory whose investigation retention already deleted has no votes left to turn, and is kept.
    orphan = memory("s", Category.APP_CRASH)
    await PgMemoryStore(pg_pool, FakeEmbedder({"s": unit(0)})).remember(orphan)
    assert await forget_disconfirmed(pg_pool) == 1
    rows = await execute(pg_pool, "SELECT investigation_id FROM incident_memory ORDER BY created_at, id")
    assert {str(r["investigation_id"]) for r in rows} == {str(kept), orphan.investigation_id}


async def test_one_unreadable_investigation_does_not_block_the_rest(pg_pool):
    # Ledger R1: a verdict that cannot be read as a memory used to stop every confirmed one after it.
    oom = {"primary_category": "memory-limit", "culprit": "deployment/cart"}
    bad = await investigation(pg_pool, {"primary_category": "not-a-category"}, votes=[True])
    good = await investigation(pg_pool, oom, votes=[True])
    with pytest.raises(ValueError, match=rf"remembered 1; 1 confirmed investigation\(s\) .*: {bad}$"):
        await remember_confirmed(pg_pool, PgMemoryStore(pg_pool, SignatureEmbedder()))
    rows = await execute(pg_pool, "SELECT investigation_id FROM incident_memory")
    assert [r["investigation_id"] for r in rows] == [good]
