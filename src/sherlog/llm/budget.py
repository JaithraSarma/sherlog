"""Budgets: the per-investigation caps (§25) and the daily token breaker.

The daily breaker is a rolling 24-hour sum of one model's tokens, tripping at `breaker_ratio` of
its TPD.

Quotas are per model (Groq free tier), so the breaker is too. When it trips, new investigations wait in the
queue rather than start and die on 429s; running ones finish (§25). `PgDailyBudget` in `store/budget_pg.py`
is the shared implementation every process sees; `MemoryDailyBudget` serves tests, evals and the MCP server.
"""

import math
import time
from collections import defaultdict, deque
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Literal, Protocol, get_args

from sherlog.clock import Clock, utc_now
from sherlog.config import Settings
from sherlog.errors import BudgetExceeded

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


BudgetKind = Literal["tool_calls", "llm_calls", "tokens", "wall_clock"]
_COUNTED: tuple[BudgetKind, ...] = ("tool_calls", "llm_calls", "tokens")


class InvestigationBudget:
    """One investigation's caps on tool calls, LLM calls, tokens and wall-clock seconds.

    `check` before spending, `spend` after: a call that is allowed may overshoot (an LLM reply's tokens are
    only known afterwards), and the next `check` stops the run.
    """

    def __init__(self, settings: Settings, clock: Callable[[], float] | None = None) -> None:
        # A monotonic clock, not the injectable UTC one: eval mode fixes that one so prompts are byte-stable,
        # which would otherwise freeze the wall-clock cap.
        self._clock = clock if clock is not None else time.monotonic
        self._started = self._clock()
        self._limits: dict[BudgetKind, int] = {
            "tool_calls": settings.max_tool_calls,
            "llm_calls": settings.max_llm_calls,
            "tokens": settings.max_tokens_per_investigation,
            "wall_clock": settings.max_wall_clock_s,
        }
        self._used: dict[BudgetKind, int] = dict.fromkeys(_COUNTED, 0)

    def spend(self, kind: BudgetKind, amount: int = 1) -> None:
        """Count `amount` of `kind` (wall-clock time counts itself)."""
        if kind not in _COUNTED:
            raise ValueError(f"cannot spend {kind}; only {', '.join(_COUNTED)} are counted")
        if amount < 0:
            raise ValueError("cannot spend a negative amount")
        self._used[kind] += amount

    def elapsed(self) -> float:
        """Wall-clock seconds this investigation has run, earlier attempts' included (`resume_elapsed`)."""
        return self._clock() - self._started

    def resume_elapsed(self, seconds: float) -> None:
        """Count `seconds` an earlier attempt already ran against the wall-clock cap, so a resumed
        investigation continues the cap instead of starting it again."""
        if seconds < 0:
            raise ValueError("cannot resume a negative elapsed time")
        self._started -= seconds

    def used(self) -> dict[BudgetKind, int]:
        """What has been spent of each counted limit (tool calls, LLM calls, tokens)."""
        return dict(self._used)

    def check(self, kind: BudgetKind, need: float | None = None) -> None:
        """Raise `BudgetExceeded(kind)` when `kind` has nothing left, or less than `need` when given."""
        if kind not in get_args(BudgetKind):
            raise ValueError(f"unknown budget kind {kind!r}")
        left = self.remaining()[kind]
        if left <= 0 or (need is not None and left < need):
            raise BudgetExceeded(kind)

    def remaining(self) -> dict[BudgetKind, int | float]:
        """What is left of each limit, never below zero; wall clock in seconds."""
        left: dict[BudgetKind, int | float] = {
            kind: max(0, self._limits[kind] - used) for kind, used in self._used.items()
        }
        left["wall_clock"] = max(0.0, self._limits["wall_clock"] - (self._clock() - self._started))
        return left
