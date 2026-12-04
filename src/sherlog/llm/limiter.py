"""The proactive per-model rate limiter: token buckets for requests and tokens per minute.

Groq's free tier allows 30 RPM and 8K TPM per model per org, and a single reasoning request may be most of a
minute's tokens. Waiting here before sending is cheaper than spending a request on a 429, and keeps the
`rate_limit_hits_total` metric meaning "our accounting was wrong" rather than "we were busy".

One limiter per process. Every worker shares the provider's quota, which is why `worker_concurrency` stays 1.
"""

import asyncio
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from sherlog.config import Settings

Sleep = Callable[[float], Awaitable[None]]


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
        """Wait until `model` has room for one request of `est_tokens` tokens, then take it."""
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

    def block(self, model: str, seconds: float) -> None:
        """Hold every caller of `model` for `seconds` (a provider's `retry-after`); never shortens a block."""
        state = self._state(model)
        state.blocked_until = max(state.blocked_until, self._clock() + seconds)
