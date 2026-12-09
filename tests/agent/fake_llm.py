"""A scripted OpenAI-compatible endpoint behind a real `LLMClient`, so the investigator is tested through the
same client, budgets, limiter and prompt checks it runs with, with only the model's replies faked."""

import json
from collections.abc import Callable
from typing import Any

import httpx2

from sherlog.config import ModelLimits, ProviderConfig, Settings
from sherlog.llm.budget import MemoryDailyBudget
from sherlog.llm.client import LLMClient
from sherlog.llm.limiter import RateLimiter

PROVIDER = ProviderConfig(
    name="groq",
    base_url="https://groq.test/openai/v1",
    reasoning_model="big",
    triage_model="small",
    supports_reasoning_effort=True,
)

# A reply is a completion body, or a function of the request body that returns one.
Reply = dict[str, Any] | Callable[[dict[str, Any]], dict[str, Any]] | httpx2.Response


def call(name: str, arguments: dict[str, Any] | str, call_id: str | None = None) -> dict[str, Any]:
    return {
        "id": call_id or f"call_{name}",
        "type": "function",
        "function": {
            "name": name,
            "arguments": arguments if isinstance(arguments, str) else json.dumps(arguments),
        },
    }


def reply(
    *calls: dict[str, Any],
    content: str | None = None,
    model: str = "big",
    prompt_tokens: int = 2500,
    completion_tokens: int = 300,
    cached_tokens: int = 0,
) -> dict[str, Any]:
    return {
        "id": "chatcmpl-1",
        "object": "chat.completion",
        "created": 1,
        "model": model,
        "choices": [
            {
                "index": 0,
                "finish_reason": "tool_calls" if calls else "stop",
                "message": {"role": "assistant", "content": content, "tool_calls": list(calls) or None},
            }
        ],
        "usage": {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": prompt_tokens + completion_tokens,
            "prompt_tokens_details": {"cached_tokens": cached_tokens},
        },
    }


class ScriptedLLM:
    """Answers chat requests from `script` in order and keeps every request body it saw."""

    def __init__(self, script: list[Reply]) -> None:
        self.script = list(script)
        self.bodies: list[dict[str, Any]] = []

    def handler(self, request: httpx2.Request) -> httpx2.Response:
        if request.url.path.endswith("/models"):
            ids = [{"id": i, "object": "model", "created": 1, "owned_by": "x"} for i in ("big", "small")]
            return httpx2.Response(200, json={"object": "list", "data": ids})
        body = json.loads(request.content)
        self.bodies.append(body)
        if not self.script:
            raise AssertionError(f"unscripted request #{len(self.bodies)}")
        step = self.script.pop(0)
        if isinstance(step, httpx2.Response):
            return step
        return httpx2.Response(200, json=step(body) if callable(step) else step)

    def reasoning_bodies(self) -> list[dict[str, Any]]:
        return [b for b in self.bodies if b["model"] == "big"]


def settings(**overrides: Any) -> Settings:
    fields: dict[str, Any] = {
        "llm_providers": [PROVIDER],
        "model_limits": {m: ModelLimits(rpm=1000, tpm=1_000_000, tpd=10_000_000) for m in ("big", "small")},
        "groq_api_key": "gsk_test_key_never_logged_0123456789",
    }
    return Settings(_env_file=None, **(fields | overrides))


def client(llm: ScriptedLLM, config: Settings | None = None) -> LLMClient:
    config = config or settings()
    http = httpx2.AsyncClient(transport=httpx2.MockTransport(llm.handler))
    return LLMClient(
        config, daily_budget=MemoryDailyBudget(config), limiter=RateLimiter(config), http_client=http
    )


def user_message(body: dict[str, Any]) -> str:
    return next(m["content"] for m in body["messages"] if m["role"] == "user")


def structured(fields: dict[str, Any] | str) -> dict[str, Any]:
    """A structured-output reply: the JSON object (or raw text) as content, no tool calls."""
    return reply(content=fields if isinstance(fields, str) else json.dumps(fields))
