import asyncio

import pytest
from fake_time import FakeTime

from sherlog.config import ModelLimits, Settings
from sherlog.llm.limiter import RateLimiter, parse_reset


def make(rpm: int = 30, tpm: int = 8000) -> tuple[RateLimiter, FakeTime]:
    time = FakeTime()
    settings = Settings(_env_file=None, model_limits={"m": ModelLimits(rpm=rpm, tpm=tpm)})
    return RateLimiter(settings, clock=time, sleep=time.sleep), time


async def test_full_buckets_do_not_wait():
    limiter, time = make()
    await limiter.acquire("m", 4000)
    await limiter.acquire("m", 4000)
    assert time.sleeps == []


async def test_waits_for_tokens_to_refill():
    limiter, time = make(tpm=6000)
    await limiter.acquire("m", 6000)
    await limiter.acquire("m", 3000)
    # 6000 TPM refills 100 tokens/s, so 3000 tokens take 30 s.
    assert time.sleeps == [pytest.approx(30.0)]


async def test_waits_for_a_request_slot():
    limiter, time = make(rpm=2, tpm=10**9)
    await limiter.acquire("m", 1)
    await limiter.acquire("m", 1)
    await limiter.acquire("m", 1)
    # 2 RPM refills one request every 30 s.
    assert time.sleeps == [pytest.approx(30.0)]


async def test_models_have_separate_buckets():
    limiter, time = make(tpm=1000)
    await limiter.acquire("m", 1000)
    await limiter.acquire("other-model", 1000)
    assert time.sleeps == []


async def test_a_request_larger_than_the_bucket_waits_for_a_full_bucket_instead_of_forever():
    limiter, time = make(tpm=1000)
    await limiter.acquire("m", 1000)
    await limiter.acquire("m", 5000)
    assert time.sleeps == [pytest.approx(60.0)]


async def test_settle_refunds_an_overestimate_and_charges_an_underestimate():
    limiter, time = make(tpm=6000)
    await limiter.acquire("m", 6000)
    limiter.settle("m", reserved=6000, actual=3000)
    await limiter.acquire("m", 3000)
    assert time.sleeps == []
    limiter.settle("m", reserved=3000, actual=4200)
    # The 1200 underestimate is debt: the bucket is at -1200, so 600 more tokens need 1800 at 100/s.
    await limiter.acquire("m", 600)
    assert time.sleeps == [pytest.approx(18.0)]


async def test_block_holds_every_caller_until_the_deadline():
    limiter, time = make()
    limiter.block("m", 12.5)
    limiter.block("m", 3.0)  # a shorter block never shortens an existing one
    await limiter.acquire("m", 1)
    assert time.sleeps == [pytest.approx(12.5)]


async def test_concurrent_callers_are_served_in_turn():
    limiter, time = make(tpm=6000)
    await asyncio.gather(*(limiter.acquire("m", 6000) for _ in range(3)))
    assert time.sleeps == [pytest.approx(60.0), pytest.approx(60.0)]


async def test_negative_estimates_are_refused():
    limiter, _ = make()
    with pytest.raises(ValueError, match="negative"):
        await limiter.acquire("m", -1)


@pytest.mark.parametrize(
    ("text", "seconds"),
    [
        ("7.66s", 7.66),
        ("2m59.56s", 179.56),
        ("120ms", 0.12),
        ("1h2m3s", 3723.0),
        ("", None),
        ("soon", None),
        ("5", None),
    ],
)
def test_parse_reset(text, seconds):
    assert parse_reset(text) == (pytest.approx(seconds) if seconds is not None else None)


async def test_observe_clamps_tokens_to_what_the_provider_reports():
    limiter, time = make(tpm=6000)
    limiter.observe("m", remaining_tokens=600)
    await limiter.acquire("m", 600)
    assert time.sleeps == []
    await limiter.acquire("m", 600)
    assert time.sleeps == [pytest.approx(6.0)]


async def test_observe_honours_the_token_reset():
    limiter, time = make(tpm=6000)
    # Full by the provider's count only in 30 s: at 100 tokens/s that is 3000 tokens short now.
    limiter.observe("m", remaining_tokens=5000, reset_tokens_s=30.0)
    await limiter.acquire("m", 6000)
    assert time.sleeps == [pytest.approx(30.0)]


async def test_observe_clamps_requests_and_never_raises_levels():
    limiter, time = make(rpm=30)
    limiter.observe("m", remaining_requests=0)
    await limiter.acquire("m", 1)
    assert time.sleeps == [pytest.approx(2.0)]  # 30 RPM refills one request every 2 s
    limiter.observe("m", remaining_tokens=10**9, remaining_requests=10**6, reset_tokens_s=0.0)
    await limiter.acquire("m", 8000)
    # Still empty after the first request: a generous header must not refill the buckets.
    assert time.sleeps == [pytest.approx(2.0), pytest.approx(2.0)]


def test_blocked_for_reports_the_remaining_block():
    limiter, time = make()
    assert limiter.blocked_for("m") == 0.0
    limiter.block("m", 90.0)
    time.now += 30
    assert limiter.blocked_for("m") == pytest.approx(60.0)
    time.now += 100
    assert limiter.blocked_for("m") == 0.0


async def test_callers_already_waiting_give_up_when_a_long_block_lands():
    from sherlog.errors import LLMUnavailable

    limiter, time = make(tpm=6000)
    await limiter.acquire("m", 6000)

    async def sleep(seconds: float) -> None:
        # While the first caller waits for tokens, a daily-quota 429 elsewhere blocks the model for an hour.
        time.sleeps.append(seconds)
        time.now += seconds
        limiter.block("m", 3600)
        await asyncio.sleep(0)

    limiter._sleep = sleep
    results = await asyncio.gather(
        limiter.acquire("m", 3000), limiter.acquire("m", 3000), return_exceptions=True
    )
    assert all(isinstance(r, LLMUnavailable) for r in results), results
    assert "blocked for 3600s" in str(results[0])
    # The first woke once from its token wait; neither then slept through the hour.
    assert time.sleeps == [pytest.approx(30.0)]


async def test_a_block_at_the_cap_is_still_waited_out():
    limiter, time = make()
    limiter.block("m", 60.0)
    await limiter.acquire("m", 1)
    assert time.sleeps == [pytest.approx(60.0)]
