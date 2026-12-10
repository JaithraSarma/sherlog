import json
import time
import uuid
from datetime import UTC, datetime, timedelta

import anyio
import httpx
import pytest
import respx
from prometheus_client import REGISTRY
from pydantic import SecretStr

from sherlog.config import Settings
from sherlog.errors import DatabaseUnavailable, FrameworkError, LLMUnavailable
from sherlog.integrations.alertmanager import Alert, dedup_key, stored_alert
from sherlog.integrations.slack import POST_MESSAGE_URL, SlackClient
from sherlog.observability import InstrumentedRecorder
from sherlog.store.queue import Completion, Job, Queue
from sherlog.store.recorder_pg import PgRecorder
from sherlog.tools.gateway import ToolGateway
from sherlog.tools.recorder import Cassette, Recorder, ToolCallRecord
from sherlog.tools.registry import build_registry
from sherlog.verdict import FindingsLedger
from sherlog.worker import Outcome, RunContext, Worker, baseline_investigation, wall_clock_fallback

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
FIXTURES = ({"tool": "kube_events", "args": "*", "response": OOM_EVENTS},)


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


def replay_gateway(job: Job, recorder: Recorder, start_step: int) -> ToolGateway:
    tools = build_registry(Settings(_env_file=None))
    return ToolGateway(
        tools,
        list(tools),
        recorder,
        str(job.id),
        attempt=job.attempts,
        start_step=start_step,
        mode="replay",
        cassette=Cassette(FIXTURES),
        clock=lambda: NOW,
    )


def worker(pool, run=baseline_investigation, *, queue=None, **kw) -> Worker:
    tools = build_registry(Settings(_env_file=None))
    return Worker(
        queue or Queue(pool, coalesce_window_s=600),
        run,
        replay_gateway,
        recorder=InstrumentedRecorder(PgRecorder(pool), known_tools=tools),
        worker_id="w-test",
        **kw,
    )


async def enqueue(w: Worker, a: Alert | None = None):
    a = a or alert()
    return await w.queue.enqueue_or_coalesce(dedup_key(a), stored_alert(a))


def slack() -> SlackClient:
    return SlackClient(SecretStr("xoxb-test"), "#sre", httpx.AsyncClient())


async def row(pool):
    async with pool.connection() as conn:
        cur = await conn.execute("SELECT * FROM investigations")
        [found] = await cur.fetchall()
        return found


async def execute(pool, sql, params=()):
    async with pool.connection() as conn:
        await conn.execute(sql, params)


def outcomes(name: str) -> float:
    return REGISTRY.get_sample_value("investigations_total", {"outcome": name}) or 0.0


async def test_idle_queue_claims_nothing(pg_pool):
    assert not await worker(pg_pool).run_once()
    assert not await worker(pg_pool).step()


@respx.mock
async def test_baseline_run_completes_records_tools_and_posts_to_slack(pg_pool):
    route = respx.post(POST_MESSAGE_URL).respond(json={"ok": True, "ts": "1700000000.000100"})
    w = worker(pg_pool, slack=slack(), ui_base_url="https://sherlog.example.com")
    queued = await enqueue(w)

    assert await w.run_once()

    done = await row(pg_pool)
    # The cassette holds only events: describe, logs and the timeline come back as tool errors, which the run
    # survives; without a timeline the rule's own culprit stands.
    assert done["state"] == "done" and done["stopped_by"] == "baseline" and done["tool_calls"] == 4
    assert done["verdict"]["primary_category"] == "memory-limit"
    assert done["verdict"]["culprit"] == "pod/cart-6f8d9c7b54-q7xkz"
    assert done["ledger"]["findings"][0]["evidence_ref"] == "tool_call://kube_events/1"
    assert done["slack_ts"] == "1700000000.000100" and done["slack_error"] is None
    async with pg_pool.connection() as conn:
        cur = await conn.execute("SELECT investigation_id, attempt, step, tool FROM tool_calls")
        assert await cur.fetchall() == [
            {"investigation_id": str(queued.id), "attempt": 1, "step": 1, "tool": "kube_events"},
            {"investigation_id": str(queued.id), "attempt": 1, "step": 2, "tool": "kube_describe"},
            {"investigation_id": str(queued.id), "attempt": 1, "step": 3, "tool": "loki_query"},
            {"investigation_id": str(queued.id), "attempt": 1, "step": 4, "tool": "deploy_timeline"},
        ]
    assert route.call_count == 1
    posted = route.calls.last.request.content.decode()
    assert "memory-limit" in posted and f"https://sherlog.example.com/i/{queued.id}" in posted


async def test_the_run_sees_every_coalesced_alert(pg_pool):
    seen = []

    async def count(ctx: RunContext) -> Outcome:
        seen.append([a.labels["pod"] for a in ctx.alerts])
        return Outcome(verdict=None, ledger=FindingsLedger(), stopped_by="test", tool_calls=0)

    w = worker(pg_pool, run=count)
    await enqueue(w, alert())
    await enqueue(w, alert(pod="cart-6f8d9c7b54-zzz22"))
    await w.run_once()
    assert seen == [["cart-6f8d9c7b54-q7xkz", "cart-6f8d9c7b54-zzz22"]]


async def test_alert_without_namespace_completes_without_a_verdict(pg_pool):
    w = worker(pg_pool)
    bare = Alert.model_validate(
        {"status": "firing", "labels": {"alertname": "Watchdog"}, "startsAt": "2026-12-01T12:00:00Z"}
    )
    await enqueue(w, bare)
    assert await w.run_once()
    done = await row(pg_pool)
    assert done["state"] == "done" and done["verdict"] is None and done["stopped_by"] == "no_namespace"


@respx.mock
async def test_slack_failure_is_recorded_and_retried_later_by_the_outbox(pg_pool):
    route = respx.post(POST_MESSAGE_URL).mock(
        side_effect=[
            httpx.Response(200, json={"ok": False, "error": "not_in_channel"}),
            httpx.Response(200, json={"ok": True, "ts": "1700000000.000100"}),
        ]
    )
    w = worker(pg_pool, slack=slack())
    await enqueue(w)
    assert await w.run_once()
    failed = await row(pg_pool)
    assert failed["state"] == "done" and failed["slack_ts"] is None
    assert "not_in_channel" in failed["slack_error"] and failed["notify_attempts"] == 1
    assert not await w.notify_once()  # backing off
    await execute(pg_pool, "UPDATE investigations SET notify_after = now()")
    assert await w.notify_once()
    assert (await row(pg_pool))["slack_ts"] == "1700000000.000100"
    assert route.call_count == 2


@respx.mock
async def test_dead_jobs_and_refires_are_announced_through_the_outbox(pg_pool):
    route = respx.post(POST_MESSAGE_URL).respond(json={"ok": True, "ts": "1700000000.000100"})
    w = worker(pg_pool, slack=slack())
    await enqueue(w)
    job = await w.queue.claim("other")
    await execute(pg_pool, "UPDATE investigations SET attempts = max_attempts")
    await w.queue.fail(job.id, job.lease_id, "FrameworkError: provider down")
    assert await w.notify_once()
    message = json.loads(route.calls.last.request.content)
    assert "could not investigate" in message["text"] and "provider down" in json.dumps(message["blocks"])

    await execute(pg_pool, "UPDATE investigations SET state = 'done'")
    later = alert().model_copy(update={"starts_at": datetime.now(UTC) + timedelta(seconds=5)})
    await enqueue(w, later)
    assert await w.notify_once()
    note = json.loads(route.calls.last.request.content)
    assert note["thread_ts"] == "1700000000.000100" and "fired again" in note["text"]
    assert not await w.notify_once()


async def test_framework_error_fails_the_attempt_with_backoff(pg_pool):
    async def broken(ctx: RunContext) -> Outcome:
        raise FrameworkError("provider down: api_key=sk-live-abcdef123456")

    w = worker(pg_pool, run=broken)
    await enqueue(w)
    before = outcomes("retry")
    assert await w.run_once()
    failed = await row(pg_pool)
    assert failed["state"] == "ready" and failed["attempts"] == 1
    assert "FrameworkError: provider down" in failed["last_error"]
    assert "sk-live-abcdef123456" not in failed["last_error"]
    assert outcomes("retry") == before + 1


async def test_a_bug_fails_the_attempt_without_taking_the_worker_down(pg_pool, caplog):
    async def buggy(ctx: RunContext) -> Outcome:
        raise KeyError("token=abcdef0123456789secret")

    w = worker(pg_pool, run=buggy)
    await enqueue(w)
    before = outcomes("bug")
    assert await w.run_once()
    failed = await row(pg_pool)
    assert failed["state"] == "ready" and "KeyError" in failed["last_error"]
    assert "abcdef0123456789secret" not in failed["last_error"]
    assert outcomes("bug") == before + 1
    assert any(r.exc_info and r.exc_info[0] is KeyError for r in caplog.records)


async def test_wall_clock_ends_with_a_baseline_over_what_was_gathered(pg_pool):
    async def slow(ctx: RunContext) -> Outcome:
        await ctx.gateway.call("kube_events", {"namespace": "shop", "workload": "cart"})
        await anyio.sleep(30)
        raise AssertionError("not reached")

    w = worker(pg_pool, run=slow, max_wall_clock_s=0.5)
    await enqueue(w)
    assert await w.run_once()
    done = await row(pg_pool)
    assert done["state"] == "done" and done["attempts"] == 1 and done["stopped_by"] == "wall_clock"
    assert done["verdict"]["source"] == "baseline_fallback"
    assert done["verdict"]["primary_category"] == "memory-limit"


def test_wall_clock_fallback_without_evidence_has_no_verdict():
    outcome = wall_clock_fallback([])
    assert outcome.verdict is None and outcome.stopped_by == "wall_clock"


def test_wall_clock_fallback_ignores_refused_tool_names():
    refused = ToolCallRecord(
        investigation_id="i",
        attempt=1,
        step=1,
        tool="not allowed tool",
        args={},
        response={"error": "tool not allowed"},
        is_error=True,
        duration_ms=0,
        truncated=False,
        created_at=NOW,
    )
    outcome = wall_clock_fallback([refused])
    assert outcome.verdict is None and outcome.tool_calls == 1


async def test_a_second_attempt_continues_the_step_numbering(pg_pool):
    async def call_then_fail(ctx: RunContext) -> Outcome:
        await ctx.gateway.call("kube_events", {"namespace": "shop"})
        raise FrameworkError("429")

    w = worker(pg_pool, run=call_then_fail)
    await enqueue(w)
    await w.run_once()
    await execute(pg_pool, "UPDATE investigations SET run_after = now()")
    await w.run_once()
    async with pg_pool.connection() as conn:
        cur = await conn.execute("SELECT attempt, step FROM tool_calls ORDER BY attempt")
        assert [(r["attempt"], r["step"]) for r in await cur.fetchall()] == [(1, 1), (2, 2)]


async def test_heartbeat_keeps_the_lease_alive(pg_pool):
    rival_claims = []

    async def steady(ctx: RunContext) -> Outcome:
        # Well past the 6 s lease: without renewals the rival below would take the job over.
        await anyio.sleep(8.5)
        return Outcome(verdict=None, ledger=FindingsLedger(), stopped_by="test", tool_calls=0)

    async def rival() -> None:
        await anyio.sleep(7.5)
        rival_claims.append(await Queue(pg_pool, coalesce_window_s=600).claim("rival"))

    w = worker(pg_pool, run=steady, lease_s=6)
    await enqueue(w)
    async with anyio.create_task_group() as tg:
        tg.start_soon(rival)
        assert await w.run_once()
    assert rival_claims == [None]
    done = await row(pg_pool)
    assert done["state"] == "done" and done["attempts"] == 1


class FlakyHeartbeatQueue(Queue):
    """The database drops out for the first `failures` heartbeats."""

    def __init__(self, *args, failures: int, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.failures = failures

    async def heartbeat(self, *args, **kwargs) -> bool:
        if self.failures:
            self.failures -= 1
            raise DatabaseUnavailable("database unavailable: OperationalError")
        return await super().heartbeat(*args, **kwargs)


async def test_a_heartbeat_blip_is_retried_within_the_lease(pg_pool):
    async def steady(ctx: RunContext) -> Outcome:
        await anyio.sleep(2.5)
        return Outcome(verdict=None, ledger=FindingsLedger(), stopped_by="test", tool_calls=0)

    queue = FlakyHeartbeatQueue(pg_pool, coalesce_window_s=600, failures=1)
    w = worker(pg_pool, run=steady, queue=queue, lease_s=3)
    await enqueue(w)
    assert await w.run_once()
    assert (await row(pg_pool))["state"] == "done" and queue.failures == 0


async def test_a_database_outage_longer_than_the_lease_loses_it(pg_pool):
    async def stuck(ctx: RunContext) -> Outcome:
        await anyio.sleep(30)
        raise AssertionError("not reached")

    queue = FlakyHeartbeatQueue(pg_pool, coalesce_window_s=600, failures=1000)
    w = worker(pg_pool, run=stuck, queue=queue, lease_s=2)
    await enqueue(w)
    before = outcomes("lease_lost")
    with anyio.fail_after(10):
        assert await w.run_once()
    assert outcomes("lease_lost") == before + 1
    assert (await row(pg_pool))["verdict"] is None


async def test_lost_lease_cancels_the_run_immediately(pg_pool):
    cancelled = anyio.Event()

    async def stuck(ctx: RunContext) -> Outcome:
        try:
            await anyio.sleep(60)
        finally:
            cancelled.set()
        raise AssertionError("not reached")

    w = worker(pg_pool, run=stuck, lease_s=3)
    await enqueue(w)
    stolen = uuid.uuid4()

    async def steal() -> None:
        await anyio.sleep(0.3)
        await execute(pg_pool, "UPDATE investigations SET lease_id = %s", (stolen,))

    started = time.monotonic()
    with anyio.fail_after(5):
        async with anyio.create_task_group() as tg:
            tg.start_soon(steal)
            assert await w.run_once()
    assert cancelled.is_set()
    # The first heartbeat (after lease_s/3 = 1 s) notices; nothing waits for the 60 s run.
    assert time.monotonic() - started < 3
    taken = await row(pg_pool)
    assert taken["state"] == "running" and taken["lease_id"] == stolen and taken["verdict"] is None


@respx.mock
async def test_a_run_finishing_after_its_lease_was_reclaimed_writes_and_posts_nothing(pg_pool):
    route = respx.post(POST_MESSAGE_URL).respond(json={"ok": True, "ts": "1.1"})
    rival: list[Job] = []

    async def overtaken(ctx: RunContext) -> Outcome:
        # The lease expires and another worker claims the job while this run is finishing.
        await execute(pg_pool, "UPDATE investigations SET lease_expires_at = now() - interval '1 second'")
        rival.append(await Queue(pg_pool, coalesce_window_s=600).claim("rival"))
        return Outcome(verdict=None, ledger=FindingsLedger(), stopped_by="test", tool_calls=0)

    w = worker(pg_pool, run=overtaken, slack=slack())
    await enqueue(w)
    lost_before, done_before = outcomes("lease_lost"), outcomes("done")
    assert await w.run_once()
    assert outcomes("lease_lost") == lost_before + 1 and outcomes("done") == done_before
    taken = await row(pg_pool)
    assert taken["state"] == "running" and taken["lease_id"] == rival[0].lease_id
    assert taken["stopped_by"] is None and taken["verdict"] is None
    assert route.call_count == 0


async def test_checkpoints_are_saved_under_the_lease(pg_pool):
    async def checkpointing(ctx: RunContext) -> Outcome:
        assert await ctx.save_checkpoint({"phase": "sweep", "step": 1})
        raise FrameworkError("429 budget exhausted")

    w = worker(pg_pool, run=checkpointing)
    await enqueue(w)
    await w.run_once()
    assert (await row(pg_pool))["checkpoint"] == {"phase": "sweep", "step": 1}


async def test_a_tripped_breaker_leaves_jobs_ready(pg_pool):
    async def tripped() -> bool:
        return False

    w = worker(pg_pool, may_start=tripped)
    await enqueue(w)
    assert not await w.step()
    assert (await row(pg_pool))["state"] == "ready"


async def test_step_refreshes_the_queue_gauges(pg_pool):
    w = worker(pg_pool, may_start=lambda: _false())
    await enqueue(w)
    await w.step()
    assert REGISTRY.get_sample_value("queue_depth", {"state": "ready"}) == 1
    assert REGISTRY.get_sample_value("queue_oldest_ready_age_seconds") >= 0


async def _false() -> bool:
    return False


async def test_run_forever_drains_the_queue_and_stops(pg_pool):
    w = worker(pg_pool, idle_s=0.05)
    for namespace in ("a", "b"):
        await enqueue(w, alert(namespace=namespace))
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


class OutageQueue(Queue):
    """Postgres is down for the first `failures` claims."""

    def __init__(self, *args, failures: int, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.failures = failures

    async def claim(self, *args, **kwargs):
        if self.failures:
            self.failures -= 1
            raise DatabaseUnavailable("database unavailable: PoolTimeout")
        return await super().claim(*args, **kwargs)


async def test_run_forever_rides_out_a_database_outage(pg_pool):
    queue = OutageQueue(pg_pool, coalesce_window_s=600, failures=2)
    w = worker(pg_pool, queue=queue, idle_s=0.05, max_db_backoff_s=0.1)
    await enqueue(w)
    stop = anyio.Event()

    async def stop_when_done() -> None:
        while True:
            if (await row(pg_pool))["state"] == "done":
                stop.set()
                return
            await anyio.sleep(0.05)

    with anyio.fail_after(10):
        async with anyio.create_task_group() as tg:
            tg.start_soon(stop_when_done)
            await w.run_forever(stop)
    assert queue.failures == 0


async def test_shutdown_releases_a_job_that_outlives_the_grace_period(pg_pool):
    started = anyio.Event()

    async def endless(ctx: RunContext) -> Outcome:
        started.set()
        await anyio.sleep(60)
        raise AssertionError("not reached")

    w = worker(pg_pool, run=endless, shutdown_grace_s=0.2)
    await enqueue(w)
    stop = anyio.Event()

    async def stop_once_started() -> None:
        await started.wait()
        stop.set()

    with anyio.fail_after(10):
        async with anyio.create_task_group() as tg:
            tg.start_soon(stop_once_started)
            await w.run_forever(stop)
    # Handed back at once, not left to its lease, and the cut-short attempt does not count.
    released = await row(pg_pool)
    assert released["state"] == "ready" and released["lease_id"] is None and released["attempts"] == 0


async def test_completion_is_unchanged_by_the_outbox_when_slack_is_off(pg_pool):
    w = worker(pg_pool)
    await enqueue(w)
    job = await w.queue.claim("x")
    done = Completion(
        verdict=None,
        ledger={"next_id": 1, "findings": []},
        stopped_by="t",
        provider=None,
        tokens=0,
        tool_calls=0,
    )
    await w.queue.complete(job.id, job.lease_id, done)
    assert not await w.notify_once()


@respx.mock
async def test_a_notification_that_cannot_be_formatted_is_recorded_not_raised(pg_pool):
    route = respx.post(POST_MESSAGE_URL).respond(json={"ok": True, "ts": "1.1"})
    w = worker(pg_pool, slack=slack())
    await enqueue(w)
    job = await w.queue.claim("x")
    broken = Completion(
        verdict={"primary_category": "memory-limit"},  # no confidence, summary, ...
        ledger={"next_id": 1, "findings": []},
        stopped_by="t",
        provider=None,
        tokens=0,
        tool_calls=0,
    )
    await w.queue.complete(job.id, job.lease_id, broken)
    assert await w.step()
    failed = await row(pg_pool)
    assert failed["notify_attempts"] == 1 and "KeyError" in failed["slack_error"]
    assert failed["slack_ts"] is None and route.call_count == 0


async def test_an_unparseable_stored_alert_fails_the_job_as_a_bug(pg_pool):
    w = worker(pg_pool)
    await enqueue(w)
    hostile = """UPDATE investigations SET alerts = '[{"labels": "token=abcdef0123456789secret"}]'"""
    await execute(pg_pool, hostile)
    before = outcomes("bug")
    assert await w.step()
    failed = await row(pg_pool)
    assert failed["state"] == "ready" and "ValidationError" in failed["last_error"]
    assert "abcdef0123456789secret" not in failed["last_error"]
    assert outcomes("bug") == before + 1


async def test_a_failing_wall_clock_fallback_fails_the_job_as_a_bug(pg_pool, monkeypatch):
    def broken_fallback(records, checkpoint):
        raise RuntimeError("fallback blew up")

    async def slow(ctx: RunContext) -> Outcome:
        await anyio.sleep(30)
        raise AssertionError("not reached")

    monkeypatch.setattr("sherlog.worker.wall_clock_fallback", broken_fallback)
    w = worker(pg_pool, run=slow, max_wall_clock_s=0.2)
    await enqueue(w)
    before = outcomes("bug")
    assert await w.run_once()
    failed = await row(pg_pool)
    assert failed["state"] == "ready" and "fallback blew up" in failed["last_error"]
    assert outcomes("bug") == before + 1


async def test_an_outcome_that_cannot_be_stored_fails_the_job_as_a_bug(pg_pool):
    async def malformed(ctx: RunContext) -> Outcome:
        return Outcome(verdict=None, ledger="not a ledger", stopped_by="t", tool_calls=0)  # type: ignore[arg-type]

    w = worker(pg_pool, run=malformed)
    await enqueue(w)
    assert await w.run_once()
    assert "AttributeError" in (await row(pg_pool))["last_error"]


# --- degraded mode (I-3) and resuming the wall clock (M-7) ---


async def last_attempt(w: Worker) -> None:
    """Make the next claim the job's last attempt."""
    await enqueue(w)
    await execute(w.queue.pool, "UPDATE investigations SET attempts = max_attempts - 1")


@respx.mock
async def test_the_last_attempt_failing_on_a_framework_error_ends_with_a_baseline_verdict(pg_pool):
    route = respx.post(POST_MESSAGE_URL).respond(json={"ok": True, "ts": "1700000000.000100"})

    async def provider_down(ctx: RunContext) -> Outcome:
        await ctx.gateway.call("kube_events", {"namespace": "shop", "workload": "cart"})
        raise LLMUnavailable("groq big: rate limited after 3 attempts")

    w = worker(pg_pool, run=provider_down, slack=slack())
    await last_attempt(w)
    before = outcomes("degraded")
    assert await w.run_once()
    done = await row(pg_pool)
    assert (done["state"], done["stopped_by"]) == ("done", "degraded:llm_unavailable")
    assert done["verdict"]["source"] == "baseline_fallback"
    assert done["verdict"]["primary_category"] == "memory-limit"
    # Over the failed attempt's own evidence: no second sweep.
    assert done["tool_calls"] == 1
    assert outcomes("degraded") == before + 1
    message = json.loads(route.calls.last.request.content)
    assert "without the model" in message["text"] and "llm_unavailable" in json.dumps(message["blocks"])


async def test_a_degraded_verdict_without_evidence_runs_a_sweep_of_its_own(pg_pool):
    async def provider_down(ctx: RunContext) -> Outcome:
        raise LLMUnavailable("no healthy LLM provider")

    w = worker(pg_pool, run=provider_down)
    await last_attempt(w)
    assert await w.run_once()
    done = await row(pg_pool)
    assert (done["state"], done["stopped_by"], done["tool_calls"]) == ("done", "degraded:llm_unavailable", 4)
    assert done["verdict"]["primary_category"] == "memory-limit"


@pytest.mark.parametrize("error", [DatabaseUnavailable("database unavailable"), KeyError("bug")])
async def test_a_lost_database_or_a_bug_on_the_last_attempt_is_not_degraded(pg_pool, error):
    async def broken(ctx: RunContext) -> Outcome:
        raise error

    w = worker(pg_pool, run=broken)
    await last_attempt(w)
    assert await w.run_once()
    assert (await row(pg_pool))["state"] == "dead"


async def test_an_earlier_attempt_failing_is_still_retried_not_degraded(pg_pool):
    async def provider_down(ctx: RunContext) -> Outcome:
        raise LLMUnavailable("groq: down")

    w = worker(pg_pool, run=provider_down)
    await enqueue(w)
    assert await w.run_once()
    assert (await row(pg_pool))["state"] == "ready"


async def test_a_tripped_breaker_gives_an_overdue_job_the_baseline_instead_of_closing_it_stale(pg_pool):
    async def tripped() -> bool:
        return False

    async def never(ctx: RunContext) -> Outcome:
        raise AssertionError("the model's run must not start while the breaker holds")

    w = worker(pg_pool, run=never, may_start=tripped)
    await enqueue(w)
    await execute(pg_pool, "UPDATE investigations SET created_at = now() - interval '2 hours'")
    assert await w.step()
    done = await row(pg_pool)
    assert (done["state"], done["stopped_by"], done["attempts"]) == ("done", "degraded:breaker", 1)
    assert done["verdict"]["source"] == "baseline_fallback"
    assert not await w.step()


async def test_a_tripped_breaker_leaves_an_overdue_job_in_backoff_alone(pg_pool):
    async def tripped() -> bool:
        return False

    async def never(ctx: RunContext) -> Outcome:
        raise AssertionError("the model's run must not start while the breaker holds")

    w = worker(pg_pool, run=never, may_start=tripped)
    await enqueue(w)
    await execute(
        pg_pool,
        "UPDATE investigations SET created_at = now() - interval '2 hours', "
        "run_after = now() + interval '1 minute'",
    )
    assert not await w.step()
    assert (await row(pg_pool))["state"] == "ready"


async def test_a_resumed_job_gets_only_what_is_left_of_the_wall_clock(pg_pool):
    from sherlog.agent.investigator import CHECKPOINT_VERSION
    from sherlog.tools.gateway import ToolResult

    earlier = ToolResult(
        step=1,
        tool="kube_events",
        args={"namespace": "shop", "workload": "cart"},
        data=OOM_EVENTS,
        digest="",
        is_error=False,
        error=None,
        truncated=False,
        duration_ms=3,
        ref="tool_call://kube_events/1",
    )
    checkpoint = {
        "version": CHECKPOINT_VERSION,
        "elapsed_s": 899.9,
        "results": [earlier.model_dump(mode="json")],
    }

    async def slow(ctx: RunContext) -> Outcome:
        await anyio.sleep(30)
        raise AssertionError("not reached")

    w = worker(pg_pool, run=slow, max_wall_clock_s=900)
    await enqueue(w)
    await execute(pg_pool, "UPDATE investigations SET checkpoint = %s", (json.dumps(checkpoint),))
    started = time.monotonic()
    assert await w.run_once()
    assert time.monotonic() - started < 10
    done = await row(pg_pool)
    assert done["stopped_by"] == "wall_clock"
    # The baseline reads the earlier attempt's checkpointed evidence.
    assert done["verdict"]["primary_category"] == "memory-limit" and done["tool_calls"] == 1
