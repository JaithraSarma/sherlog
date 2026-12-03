"""Record/replay for tool calls (blueprint §16): every call is persisted, and a run can be replayed from a
cassette.

Records and cassette entries share one shape for responses: the tool's data, or `{"error": message}` when
`is_error`, so recorded calls can be turned into replay fixtures as they are.
"""

import json
from collections import deque
from collections.abc import Iterable
from datetime import datetime
from pathlib import Path
from typing import Any, Literal, Protocol, Self

from pydantic import BaseModel, ConfigDict, model_validator

WILDCARD = "*"


def canonical_json(value: Any) -> str:
    """Byte-stable JSON (sorted keys, no whitespace): the identity of a set of args for cache and cassette."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


class ToolCallRecord(BaseModel):
    """One tool call as persisted. `args` and `response` are already redacted."""

    model_config = ConfigDict(frozen=True)

    investigation_id: str
    attempt: int
    step: int
    tool: str
    args: dict[str, Any]
    response: dict[str, Any]
    is_error: bool
    duration_ms: int
    truncated: bool
    created_at: datetime


class Recorder(Protocol):
    async def record(self, rec: ToolCallRecord) -> None: ...


class MemoryRecorder:
    """Keeps records in memory; for tests, evals and the MCP server when no database is configured.

    `max_records` keeps only the newest records, so a long-lived process cannot grow without bound.
    """

    def __init__(self, max_records: int | None = None) -> None:
        self.max_records = max_records
        self._records: deque[ToolCallRecord] = deque(maxlen=max_records)

    @property
    def records(self) -> list[ToolCallRecord]:
        return list(self._records)

    async def record(self, rec: ToolCallRecord) -> None:
        self._records.append(rec)


class CassetteEntry(BaseModel):
    """A recorded response. `args` "*" answers any args of `tool` that have no exact entry."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    tool: str
    args: dict[str, Any] | Literal["*"]
    response: dict[str, Any]
    is_error: bool = False

    @model_validator(mode="after")
    def _error_has_message(self) -> Self:
        if self.is_error and not isinstance(self.response.get("error"), str):
            raise ValueError('an is_error entry needs response {"error": "<message>"}')
        return self


class Cassette:
    """Frozen tool responses for replay: exact args first, then the tool's wildcard entry, else a
    not-recorded error result (missing data the model can see, not a framework failure)."""

    def __init__(self, entries: Iterable[CassetteEntry | dict[str, Any]]) -> None:
        # Both are reported per eval run: answers that were not recorded for these exact args.
        self.wildcard_hits = 0
        self.misses = 0
        self._exact: dict[tuple[str, str], CassetteEntry] = {}
        self._wildcard: dict[str, CassetteEntry] = {}
        for raw in entries:
            entry = CassetteEntry.model_validate(raw)
            if entry.args == WILDCARD:
                if entry.tool in self._wildcard:
                    raise ValueError(f"duplicate wildcard entry for {entry.tool}")
                self._wildcard[entry.tool] = entry
                continue
            key = (entry.tool, canonical_json(entry.args))
            if key in self._exact:
                raise ValueError(f"duplicate entry for {entry.tool} {key[1]}")
            self._exact[key] = entry

    @classmethod
    def load(cls, path: Path) -> Self:
        """A cassette from a JSON file holding a list of entries."""
        return cls(json.loads(path.read_text(encoding="utf-8")))

    def replay(self, tool: str, args: dict[str, Any]) -> CassetteEntry:
        """The recorded entry for `tool` called with (already redacted) `args`."""
        args_json = canonical_json(args)
        exact = self._exact.get((tool, args_json))
        if exact is not None:
            return exact
        wildcard = self._wildcard.get(tool)
        if wildcard is not None:
            self.wildcard_hits += 1
            return wildcard
        self.misses += 1
        return CassetteEntry(
            tool=tool,
            args=args,
            response={"error": f"no recorded response for {tool} {args_json}"},
            is_error=True,
        )
