"""The Postgres `Recorder`: every tool call of every investigation attempt, as the gateway recorded it."""

from psycopg.types.json import Jsonb

from sherlog.store.db import Pool, connection, pg_safe
from sherlog.tools.recorder import ToolCallRecord


class PgRecorder:
    def __init__(self, pool: Pool) -> None:
        self.pool = pool

    async def record(self, rec: ToolCallRecord) -> None:
        """Insert one call. A repeated (investigation, attempt, step) is a gateway bug and raises. Tool names
        and args may be the model's raw text, so they are made storable and redacted (`pg_safe`) like the
        response."""
        async with connection(self.pool) as conn:
            await conn.execute(
                """
                INSERT INTO tool_calls (investigation_id, attempt, step, tool, args, response, is_error,
                                        duration_ms, truncated, created_at)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    rec.investigation_id,
                    rec.attempt,
                    rec.step,
                    pg_safe(rec.tool),
                    Jsonb(pg_safe(rec.args)),
                    Jsonb(pg_safe(rec.response)),
                    rec.is_error,
                    rec.duration_ms,
                    rec.truncated,
                    rec.created_at,
                ),
            )


async def next_step(pool: Pool, investigation_id: str) -> int:
    """The step number a new attempt starts at: one past the highest recorded across all attempts, so every
    `tool_call://<tool>/<step>` ref stays unique within the investigation."""
    async with connection(pool) as conn:
        cur = await conn.execute(
            "SELECT coalesce(max(step), 0) + 1 AS next FROM tool_calls WHERE investigation_id = %s",
            (investigation_id,),
        )
        row = await cur.fetchone()
    assert row is not None  # noqa: S101  # an aggregate always returns a row
    return int(row["next"])
