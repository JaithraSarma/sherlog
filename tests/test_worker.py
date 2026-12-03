import time
import uuid
from datetime import UTC, datetime

import anyio
import httpx
import pytest
import respx
from pydantic import SecretStr

from sherlog.config import Settings
from sherlog.errors import FrameworkError
from sherlog.integrations.alertmanager import Alert
from sherlog.integrations.slack import POST_MESSAGE_URL, SlackClient
from sherlog.observability import InstrumentedRecorder
from sherlog.store.queue import Job, Queue
from sherlog.store.recorder_pg import PgRecorder
from sherlog.tools.gateway import ToolGateway
from sherlog.tools.recorder import Cassette
from sherlog.tools.registry import build_registry
from sherlog.verdict import FindingsLedger
from sherlog.worker import Outcome, RunContext, Worker, baseline_investigation

pytestmark = pytest.mark.pg

NOW = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
OOM_EVENTS = {
    "namespace": "shop",
    "workload": "cart",
    "since_minutes": 60,
    "total": 1,
    "truncated": False,
    "by_reason": {"OOMKilling": 3},
    "events": [
        {
            "type": "Warning",
            "reason": "OOMKilling",
            "object": "Pod/cart-6f8d9c7b54-q7xkz",
            "message": "Memory cgroup out of memory: Killed process 4242 (cart)",
            "count": 3,
            "first_seen": "2026-12-01T11:50:00+00:00",
            "last_seen": "2026-12-01T11:58:00+00:00",
        }
    ],
}


def alert(**labels) -> Alert:
    return Alert.model_validate(
        {
            "status": "firing",
            "labels": {
                "alertname": "KubePodCrashLooping",
                "namespace": "shop",
                "pod": "cart-6f8d9c7b54-q7xkz",
            }
            | labels,
            "startsAt": NOW.isoformat(),
        }
    )


def replay_factory(pool, fixtures=({"tool": "kube_events", "args": "*", "response": OOM_EVENTS},)):
    settings = Settings(_env_file=None)
    tools = build_registry(settings)
    recorder = InstrumentedRecorder(PgRecorder(pool), known_tools=tools)

    def make(job: Job) -> ToolGateway:
        return ToolGateway(
            tools,
            list(tools),
            recorder,
            str(job.id),
            attempt=job.attempts,
            mode="replay",
            cassette=Cassette(fixtures),
            clock=lambda: NOW,
        )

    return make


def worker(pool, run=baseline_investigation, **kw) -> Worker:
    return Worker(
        Queue(pool, coalesce_window_s=600),
        run,
        kw.pop("make_gateway", None) or replay_factory(pool),
        worker_id="w-test",
        **kw,
    )


def slack() -> SlackClient:
    return SlackClient(SecretStr("xoxb-test"), "#sre", httpx.AsyncClient())


async def row(pool):
    async with pool.connection() as conn:
        cur = await conn.execute("SELECT * FROM investigations")
        [found] = await cur.fetchall()
        return found


async def test_idle_queue_claims_nothing(pg_pool):
    assert not await worker(pg_pool).run_once()


@respx.mock
async def test_baseline_run_completes_records_tools_and_posts_to_slack(pg_pool):
    route = respx.post(POST_MESSAGE_URL).respond(json={"ok": True, "ts": "1700000000.000100"})
    w = worker(pg_pool, slack=slack(), ui_base_url="https://sherlog.example.com")
    queued = await w.queue.enqueue_or_coalesce(alert())

    assert await w.run_once()

    done = await row(pg_pool)
    assert done["state"] == "done" and done["stopped_by"] == "baseline" and done["tool_calls"] == 1
    assert done["verdict"]["primary_category"] == "memory-limit"
    assert done["verdict"]["culprit"] == "pod/cart-6f8d9c7b54-q7xkz"
    assert done["ledger"]["findings"][0]["evidence_ref"] == "tool_call://kube_events/1"
    assert done["slack_ts"] == "1700000000.000100" and done["slack_error"] is None
    async with pg_pool.connection() as conn:
        cur = await conn.execute("SELECT investigation_id, attempt, step, tool FROM tool_calls")
        assert await cur.fetchall() == [
            {"investigation_id": str(queued.id), "attempt": 1, "step": 1, "tool": "kube_events"}
        ]
    assert route.call_count == 1
    posted = route.calls.last.request.content.decode()
    assert "memory-limit" in posted and f"https://sherlog.example.com/i/{queued.id}" in posted


async def test_alert_without_namespace_completes_without_a_verdict(pg_pool):
    w = worker(pg_pool)
    bare = Alert.model_validate(
        {"status": "firing", "labels": {"alertname": "Watchdog"}, "startsAt": "2026-12-01T12:00:00Z"}
    )
    await w.queue.enqueue_or_coalesce(bare)
    assert await w.run_once()
    done = await row(pg_pool)
    assert done["state"] == "done" and done["verdict"] is None and done["stopped_by"] == "no_namespace"


@respx.mock
async def test_slack_failure_is_recorded_not_retried(pg_pool):
    route = respx.post(POST_MESSAGE_URL).respond(json={"ok": False, "error": "not_in_channel"})
    w = worker(pg_pool, slack=slack())
    await w.queue.enqueue_or_coalesce(alert())
    assert await w.run_once()
    done = await row(pg_pool)
    assert done["state"] == "done" and done["slack_ts"] is None
    assert "not_in_channel" in done["slack_error"]
    assert route.call_count == 1


async def test_framework_error_fails_the_attempt_with_backoff(pg_pool):
    async def broken(ctx: RunContext) -> Outcome:
        raise FrameworkError("provider down: api_key=sk-live-abcdef123456")

    w = worker(pg_pool, run=broken)
    await w.queue.enqueue_or_coalesce(alert())
    assert await w.run_once()
    failed = await row(pg_pool)
    assert failed["state"] == "ready" and failed["attempts"] == 1
    assert "FrameworkError: provider down" in failed["last_error"]
    assert "sk-live-abcdef123456" not in failed["last_error"]


async def test_a_bug_fails_the_attempt_and_propagates(pg_pool):
    async def buggy(ctx: RunContext) -> Outcome:
        raise KeyError("oops")

    w = worker(pg_pool, run=buggy)
    await w.queue.enqueue_or_coalesce(alert())
    with pytest.raises(KeyError):
        await w.run_once()
    failed = await row(pg_pool)
    assert failed["state"] == "ready" and "KeyError" in failed["last_error"]


async def test_wall_clock_limit_fails_the_attempt(pg_pool):
    async def slow(ctx: RunContext) -> Outcome:
        await anyio.sleep(30)
        raise AssertionError("not reached")

    w = worker(pg_pool, run=slow, max_wall_clock_s=0.2)
    await w.queue.enqueue_or_coalesce(alert())
    assert await w.run_once()
    failed = await row(pg_pool)
    assert failed["state"] == "ready" and "wall clock" in failed["last_error"]


async def test_heartbeat_keeps_the_lease_alive(pg_pool):
    rival_claims = []

    async def steady(ctx: RunContext) -> Outcome:
        # Past the 2 s lease: without renewals the rival below would take the job over.
        await anyio.sleep(3)
        return Outcome(verdict=None, ledger=FindingsLedger(), stopped_by="test", tool_calls=0)

    async def rival() -> None:
        await anyio.sleep(2.5)
        rival_claims.append(await Queue(pg_pool, coalesce_window_s=600).claim("rival"))

    w = worker(pg_pool, run=steady, lease_s=2)
    await w.queue.enqueue_or_coalesce(alert())
    async with anyio.create_task_group() as tg:
        tg.start_soon(rival)
        assert await w.run_once()
    assert rival_claims == [None]
    done = await row(pg_pool)
    assert done["state"] == "done" and done["attempts"] == 1


async def test_lost_lease_cancels_the_run_immediately(pg_pool):
    cancelled = anyio.Event()

    async def stuck(ctx: RunContext) -> Outcome:
        try:
            await anyio.sleep(60)
        finally:
            cancelled.set()
        raise AssertionError("not reached")

    w = worker(pg_pool, run=stuck, lease_s=3)
    await w.queue.enqueue_or_coalesce(alert())
    stolen = uuid.uuid4()

    async def steal() -> None:
        await anyio.sleep(0.3)
        async with pg_pool.connection() as conn:
            await conn.execute("UPDATE investigations SET lease_id = %s", (stolen,))

    started = time.monotonic()
    async with anyio.create_task_group() as tg:
        tg.start_soon(steal)
        assert await w.run_once()
    assert cancelled.is_set()
    # The first heartbeat (after lease_s/3 = 1 s) notices; nothing waits for the 60 s run.
    assert time.monotonic() - started < 3
    taken = await row(pg_pool)
    assert taken["state"] == "running" and taken["lease_id"] == stolen and taken["verdict"] is None


async def test_checkpoints_are_saved_under_the_lease(pg_pool):
    async def checkpointing(ctx: RunContext) -> Outcome:
        assert await ctx.save_checkpoint({"phase": "sweep", "step": 1})
        raise FrameworkError("429 budget exhausted")

    w = worker(pg_pool, run=checkpointing)
    await w.queue.enqueue_or_coalesce(alert())
    await w.run_once()
    assert (await row(pg_pool))["checkpoint"] == {"phase": "sweep", "step": 1}


async def test_run_forever_drains_the_queue_and_stops(pg_pool):
    w = worker(pg_pool, idle_s=0.05)
    for namespace in ("a", "b"):
        await w.queue.enqueue_or_coalesce(alert(namespace=namespace))
    stop = anyio.Event()

    async def stop_when_drained() -> None:
        while True:
            async with pg_pool.connection() as conn:
                cur = await conn.execute("SELECT count(*) AS n FROM investigations WHERE state = 'done'")
                if (await cur.fetchone())["n"] == 2:
                    stop.set()
                    return
            await anyio.sleep(0.05)

    with anyio.fail_after(10):
        async with anyio.create_task_group() as tg:
            tg.start_soon(stop_when_drained)
            await w.run_forever(stop)


async def test_shutdown_abandons_a_job_that_outlives_the_grace_period(pg_pool):
    started = anyio.Event()

    async def endless(ctx: RunContext) -> Outcome:
        started.set()
        await anyio.sleep(60)
        raise AssertionError("not reached")

    w = worker(pg_pool, run=endless, shutdown_grace_s=0.2)
    await w.queue.enqueue_or_coalesce(alert())
    stop = anyio.Event()

    async def stop_once_started() -> None:
        await started.wait()
        stop.set()

    with anyio.fail_after(10):
        async with anyio.create_task_group() as tg:
            tg.start_soon(stop_once_started)
            await w.run_forever(stop)
    # Left running under its lease, for another worker to reclaim once it expires.
    abandoned = await row(pg_pool)
    assert abandoned["state"] == "running" and abandoned["lease_id"] is not None
