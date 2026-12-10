"""MCP contract tests (blueprint §26): an in-process client over the real JSON-RPC stream loop."""

import json
import os
from datetime import UTC, datetime
from pathlib import Path

import pytest
from fake_kube import FakeApps, FakeCore, event
from jsonschema import Draft202012Validator
from kubernetes.client.exceptions import ApiException
from mcp import Client

from sherlog.config import Settings
from sherlog.memory.store import PgMemoryStore
from sherlog.store.recorder_pg import PgRecorder
from sherlog.tools import mcp_server
from sherlog.tools.gateway import ToolGateway
from sherlog.tools.kube import Kube
from sherlog.tools.mcp_server import MCP_SPEC_REVISION, build_server, estimated_tokens, tool_definitions
from sherlog.tools.recorder import MemoryRecorder
from sherlog.tools.registry import ToolContext, build_registry

SNAPSHOT = Path(__file__).parent.parent / "snapshots" / "tools_list.json"
NOW = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)


@pytest.fixture
def setup():
    settings = Settings(_env_file=None)
    tools = build_registry(settings)
    core = FakeCore(events=[event("Pod", "cart-0", "OOMKilling", NOW, message="Memory cgroup out of memory")])
    ctx = ToolContext(settings=settings, kube=Kube(core, FakeApps(), timeout=(5.0, 20.0)), clock=lambda: NOW)
    recorder = MemoryRecorder()
    gateway = ToolGateway(tools, list(tools), recorder, "mcp-test", ctx=ctx, clock=lambda: NOW)
    return build_server(gateway, tools), recorder, core


def snapshot_document(tools) -> dict:
    definitions = [
        t.model_dump(mode="json", by_alias=True, exclude_none=True) for t in tool_definitions(tools)
    ]
    return {
        "spec_revision": MCP_SPEC_REVISION,
        "estimated_tokens": estimated_tokens(definitions),
        "tools": definitions,
    }


def test_tools_list_matches_snapshot():
    document = snapshot_document(build_registry(Settings(_env_file=None)))
    rendered = json.dumps(document, indent=2, sort_keys=True) + "\n"
    if os.environ.get("UPDATE_SNAPSHOTS") == "1":
        SNAPSHOT.parent.mkdir(exist_ok=True)
        SNAPSHOT.write_text(rendered, encoding="utf-8", newline="\n")
    # Any diff here is a reviewed change to what every MCP client (and the agent) is told.
    assert SNAPSHOT.read_text(encoding="utf-8") == rendered, (
        "tools/list changed: rerun with UPDATE_SNAPSHOTS=1"
    )


def test_every_input_schema_is_valid_json_schema():
    for definition in tool_definitions(build_registry(Settings(_env_file=None))):
        Draft202012Validator.check_schema(definition.input_schema)
        assert definition.input_schema["type"] == "object"
        assert definition.annotations.read_only_hint is True


def test_every_tool_schema_together_fits_the_prompt_budget():
    # The reasoning prompt is capped at 4,500 tokens; tool schemas may take at most 1,300 of them.
    assert snapshot_document(build_registry(Settings(_env_file=None)))["estimated_tokens"] <= 1300


def test_compact_schema_drops_noise_keywords_but_not_property_names():
    schema = {
        "title": "Args",
        "properties": {
            "title": {"title": "Title", "type": "string", "pattern": "^x$", "maxLength": 3},
            "n": {"anyOf": [{"type": "string", "pattern": "^y$"}, {"type": "null"}]},
        },
    }
    assert mcp_server.compact_schema(schema) == {
        "properties": {"title": {"type": "string"}, "n": {"anyOf": [{"type": "string"}, {"type": "null"}]}}
    }


def test_estimated_tokens_uses_chars_over_three_and_a_half():
    assert estimated_tokens([{"a": "b"}]) == 4  # '[{"a":"b"}]' is 11 chars; 11 / 3.5 rounds up to 4


async def test_negotiates_the_pinned_spec_revision(setup):
    server, _, _ = setup
    async with Client(server, mode="legacy") as client:
        assert client.protocol_version == MCP_SPEC_REVISION


async def test_lists_tools(setup):
    server, _, _ = setup
    async with Client(server, mode="legacy") as client:
        listed = await client.list_tools()
    by_name = {t.name: t for t in listed.tools}
    assert sorted(by_name) == [
        "dependency_graph",
        "deploy_timeline",
        "kube_describe",
        "kube_events",
        "loki_query",
        "prom_query",
    ]
    assert by_name["kube_events"].input_schema["required"] == ["namespace"]


async def test_valid_call_goes_through_the_gateway(setup):
    server, recorder, _ = setup
    async with Client(server, mode="legacy") as client:
        result = await client.call_tool("kube_events", {"namespace": "shop"})
    assert result.is_error is False
    data = json.loads(result.content[0].text)
    assert data["events"][0]["reason"] == "OOMKilling"
    assert result.structured_content == data
    [record] = recorder.records
    assert (record.investigation_id, record.step, record.tool) == ("mcp-test", 1, "kube_events")


async def test_invalid_args_come_back_as_an_error_result(setup):
    server, recorder, _ = setup
    async with Client(server, mode="legacy") as client:
        result = await client.call_tool("kube_events", {"namespace": "Not A Namespace"})
    assert result.is_error is True
    assert result.content[0].text.startswith("invalid arguments: namespace:")
    assert recorder.records[0].is_error


async def test_unknown_tool_is_an_error_result_not_a_protocol_error(setup):
    server, _, _ = setup
    async with Client(server, mode="legacy") as client:
        result = await client.call_tool("kubectl_delete", {"namespace": "shop"})
    assert result.is_error is True
    assert result.content[0].text == "tool kubectl_delete is not allowed"


async def test_tool_errors_use_the_error_channel(setup):
    server, _, core = setup
    core.error = ApiException(status=403, reason="Forbidden")
    async with Client(server, mode="legacy") as client:
        result = await client.call_tool("kube_events", {"namespace": "shop"})
    assert result.is_error is True
    assert "403 Forbidden" in result.content[0].text


async def test_missing_arguments_are_validated_not_crashed(setup):
    server, _, _ = setup
    async with Client(server, mode="legacy") as client:
        result = await client.call_tool("kube_events")
    assert result.is_error is True
    assert result.content[0].text == "invalid arguments: namespace: Field required"


def test_default_gateway_records_in_memory_with_every_registered_tool(monkeypatch):
    monkeypatch.setattr(
        mcp_server.Kube,
        "from_environment",
        classmethod(lambda cls, settings: cls(FakeCore(), FakeApps(), timeout=(5.0, 20.0))),
    )
    gateway, tools = mcp_server.default_gateway(Settings(_env_file=None))
    assert set(tools) == {
        "dependency_graph",
        "deploy_timeline",
        "kube_describe",
        "kube_events",
        "loki_query",
        "prom_query",
    }
    assert isinstance(gateway.recorder, MemoryRecorder)
    assert gateway.recorder.max_records == 1000
    assert gateway.investigation_id.startswith("mcp-")


def test_default_gateway_records_to_the_given_recorder(monkeypatch):
    monkeypatch.setattr(
        mcp_server.Kube,
        "from_environment",
        classmethod(lambda cls, settings: cls(FakeCore(), FakeApps(), timeout=(5.0, 20.0))),
    )
    recorder = MemoryRecorder()
    gateway, _ = mcp_server.default_gateway(Settings(_env_file=None), recorder)
    assert gateway.recorder is recorder


@pytest.fixture
def served(monkeypatch):
    """What `serve` would hand to the stdio loop, without touching stdin/stdout or a cluster."""
    monkeypatch.setattr(
        mcp_server.Kube,
        "from_environment",
        classmethod(lambda cls, settings: cls(FakeCore(), FakeApps(), timeout=(5.0, 20.0))),
    )
    seen = []

    async def capture(gateway, tools):
        seen.append(gateway)

    monkeypatch.setattr(mcp_server, "_serve_stdio", capture)
    return seen


async def test_serve_records_in_memory_without_a_database(served):
    await mcp_server.serve(Settings(_env_file=None))
    assert isinstance(served[0].recorder, MemoryRecorder)


@pytest.mark.pg
async def test_serve_records_to_postgres_when_a_database_is_configured(served, pg_url):
    await mcp_server.serve(Settings(_env_file=None, database_url=pg_url))
    assert isinstance(served[0].recorder, PgRecorder)
    # The pool is closed once the client disconnects.
    assert served[0].recorder.pool.closed


async def test_serve_refuses_memory_without_a_database(served):
    with pytest.raises(ValueError, match="needs a database"):
        await mcp_server.serve(Settings(_env_file=None, memory_enabled=True))
    assert served == []


@pytest.mark.pg
async def test_serve_searches_postgres_memory_when_enabled(served, pg_url):
    settings = Settings(
        _env_file=None,
        database_url=pg_url,
        memory_enabled=True,
        cf_account_id="0123456789abcdef0123456789abcdef",
        cf_api_token="cf-test-token",
    )
    await mcp_server.serve(settings)
    assert isinstance(served[0].ctx.memory, PgMemoryStore)
    assert "incident_memory_search" in served[0].allowlist


# Per tool: arguments a model may send that the tool accepts, and ones it refuses. Pod and optional-enum
# cases matter most: a provider that checks arguments against the compacted schema must accept every one of
# the first and none of the second.
CONTRACT = {
    "kube_events": (
        [{"namespace": "shop"}, {"namespace": "shop", "workload": "cart", "since_minutes": 30}],
        [{}, {"namespace": "shop", "since_minutes": "soon"}, {"namespace": "shop", "extra": 1}],
    ),
    "kube_describe": (
        [
            {"namespace": "shop", "name": "cart"},
            {"namespace": "shop", "name": "cart", "kind": None},
            {"namespace": "shop", "name": "cart", "kind": "Deployment"},
            {"namespace": "shop", "name": "cart-6f8d9c7b54-q7xkz", "kind": "Pod"},
        ],
        [
            {"namespace": "shop", "name": "cart", "kind": "deployment"},
            {"namespace": "shop", "name": "cart", "kind": "ReplicaSet"},
            {"namespace": "shop"},
        ],
    ),
    "dependency_graph": ([{"namespace": "shop", "workload": "cart"}], [{"namespace": "shop"}]),
    "deploy_timeline": (
        [
            {"namespace": "shop"},
            {"namespace": "shop", "workload": None, "alert_start": None},
            {
                "namespace": "shop",
                "workload": "cart",
                "alert_start": "2026-12-01T11:55:00Z",
                "lookback_hours": 6,
            },
        ],
        [{"namespace": "shop", "lookback_hours": 0}, {"namespace": "shop", "workload": 3}],
    ),
    "prom_query": (
        [{"template": "oom_kills", "namespace": "shop", "workload": "cart", "window": "1h"}],
        [
            {"template": "free_form", "namespace": "shop", "workload": "cart", "window": "1h"},
            {"template": "oom_kills", "namespace": "shop", "workload": "cart", "window": "2h"},
        ],
    ),
    "loki_query": (
        [
            {"namespace": "shop", "workload": "cart", "window": "15m"},
            {"namespace": "shop", "workload": "cart", "window": "1h", "compare_baseline": False},
        ],
        [
            {"namespace": "shop", "workload": "cart"},
            {"namespace": "shop", "workload": "cart", "window": "1d"},
        ],
    ),
}


def test_compacted_schemas_accept_what_the_tools_accept_and_refuse_the_rest():
    tools = build_registry(Settings(_env_file=None))
    assert set(CONTRACT) == set(tools)
    for definition in tool_definitions(tools):
        validator = Draft202012Validator(definition.input_schema)
        args_model = tools[definition.name].args_model
        valid, invalid = CONTRACT[definition.name]
        for args in valid:
            assert not list(validator.iter_errors(args)), (definition.name, args)
            args_model.model_validate(args)
        for args in invalid:
            assert list(validator.iter_errors(args)), (definition.name, args)
