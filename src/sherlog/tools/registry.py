"""The tool catalogue: an explicit list, so what the agent can call is readable in one place.

Every tool is read-only by construction: handlers only list and read, and no write tool exists.
"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel

from sherlog.clock import Clock, utc_now
from sherlog.config import Settings
from sherlog.tools.kube import Kube

if TYPE_CHECKING:
    from sherlog.llm.client import LLMSession


@dataclass(frozen=True)
class ToolContext:
    """What handlers may use. `kube` is None when no cluster is reachable (replay); `triage_llm` is None when
    no model may be called (the LLM-free baseline), and tools then fall back to code-only behaviour."""

    settings: Settings
    kube: Kube | None = None
    triage_llm: "LLMSession | None" = None
    clock: Clock = utc_now
    # Namespace dependency graphs by namespace, with their expiry (dependency_graph's 60 s cache). Shared by
    # every gateway on this context: a graph holds only object names and edges, never values.
    graph_cache: dict[str, Any] = field(default_factory=dict)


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
    from sherlog.tools import dependency_graph, deploy_timeline, kube_describe, kube_events, loki, prom

    tools = [
        Tool(
            name="kube_events",
            description=kube_events.DESCRIPTION,
            args_model=kube_events.KubeEventsArgs,
            handler=kube_events.handle,
            digest=kube_events.digest,
        ),
        Tool(
            name="kube_describe",
            description=kube_describe.DESCRIPTION,
            args_model=kube_describe.KubeDescribeArgs,
            handler=kube_describe.handle,
            digest=kube_describe.digest,
        ),
        Tool(
            name="dependency_graph",
            description=dependency_graph.DESCRIPTION,
            args_model=dependency_graph.DependencyGraphArgs,
            handler=dependency_graph.handle,
            digest=dependency_graph.digest,
            cacheable_s=60,
        ),
        Tool(
            name="deploy_timeline",
            description=deploy_timeline.DESCRIPTION,
            args_model=deploy_timeline.DeployTimelineArgs,
            handler=deploy_timeline.handle,
            digest=deploy_timeline.digest,
        ),
        Tool(
            name="prom_query",
            description=prom.DESCRIPTION,
            args_model=prom.PromQueryArgs,
            handler=prom.handle,
            digest=prom.digest,
            cacheable_s=60,
        ),
        Tool(
            name="loki_query",
            description=loki.DESCRIPTION,
            args_model=loki.LokiQueryArgs,
            handler=loki.handle,
            digest=loki.digest,
            cacheable_s=60,
        ),
    ]
    return {tool.name: tool for tool in tools}
