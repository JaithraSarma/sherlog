"""`sherlog maintain`: retention. Run it on a schedule (daily); the deletes are real queries, so the same job
keeps a Supabase free-tier project from pausing after a week of inactivity (§24)."""

from dataclasses import asdict, dataclass

from psycopg.types.json import Jsonb

from sherlog.store.db import Pool, connection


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
