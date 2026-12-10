"""`sherlog maintain` upkeep of incident memory: prune memories of workloads that are gone, never on error."""

import logging
import uuid

import pytest
from fake_kube import FakeApps, FakeCore, deployment, statefulset
from kubernetes.client.exceptions import ApiException
from kubernetes.config import ConfigException

from sherlog import cli
from sherlog.config import Settings
from sherlog.maintain import prune_memories
from sherlog.memory.embed import HashEmbedder
from sherlog.memory.store import Memory, PgMemoryStore
from sherlog.tools.kube import Kube
from sherlog.vocab import Category

ACCOUNT = "0123456789abcdef0123456789abcdef"


def kube(apps: FakeApps) -> Kube:
    return Kube(FakeCore(), apps, timeout=(5.0, 20.0))


async def test_workload_exists_tries_every_workload_kind_and_only_404_means_no():
    apps = FakeApps(
        objects={("StatefulSet", "db"): statefulset("db"), ("Deployment", "cart"): deployment("cart")}
    )
    assert await kube(apps).workload_exists("shop", "cart")
    assert await kube(apps).workload_exists("shop", "db")
    assert not await kube(apps).workload_exists("shop", "gone")
    assert not await kube(apps).workload_exists("other", "cart")


async def fetch(pool, sql):
    async with pool.connection() as conn:
        cur = await conn.execute(sql)
        return await cur.fetchall()


async def seed(pool, *workloads: tuple[str, str]) -> None:
    store = PgMemoryStore(pool, HashEmbedder())
    for namespace, service in workloads:
        memory = Memory(str(uuid.uuid4()), Category.APP_CRASH, None, namespace, service, "category:app-crash")
        await store.remember(memory)


async def remaining(pool) -> list[tuple[str, str]]:
    rows = await fetch(pool, "SELECT namespace, service FROM incident_memory ORDER BY 1, 2")
    return [(r["namespace"], r["service"]) for r in rows]


@pytest.mark.pg
async def test_prune_deletes_memories_of_workloads_that_no_longer_exist(pg_pool):
    await seed(pg_pool, ("shop", "cart"), ("shop", "cart"), ("shop", "renamed"), ("shop", "db"))
    apps = FakeApps(
        objects={("Deployment", "cart"): deployment("cart"), ("StatefulSet", "db"): statefulset("db")}
    )
    assert await prune_memories(pg_pool, kube(apps)) == 1
    assert await remaining(pg_pool) == [("shop", "cart"), ("shop", "cart"), ("shop", "db")]
    [audit] = await fetch(pg_pool, "SELECT action, details FROM audit_log")
    assert audit == {"action": "memory_prune", "details": {"deleted": 1, "workloads_gone": ["shop/renamed"]}}


@pytest.mark.pg
@pytest.mark.parametrize("status", [403, 500, 0])
async def test_prune_deletes_nothing_when_any_check_fails(pg_pool, status, caplog):
    await seed(pg_pool, ("shop", "gone"))
    apps = FakeApps(error=ApiException(status=status, reason="nope"))
    with caplog.at_level(logging.WARNING, logger="sherlog.maintain"):
        assert await prune_memories(pg_pool, kube(apps)) is None
    assert await remaining(pg_pool) == [("shop", "gone")]
    assert "incident memory prune skipped" in caplog.text
    assert await fetch(pg_pool, "SELECT * FROM audit_log") == []


@pytest.mark.pg
async def test_prune_without_a_cluster_is_skipped_with_a_reason(pg_pool, caplog):
    await seed(pg_pool, ("shop", "gone"))
    with caplog.at_level(logging.WARNING, logger="sherlog.maintain"):
        assert await prune_memories(pg_pool, None) is None
    assert "no Kubernetes cluster is configured" in caplog.text
    assert await remaining(pg_pool) == [("shop", "gone")]


@pytest.mark.pg
async def test_maintain_remembers_and_prunes_when_memory_is_enabled(pg_pool, capsys, monkeypatch):
    def no_cluster(cls, settings):
        raise ConfigException("no kubeconfig")

    monkeypatch.setattr(cli.Kube, "from_environment", classmethod(no_cluster))
    settings = Settings(_env_file=None, memory_enabled=True, cf_account_id=ACCOUNT, cf_api_token="t")
    await cli._maintain(pg_pool, settings)
    assert capsys.readouterr().out.splitlines() == [
        "incident memory: remembered 0 confirmed verdicts",
        "incident memory: prune skipped",
        "retention 14 days: deleted 0 tool calls, 0 llm calls, 0 investigations",
    ]


@pytest.mark.pg
async def test_maintain_reports_the_pruned_count(pg_pool, capsys, monkeypatch):
    monkeypatch.setattr(cli.Kube, "from_environment", classmethod(lambda cls, settings: kube(FakeApps())))
    await seed(pg_pool, ("shop", "gone"))
    settings = Settings(_env_file=None, memory_enabled=True, cf_account_id=ACCOUNT, cf_api_token="t")
    await cli._maintain(pg_pool, settings)
    assert "incident memory: pruned 1" in capsys.readouterr().out
