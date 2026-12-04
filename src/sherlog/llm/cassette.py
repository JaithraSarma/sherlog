"""LLM cassettes: the recorded LLM turns of one eval run, replayed in order (§16, ADR 0010).

A replay that asks for a turn the cassette lacks, or sends a prompt that hashes differently from the recorded
one, is a `FrameworkError`: the run tests plumbing against stale data, so the eval job fails rather than
quietly scoring it. Unlike tool cassettes there is no wildcard; an LLM turn only means something for the
exact prompt that produced it.
"""

import hashlib
import re
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, model_validator

from sherlog.errors import CassetteDrift, CassetteMiss
from sherlog.llm.response import LLMResponse, Role
from sherlog.tools.recorder import canonical_json

CassetteMode = Literal["record", "replay"]
# What a turn asked for: tool calls, or a reply in a given structure (`response_format`). Recorded so a replay
# that asks for the other kind fails as drift with a message that says so.
RequestKind = Literal["tools", "structured"]
# Sentinel session ids vary per investigation, not per prompt; they must not turn a replay into drift.
_SENTINEL_SESSION = re.compile(r"(<<<LOG_BEGIN session=)[A-Za-z0-9_-]{1,64}(>>>)")


def prompt_sha256(
    role: Role,
    messages: list[dict[str, Any]],
    *,
    tools: list[dict[str, Any]] | None = None,
    tool_choice: Any = None,
    response_format: dict[str, Any] | None = None,
) -> str:
    """The identity of everything a call sends that shapes the reply. The model id is left out: the provider
    is pinned per run and recorded in the response, so it shows up in results instead of as drift."""
    request = {
        "role": role,
        "messages": messages,
        "tools": tools,
        "tool_choice": tool_choice,
        "response_format": response_format,
    }
    canonical = _SENTINEL_SESSION.sub(r"\1*\2", canonical_json(request))
    return hashlib.sha256(canonical.encode()).hexdigest()


class CassetteEntry(BaseModel):
    turn: int
    role: Role
    kind: RequestKind = "tools"
    prompt_sha256: str
    response: LLMResponse


class _CassetteFile(BaseModel):
    scenario_id: str
    run: int
    entries: list[CassetteEntry]

    @model_validator(mode="after")
    def _turns_in_order(self) -> "_CassetteFile":
        # Replay indexes entries by position, so a hand-edited file must not shift turns.
        if [e.turn for e in self.entries] != list(range(len(self.entries))):
            raise ValueError("cassette turns must run 0..n-1 in order")
        return self


class LLMCassette:
    """One (scenario, run)'s LLM turns, indexed by turn number (0 is the run's first call)."""

    def __init__(
        self, scenario_id: str, run: int, *, mode: CassetteMode, entries: list[CassetteEntry] | None = None
    ) -> None:
        self.scenario_id = scenario_id
        self.run = run
        self.mode = mode
        self.entries = list(entries or [])
        # Turns served so far in replay, to tell a run that ended early from one that matched the recording.
        self.replayed = 0

    @classmethod
    def load(cls, path: Path) -> "LLMCassette":
        """A cassette saved by `save`, opened for replay."""
        data = _CassetteFile.model_validate_json(path.read_text(encoding="utf-8"))
        return cls(data.scenario_id, data.run, mode="replay", entries=data.entries)

    def save(self, path: Path) -> None:
        """Write the cassette as indented JSON, so a re-record shows up as a reviewable diff."""
        path.parent.mkdir(parents=True, exist_ok=True)
        data = _CassetteFile(scenario_id=self.scenario_id, run=self.run, entries=self.entries)
        path.write_text(data.model_dump_json(indent=2) + "\n", encoding="utf-8")

    def replay(self, turn: int, role: Role, prompt_hash: str, kind: RequestKind = "tools") -> LLMResponse:
        """The recorded response for `turn`, if the same kind of request with the same prompt produced it."""
        where = f"{self.scenario_id} run {self.run}"
        if turn >= len(self.entries):
            raise CassetteMiss(f"{where}: no LLM turn {turn}; re-record required")
        entry = self.entries[turn]
        if entry.kind != kind:
            raise CassetteDrift(
                f"{where} turn {turn}: recorded a {entry.kind} request, replay sent {kind}; "
                "re-record required"
            )
        if entry.role != role or entry.prompt_sha256 != prompt_hash:
            raise CassetteDrift(f"{where} turn {turn}: prompt changed, re-record required")
        self.replayed = max(self.replayed, turn + 1)
        return entry.response

    def check_finished(self) -> None:
        """Raise `CassetteDrift` when a replay used fewer turns than were recorded: the run took another path
        than the recording (it stopped early), so the recording no longer describes it."""
        if self.mode == "replay" and self.replayed != len(self.entries):
            raise CassetteDrift(
                f"{self.scenario_id} run {self.run}: replay ended at turn {self.replayed} but recording has "
                f"{len(self.entries)} turns; re-record required"
            )

    def record(
        self, turn: int, role: Role, prompt_hash: str, response: LLMResponse, kind: RequestKind = "tools"
    ) -> None:
        """Append `turn`; turns arrive in call order, so any gap or repeat is a caller bug."""
        if self.mode != "record":
            raise ValueError("a replay cassette cannot record")
        if turn != len(self.entries):
            raise ValueError(f"turn {turn} recorded out of order; expected {len(self.entries)}")
        self.entries.append(
            CassetteEntry(turn=turn, role=role, kind=kind, prompt_sha256=prompt_hash, response=response)
        )
