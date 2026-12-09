"""The investigator behind the worker: breaker gate, completion, triage wiring and resume across attempts."""

import uuid
from dataclasses import replace

import httpx2
import pytest
from fake_llm import PROVIDER, ScriptedLLM, call, client, reply, settings, structured
from test_investigator import NS_EVENTS_ARGS, OOM, UNANSWERED, finding, replay_gateway, verdict

from sherlog.config import ProviderConfig
from sherlog.integrations.alertmanager import dedup_key, stored_alert
from sherlog.llm.budget import MemoryDailyBudget, breaker_limit
from sherlog.observability import InstrumentedRecorder
from sherlog.store.budget_pg import PgDailyBudget
from sherlog.store.queue import Job, Queue
from sherlog.store.recorder_pg import PgRecorder
from sherlog.tools.gateway import ToolGateway
from sherlog.tools.recorder import MemoryRecorder, Recorder
from sherlog.tools.registry import ToolContext, build_registry
from sherlog.worker import RunContext, Worker, breaker_gate, llm_investigation

LOCAL = ProviderConfig(
    name="local",
    base_url="http://local.test/v1",
    reasoning_model="qwen",
    triage_model="qwen",
    requires_api_key=False,
)


async def trip(budget, model: str) -> None:
    await budget.record(
        model=model, provider="groq", prompt_tokens=breaker_limit(budget.settings, model), completion_tokens=0
    )


@pytest.mark.parametrize("model", ["big", "small"])
async def test_the_gate_closes_when_either_model_of_the_provider_is_tripped(model):
    config = settings()
    budget = MemoryDailyBudget(config)
    gate = breaker_gate(config, budget)
    assert await gate()
    await trip(budget, model)
    assert not await gate()


async def test_the_gate_follows_the_pinning_order():
    # A provider missing the key it needs could never be pinned, however untouched its models are.
    nokey = PROVIDER.model_copy(update={"name": "nokey", "reasoning_model": "r", "triage_model": "t"})
    config = settings(llm_providers=[nokey, PROVIDER])
    budget = MemoryDailyBudget(config)
    await trip(budget, "big")
    assert not await breaker_gate(config, budget)()
    config = settings(llm_providers=[PROVIDER, LOCAL])
    budget = MemoryDailyBudget(config)
    await trip(budget, "small")
    assert await breaker_gate(config, budget)()


def oom_job(checkpoint=None) -> Job:
    return Job(uuid.uuid4(), uuid.uuid4(), 1, 3, [stored_alert(OOM.alert)], checkpoint)


async def test_live_tools_triage_on_the_pinned_session():
    llm = ScriptedLLM(
        [reply(call("record_finding", {"claim": "x", "evidence_ref": "tool_call://kube_events/1"}))]
    )
    config = settings()
    tools = build_registry(config)

    async def events(args, ctx):
        return next(e.response for e in OOM.fixtures if e.tool == "kube_events")

    # Only kube_events is allowed, so the sweep's other calls are refused without needing a cluster.
    tools["kube_events"] = replace(tools["kube_events"], handler=events)
    gateway = ToolGateway(tools, ["kube_events"], MemoryRecorder(), "inv", ctx=ToolContext(settings=config))
    saved: list[dict] = []

    async def save(state):
        saved.append(state)
        return True

    llm.script += [reply(content="concluded"), structured(verdict(culprit=None))]
    outcome = await llm_investigation(client(llm, config))(RunContext(oom_job(), [OOM.alert], gateway, save))
    assert gateway.ctx.triage_llm is not None
    assert gateway.ctx.triage_llm.provider.name == "groq"
    assert (outcome.stopped_by, outcome.provider, outcome.tokens) == ("concluded", "groq", 3 * 2800)
    assert saved


def pg_worker(pool, llm: ScriptedLLM) -> Worker:
    config = settings()
    tools = build_registry(config)

    def make_gateway(job: Job, recorder: Recorder, start_step: int) -> ToolGateway:
        return replay_gateway(
            OOM, recorder, start_step=start_step, attempt=job.attempts, investigation_id=str(job.id)
        )

    return Worker(
        Queue(pool, coalesce_window_s=600),
        llm_investigation(client(llm, config)),
        make_gateway,
        recorder=InstrumentedRecorder(PgRecorder(pool), known_tools=tools),
        worker_id="w-test",
    )


async def investigation(pool) -> dict:
    async with pool.connection() as conn:
        cur = await conn.execute("SELECT * FROM investigations")
        [found] = await cur.fetchall()
        return found


@pytest.mark.pg
async def test_a_failed_attempt_resumes_from_its_checkpoint_in_the_next(pg_pool):
    llm = ScriptedLLM(
        [reply(call("kube_events", NS_EVENTS_ARGS), finding()), httpx2.Response(401, json={"error": "no"})]
    )
    w = pg_worker(pg_pool, llm)
    await w.queue.enqueue_or_coalesce(dedup_key(OOM.alert), stored_alert(OOM.alert))
    assert await w.run_once()
    failed = await investigation(pg_pool)
    assert failed["state"] == "ready" and failed["checkpoint"]["next_step"] == 6

    async with pg_pool.connection() as conn:
        await conn.execute("UPDATE investigations SET run_after = now()")
    llm.script += [
        reply(call("kube_describe", UNANSWERED)),
        reply(content="concluded"),
        structured(verdict()),
    ]
    assert await w.run_once()
    done = await investigation(pg_pool)
    assert (done["state"], done["stopped_by"], done["provider"]) == ("done", "concluded", "groq")
    assert done["verdict"]["source"] == "agent"
    assert (done["tool_calls"], done["tokens"]) == (6, 4 * 2800)
    async with pg_pool.connection() as conn:
        cur = await conn.execute("SELECT attempt, step FROM tool_calls ORDER BY step")
        steps = [(r["attempt"], r["step"]) for r in await cur.fetchall()]
    assert steps == [(1, 1), (1, 2), (1, 3), (1, 4), (1, 5), (2, 6)]


@pytest.mark.pg
async def test_a_tripped_triage_model_keeps_jobs_ready(pg_pool):
    config = settings()
    budget = PgDailyBudget(pg_pool, config)
    w = pg_worker(pg_pool, ScriptedLLM([]))
    w.may_start = breaker_gate(config, budget)
    await w.queue.enqueue_or_coalesce(dedup_key(OOM.alert), stored_alert(OOM.alert))
    await trip(budget, "small")
    assert not await w.step()
    assert (await investigation(pg_pool))["state"] == "ready"
