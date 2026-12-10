"""The one LLM client: any OpenAI-compatible endpoint, with the provider pinned per investigation (§27).

Providers differ only in data (`ProviderConfig`), never in code paths, so there is no provider hierarchy.
Every call is bounded before it is sent (prompt size, investigation budget, per-model rate limit) and
accounted after (daily breaker, metrics, investigation budget).
"""

import json
import logging
import math
import re
from dataclasses import dataclass
from typing import Any

import httpx2
import openai
from openai import AsyncOpenAI

from sherlog.config import ProviderConfig, Settings
from sherlog.context.sanitize import untrusted_field
from sherlog.errors import (
    CassetteProviderMismatch,
    FrameworkError,
    LLMUnavailable,
    MixedProviderRun,
    PromptTooLarge,
)
from sherlog.llm.budget import BudgetKind, DailyBudget, InvestigationBudget
from sherlog.llm.cassette import LLMCassette, RequestKind, prompt_sha256
from sherlog.llm.limiter import MAX_BLOCK_S, RateLimiter, parse_reset
from sherlog.llm.response import LLMResponse, Role, ToolCall
from sherlog.observability import LLM_CACHED_TOKENS, LLM_TOKENS, RATE_LIMIT_HITS
from sherlog.tools.recorder import canonical_json

logger = logging.getLogger("sherlog.llm")

# The ratio in the global constraints; conservative for English and JSON, which is what prompts are.
CHARS_PER_TOKEN = 3.5
MAX_ATTEMPTS = 3
# One meaning of "too long to wait" for a provider's retry-after and the limiter's blocks.
MAX_RETRY_AFTER_S = MAX_BLOCK_S
# Groq's error code for a model-written tool call that breaks the schema it was given.
TOOL_USE_FAILED = "tool_use_failed"
# Groq's code for a structured-output reply that breaks the `response_format` schema it was given.
JSON_VALIDATE_FAILED = "json_validate_failed"
# Long enough for a refusal that lists every allowed enum value (the full root-cause vocabulary).
_REFUSAL_MAX_CHARS = 1000
_SENT_VALUE_MAX_CHARS = 160
# The JSON pointers a refusal names: Groq writes "`/kind`: value must be one of ...", others "/kind : ...".
_REFUSED_PATH = re.compile(r"`?(/[A-Za-z0-9_][A-Za-z0-9_/]*)`?\s*:")
_MISSING = object()
# OpenAI's SDK refuses to build a client without a key and would otherwise fall back to OPENAI_API_KEY from
# the environment, which must never be sent to some other provider. Keyless endpoints (Ollama) ignore it.
_NO_KEY = "unused"


def estimate_tokens(messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None) -> int:
    """Prompt tokens as chars/3.5 over everything sent, tool schemas included (they count against TPM)."""
    chars = len(canonical_json(messages)) + (len(canonical_json(tools)) if tools else 0)
    return math.ceil(chars / CHARS_PER_TOKEN)


def _header_int(headers: httpx2.Headers, name: str) -> int | None:
    value = headers.get(name)
    return int(value) if value is not None and value.isdigit() else None


def _header_reset(headers: httpx2.Headers, name: str) -> float | None:
    value = headers.get(name)
    return parse_reset(value) if value is not None else None


def _at(value: Any, pointer: str) -> Any:
    for part in pointer.strip("/").split("/"):
        if isinstance(value, dict) and part in value:
            value = value[part]
        elif isinstance(value, list) and part.isdigit() and int(part) < len(value):
            value = value[int(part)]
        else:
            return _MISSING
    return value


def _shape(value: Any, depth: int = 5) -> str:
    """`value`'s structure with every leaf replaced by its type name, e.g. `{name: str, arguments: str}`."""
    if isinstance(value, dict):
        if depth == 0:
            return "{...}"
        inner = ", ".join(f"{untrusted_field(str(k), 40)}: {_shape(v, depth - 1)}" for k, v in value.items())
        return "{" + inner + "}"
    if isinstance(value, list):
        return f"[{_shape(value[0], depth - 1)}, ...]" if value and depth else "[]"
    return type(value).__name__


def refused_values(body: dict[str, Any], message: str) -> str | None:
    """What the model sent that the provider refused: the tool name and the values at the paths the
    refusal names, read from `failed_generation`, each redacted, whitelisted and capped. Never the generation
    itself, which is the model's raw output and may echo cluster text. None when nothing can be read."""
    raw = body.get("failed_generation")
    if not isinstance(raw, str):
        return None
    try:
        generation = json.loads(raw)
    except json.JSONDecodeError:
        return None
    if isinstance(generation, list) and generation:
        generation = generation[0]
    if not isinstance(generation, dict):
        return None
    parts = []
    name = generation.get("name")
    # A tool call wraps its arguments; a structured reply is the object itself.
    target: Any = generation
    if isinstance(name, str):
        parts.append(f"tool {untrusted_field(name, _SENT_VALUE_MAX_CHARS)}")
        target = generation.get("arguments", generation.get("parameters"))
        if isinstance(target, str):
            try:
                target = json.loads(target)
            except json.JSONDecodeError:
                target = None
    for pointer in dict.fromkeys(_REFUSED_PATH.findall(message)):
        value = _at(target, pointer)
        if value is _MISSING:
            # Not where Groq's refusals put it so far: log the generation's shape (keys and types, never
            # values), so the next refusal shows where to look.
            logger.warning(
                "refused value %s not found; failed_generation shape: %s", pointer, _shape(generation)
            )
            continue
        text = value if isinstance(value, str) else canonical_json(value)
        parts.append(f"{pointer}={untrusted_field(text, _SENT_VALUE_MAX_CHARS)}")
    return "; ".join(parts) or None


def _retry_after(error: openai.APIStatusError) -> float | None:
    value = error.response.headers.get("retry-after")
    if value is None:
        return None
    try:
        return float(value)
    except ValueError:
        # The HTTP-date form is allowed but no LLM provider we target sends it; back off instead.
        return None


@dataclass(frozen=True)
class Sampling:
    """How a session's replies are sampled when they are not the production default (temperature 0, the
    configured seed): eval runs, see `Settings.eval_temperature`."""

    temperature: float
    seed: int


class LLMSession:
    """One investigation's view of the pinned provider. Turns are numbered in call order for cassettes."""

    def __init__(
        self,
        client: "LLMClient",
        provider: ProviderConfig,
        investigation_id: str,
        *,
        budget: InvestigationBudget | None,
        cassette: LLMCassette | None,
        sampling: Sampling | None = None,
    ) -> None:
        self._client = client
        self.provider = provider
        self.investigation_id = investigation_id
        self._budget = budget
        self._cassette = cassette
        self.sampling = sampling
        self._turn = 0
        # Prompt tokens served from the provider's cache over the session, replayed ones included.
        self.cached_tokens = 0

    async def chat(
        self,
        role: Role,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        tool_choice: Any = None,
        response_format: dict[str, Any] | None = None,
    ) -> LLMResponse:
        """Send one chat completion to the role's model, or replay it from the cassette."""
        settings = self._client.settings
        estimate = estimate_tokens(messages, tools)
        if estimate > settings.prompt_token_limit:
            raise PromptTooLarge(
                f"prompt is ~{estimate} tokens, over the limit {settings.prompt_token_limit}"
            )
        model = self.model_for(role)
        if self._budget is not None:
            kinds: tuple[BudgetKind, ...] = ("llm_calls", "wall_clock")
            for kind in kinds:
                self._budget.check(kind)
            # A hard ceiling: the call goes ahead only if its largest possible reply still fits.
            self._budget.check("tokens", need=estimate + settings.completion_cap(role))

        turn = self._turn
        self._turn += 1
        prompt_hash = prompt_sha256(
            role, messages, tools=tools, tool_choice=tool_choice, response_format=response_format
        )
        kind: RequestKind = "structured" if response_format is not None else "tools"
        if self._cassette is not None and self._cassette.mode == "replay":
            response = self._cassette.replay(turn, role, prompt_hash, kind)
            if not self._answered(response, model):
                raise CassetteProviderMismatch(
                    f"{self._cassette.scenario_id} run {self._cassette.run} turn {turn}: recorded "
                    f"{response.provider} {response.model}, pinned {self.provider.name} {model}"
                )
        else:
            request: dict[str, Any] = {"messages": messages}
            for name, value in (
                ("tools", tools),
                ("tool_choice", tool_choice),
                ("response_format", response_format),
            ):
                if value is not None:
                    request[name] = value
            response = await self._client._send(self, role, request, estimate)
            # The model the provider says answered, not the one asked for: a provider that substitutes
            # another model would otherwise mix models in one run unnoticed (constraint 9).
            if not self._answered(response, model):
                raise MixedProviderRun(
                    f"asked {self.provider.name} for {model}, "
                    f"answered by {response.provider} {response.model}"
                )
            if self._cassette is not None:
                self._cassette.record(turn, role, prompt_hash, response, kind)

        self.cached_tokens += response.cached_tokens
        if self._budget is not None:
            self._budget.spend("llm_calls")
            # The full total: the 25k cap bounds what an investigation sends, cached or not.
            self._budget.spend("tokens", response.prompt_tokens + response.completion_tokens)
        return response

    def _answered(self, response: LLMResponse, model: str) -> bool:
        return response.provider == self.provider.name and self.provider.answers_as(model, response.model)

    @property
    def settings(self) -> Settings:
        """The client's settings: prompt limit and completion caps for callers that budget their prompts."""
        return self._client.settings

    def model_for(self, role: Role) -> str:
        """The pinned provider's model for `role`."""
        return self.provider.reasoning_model if role == "reasoning" else self.provider.triage_model


class LLMClient:
    """Shared per process: holds one SDK client per provider and the process-wide rate limiter."""

    def __init__(
        self,
        settings: Settings,
        *,
        daily_budget: DailyBudget,
        limiter: RateLimiter,
        http_client: httpx2.AsyncClient | None = None,
    ) -> None:
        self.settings = settings
        self.daily_budget = daily_budget
        self.limiter = limiter
        self._http_client = http_client
        self._sdk: dict[str, AsyncOpenAI] = {}

    def _sdk_for(self, provider: ProviderConfig) -> AsyncOpenAI:
        sdk = self._sdk.get(provider.name)
        if sdk is None:
            key = provider.api_key()
            sdk = AsyncOpenAI(
                api_key=key.get_secret_value() if key is not None else _NO_KEY,
                base_url=provider.base_url,
                timeout=self.settings.llm_timeout_s,
                # Retries are ours: the SDK's would bypass the limiter, the retry-after cap and the metric.
                max_retries=0,
                http_client=self._http_client,
            )
            self._sdk[provider.name] = sdk
        return sdk

    async def for_investigation(
        self,
        investigation_id: str,
        *,
        budget: InvestigationBudget | None = None,
        eval_provider: str | None = None,
        cassette: LLMCassette | None = None,
        sampling: Sampling | None = None,
        resume_provider: str | None = None,
    ) -> LLMSession:
        """A session pinned to the first healthy provider in the chain, used for the whole investigation.

        Eval runs name their provider instead: no health probe and no fallback, so a run can never mix
        providers (a failure becomes a framework error, not a silent switch). A resumed investigation names
        the provider its checkpoint was pinned to (`resume_provider`): that one or none, so an attempt that
        died on a 429 never carries on with another provider's model.
        """
        if resume_provider is not None:
            pinned = next((p for p in self.settings.llm_providers if p.name == resume_provider), None)
            if pinned is None:
                raise FrameworkError(
                    f"the checkpoint is pinned to LLM provider {resume_provider}, no longer configured"
                )
            problem = await self._health_problem(pinned)
            if problem is not None:
                raise LLMUnavailable(f"{resume_provider} (pinned by the checkpoint): {problem}")
            logger.info("investigation %s resumes on LLM provider %s", investigation_id, resume_provider)
            return LLMSession(
                self, pinned, investigation_id, budget=budget, cassette=cassette, sampling=sampling
            )
        if eval_provider is not None:
            matches = [p for p in self.settings.llm_providers if p.name == eval_provider]
            if not matches:
                raise ValueError(f"no provider named {eval_provider}")
            # Only pure replay spends no quota; live and recording runs must not drain a tripped model.
            if cassette is None or cassette.mode == "record":
                for model in (matches[0].reasoning_model, matches[0].triage_model):
                    if await self.daily_budget.tripped(model):
                        raise LLMUnavailable(f"{eval_provider}: daily breaker tripped for {model}")
            return LLMSession(
                self, matches[0], investigation_id, budget=budget, cassette=cassette, sampling=sampling
            )

        problems: list[str] = []
        for provider in self.settings.llm_providers:
            problem = await self._health_problem(provider)
            if problem is None:
                logger.info("investigation %s pinned to LLM provider %s", investigation_id, provider.name)
                return LLMSession(
                    self, provider, investigation_id, budget=budget, cassette=cassette, sampling=sampling
                )
            logger.warning("LLM provider skipped: %s: %s", provider.name, problem)
            problems.append(f"{provider.name}: {problem}")
        raise LLMUnavailable("no healthy LLM provider: " + "; ".join(problems))

    async def _health_problem(self, provider: ProviderConfig) -> str | None:
        """Why `provider` cannot take a new investigation, or None when it can."""
        if provider.requires_api_key and provider.api_key() is None:
            return "no API key"
        models = (provider.reasoning_model, provider.triage_model)
        for model in models:
            if await self.daily_budget.tripped(model):
                return f"daily breaker tripped for {model}"
            # A long block is a spent quota: pinning this provider would fail the whole investigation.
            blocked = self.limiter.blocked_for(model)
            if blocked > MAX_RETRY_AFTER_S:
                return f"{model} rate limited for {blocked:.0f}s"
        try:
            page = await self._sdk_for(provider).models.list()
        except openai.APIConnectionError:
            return "unreachable"
        except openai.APIStatusError as e:
            return f"HTTP {e.status_code}"
        served = {m.id for m in page.data}
        for model in models:
            if model not in served:
                return f"does not serve {model}"
        return None

    async def _send(
        self, session: LLMSession, role: Role, request: dict[str, Any], estimate: int
    ) -> LLMResponse:
        provider = session.provider
        model = session.model_for(role)
        cap = self.settings.completion_cap(role)
        params: dict[str, Any] = {
            **request,
            "model": model,
            "temperature": session.sampling.temperature if session.sampling else 0,
            "seed": session.sampling.seed if session.sampling else self.settings.seed,
            "max_completion_tokens": cap,
        }
        if provider.supports_reasoning_effort:
            params["reasoning_effort"] = self.settings.reasoning_effort
        # TPM counts the completion too, so reserve the most it can be and settle on the real figure.
        reserved = estimate + cap
        where = f"{provider.name} {model}"
        sdk = self._sdk_for(provider)

        # Other 4xx (a malformed request) propagate as they are: that is a bug in Sherlog, not an outage.
        attempt = 0
        while True:
            attempt += 1
            # A block this long is a spent daily quota, not pacing: sending would only collect a 429.
            blocked = self.limiter.blocked_for(model)
            if blocked > MAX_RETRY_AFTER_S:
                raise LLMUnavailable(f"{where}: provider quota exhausted for {blocked:.0f}s")
            await self.limiter.acquire(model, reserved)
            try:
                # The raw response, for the provider's own rate-limit headers.
                raw = await sdk.chat.completions.with_raw_response.create(**params)
            except openai.RateLimitError as e:
                RATE_LIMIT_HITS.labels(provider=provider.name).inc()
                # A refused request consumed no tokens; give the reservation back.
                self.limiter.settle(model, reserved=reserved, actual=0)
                wait = _retry_after(e)
                if wait is not None and wait > MAX_RETRY_AFTER_S:
                    raise LLMUnavailable(
                        f"{where}: retry-after {wait:.0f}s is past the {MAX_RETRY_AFTER_S:.0f}s cap"
                    ) from e
                if attempt == MAX_ATTEMPTS:
                    raise LLMUnavailable(f"{where}: rate limited after {MAX_ATTEMPTS} attempts") from e
                # Block the limiter rather than sleep here: that holds every caller of this model.
                self.limiter.block(model, wait if wait is not None else 2.0**attempt)
                continue
            except (openai.AuthenticationError, openai.PermissionDeniedError) as e:
                raise LLMUnavailable(f"{where}: credentials rejected (HTTP {e.status_code})") from e
            except openai.BadRequestError as e:
                # A structured reply that broke its schema is refused the same way as a bad tool call.
                correctable = e.code == TOOL_USE_FAILED or (
                    e.code == JSON_VALIDATE_FAILED and "response_format" in request
                )
                if not correctable:
                    raise
                # Groq checks tool-call arguments against the schema server-side and refuses a call that
                # breaks it. That is the model's mistake, which it can correct, not an outage or a bug here.
                return await self._refused(session, model, reserved, estimate, e)
            except (openai.APIConnectionError, openai.InternalServerError) as e:
                self.limiter.settle(model, reserved=reserved, actual=0)
                if attempt == MAX_ATTEMPTS:
                    raise LLMUnavailable(f"{where}: unreachable after {MAX_ATTEMPTS} attempts") from e
                self.limiter.block(model, 2.0**attempt)
                continue
            # Settle first: refunding the reservation after the clamp would lift the bucket above the
            # provider's own remaining-tokens figure.
            response = await self._account(session, model, reserved, raw.parse())
            self._observe_limits(model, raw.headers)
            return response

    def _observe_limits(self, model: str, headers: httpx2.Headers) -> None:
        self.limiter.observe(
            model,
            remaining_tokens=_header_int(headers, "x-ratelimit-remaining-tokens"),
            reset_tokens_s=_header_reset(headers, "x-ratelimit-reset-tokens"),
            remaining_requests=_header_int(headers, "x-ratelimit-remaining-requests"),
        )
        # No requests left: hold the model until the reset. A reset past MAX_RETRY_AFTER_S is a daily quota,
        # and the next call fails at once on it rather than sleeping for hours.
        reset = _header_reset(headers, "x-ratelimit-reset-requests")
        if _header_int(headers, "x-ratelimit-remaining-requests") == 0 and reset is not None:
            self.limiter.block(model, reset)

    async def _refused(
        self, session: LLMSession, model: str, reserved: int, estimate: int, error: openai.BadRequestError
    ) -> LLMResponse:
        # The refusal carries no usage: the prompt is counted at its estimate, and the limiter keeps the whole
        # reservation because the provider may have metered a generation we never see.
        self.limiter.settle(model, reserved=reserved, actual=reserved)
        LLM_TOKENS.labels(model=model).inc(estimate)
        provider = session.provider.name
        await self.daily_budget.record(
            model=model,
            provider=provider,
            prompt_tokens=estimate,
            completion_tokens=0,
            investigation_id=session.investigation_id,
        )
        body = error.body if isinstance(error.body, dict) else {}
        message = str(body.get("message") or "reply refused by the provider")
        refusal = untrusted_field(message, _REFUSAL_MAX_CHARS)
        sent = refused_values(body, message)
        if sent is not None:
            # In the error, so the model sees what it got wrong and the cassette replays it as recorded.
            refusal += f" (you sent: {sent})"
        logger.warning("%s %s refused a reply (%s): %s", provider, model, error.code, sent or "-")
        return LLMResponse(
            content=None,
            tool_calls=[],
            model=model,
            provider=provider,
            prompt_tokens=estimate,
            completion_tokens=0,
            finish_reason=str(error.code),
            error=refusal,
        )

    async def _account(self, session: LLMSession, model: str, reserved: int, completion: Any) -> LLMResponse:
        provider = session.provider.name
        usage = completion.usage
        if usage is None:
            self.limiter.settle(model, reserved=reserved, actual=reserved)
            raise LLMUnavailable(f"{provider} {model}: reply carried no token usage")
        total = usage.prompt_tokens + usage.completion_tokens
        details = getattr(usage, "prompt_tokens_details", None)
        cached = min(usage.prompt_tokens, getattr(details, "cached_tokens", None) or 0)
        self.limiter.settle(model, reserved=reserved, actual=total)
        LLM_TOKENS.labels(model=model).inc(total)
        LLM_CACHED_TOKENS.labels(model=model).inc(cached)
        # The daily breaker tracks the provider's daily quota, which does not charge cached prompt tokens.
        await self.daily_budget.record(
            model=model,
            provider=provider,
            prompt_tokens=usage.prompt_tokens - cached,
            completion_tokens=usage.completion_tokens,
            investigation_id=session.investigation_id,
        )
        message = completion.choices[0].message
        return LLMResponse(
            content=message.content,
            # Only function tools are ever offered, so only function calls are kept.
            tool_calls=[
                ToolCall(id=c.id, name=c.function.name, arguments=c.function.arguments)
                for c in message.tool_calls or []
                if c.type == "function"
            ],
            model=completion.model,
            provider=provider,
            prompt_tokens=usage.prompt_tokens,
            completion_tokens=usage.completion_tokens,
            cached_tokens=cached,
            finish_reason=completion.choices[0].finish_reason,
        )
