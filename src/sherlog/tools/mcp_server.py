"""The tool registry over MCP (stdio). Calls go through a ToolGateway exactly as the agent's do (ADR 0005).

Built on the SDK's low-level `Server` rather than its decorator API, because arguments must reach the gateway
unvalidated: the gateway's pydantic validation is what turns bad arguments into an `isError` result.
"""

import json
import math
import uuid
from collections.abc import Mapping
from importlib.metadata import version
from typing import Any

import anyio
from mcp import types
from mcp.server import Server
from mcp.server.stdio import stdio_server

from sherlog.config import Settings
from sherlog.tools.gateway import ToolGateway
from sherlog.tools.kube import Kube
from sherlog.tools.recorder import MemoryRecorder
from sherlog.tools.registry import Tool, ToolContext, build_registry

# The MCP revision this server is written and contract-tested against (handshake era).
MCP_SPEC_REVISION = "2025-11-25"


def tool_definitions(tools: Mapping[str, Tool]) -> list[types.Tool]:
    """What `tools/list` returns, sorted by name."""
    return [
        types.Tool(
            name=tool.name,
            description=tool.description,
            input_schema=tool.args_model.model_json_schema(),
            # Hints for clients only; read-only is enforced by having no write tools, not by these.
            annotations=types.ToolAnnotations(
                read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False
            ),
        )
        for _, tool in sorted(tools.items())
    ]


def estimated_tokens(definitions: list[dict[str, Any]]) -> int:
    """Prompt tokens the definitions cost, estimated as compact-JSON chars / 3.5 like every prompt budget."""
    return math.ceil(len(json.dumps(definitions, separators=(",", ":"))) / 3.5)


def build_server(gateway: ToolGateway, tools: Mapping[str, Tool]) -> Server:
    """An MCP server listing `tools` and running every call through `gateway`."""
    definitions = tool_definitions({name: tools[name] for name in gateway.allowlist})

    async def list_tools(ctx: Any, params: types.PaginatedRequestParams | None) -> types.ListToolsResult:
        return types.ListToolsResult(tools=definitions)

    async def call_tool(ctx: Any, params: types.CallToolRequestParams) -> types.CallToolResult:
        result = await gateway.call(params.name, params.arguments or {})
        if result.is_error:
            # Tool errors are results the model can read and recover from, never JSON-RPC errors (§26).
            return types.CallToolResult(content=[types.TextContent(text=result.error or "")], is_error=True)
        return types.CallToolResult(
            content=[types.TextContent(text=json.dumps(result.data, sort_keys=True))],
            structured_content=result.data,
        )

    return Server("sherlog", version=version("sherlog"), on_list_tools=list_tools, on_call_tool=call_tool)


def default_gateway(settings: Settings) -> tuple[ToolGateway, dict[str, Tool]]:
    """A live gateway over every registered tool, recording in memory, with no triage model."""
    # TODO(Task 5): record to Postgres when a database is configured, once the Postgres recorder exists. Until
    # then the newest 1,000 calls are kept, so a long-lived server cannot grow without bound.
    tools = build_registry(settings)
    ctx = ToolContext(settings=settings, kube=Kube.from_environment(settings))
    gateway = ToolGateway(
        tools, list(tools), MemoryRecorder(max_records=1000), f"mcp-{uuid.uuid4().hex}", ctx=ctx
    )
    return gateway, tools


async def serve(settings: Settings) -> None:
    """Serve MCP on stdin/stdout until the client disconnects."""
    gateway, tools = default_gateway(settings)
    server = build_server(gateway, tools)
    async with stdio_server() as (read_stream, write_stream):
        await server.run(read_stream, write_stream, server.create_initialization_options())


def main() -> None:
    anyio.run(serve, Settings())
