"""`sherlog maintain` upkeep of incident memory: retention first, prune only on a 404 for the stored kind, and
a failed upkeep step never stops the others or retention."""

import logging
import uuid

import pytest
from fake_kube import FakeApps, FakeCore, deployment, statefulset
from kubernetes.client.exceptions import ApiException
from kubernetes.config import ConfigException

from sherlog import cli
from sherlog.config import Settings
from sherlog.errors import FrameworkError
from sherlog.maintain import memory_upkeep, prune_memories
from sherlog.memory.embed import HashEmbedder
from sherlog.memory.store import Memory, PgMemoryStore
from sherlog.tools.kube import Kube
from sherlog.vocab import Category

ACCOUNT = "0123456789abcdef0123456789abcdef"


def kube(apps: FakeApps) -> Kube:
    return Kube(FakeCore(), apps, timeout=(5.0, 20.0))


async def test_workload_exists_reads_only_the_given_kind_and_only_404_means_no():
    apps = FakeApps(
        objects={("StatefulSet", "db"): statefulset("db"), ("Deployment", "cart"): deployment("cart")}
    )
    assert await kube(apps).workload_exists("shop", "cart", "Deployment")
    assert await kube(apps).workload_exists("shop", "db", "StatefulSet")
    assert not await kube(apps).workload_exists("shop", "db", "Deployment")
    assert not await kube(apps).workload_exists("other", "cart", "Deployment")


async def fetch(pool, sql):
    async with pool.connection() as conn:
        cur = await conn.execute(sql)
        return await cur.fetchall()


async def seed(pool, *workloads: tuple[str, str, str | None]) -> None:
    store = PgMemoryStore(pool, HashEmbedder())
    for namespace, service, kind in workloads:
        memory = Memory(
            str(uuid.uuid4()),
            Category.APP_CRASH,
            None,
            namespace,
            service,
            "category:app-crash",
            workload_kind=kind,
        )
        await store.remember(memory)


async def remaining(pool) -> list[tuple[str, str]]:
    rows = await fetch(pool, "SELECT namespace, service FROM incident_memory ORDER BY 1, 2")
    return [(r["namespace"], r["service"]) for r in rows]


@pytest.mark.pg
async def test_prune_deletes_memories_whose_workload_of_the_stored_kind_is_gone(pg_pool):
    await seed(
        pg_pool,
        ("shop", "cart", "deployment"),
        ("shop", "cart", "deployment"),
        ("shop", "renamed", "deployment"),
        ("shop", "db", "statefulset"),
        # Remembered before kinds were stored: never pruned, whatever the cluster says.
        ("shop", "legacy", None),
    )
    apps = FakeApps(
        objects={("Deployment", "cart"): deployment("cart"), ("StatefulSet", "db"): statefulset("db")}
    )
    assert await prune_memories(pg_pool, kube(apps)) == 1
    assert await remaining(pg_pool) == [
        ("shop", "cart"),
        ("shop", "cart"),
        ("shop", "db"),
        ("shop", "legacy"),
    ]
    [audit] = await fetch(pg_pool, "SELECT action, details FROM audit_log")
    assert audit == {
        "action": "memory_prune",
        "details": {"deleted": 1, "workloads_gone": ["shop/deployment/renamed"]},
    }


@pytest.mark.pg
async def test_a_workload_of_another_kind_with_the_same_name_does_not_keep_it_alive(pg_pool):
    # Only the stored kind is read: a Deployment called `db` says nothing about the StatefulSet `db`.
    await seed(pg_pool, ("shop", "db", "statefulset"))
    assert (
        await prune_memories(pg_pool, kube(FakeApps(objects={("Deployment", "db"): deployment("db")}))) == 1
    )


@pytest.mark.pg
@pytest.mark.parametrize("status", [403, 500, 0])
async def test_prune_deletes_nothing_when_any_check_fails(pg_pool, status, caplog):
    await seed(pg_pool, ("shop", "gone", "deployment"))
    apps = FakeApps(error=ApiException(status=status, reason="nope"))
    with caplog.at_level(logging.WARNING, logger="sherlog.maintain"):
        assert await prune_memories(pg_pool, kube(apps)) is None
    assert await remaining(pg_pool) == [("shop", "gone")]
    assert "incident memory prune skipped" in caplog.text
    assert await fetch(pg_pool, "SELECT * FROM audit_log") == []


@pytest.mark.pg
async def test_prune_without_cluster_credentials_is_skipped_with_a_reason(pg_pool, caplog):
    await seed(pg_pool, ("shop", "gone", "deployment"))
    with caplog.at_level(logging.WARNING, logger="sherlog.maintain"):
        assert await prune_memories(pg_pool, None) is None
    assert "no Kubernetes credentials" in caplog.text
    assert await remaining(pg_pool) == [("shop", "gone")]


def no_cluster(cls, settings):
    raise ConfigException("no kubeconfig")


@pytest.mark.pg
async def test_maintain_runs_retention_then_memory_upkeep(pg_pool, capsys, monkeypatch):
    monkeypatch.setattr(cli.Kube, "from_environment", classmethod(no_cluster))
    settings = Settings(_env_file=None, memory_enabled=True, cf_account_id=ACCOUNT, cf_api_token="t")
    await cli._maintain(pg_pool, settings)
    assert capsys.readouterr().out.splitlines() == [
        "retention 14 days: deleted 0 tool calls, 0 llm calls, 0 investigations",
        "incident memory: forgot 0, pruned -, remembered 0",
    ]


@pytest.mark.pg
async def test_maintain_reports_the_pruned_count(pg_pool, capsys, monkeypatch):
    monkeypatch.setattr(cli.Kube, "from_environment", classmethod(lambda cls, settings: kube(FakeApps())))
    await seed(pg_pool, ("shop", "gone", "deployment"))
    settings = Settings(_env_file=None, memory_enabled=True, cf_account_id=ACCOUNT, cf_api_token="t")
    await cli._maintain(pg_pool, settings)
    assert "incident memory: forgot 0, pruned 1, remembered 0" in capsys.readouterr().out


@pytest.mark.pg
async def test_a_memory_upkeep_failure_never_stops_retention(pg_pool, capsys, monkeypatch, caplog):
    # The shape of a chart that turns memory on without the Workers AI token for the maintain job.
    monkeypatch.setattr(cli.Kube, "from_environment", classmethod(no_cluster))
    async with pg_pool.connection() as conn:
        await conn.execute(
            "INSERT INTO llm_calls (model, provider, prompt_tokens, completion_tokens, at)"
            " VALUES ('m', 'p', 1, 1, now() - interval '30 days')"
        )
    settings = Settings(_env_file=None, memory_enabled=True)
    with caplog.at_level(logging.ERROR, logger="sherlog.maintain"), pytest.raises(SystemExit) as exit_info:
        await cli._maintain(pg_pool, settings)
    assert exit_info.value.code == 1
    assert capsys.readouterr().out.splitlines() == [
        "retention 14 days: deleted 0 tool calls, 1 llm calls, 0 investigations",
        "incident memory: forgot 0, pruned -, remembered -",
    ]
    assert "incident memory remember failed: ValueError: Cloudflare embeddings need" in caplog.text
    audits = await fetch(pg_pool, "SELECT action, details FROM audit_log ORDER BY id")
    assert [a["action"] for a in audits] == ["retention", "memory_upkeep_failed"]
    assert audits[1]["details"]["failures"][0].startswith("remember: ValueError: Cloudflare embeddings need")


@pytest.mark.pg
async def test_each_upkeep_step_fails_alone(pg_pool, caplog):
    def unreachable():
        raise FrameworkError("kubernetes API read_namespaced_deployment failed: ConnectTimeoutError")

    await seed(pg_pool, ("shop", "cart", "deployment"))
    with caplog.at_level(logging.ERROR, logger="sherlog.maintain"):
        upkeep = await memory_upkeep(pg_pool, HashEmbedder, unreachable)
    assert (upkeep.forgotten, upkeep.pruned, upkeep.remembered) == (0, None, 0)
    assert upkeep.failures == (
        "prune: FrameworkError: kubernetes API read_namespaced_deployment failed: ConnectTimeoutError",
    )
    assert await remaining(pg_pool) == [("shop", "cart")]
