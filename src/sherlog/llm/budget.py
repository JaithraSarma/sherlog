"""The daily token breaker: a rolling 24-hour sum of one model's tokens, tripping at `breaker_ratio` of
its TPD.

Quotas are per model (Groq free tier), so the breaker is too. When it trips, new investigations wait in the
queue rather than start and die on 429s; running ones finish (§25). `PgDailyBudget` in `store/budget_pg.py`
is the shared implementation every process sees; this in-memory one serves tests, evals and the MCP server.
"""

import math
from collections import defaultdict, deque
from datetime import datetime, timedelta
from typing import Protocol

from sherlog.config import Settings
from sherlog.tools.registry import Clock, utc_now

WINDOW = timedelta(hours=24)


class DailyBudget(Protocol):
    async def record(
        self,
        *,
        model: str,
        provider: str,
        prompt_tokens: int,
        completion_tokens: int,
        investigation_id: str | None = None,
    ) -> None: ...

    async def used(self, model: str) -> int: ...

    async def tripped(self, model: str) -> bool: ...


def breaker_limit(settings: Settings, model: str) -> int:
    """Tokens `model` may use in any 24 hours before the breaker trips."""
    return math.floor(settings.breaker_ratio * settings.limits_for(model).tpd)


class MemoryDailyBudget:
    def __init__(self, settings: Settings, clock: Clock = utc_now) -> None:
        self.settings = settings
        self._clock = clock
        self._calls: defaultdict[str, deque[tuple[datetime, int]]] = defaultdict(deque)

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
        if prompt_tokens < 0 or completion_tokens < 0:
            raise ValueError("token counts cannot be negative")
        self._calls[model].append((self._clock(), prompt_tokens + completion_tokens))

    async def used(self, model: str) -> int:
        """Tokens `model` used in the last 24 hours."""
        calls = self._calls[model]
        cutoff = self._clock() - WINDOW
        while calls and calls[0][0] <= cutoff:
            calls.popleft()
        return sum(tokens for _, tokens in calls)

    async def tripped(self, model: str) -> bool:
        """Whether `model` has reached its breaker limit."""
        return await self.used(model) >= breaker_limit(self.settings, model)
