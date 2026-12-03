"""The tool catalogue: an explicit list, so what the agent can call is readable in one place.

Every tool is read-only by construction: handlers only list and read, and no write tool exists.
"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from pydantic import BaseModel

from sherlog.config import Settings
from sherlog.tools.kube import Kube

Clock = Callable[[], datetime]


def utc_now() -> datetime:
    return datetime.now(UTC)


@dataclass(frozen=True)
class ToolContext:
    """What handlers may use. `kube` is None when no cluster is reachable (replay); `triage_llm` is None when
    no model may be called (the LLM-free baseline), and tools then fall back to code-only behaviour."""

    settings: Settings
    kube: Kube | None = None
    triage_llm: object | None = None
    clock: Clock = utc_now


@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    args_model: type[BaseModel]
    # Gets validated args, returns JSON-serialisable data; raises ToolError for failures the model should see.
    handler: Callable[[Any, ToolContext], Awaitable[dict[str, Any]]]
    # Builds the compact text the reasoning loop sees from the (redacted, possibly truncated) data.
    digest: Callable[[dict[str, Any]], str]
    cacheable_s: int = 0


def build_registry(settings: Settings) -> dict[str, Tool]:
    """Every tool, by name."""
    # Imported here because tool modules import `Tool`/`ToolContext` from this module.
    from sherlog.tools import kube_events

    tools = [
        Tool(
            name="kube_events",
            description=kube_events.DESCRIPTION,
            args_model=kube_events.KubeEventsArgs,
            handler=kube_events.handle,
            digest=kube_events.digest,
        ),
    ]
    return {tool.name: tool for tool in tools}
