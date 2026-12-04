from datetime import UTC, datetime, timedelta

import pytest

from sherlog.config import ModelLimits, Settings
from sherlog.llm.budget import MemoryDailyBudget, breaker_limit


class Clock:
    def __init__(self) -> None:
        self.now = datetime(2026, 12, 1, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now


def make(tpd: int = 1000) -> tuple[MemoryDailyBudget, Clock]:
    clock = Clock()
    settings = Settings(_env_file=None, model_limits={"m": ModelLimits(tpd=tpd)}, breaker_ratio=0.8)
    return MemoryDailyBudget(settings, clock=clock), clock


def test_breaker_limit_is_ratio_of_the_models_tpd():
    settings = Settings(_env_file=None, breaker_ratio=0.8)
    assert breaker_limit(settings, "openai/gpt-oss-120b") == 160_000


async def test_rolling_window_and_trip():
    budget, clock = make()
    await budget.record(model="m", provider="groq", prompt_tokens=500, completion_tokens=200)
    await budget.record(model="other", provider="groq", prompt_tokens=5000, completion_tokens=0)
    clock.now += timedelta(hours=23)
    await budget.record(model="m", provider="groq", prompt_tokens=100, completion_tokens=0)
    assert await budget.used("m") == 800
    assert await budget.tripped("m")
    clock.now += timedelta(hours=1)
    assert await budget.used("m") == 100
    assert not await budget.tripped("m")


async def test_negative_tokens_are_refused():
    budget, _ = make()
    with pytest.raises(ValueError, match="negative"):
        await budget.record(model="m", provider="groq", prompt_tokens=-1, completion_tokens=0)


class Monotonic:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now


def investigation_budget(**overrides):
    from sherlog.llm.budget import InvestigationBudget

    fields = {
        "max_tool_calls": 2,
        "max_llm_calls": 2,
        "max_tokens_per_investigation": 100,
        "max_wall_clock_s": 60,
    }
    clock = Monotonic()
    settings = Settings(_env_file=None, **(fields | overrides))
    return InvestigationBudget(settings, clock=clock), clock


def test_investigation_budget_counts_and_trips_each_limit():
    from sherlog.errors import BudgetExceeded

    budget, clock = investigation_budget()
    for kind in ("tool_calls", "llm_calls", "tokens", "wall_clock"):
        budget.check(kind)
    budget.spend("tool_calls")
    budget.spend("llm_calls")
    budget.spend("tokens", 60)
    clock.now += 30
    assert budget.remaining() == {"tool_calls": 1, "llm_calls": 1, "tokens": 40, "wall_clock": 30.0}
    budget.spend("tool_calls")
    with pytest.raises(BudgetExceeded) as caught:
        budget.check("tool_calls")
    assert caught.value.limit == "tool_calls"
    budget.check("llm_calls")
    budget.spend("tokens", 40)
    with pytest.raises(BudgetExceeded, match="tokens"):
        budget.check("tokens")
    clock.now += 30
    with pytest.raises(BudgetExceeded, match="wall_clock"):
        budget.check("wall_clock")


def test_investigation_budget_remaining_never_goes_negative():
    budget, clock = investigation_budget()
    budget.spend("tokens", 500)
    clock.now += 1000
    remaining = budget.remaining()
    assert remaining["tokens"] == 0
    assert remaining["wall_clock"] == 0.0
    # What was spent is kept as spent, overshoot included: a checkpoint restores it exactly.
    assert budget.used() == {"tool_calls": 0, "llm_calls": 0, "tokens": 500}


def test_investigation_budget_refuses_negative_spend_and_unknown_kinds():
    budget, _ = investigation_budget()
    with pytest.raises(ValueError, match="negative"):
        budget.spend("tokens", -1)
    with pytest.raises(ValueError, match="wall_clock"):
        budget.spend("wall_clock", 1)
    with pytest.raises(ValueError, match="unknown"):
        budget.check("dollars")  # type: ignore[arg-type]


def test_check_can_require_room_for_a_known_amount():
    from sherlog.errors import BudgetExceeded

    budget, _ = investigation_budget()
    budget.spend("tokens", 40)
    budget.check("tokens", need=60)
    with pytest.raises(BudgetExceeded, match="tokens"):
        budget.check("tokens", need=61)
