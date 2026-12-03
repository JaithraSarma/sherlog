"""The Postgres `Recorder`: every tool call of every investigation attempt, as the gateway recorded it."""

from psycopg.types.json import Jsonb

from sherlog.store.db import Pool
from sherlog.tools.recorder import ToolCallRecord


class PgRecorder:
    def __init__(self, pool: Pool) -> None:
        self.pool = pool

    async def record(self, rec: ToolCallRecord) -> None:
        """Insert one call. A repeated (investigation, attempt, step) is a gateway bug and raises."""
        async with self.pool.connection() as conn:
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
                    rec.tool,
                    Jsonb(rec.args),
                    Jsonb(rec.response),
                    rec.is_error,
                    rec.duration_ms,
                    rec.truncated,
                    rec.created_at,
                ),
            )
