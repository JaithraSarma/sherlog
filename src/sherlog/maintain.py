"""`sherlog maintain`: retention, and with incident memory on, remembering confirmed verdicts and pruning
memories of workloads that are gone. Run it on a schedule (daily); the deletes are real queries, so the same
job keeps a Supabase free-tier project from pausing after a week of inactivity (§24)."""

import logging
from dataclasses import asdict, dataclass

from psycopg.types.json import Jsonb

from sherlog.context.redact import redact
from sherlog.errors import FrameworkError, ToolError
from sherlog.store.db import Pool, connection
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


async def prune_memories(pool: Pool, kube: Kube | None) -> int | None:
    """Delete incident memories whose workload no longer exists (renamed or removed, §22) and audit the count;
    None when skipped. Every workload is checked before anything is deleted, and any failure to check (no
    cluster configured, RBAC refusal, unreachable API) skips the whole prune: a memory is never deleted on an
    error, only on a 404."""
    if kube is None:
        log.warning("incident memory prune skipped: no Kubernetes cluster is configured")
        return None
    async with connection(pool) as conn:
        cur = await conn.execute("SELECT DISTINCT namespace, service FROM incident_memory ORDER BY 1, 2")
        workloads = [(row["namespace"], row["service"]) for row in await cur.fetchall()]
    gone: list[tuple[str, str]] = []
    for namespace, service in workloads:
        try:
            exists = await kube.workload_exists(namespace, service)
        except (ToolError, FrameworkError) as e:
            log.warning("incident memory prune skipped: %s", redact(str(e)))
            return None
        if not exists:
            gone.append((namespace, service))
    async with connection(pool) as conn, conn.transaction():
        deleted = 0
        for namespace, service in gone:
            cur = await conn.execute(
                "DELETE FROM incident_memory WHERE namespace = %s AND service = %s", (namespace, service)
            )
            deleted += cur.rowcount
        await conn.execute(
            "INSERT INTO audit_log (actor, action, details) VALUES ('sherlog maintain', 'memory_prune', %s)",
            (Jsonb({"deleted": deleted, "workloads_gone": [f"{ns}/{svc}" for ns, svc in gone]}),),
        )
    return deleted
