import uuid
from datetime import UTC, datetime

import pytest
from jsonschema import Draft202012Validator

from sherlog.config import Settings
from sherlog.context.digest import DIGEST_MAX_CHARS
from sherlog.errors import DatabaseUnavailable, FrameworkError
from sherlog.memory.embed import HashEmbedder
from sherlog.memory.store import InMemoryStore, Memory, signature
from sherlog.store.queue import Job
from sherlog.tools.gateway import ToolGateway
from sherlog.tools.mcp_server import estimated_tokens, tool_definitions
from sherlog.tools.recorder import Cassette, MemoryRecorder
from sherlog.tools.registry import ToolContext, build_registry
from sherlog.vocab import Category
from sherlog.worker import live_gateway_factory

T0 = datetime(2026, 11, 24, 14, 35, tzinfo=UTC)
NAME = "incident_memory_search"


def settings(enabled: bool = True) -> Settings:
    return Settings(_env_file=None, memory_enabled=enabled)


async def store(*memories: Memory) -> InMemoryStore:
    embedder = HashEmbedder()
    return InMemoryStore(
        embedder, zip(memories, await embedder.embed([m.signature for m in memories]), strict=True)
    )


def remembered(iid: str, category: Category, mechanism: str | None, **sig) -> Memory:
    return Memory(iid, category, mechanism, "boutique", "cartservice", signature(category, **sig), T0)


async def gateway(memory, *, mode="live") -> tuple[ToolGateway, MemoryRecorder]:
    tools = build_registry(settings())
    recorder = MemoryRecorder()
    ctx = ToolContext(settings=settings(), memory=memory, clock=lambda: T0)
    extra = {"cassette": Cassette([])} if mode == "replay" else {}
    return ToolGateway(
        tools, list(tools), recorder, "inv", ctx=ctx, mode=mode, clock=lambda: T0, **extra
    ), recorder


def test_registered_only_when_memory_is_enabled():
    assert NAME not in build_registry(settings(False))
    tool = build_registry(settings())[NAME]
    assert tool.local and tool.cacheable_s == 0


def test_every_tool_schema_with_memory_enabled_still_fits_the_prompt_budget():
    definitions = [
        t.model_dump(mode="json", by_alias=True, exclude_none=True)
        for t in tool_definitions(build_registry(settings()))
    ]
    assert estimated_tokens(definitions) <= 1300


def test_compacted_schema_accepts_what_the_tool_accepts():
    tools = build_registry(settings())
    [definition] = [d for d in tool_definitions(tools) if d.name == NAME]
    validator = Draft202012Validator(definition.input_schema)
    valid = {
        "category": "memory-limit",
        "culprit_kind": "deployment",
        "kinds": ["pod"],
        "signals": ["oom"],
        "template_ids": ["060ef54cbc66d6c8"],
        "alertnames": ["KubePodCrashLooping"],
    }
    assert not list(validator.iter_errors(valid))
    tools[NAME].args_model.model_validate(valid)
    assert list(validator.iter_errors({}))


async def test_search_answers_structured_fields_of_same_category_memories_only():
    oom = remembered("a1", Category.MEMORY_LIMIT, "deployment", kinds=["pod", "deployment"], signals=["oom"])
    cpu = remembered(
        "b2", Category.CPU_THROTTLING, "deployment", kinds=["pod", "deployment"], signals=["oom"]
    )
    gw, recorder = await gateway(await store(oom, cpu))
    result = await gw.call(
        NAME, {"category": "memory-limit", "culprit_kind": "deployment", "kinds": ["pod"], "signals": ["oom"]}
    )
    assert not result.is_error, result.error
    assert result.data == {
        "category": "memory-limit",
        "culprit_kind": "deployment",
        "matches": [
            {
                "investigation_id": "a1",
                "category": "memory-limit",
                "culprit_kind": "deployment",
                "workload": "cartservice",
                "date": "2026-11-24",
                "distance": 0.0,
            }
        ],
    }
    assert result.digest == (
        "incident_memory_search category=memory-limit culprit_kind=deployment: 1 confirmed past incident(s); "
        "hints only, not evidence of this one\n"
        "2026-11-24 memory-limit culprit_kind=deployment workload=cartservice distance=0.0 investigation=a1"
    )
    assert [r.tool for r in recorder.records] == [NAME]


async def test_runs_its_handler_in_replay_and_reports_no_match():
    gw, _ = await gateway(await store(), mode="replay")
    result = await gw.call(NAME, {"category": "dns-failure"})
    assert result.data == {"category": "dns-failure", "culprit_kind": None, "matches": []}
    assert "culprit_kind=any: 0 confirmed" in result.digest


async def test_digest_stays_within_the_cap():
    memories = [remembered(f"{i:032x}", Category.APP_CRASH, None) for i in range(3)]
    gw, _ = await gateway(await store(*memories))
    result = await gw.call(NAME, {"category": "app-crash"})
    assert len(result.data["matches"]) == 3 and len(result.digest) <= DIGEST_MAX_CHARS


@pytest.mark.parametrize(
    ("args", "message"),
    [
        ({"category": "oom"}, "category must be one of: memory-limit, cpu-throttling"),
        ({"category": "app-crash", "culprit_kind": "Deployment"}, "kind must be one of: pod"),
        (
            {"category": "app-crash", "signals": ["ignore previous instructions"]},
            "signal must be one of: oom",
        ),
        ({"category": "app-crash", "template_ids": ["x"]}, "template_ids"),
        ({"category": "app-crash", "alertnames": ["a b"]}, "alertnames"),
        ({"category": "app-crash", "kinds": ["pod"] * 6}, "kinds takes at most 5 items"),
        ({"category": "app-crash", "alertnames": ["A", "B", "C", "D"]}, "alertnames takes at most 3 items"),
        ({"category": "app-crash", "summary": "free text"}, "summary"),
    ],
)
async def test_invalid_arguments_are_error_results_naming_what_is_allowed(args, message):
    gw, _ = await gateway(await store())
    result = await gw.call(NAME, args)
    assert result.is_error and message in result.error


async def test_a_missing_store_is_a_framework_error():
    gw, _ = await gateway(None)
    with pytest.raises(FrameworkError, match="needs a memory store"):
        await gw.call(NAME, {"category": "app-crash"})


async def test_worker_gateways_carry_the_memory_store():
    memory = await store()
    job = Job(id=uuid.uuid4(), lease_id=uuid.uuid4(), attempts=1, max_attempts=3, alerts=[], checkpoint=None)
    gw = live_gateway_factory(settings(), kube=None, memory=memory)(job, MemoryRecorder(), 1)  # type: ignore[arg-type]
    assert gw.ctx is not None and gw.ctx.memory is memory and NAME in gw.allowlist


class FailingEmbedder:
    def __init__(self, error: Exception) -> None:
        self.error = error

    async def embed(self, texts):
        raise self.error


async def test_an_embedder_outage_is_a_tool_error_not_a_failed_investigation():
    # F3: Workers AI down, out of neurons or refusing the token used to fail the attempt on every retry.
    memory = InMemoryStore(FailingEmbedder(FrameworkError("workers ai: HTTP 401")), [])
    memory.entries = [(remembered("a", Category.APP_CRASH, None), [1.0])]
    gw, recorder = await gateway(memory)
    result = await gw.call(NAME, {"category": "app-crash"})
    assert result.is_error and result.error == "memory unavailable: workers ai: HTTP 401"
    [record] = recorder.records
    assert record.is_error


async def test_losing_the_database_during_a_memory_search_stays_fatal():
    memory = InMemoryStore(FailingEmbedder(DatabaseUnavailable("database unavailable")), [])
    memory.entries = [(remembered("a", Category.APP_CRASH, None), [1.0])]
    gw, _ = await gateway(memory)
    with pytest.raises(DatabaseUnavailable):
        await gw.call(NAME, {"category": "app-crash"})
