"""The proactive per-model rate limiter: token buckets for requests and tokens per minute.

Groq's free tier allows 30 RPM and 8K TPM per model per org, and a single reasoning request may be most of a
minute's tokens. Waiting here before sending is cheaper than spending a request on a 429, and keeps the
`rate_limit_hits_total` metric meaning "our accounting was wrong" rather than "we were busy".

One limiter per process. Every worker shares the provider's quota, which is why `worker_concurrency` stays 1.
"""

import asyncio
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from sherlog.config import Settings
from sherlog.errors import LLMUnavailable

Sleep = Callable[[float], Awaitable[None]]
_RESET_PART = re.compile(r"(\d+(?:\.\d+)?)(ms|h|m|s)")
_RESET_UNIT_S = {"ms": 0.001, "s": 1.0, "m": 60.0, "h": 3600.0}
# The token bucket refills over a minute; a longer token reset is some other quota (daily), not TPM pacing.
_MAX_TOKEN_RESET_S = 60.0
# Longer blocks than this are daily-quota or outage signals, not per-minute pacing: the TPM window is a
# minute, and an investigation has 900 s in all. Failing fast lets the run end as a framework error.
MAX_BLOCK_S = 60.0


def parse_reset(text: str) -> float | None:
    """Seconds in a rate-limit reset header ("7.66s", "2m59.56s", "120ms"); None when it is not one."""
    parts = _RESET_PART.findall(text)
    if not parts or "".join(n + u for n, u in parts) != text:
        return None
    return sum(float(n) * _RESET_UNIT_S[u] for n, u in parts)


@dataclass
class _Bucket:
    capacity: float
    per_second: float
    level: float
    at: float

    def refill(self, now: float) -> None:
        self.level = min(self.capacity, self.level + (now - self.at) * self.per_second)
        self.at = now

    def wait_for(self, amount: float) -> float:
        return max(0.0, (amount - self.level) / self.per_second)


@dataclass
class _ModelState:
    requests: _Bucket
    tokens: _Bucket
    lock: asyncio.Lock
    blocked_until: float = 0.0


class RateLimiter:
    def __init__(
        self, settings: Settings, clock: Callable[[], float] = time.monotonic, sleep: Sleep = asyncio.sleep
    ) -> None:
        self.settings = settings
        self._clock = clock
        self._sleep = sleep
        self._models: dict[str, _ModelState] = {}

    def _state(self, model: str) -> _ModelState:
        state = self._models.get(model)
        if state is None:
            limits = self.settings.limits_for(model)
            now = self._clock()
            # Buckets start full: a fresh process has no record of what the last minute used.
            state = _ModelState(
                requests=_Bucket(limits.rpm, limits.rpm / 60, limits.rpm, now),
                tokens=_Bucket(limits.tpm, limits.tpm / 60, limits.tpm, now),
                lock=asyncio.Lock(),
            )
            self._models[model] = state
        return state

    async def acquire(self, model: str, est_tokens: int) -> None:
        """Wait until `model` has room for one request of `est_tokens` tokens, then take it.

        Raises `LLMUnavailable` once `model` is blocked for longer than `MAX_BLOCK_S`, including a block that
        lands while this caller is already waiting: sleeping through a spent daily quota helps no one.
        """
        if est_tokens < 0:
            raise ValueError("token estimate cannot be negative")
        state = self._state(model)
        # A request bigger than a whole minute's tokens could never fit; wait for a full bucket instead and
        # let the provider decide (the prompt limit keeps real requests well under TPM).
        tokens = min(float(est_tokens), state.tokens.capacity)
        # The lock is held while sleeping so callers are served in arrival order rather than racing.
        async with state.lock:
            while True:
                now = self._clock()
                state.requests.refill(now)
                state.tokens.refill(now)
                blocked = state.blocked_until - now
                if blocked > MAX_BLOCK_S:
                    raise LLMUnavailable(f"{model}: blocked for {blocked:.0f}s")
                wait = max(
                    state.requests.wait_for(1),
                    state.tokens.wait_for(tokens),
                    state.blocked_until - now,
                )
                if wait <= 0:
                    break
                await self._sleep(wait)
            state.requests.level -= 1
            state.tokens.level -= tokens

    def settle(self, model: str, *, reserved: int, actual: int) -> None:
        """Correct a reservation once the provider reports real usage: refund an overestimate, or carry an
        underestimate as debt the next caller waits out."""
        state = self._state(model)
        state.tokens.refill(self._clock())
        state.tokens.level = min(state.tokens.capacity, state.tokens.level + reserved - actual)

    def blocked_for(self, model: str) -> float:
        """Seconds until a `block` on `model` lifts (0 when none)."""
        return max(0.0, self._state(model).blocked_until - self._clock())

    def block(self, model: str, seconds: float) -> None:
        """Hold every caller of `model` for `seconds` (a provider's `retry-after`); never shortens a block."""
        state = self._state(model)
        state.blocked_until = max(state.blocked_until, self._clock() + seconds)

    def observe(
        self,
        model: str,
        *,
        remaining_tokens: int | None = None,
        reset_tokens_s: float | None = None,
        remaining_requests: int | None = None,
    ) -> None:
        """Lower the buckets to what the provider reports after a response; never raise them.

        A fresh process starts with full buckets and a provider may meter differently, so its own count is
        the better truth. The token reset is when the provider's token bucket is full again: ours must not
        refill sooner. Request headers are only clamped: Groq's count the day, not the minute.
        """
        state = self._state(model)
        now = self._clock()
        state.tokens.refill(now)
        state.requests.refill(now)
        if remaining_tokens is not None:
            state.tokens.level = min(state.tokens.level, remaining_tokens)
        if reset_tokens_s is not None:
            until_full = min(reset_tokens_s, _MAX_TOKEN_RESET_S)
            state.tokens.level = min(
                state.tokens.level, state.tokens.capacity - until_full * state.tokens.per_second
            )
        if remaining_requests is not None:
            state.requests.level = min(state.requests.level, remaining_requests)
