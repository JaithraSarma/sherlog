"""ToolGateway: the one path every tool call takes, whoever makes it (agent, baseline, sweep, MCP server).

allowlist -> validate -> redact args -> cache -> handler | cassette (local tools: handler) -> redact
-> truncate -> digest -> record
"""

import hashlib
from collections.abc import Collection, Mapping
from datetime import datetime, timedelta
from typing import Any, Literal

from pydantic import BaseModel, ValidationError

from sherlog.clock import Clock, utc_now
from sherlog.context.digest import cap_digest
from sherlog.context.redact import redact
from sherlog.context.sanitize import untrusted_field
from sherlog.errors import FrameworkError, ToolError
from sherlog.tools.recorder import Cassette, Recorder, ToolCallRecord, canonical_json
from sherlog.tools.registry import Tool, ToolContext


class ToolResult(BaseModel):
    """What a caller gets back. `data` is redacted and possibly truncated; `ref` is what verdicts cite."""

    step: int
    tool: str
    args: dict[str, Any]
    data: dict[str, Any] | None
    digest: str
    is_error: bool
    error: str | None
    truncated: bool
    duration_ms: int
    ref: str


_NAME_MAX_CHARS = 64
_VALUE_MAX_CHARS = 160
_REJECTED_ARGS_MAX_CHARS = 2000


def _rejected_args(raw: object) -> dict[str, str]:
    """Rejected input as it is recorded and returned: redacted, whitelisted and capped, because it is whatever
    the model (or an attacker steering it) sent, and it is shown to the model again."""
    items = raw.items() if isinstance(raw, dict) else [("args", raw)]
    kept: dict[str, str] = {}
    for key, value in items:
        text = value if isinstance(value, str) else canonical_json(value)
        candidate = {
            **kept,
            untrusted_field(str(key), _NAME_MAX_CHARS): untrusted_field(text, _VALUE_MAX_CHARS),
        }
        if len(canonical_json(candidate)) > _REJECTED_ARGS_MAX_CHARS:
            break
        kept = candidate
    return kept


def _describe(error: ValidationError) -> str:
    # include_input=False: the rejected value is model- or attacker-chosen and must not be echoed back.
    problems = "; ".join(
        f"{'.'.join(str(part) for part in e['loc'])}: {e['msg']}"
        for e in error.errors(include_url=False, include_input=False)
    )
    return f"invalid arguments: {problems}"


def _truncate(data: dict[str, Any], max_chars: int) -> tuple[dict[str, Any], bool]:
    """`data` shortened to fit `max_chars` of canonical JSON by dropping items from the end of its longest
    top-level list, one at a time. Tools put their most important items first, so the tail is what goes."""
    if len(canonical_json(data)) <= max_chars:
        return data, False
    data = dict(data)
    while len(canonical_json(data)) > max_chars:
        lists = [key for key, value in data.items() if isinstance(value, list) and value]
        if not lists:
            # Tools cap their own strings; a response this large with nothing left to drop is a tool bug.
            raise FrameworkError(f"tool response exceeds {max_chars} chars with every list emptied")
        longest = max(lists, key=lambda key: len(canonical_json(data[key])))
        data[longest] = data[longest][:-1]
    return data, True


class ToolGateway:
    """Runs tool calls for one investigation attempt, numbering steps and recording every completed call.

    Tool failures (bad name, invalid args, ToolError, cassette miss) come back as `is_error` results the model
    can read. FrameworkError propagates with a redacted message; any other exception propagates unchanged.
    Neither is recorded: the run is void either way.
    """

    def __init__(
        self,
        tools: Mapping[str, Tool],
        allowlist: Collection[str],
        recorder: Recorder,
        investigation_id: str,
        *,
        attempt: int = 1,
        start_step: int = 1,
        mode: Literal["live", "replay"] = "live",
        cassette: Cassette | None = None,
        ctx: ToolContext | None = None,
        max_response_chars: int = 8000,
        clock: Clock = utc_now,
    ) -> None:
        unknown = sorted(set(allowlist) - set(tools))
        if unknown:
            raise ValueError(f"allowlist names unregistered tools: {', '.join(unknown)}")
        if mode == "replay" and cassette is None:
            raise ValueError("replay mode needs a cassette")
        if mode == "live" and ctx is None:
            raise ValueError("live mode needs a ToolContext")
        if ctx is None and any(tools[name].local for name in allowlist):
            raise ValueError("local tools need a ToolContext, in replay too")
        self.tools = tools
        self.allowlist = frozenset(allowlist)
        self.recorder = recorder
        self.investigation_id = investigation_id
        self.attempt = attempt
        self.mode = mode
        self.cassette = cassette
        self.ctx = ctx
        self.max_response_chars = max_response_chars
        self._clock = clock
        self._next_step = start_step
        # Per gateway, so one investigation never sees another's data. Values are redacted data and expiry.
        self._cache: dict[str, tuple[datetime, dict[str, Any]]] = {}

    @property
    def next_step(self) -> int:
        """The step number the next call will take."""
        return self._next_step

    async def call(self, name: str, raw_args: object) -> ToolResult:
        """Run tool `name` with model- or code-supplied `raw_args`."""
        # Taken before any await, so concurrent calls still get distinct, ordered steps.
        step = self._next_step
        self._next_step += 1
        started = self._clock()

        tool = self.tools[name] if name in self.allowlist else None
        if tool is None:
            safe_name = untrusted_field(name, _NAME_MAX_CHARS)
            return await self._error(
                step, safe_name, _rejected_args(raw_args), started, f"tool {safe_name} is not allowed"
            )
        try:
            parsed = tool.args_model.model_validate(raw_args)
        except ValidationError as e:
            return await self._error(step, name, _rejected_args(raw_args), started, _describe(e))
        valid_args = parsed.model_dump(mode="json")
        args = redact(valid_args)

        # Keyed on the real args, hashed so they are never stored: distinct secrets that redact alike must not
        # share an entry.
        key = hashlib.sha256(f"{name} {canonical_json(valid_args)}".encode()).hexdigest()
        cached = self._cache.get(key)
        if cached is not None and started < cached[0]:
            data = cached[1]
        else:
            try:
                data = redact(await self._fetch(tool, parsed, args))
            except ToolError as e:
                return await self._error(step, name, args, started, str(e))
            except FrameworkError as e:
                e.args = (redact(str(e)),)
                raise
            if tool.cacheable_s > 0:
                self._cache[key] = (started + timedelta(seconds=tool.cacheable_s), data)

        shown, truncated = _truncate(data, self.max_response_chars)
        if truncated and "truncated" in shown:
            # A tool's own flag only covers its own cap; after the gateway cut, the payload is incomplete too.
            shown["truncated"] = True
        result = ToolResult(
            step=step,
            tool=name,
            args=args,
            data=shown,
            digest=cap_digest(tool.digest(shown)),
            is_error=False,
            error=None,
            truncated=truncated,
            duration_ms=self._elapsed_ms(started),
            ref=f"tool_call://{name}/{step}",
        )
        # The record keeps the full redacted response; only what is passed on is truncated.
        await self._record(result, data, started)
        return result

    async def _fetch(self, tool: Tool, parsed: BaseModel, args: dict[str, Any]) -> dict[str, Any]:
        if self.mode == "live" or tool.local:
            return await tool.handler(parsed, self.ctx)
        entry = self.cassette.replay(tool.name, args)  # type: ignore[union-attr]  # checked in __init__
        if entry.is_error:
            # Replayed failures take the same path as live ones.
            raise ToolError(entry.response["error"])
        return entry.response

    async def _error(self, step: int, name: str, args: Any, started: datetime, message: str) -> ToolResult:
        message = redact(message)
        result = ToolResult(
            step=step,
            tool=name,
            args=args,
            data=None,
            digest=cap_digest(f"{name} error: {message}"),
            is_error=True,
            error=message,
            truncated=False,
            duration_ms=self._elapsed_ms(started),
            ref=f"tool_call://{name}/{step}",
        )
        await self._record(result, {"error": message}, started)
        return result

    def _elapsed_ms(self, started: datetime) -> int:
        return round((self._clock() - started).total_seconds() * 1000)

    async def _record(self, result: ToolResult, response: dict[str, Any], started: datetime) -> None:
        await self.recorder.record(
            ToolCallRecord(
                investigation_id=self.investigation_id,
                attempt=self.attempt,
                step=result.step,
                tool=result.tool,
                args=result.args,
                response=response,
                is_error=result.is_error,
                duration_ms=result.duration_ms,
                truncated=result.truncated,
                created_at=started,
            )
        )
