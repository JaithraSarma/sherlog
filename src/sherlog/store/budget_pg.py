"""`DailyBudget` over the `llm_calls` table, so the API, the worker and every replica share one breaker."""

from sherlog.config import Settings
from sherlog.llm.budget import breaker_limit
from sherlog.store.db import Pool, connection


class PgDailyBudget:
    def __init__(self, pool: Pool, settings: Settings) -> None:
        self.pool = pool
        self.settings = settings

    async def record(
        self,
        *,
        model: str,
        provider: str,
        prompt_tokens: int,
        completion_tokens: int,
        investigation_id: str | None = None,
    ) -> None:
        """Count one LLM call's tokens against `model`."""
        async with connection(self.pool) as conn:
            await conn.execute(
                "INSERT INTO llm_calls (investigation_id, model, provider, prompt_tokens, completion_tokens)"
                " VALUES (%s, %s, %s, %s, %s)",
                (investigation_id, model, provider, prompt_tokens, completion_tokens),
            )

    async def used(self, model: str) -> int:
        """Tokens `model` used in the last 24 hours (served by the (model, at) index)."""
        async with connection(self.pool) as conn:
            cur = await conn.execute(
                "SELECT coalesce(sum(prompt_tokens + completion_tokens), 0) AS used FROM llm_calls"
                " WHERE model = %s AND at > now() - interval '24 hours'",
                (model,),
            )
            row = await cur.fetchone()
        assert row is not None  # noqa: S101  # an aggregate always returns a row
        return int(row["used"])

    async def tripped(self, model: str) -> bool:
        """Whether `model` has reached its breaker limit."""
        return await self.used(model) >= breaker_limit(self.settings, model)
