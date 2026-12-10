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
from sherlog.memory.embed import CloudflareEmbedder
from sherlog.memory.store import MemoryStore, PgMemoryStore
from sherlog.store.db import database_url, event_loop, open_pool
from sherlog.store.recorder_pg import PgRecorder
from sherlog.tools.gateway import ToolGateway
from sherlog.tools.kube import Kube
from sherlog.tools.recorder import MemoryRecorder, Recorder
from sherlog.tools.registry import Tool, ToolContext, build_registry

# The MCP revision this server is written and contract-tested against (handshake era).
MCP_SPEC_REVISION = "2025-11-25"


# Schema keys that cost prompt tokens and tell a caller nothing it needs: titles restate the field names, and
# name patterns and lengths are enforced by the gateway, which reports a violation as a readable error.
_SCHEMA_NOISE = frozenset({"title", "pattern", "maxLength"})


def compact_schema(schema: Any) -> Any:
    """`schema` without `_SCHEMA_NOISE` keywords at any depth. Property names are data, not keywords, so a
    field called `title` keeps its place."""
    if isinstance(schema, dict):
        return {
            k: {name: compact_schema(p) for name, p in v.items()} if k == "properties" else compact_schema(v)
            for k, v in schema.items()
            if k not in _SCHEMA_NOISE
        }
    if isinstance(schema, list):
        return [compact_schema(v) for v in schema]
    return schema


def tool_definitions(tools: Mapping[str, Tool]) -> list[types.Tool]:
    """What `tools/list` returns, sorted by name."""
    return [
        types.Tool(
            name=tool.name,
            description=tool.description,
            input_schema=compact_schema(tool.args_model.model_json_schema()),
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


def default_gateway(
    settings: Settings, recorder: Recorder | None = None, memory: MemoryStore | None = None
) -> tuple[ToolGateway, dict[str, Tool]]:
    """A live gateway over every registered tool with no triage model, recording to `recorder`, else in
    memory (the newest 1,000 calls, so a long-lived server cannot grow without bound)."""
    tools = build_registry(settings)
    ctx = ToolContext(settings=settings, kube=Kube.from_environment(settings), memory=memory)
    recorder = recorder if recorder is not None else MemoryRecorder(max_records=1000)
    gateway = ToolGateway(tools, list(tools), recorder, f"mcp-{uuid.uuid4().hex}", ctx=ctx)
    return gateway, tools


async def _serve_stdio(gateway: ToolGateway, tools: Mapping[str, Tool]) -> None:
    server = build_server(gateway, tools)
    async with stdio_server() as (read_stream, write_stream):
        await server.run(read_stream, write_stream, server.create_initialization_options())


async def serve(settings: Settings) -> None:
    """Serve MCP on stdin/stdout until the client disconnects, recording calls to Postgres when a database
    is configured (under the session id `mcp-<hex>`)."""
    if settings.database_url is None:
        if settings.memory_enabled:
            raise ValueError("SHERLOG_MEMORY_ENABLED needs a database (SHERLOG_DATABASE_URL)")
        await _serve_stdio(*default_gateway(settings))
        return
    pool = await open_pool(database_url(settings))
    try:
        memory = (
            PgMemoryStore(pool, CloudflareEmbedder.from_settings(settings))
            if settings.memory_enabled
            else None
        )
        await _serve_stdio(*default_gateway(settings, PgRecorder(pool), memory))
    finally:
        await pool.close()


def main(settings: Settings) -> None:
    """`sherlog mcp`."""
    anyio.run(serve, settings, backend_options={"loop_factory": event_loop})
