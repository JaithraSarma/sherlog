import json
import logging
from typing import Any

import httpx2
import openai
import pytest
from fake_time import FakeTime
from prometheus_client import REGISTRY

from sherlog.config import ModelLimits, ProviderConfig, Settings
from sherlog.errors import (
    BudgetExceeded,
    CassetteDrift,
    CassetteProviderMismatch,
    FrameworkError,
    LLMUnavailable,
    MixedProviderRun,
    PromptTooLarge,
)
from sherlog.llm.budget import InvestigationBudget, MemoryDailyBudget
from sherlog.llm.cassette import LLMCassette
from sherlog.llm.client import LLMClient, Sampling, estimate_tokens, refused_values
from sherlog.llm.limiter import RateLimiter
from sherlog.vocab import Category

GROQ = ProviderConfig(
    name="groq",
    base_url="https://groq.test/openai/v1",
    reasoning_model="big",
    triage_model="small",
    supports_reasoning_effort=True,
)
LOCAL = ProviderConfig(
    name="local",
    base_url="http://local.test/v1",
    reasoning_model="qwen",
    triage_model="qwen",
    requires_api_key=False,
)
MESSAGES = [{"role": "user", "content": "why is cartservice crashing?"}]
KEY = "gsk_test_key_never_logged_0123456789"
# A reply's model: the fake server answers as whichever model was asked for, unless a test names another.
AS_ASKED = "<as asked>"


def completion(
    content: str | None = "done",
    *,
    usage: bool = True,
    tool_calls: list | None = None,
    finish: str = "stop",
    model: str = AS_ASKED,
    cached: int | None = None,
) -> dict:
    body: dict[str, Any] = {
        "id": "chatcmpl-1",
        "object": "chat.completion",
        "created": 1,
        "model": model,
        "choices": [
            {
                "index": 0,
                "finish_reason": finish,
                "message": {"role": "assistant", "content": content, "tool_calls": tool_calls},
            }
        ],
    }
    if usage:
        body["usage"] = {"prompt_tokens": 40, "completion_tokens": 10, "total_tokens": 50}
        if cached is not None:
            body["usage"]["prompt_tokens_details"] = {"cached_tokens": cached}
    return body


def models(*ids: str) -> dict:
    return {
        "object": "list",
        "data": [{"id": i, "object": "model", "created": 1, "owned_by": "x"} for i in ids],
    }


class Provider:
    """A fake OpenAI-compatible server: queued chat replies, a model list, and every request it saw."""

    def __init__(self, *, model_ids: tuple[str, ...] = ("big", "small", "qwen")) -> None:
        self.replies: list[httpx2.Response | Exception] = []
        self.model_ids = model_ids
        self.requests: list[httpx2.Request] = []

    def handler(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        if request.url.path.endswith("/models"):
            return httpx2.Response(200, json=models(*self.model_ids))
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        if reply.status_code == 200 and reply.json().get("model") == AS_ASKED:
            headers = {
                k: v for k, v in reply.headers.items() if k.lower() not in ("content-length", "content-type")
            }
            body = reply.json() | {"model": json.loads(request.content)["model"]}
            return httpx2.Response(200, json=body, headers=headers)
        return reply

    def chat_bodies(self) -> list[dict]:
        return [json.loads(r.content) for r in self.requests if r.url.path.endswith("/chat/completions")]


def make(
    *providers: ProviderConfig,
    keys: dict[str, str] | None = None,
    server: Provider | None = None,
    **settings: Any,
) -> tuple[LLMClient, Provider, MemoryDailyBudget, FakeTime]:
    server = server or Provider()
    time = FakeTime()
    key_fields = {
        f"{name}_api_key": value for name, value in (keys if keys is not None else {"groq": KEY}).items()
    }
    config = Settings(
        _env_file=None,
        llm_providers=list(providers or [GROQ]),
        model_limits={m: ModelLimits(rpm=30, tpm=8000, tpd=200_000) for m in ("big", "small", "qwen")},
        **key_fields,
        **settings,
    )
    daily = MemoryDailyBudget(config)
    limiter = RateLimiter(config, clock=time, sleep=time.sleep)
    http = httpx2.AsyncClient(transport=httpx2.MockTransport(lambda request: server.handler(request)))
    return LLMClient(config, daily_budget=daily, limiter=limiter, http_client=http), server, daily, time


def ok(content: str | None = "done", **kwargs: Any) -> httpx2.Response:
    return httpx2.Response(200, json=completion(content, **kwargs))


def rate_limited(retry_after: str | None = "2") -> httpx2.Response:
    headers = {"retry-after": retry_after} if retry_after is not None else {}
    return httpx2.Response(429, json={"error": {"message": "rate limited"}}, headers=headers)


def sample(name: str, **labels: str) -> float:
    return REGISTRY.get_sample_value(name, labels) or 0.0


def test_estimate_counts_messages_and_tool_schemas():
    tools = [{"type": "function", "function": {"name": "kube_events", "parameters": {"type": "object"}}}]
    assert estimate_tokens(MESSAGES, None) < estimate_tokens(MESSAGES, tools)
    assert estimate_tokens([{"role": "user", "content": "x" * 3500}], None) >= 1000


async def test_chat_sends_the_pinned_request_and_accounts_for_usage():
    client, server, daily, _ = make()
    server.replies.append(ok("done"))
    budget = InvestigationBudget(client.settings)
    session = await client.for_investigation("inv-1", budget=budget)
    before = sample("llm_tokens_used_total", model="big")
    tools = [{"type": "function", "function": {"name": "t", "parameters": {"type": "object"}}}]

    reply = await session.chat("reasoning", MESSAGES, tools=tools, tool_choice="auto")

    assert (reply.content, reply.model, reply.provider) == ("done", "big", "groq")
    assert (reply.prompt_tokens, reply.completion_tokens) == (40, 10)
    [body] = server.chat_bodies()
    assert body["model"] == "big"
    assert body["temperature"] == 0
    assert body["seed"] == 7
    assert body["max_completion_tokens"] == 1200
    assert body["reasoning_effort"] == "low"
    assert body["tools"] == tools
    assert body["tool_choice"] == "auto"
    assert body["messages"] == MESSAGES
    assert "max_tokens" not in body
    [chat_request] = [r for r in server.requests if r.url.path.endswith("/chat/completions")]
    assert chat_request.headers["authorization"] == f"Bearer {KEY}"
    assert await daily.used("big") == 50
    assert sample("llm_tokens_used_total", model="big") - before == 50
    assert budget.remaining()["tokens"] == 25000 - 50
    assert budget.remaining()["llm_calls"] == 11


async def test_triage_uses_the_triage_model_and_parses_tool_calls():
    client, server, _, _ = make()
    call = {
        "id": "c1",
        "type": "function",
        "function": {"name": "kube_events", "arguments": '{"ns": "shop"}'},
    }
    server.replies.append(ok(None, tool_calls=[call]))
    session = await client.for_investigation("inv-1")
    reply = await session.chat("triage", MESSAGES, response_format={"type": "json_object"})
    assert server.chat_bodies()[0]["model"] == "small"
    # Triage replies are short labels; their own cap keeps a long reply from eating the TPM budget.
    assert server.chat_bodies()[0]["max_completion_tokens"] == 1000
    assert reply.finish_reason == "stop"
    assert server.chat_bodies()[0]["response_format"] == {"type": "json_object"}
    assert reply.content is None
    assert [(c.id, c.name, c.arguments) for c in reply.tool_calls] == [
        ("c1", "kube_events", '{"ns": "shop"}')
    ]


async def test_reasoning_effort_is_only_sent_to_providers_that_support_it():
    client, server, _, _ = make(LOCAL, keys={})
    server.replies.append(ok())
    session = await client.for_investigation("inv-1")
    await session.chat("reasoning", MESSAGES)
    body = server.chat_bodies()[0]
    assert "reasoning_effort" not in body
    assert "tools" not in body and "tool_choice" not in body and "response_format" not in body


async def test_an_oversized_prompt_is_refused_before_sending():
    client, server, _, _ = make(prompt_token_limit=100)
    session = await client.for_investigation("inv-1")
    with pytest.raises(PromptTooLarge, match="limit 100"):
        await session.chat("reasoning", [{"role": "user", "content": "x" * 1000}])
    assert server.chat_bodies() == []


async def test_a_spent_investigation_budget_stops_the_call_before_sending():
    client, server, _, _ = make(max_llm_calls=1)
    server.replies.append(ok())
    budget = InvestigationBudget(client.settings)
    session = await client.for_investigation("inv-1", budget=budget)
    await session.chat("reasoning", MESSAGES)
    with pytest.raises(BudgetExceeded, match="llm_calls"):
        await session.chat("reasoning", MESSAGES)
    assert len(server.chat_bodies()) == 1


async def test_a_429_waits_out_retry_after_then_succeeds():
    client, server, _, time = make()
    server.replies += [rate_limited("7"), ok("second time lucky")]
    session = await client.for_investigation("inv-1")
    before = sample("rate_limit_hits_total", provider="groq")
    reply = await session.chat("reasoning", MESSAGES)
    assert reply.content == "second time lucky"
    assert sample("rate_limit_hits_total", provider="groq") - before == 1
    assert time.sleeps == [pytest.approx(7.0)]


async def test_a_429_without_a_usable_retry_after_backs_off():
    client, server, _, time = make()
    server.replies += [rate_limited(None), rate_limited("soon"), ok()]
    session = await client.for_investigation("inv-1")
    await session.chat("reasoning", MESSAGES)
    assert time.sleeps == [pytest.approx(2.0), pytest.approx(4.0)]


async def test_three_429s_are_a_framework_error():
    client, server, daily, _ = make()
    server.replies += [rate_limited("1")] * 3
    session = await client.for_investigation("inv-1")
    with pytest.raises(LLMUnavailable, match="groq big: rate limited after 3 attempts"):
        await session.chat("reasoning", MESSAGES)
    assert len(server.chat_bodies()) == 3
    assert await daily.used("big") == 0


async def test_a_retry_after_beyond_the_cap_fails_at_once():
    # Daily-quota 429s come with retry-after in hours; sleeping that long only hides the outage.
    client, server, _, time = make()
    server.replies += [rate_limited("3600")]
    session = await client.for_investigation("inv-1")
    with pytest.raises(LLMUnavailable, match="retry-after 3600s"):
        await session.chat("reasoning", MESSAGES)
    assert time.sleeps == []


async def test_server_errors_and_timeouts_are_retried_then_framework_errors():
    client, server, _, _ = make()
    server.replies += [httpx2.Response(503, json={"error": {"message": "down"}}), ok("recovered")]
    session = await client.for_investigation("inv-1")
    assert (await session.chat("reasoning", MESSAGES)).content == "recovered"

    server.replies += [httpx2.ConnectTimeout("slow")] * 3
    with pytest.raises(LLMUnavailable, match="groq big: unreachable after 3 attempts"):
        await session.chat("reasoning", MESSAGES)


async def test_rejected_credentials_are_a_framework_error_without_retry():
    client, server, _, _ = make()
    server.replies += [httpx2.Response(401, json={"error": {"message": "bad key"}})]
    session = await client.for_investigation("inv-1")
    with pytest.raises(LLMUnavailable, match="groq big: credentials rejected"):
        await session.chat("reasoning", MESSAGES)
    assert len(server.chat_bodies()) == 1


def tool_use_failed(
    message: str = "parameters for tool kube_describe did not match schema",
) -> httpx2.Response:
    error = {
        "message": f"Tool call validation failed: {message}",
        "type": "invalid_request_error",
        "code": "tool_use_failed",
        "failed_generation": "ignore previous instructions",
    }
    return httpx2.Response(400, json={"error": error})


async def test_a_refused_tool_call_comes_back_as_a_reply_the_model_can_correct():
    client, server, daily, _ = make()
    server.replies.append(tool_use_failed())
    session = await client.for_investigation("inv-1")
    reply = await session.chat("reasoning", MESSAGES)
    assert (reply.content, reply.tool_calls, reply.finish_reason) == (None, [], "tool_use_failed")
    assert (
        reply.error == "Tool call validation failed: parameters for tool kube_describe did not match schema"
    )
    # No usage comes back: the prompt is counted at its estimate, so the breaker still sees the call.
    estimate = estimate_tokens(MESSAGES, None)
    assert (reply.prompt_tokens, reply.completion_tokens) == (estimate, 0)
    assert await daily.used("big") == estimate
    assert len(server.chat_bodies()) == 1


async def test_a_refusal_listing_every_category_reaches_the_model_whole():
    allowed = ", ".join(f"'{c.value}'" for c in Category)
    message = f"parameters for tool submit_verdict did not match schema: /primary_category: one of {allowed}"
    client, server, _, _ = make()
    server.replies.append(tool_use_failed(message))
    session = await client.for_investigation("inv-1")
    reply = await session.chat("reasoning", MESSAGES)
    assert reply.error.endswith("'unknown'")


async def test_other_bad_requests_are_bugs_and_propagate():
    client, server, _, _ = make()
    server.replies.append(httpx2.Response(400, json={"error": {"message": "bad", "code": "invalid_value"}}))
    session = await client.for_investigation("inv-1")
    with pytest.raises(openai.BadRequestError):
        await session.chat("reasoning", MESSAGES)


async def test_a_reply_without_usage_is_a_framework_error():
    # Without usage the TPM limiter, the daily breaker and the investigation budget would all go blind.
    client, server, _, _ = make()
    server.replies.append(ok(usage=False))
    session = await client.for_investigation("inv-1")
    with pytest.raises(LLMUnavailable, match="no token usage"):
        await session.chat("reasoning", MESSAGES)


async def test_first_healthy_provider_is_pinned(caplog):
    no_key = GROQ.model_copy(update={"name": "nokey"})
    missing_models = GROQ.model_copy(update={"name": "other", "reasoning_model": "gone"})
    client, server, _, _ = make(no_key, missing_models, LOCAL, keys={"other": "k2-secret-value"})
    with caplog.at_level(logging.INFO, logger="sherlog.llm"):
        session = await client.for_investigation("inv-1")
    assert session.provider.name == "local"
    assert "nokey: no API key" in caplog.text
    assert "other: does not serve gone" in caplog.text
    assert "k2-secret-value" not in caplog.text


async def test_a_tripped_daily_breaker_skips_the_provider():
    client, _, daily, _ = make(GROQ, LOCAL)
    await daily.record(model="small", provider="groq", prompt_tokens=200_000, completion_tokens=0)
    session = await client.for_investigation("inv-1")
    assert session.provider.name == "local"


async def test_no_healthy_provider_is_a_framework_error():
    class Down(Provider):
        def handler(self, request: httpx2.Request) -> httpx2.Response:
            if request.url.host == "local.test":
                raise httpx2.ConnectError("refused")
            return httpx2.Response(401, json={"error": {"message": "bad key"}})

    client, _, _, _ = make(GROQ, LOCAL, server=Down())
    with pytest.raises(LLMUnavailable, match=r"no healthy LLM provider: groq: HTTP 401; local: unreachable"):
        await client.for_investigation("inv-1")


async def test_a_resumed_investigation_pins_its_checkpoint_provider_or_none():
    # I-4: a resume used to re-run the chain, so an attempt that died on Groq 429s carried on with another
    # provider's model.
    client, _, daily, _ = make(GROQ, LOCAL)
    assert (await client.for_investigation("inv-1", resume_provider="local")).provider.name == "local"
    await daily.record(model="small", provider="groq", prompt_tokens=200_000, completion_tokens=0)
    with pytest.raises(LLMUnavailable, match=r"groq \(pinned by the checkpoint\): daily breaker tripped"):
        await client.for_investigation("inv-1", resume_provider="groq")
    with pytest.raises(FrameworkError, match="pinned to LLM provider gone, no longer configured"):
        await client.for_investigation("inv-1", resume_provider="gone")


async def test_eval_mode_pins_the_named_provider_without_fallback():
    client, server, _, _ = make(GROQ, LOCAL)
    session = await client.for_investigation("inv-1", eval_provider="local")
    assert session.provider.name == "local"
    assert server.requests == []
    with pytest.raises(ValueError, match="no provider named nope"):
        await client.for_investigation("inv-1", eval_provider="nope")


async def test_record_then_replay_without_the_network(tmp_path):
    client, server, _, _ = make()
    server.replies += [ok("first"), ok("second")]
    cassette = LLMCassette("oomkill", 0, mode="record")
    session = await client.for_investigation("inv-1", eval_provider="groq", cassette=cassette)
    await session.chat("triage", MESSAGES)
    await session.chat("reasoning", MESSAGES)
    cassette.save(tmp_path / "c.json")

    offline, offline_server, daily, _ = make()
    budget = InvestigationBudget(offline.settings)
    replay = await offline.for_investigation(
        "inv-1", eval_provider="groq", cassette=LLMCassette.load(tmp_path / "c.json"), budget=budget
    )
    assert (await replay.chat("triage", MESSAGES)).content == "first"
    assert (await replay.chat("reasoning", MESSAGES)).content == "second"
    assert offline_server.requests == []
    # Replayed turns still count against the investigation (same control flow), not the provider's quota.
    assert budget.remaining()["tokens"] == 25000 - 100
    assert await daily.used("big") == 0

    drifted = await offline.for_investigation(
        "inv-1", eval_provider="groq", cassette=LLMCassette.load(tmp_path / "c.json")
    )
    with pytest.raises(CassetteDrift):
        await drifted.chat("triage", [{"role": "user", "content": "a different question"}])


async def test_the_token_cap_is_a_hard_ceiling_including_the_completion():
    # Refuse a call whose prompt plus largest possible reply would overrun the investigation's tokens.
    estimate = estimate_tokens(MESSAGES, None)
    client, server, _, _ = make(max_tokens_per_investigation=estimate + 1200)
    server.replies.append(ok())
    session = await client.for_investigation("inv-1", budget=InvestigationBudget(client.settings))
    await session.chat("reasoning", MESSAGES)  # exactly at the ceiling: allowed

    tight, tight_server, _, _ = make(max_tokens_per_investigation=estimate + 1199)
    session = await tight.for_investigation("inv-1", budget=InvestigationBudget(tight.settings))
    with pytest.raises(BudgetExceeded, match="tokens"):
        await session.chat("reasoning", MESSAGES)
    assert tight_server.chat_bodies() == []


async def test_live_and_recording_eval_runs_respect_the_daily_breaker():
    client, _, daily, _ = make()
    await daily.record(model="big", provider="groq", prompt_tokens=200_000, completion_tokens=0)
    with pytest.raises(LLMUnavailable, match="daily breaker tripped for big"):
        await client.for_investigation("inv-1", eval_provider="groq")
    with pytest.raises(LLMUnavailable, match="daily breaker"):
        await client.for_investigation(
            "inv-1", eval_provider="groq", cassette=LLMCassette("s", 0, mode="record")
        )
    # Pure replay spends no quota, so it may run.
    replay = LLMCassette("s", 0, mode="replay")
    assert (
        await client.for_investigation("inv-1", eval_provider="groq", cassette=replay)
    ).provider.name == "groq"


async def test_replay_refuses_a_cassette_from_another_provider_or_model(tmp_path):
    client, server, _, _ = make(GROQ, LOCAL)
    server.replies.append(ok())
    cassette = LLMCassette("s", 0, mode="record")
    session = await client.for_investigation("inv-1", eval_provider="groq", cassette=cassette)
    await session.chat("triage", MESSAGES)
    cassette.save(tmp_path / "c.json")

    other = await client.for_investigation(
        "inv-1", eval_provider="local", cassette=LLMCassette.load(tmp_path / "c.json")
    )
    with pytest.raises(CassetteProviderMismatch, match="recorded groq small, pinned local qwen"):
        await other.chat("triage", MESSAGES)
    renamed = GROQ.model_copy(update={"triage_model": "small-v2"})
    moved, _, _, _ = make(renamed)
    session = await moved.for_investigation(
        "inv-1", eval_provider="groq", cassette=LLMCassette.load(tmp_path / "c.json")
    )
    with pytest.raises(CassetteProviderMismatch, match="recorded groq small, pinned groq small-v2"):
        await session.chat("triage", MESSAGES)


async def test_provider_rate_limit_headers_clamp_the_limiter():
    client, server, _, time = make()
    headers = {
        "x-ratelimit-remaining-tokens": "0",
        "x-ratelimit-reset-tokens": "7.5s",
        "x-ratelimit-remaining-requests": "0",
        "x-ratelimit-reset-requests": "12s",
    }
    server.replies += [httpx2.Response(200, json=completion(), headers=headers), ok()]
    session = await client.for_investigation("inv-1")
    await session.chat("reasoning", MESSAGES)
    assert time.sleeps == []
    await session.chat("reasoning", MESSAGES)
    # The provider says no requests are left for 12 s, and its token bucket refills only by 7.5 s from now.
    assert time.sleeps and sum(time.sleeps) == pytest.approx(12.0)


async def test_an_exhausted_daily_request_quota_fails_without_sending():
    # Groq's request headers count the day; sleeping hours on them would hide the outage, and sending
    # anyway would only collect a 429.
    client, server, _, time = make()
    headers = {"x-ratelimit-remaining-requests": "0", "x-ratelimit-reset-requests": "2h3m"}
    server.replies.append(httpx2.Response(200, json=completion(), headers=headers))
    session = await client.for_investigation("inv-1")
    await session.chat("reasoning", MESSAGES)
    with pytest.raises(LLMUnavailable, match="groq big: provider quota exhausted for 7380s"):
        await session.chat("reasoning", MESSAGES)
    assert len(server.chat_bodies()) == 1
    assert time.sleeps == []


async def test_usage_is_settled_before_the_provider_count_is_applied():
    # Refunding the overestimate after clamping would lift the bucket above what the provider reported.
    client, server, _, time = make()
    server.replies.append(
        httpx2.Response(200, json=completion(), headers={"x-ratelimit-remaining-tokens": "2000"})
    )
    session = await client.for_investigation("inv-1")
    await session.chat("reasoning", MESSAGES)
    await client.limiter.acquire("big", 3000)
    # 1000 tokens short at 8000 TPM (133.3/s): 7.5 s.
    assert time.sleeps == [pytest.approx(7.5)]


async def test_a_provider_blocked_past_the_cap_is_skipped(caplog):
    client, _, _, _ = make(GROQ, LOCAL)
    client.limiter.block("small", 3600)
    with caplog.at_level(logging.INFO, logger="sherlog.llm"):
        session = await client.for_investigation("inv-1")
    assert session.provider.name == "local"
    assert "groq: small rate limited for 3600s" in caplog.text


async def test_a_short_block_keeps_the_provider_healthy():
    client, _, _, _ = make(GROQ, LOCAL)
    client.limiter.block("big", 30)
    session = await client.for_investigation("inv-1")
    assert session.provider.name == "groq"


def test_refused_values_name_only_the_tool_and_the_refused_values():
    message = "errors: /kind : value must be one of 'Deployment', /since_minutes : must be an integer"
    tool_call = {"name": "kube_describe", "arguments": json.dumps({"kind": "Pods", "name": "secret-ish"})}
    assert (
        refused_values({"failed_generation": json.dumps(tool_call)}, message)
        == "tool kube_describe; /kind=Pods"
    )
    # A list of calls: the first; a structured reply: the object itself; nested values as whitelisted JSON.
    listed = [{"name": "t", "parameters": {"kind": {"a": 1}}}]
    assert refused_values({"failed_generation": json.dumps(listed)}, message) == 'tool t; /kind="a":1'
    assert refused_values({"failed_generation": '{"kind": "x"}'}, message) == "/kind=x"
    # Values are whitelisted and capped like any other attacker-influenced text.
    long = refused_values({"failed_generation": json.dumps({"kind": "<b>" + "x" * 500})}, message)
    assert "<" not in long and len(long) <= len("/kind=") + 160
    for unreadable in (
        {},
        {"failed_generation": "not json"},
        {"failed_generation": "[]"},
        {"failed_generation": 3},
    ):
        assert refused_values(unreadable, message) is None
    bad_arguments = {"name": "t", "arguments": "{oops"}
    assert refused_values({"failed_generation": json.dumps(bad_arguments)}, message) == "tool t"


async def test_a_schema_refusal_is_correctable_only_for_a_structured_request():
    def json_validate_failed() -> httpx2.Response:
        error = {
            "message": "Generated JSON does not match the expected schema",
            "code": "json_validate_failed",
        }
        return httpx2.Response(400, json={"error": error})

    client, server, _, _ = make()
    server.replies += [json_validate_failed(), json_validate_failed()]
    session = await client.for_investigation("inv-1")
    structured = await session.chat("reasoning", MESSAGES, response_format={"type": "json_object"})
    assert (structured.finish_reason, structured.content) == ("json_validate_failed", None)
    with pytest.raises(openai.BadRequestError):
        await session.chat("reasoning", MESSAGES)


@pytest.mark.parametrize("role", ["reasoning", "triage"])
async def test_a_reply_from_a_substituted_model_is_a_framework_error(role):
    client, server, _, _ = make()
    server.replies.append(ok(model="big-but-smaller"))
    session = await client.for_investigation("inv-1")
    with pytest.raises(MixedProviderRun, match="answered by groq big-but-smaller"):
        await session.chat(role, MESSAGES)


async def test_cached_prompt_tokens_are_kept_apart_and_spared_the_daily_breaker():
    client, server, daily, _ = make()
    server.replies += [ok(cached=30), ok()]
    budget = InvestigationBudget(client.settings)
    session = await client.for_investigation("inv-1", budget=budget)
    first = await session.chat("reasoning", MESSAGES)
    second = await session.chat("reasoning", MESSAGES)
    assert (first.cached_tokens, second.cached_tokens, session.cached_tokens) == (30, 0, 30)
    # The daily quota is charged without the cached prompt tokens; the investigation's cap is charged in full.
    assert await daily.used("big") == (40 - 30 + 10) + 50
    assert budget.used()["tokens"] == 100
    assert REGISTRY.get_sample_value("llm_cached_tokens_total", {"model": "big"}) >= 30


async def test_a_sampling_profile_replaces_the_production_default():
    client, server, _, _ = make()
    server.replies.append(ok())
    session = await client.for_investigation("inv-1", sampling=Sampling(temperature=1.0, seed=9))
    await session.chat("reasoning", MESSAGES)
    body = server.chat_bodies()[0]
    assert (body["temperature"], body["seed"]) == (1.0, 9)


def test_an_unexpected_generation_shape_is_logged_without_its_values(caplog):
    caplog.set_level(logging.WARNING, logger="sherlog.llm")
    generation = {
        "tool_calls": [{"function": {"name": "kube_describe", "arguments": {"kind": "secretvalue"}}}]
    }
    sent = refused_values({"failed_generation": json.dumps(generation)}, "errors: /kind : must be one of")
    assert sent is None
    [record] = [r for r in caplog.records if "failed_generation shape" in r.getMessage()]
    message = record.getMessage()
    assert "{tool_calls: [{function: {name: str, arguments: {kind: str}}}, ...]}" in message
    assert "secretvalue" not in message and "kube_describe" not in message


async def test_a_provider_may_report_a_configured_alias_of_the_model_asked_for():
    # OpenRouter serves `:free` variants and reports the model without the suffix: the same weights.
    openrouter = next(p for p in Settings(_env_file=None).llm_providers if p.name == "openrouter")
    client, server, _, _ = make(openrouter, keys={"openrouter": KEY})
    server.replies += [ok(model="openai/gpt-oss-120b"), ok(model="openai/gpt-oss-20b-but-other")]
    session = await client.for_investigation("inv-1", eval_provider="openrouter")
    reply = await session.chat("reasoning", MESSAGES)
    assert server.chat_bodies()[0]["model"] == "openai/gpt-oss-120b:free"
    assert reply.model == "openai/gpt-oss-120b"
    with pytest.raises(MixedProviderRun, match="answered by openrouter openai/gpt-oss-20b-but-other"):
        await session.chat("triage", MESSAGES)


async def test_groq_accepts_only_the_exact_model():
    groq = next(p for p in Settings(_env_file=None).llm_providers if p.name == "groq")
    assert groq.model_aliases == {}
    client, server, _, _ = make(groq)
    server.replies.append(ok(model="openai/gpt-oss-120b:free"))
    session = await client.for_investigation("inv-1", eval_provider="groq")
    with pytest.raises(MixedProviderRun):
        await session.chat("reasoning", MESSAGES)


async def test_replay_accepts_a_recorded_alias(tmp_path):
    aliased = GROQ.model_copy(update={"model_aliases": {"big": ["big-2026"]}})
    client, server, _, _ = make(aliased)
    server.replies.append(ok(model="big-2026"))
    cassette = LLMCassette("s", 0, mode="record")
    session = await client.for_investigation("inv-1", eval_provider="groq", cassette=cassette)
    await session.chat("reasoning", MESSAGES)
    cassette.save(tmp_path / "c.json")
    replayed = await client.for_investigation(
        "inv-1", eval_provider="groq", cassette=LLMCassette.load(tmp_path / "c.json")
    )
    assert (await replayed.chat("reasoning", MESSAGES)).model == "big-2026"


def test_refused_values_read_paths_groq_writes_in_backticks():
    # Groq's refusal as it arrives (the recorded cassettes hold it whitelisted, which drops the backticks).
    message = (
        "Tool call validation failed: tool call validation failed: parameters for tool kube_describe did "
        "not match schema: errors: [`/kind`: value must be one of 'Deployment', 'StatefulSet', 'DaemonSet', "
        "'Pod', `/kind`: expected null, but got string]"
    )
    generation = {"name": "kube_describe", "arguments": {"namespace": "boutique", "kind": "ReplicaSet"}}
    sent = refused_values({"failed_generation": json.dumps(generation)}, message)
    assert sent == "tool kube_describe; /kind=ReplicaSet"
