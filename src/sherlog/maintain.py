"""`sherlog maintain`: retention, and with incident memory on, remembering confirmed verdicts and pruning
memories of workloads that are gone. Run it on a schedule (daily); the deletes are real queries, so the same
job keeps a Supabase free-tier project from pausing after a week of inactivity (§24)."""

import logging
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass

from psycopg.types.json import Jsonb

from sherlog.context.redact import redact
from sherlog.errors import FrameworkError, ToolError
from sherlog.memory.embed import Embedder
from sherlog.memory.store import PgMemoryStore, forget_disconfirmed, remember_confirmed
from sherlog.store.db import Pool, connection, pg_safe
from sherlog.tools.kube import Kube

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Deleted:
    tool_calls: int
    llm_calls: int
    investigations: int


async def run_maintenance(pool: Pool, retention_days: int) -> Deleted:
    """Delete tool calls, LLM calls and finished (`done`) investigations older than `retention_days`, and
    audit the counts. Dead investigations and their tool calls are kept (never deleted here): they are what
    an operator has to look at."""
    if retention_days < 1:
        # The daily breaker reads the last 24 hours of llm_calls.
        raise ValueError(f"retention_days must be at least 1, got {retention_days}")
    params = {"days": retention_days}
    async with connection(pool) as conn, conn.transaction():
        # Steps of dead (and still live) investigations stay as long as the investigation does: they are the
        # evidence an operator reads to find out why it died. MCP sessions and done investigations age out.
        tool_calls = await conn.execute(
            """
            DELETE FROM tool_calls
             WHERE created_at < now() - make_interval(days => %(days)s)
               AND investigation_id NOT IN (SELECT id::text FROM investigations WHERE state <> 'done')
            """,
            params,
        )
        llm_calls = await conn.execute(
            "DELETE FROM llm_calls WHERE at < now() - make_interval(days => %(days)s)", params
        )
        investigations = await conn.execute(
            "DELETE FROM investigations"
            " WHERE state = 'done' AND finished_at < now() - make_interval(days => %(days)s)",
            params,
        )
        deleted = Deleted(tool_calls.rowcount, llm_calls.rowcount, investigations.rowcount)
        await conn.execute(
            "INSERT INTO audit_log (actor, action, details) VALUES ('sherlog maintain', 'retention', %s)",
            (Jsonb({"retention_days": retention_days, **asdict(deleted)}),),
        )
    return deleted


# incident_memory.workload_kind -> the Kubernetes kind Kube.workload_exists reads.
_KINDS = {"deployment": "Deployment", "statefulset": "StatefulSet", "daemonset": "DaemonSet"}


async def prune_memories(pool: Pool, kube: Kube | None) -> int | None:
    """Delete incident memories whose workload no longer exists (renamed or removed, §22) and audit the count;
    None when skipped. Each memory's workload is read as the kind it was remembered as (memories without one
    are never pruned). Every workload is checked before anything is deleted, and any failure to check (no
    cluster configured, RBAC refusal, unreachable API) skips the whole prune: a memory is deleted only on a
    404 for its own kind, never on an error."""
    if kube is None:
        log.warning("incident memory prune skipped: no Kubernetes credentials (in-cluster or kubeconfig)")
        return None
    async with connection(pool) as conn:
        cur = await conn.execute(
            "SELECT DISTINCT namespace, service, workload_kind FROM incident_memory"
            " WHERE workload_kind IS NOT NULL ORDER BY 1, 2, 3"
        )
        workloads = [(row["namespace"], row["service"], row["workload_kind"]) for row in await cur.fetchall()]
    gone: list[tuple[str, str, str]] = []
    for namespace, service, kind in workloads:
        try:
            exists = await kube.workload_exists(namespace, service, _KINDS[kind])
        except (ToolError, FrameworkError) as e:
            log.warning("incident memory prune skipped: %s", redact(str(e)))
            return None
        if not exists:
            gone.append((namespace, service, kind))
    async with connection(pool) as conn, conn.transaction():
        deleted = 0
        for namespace, service, kind in gone:
            cur = await conn.execute(
                "DELETE FROM incident_memory WHERE namespace = %s AND service = %s AND workload_kind = %s",
                (namespace, service, kind),
            )
            deleted += cur.rowcount
        await conn.execute(
            "INSERT INTO audit_log (actor, action, details) VALUES ('sherlog maintain', 'memory_prune', %s)",
            (Jsonb({"deleted": deleted, "workloads_gone": [f"{ns}/{k}/{svc}" for ns, svc, k in gone]}),),
        )
    return deleted


@dataclass(frozen=True)
class MemoryUpkeep:
    """What one maintain run did to incident memory; a count is None when its step failed or was skipped."""

    forgotten: int | None
    pruned: int | None
    remembered: int | None
    # "<step>: <redacted reason>" for each step that failed.
    failures: tuple[str, ...]


async def memory_upkeep(
    pool: Pool, embedder: Callable[[], Embedder], kube: Callable[[], Kube | None]
) -> MemoryUpkeep:
    """Forget disconfirmed memories, prune those of gone workloads, remember newly confirmed verdicts. Run
    after retention, and each step on its own: a Workers AI outage, a missing token or an unreachable cluster
    fails that step only. A failure is logged with a redacted reason and audited (`memory_upkeep_failed`),
    so it is queryable as well as visible in the job's exit status (see `sherlog.cli`)."""
    failures: list[str] = []

    async def step(name: str, run: Callable[[], Awaitable[int | None]]) -> int | None:
        try:
            return await run()
        except (ValueError, FrameworkError) as e:
            reason = redact(f"{type(e).__name__}: {e}")
            log.error("incident memory %s failed: %s", name, reason)
            failures.append(f"{name}: {reason}")
            return None

    async def remember() -> int:
        return await remember_confirmed(pool, PgMemoryStore(pool, embedder()))

    forgotten = await step("forget", lambda: forget_disconfirmed(pool))
    pruned = await step("prune", lambda: prune_memories(pool, kube()))
    remembered = await step("remember", remember)
    if failures:
        async with connection(pool) as conn:
            await conn.execute(
                "INSERT INTO audit_log (actor, action, details)"
                " VALUES ('sherlog maintain', 'memory_upkeep_failed', %s)",
                (Jsonb(pg_safe({"failures": failures})),),
            )
    return MemoryUpkeep(forgotten, pruned, remembered, tuple(failures))
