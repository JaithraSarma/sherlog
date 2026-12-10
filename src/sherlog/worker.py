"""The worker: claim a job, investigate it under a heartbeated lease, store the outcome, and drain the Slack
outbox.

`run_investigation` is the seam: the LLM investigator (`llm_investigation`), or with `llm_enabled` off the
first sweep plus the rules baseline. Nothing here holds a database transaction while investigating:
claim, heartbeat, checkpoint and completion are each one short statement. The loop survives the database
going away (it backs off and retries) and bugs in one investigation (the attempt is failed and retried up to
the job's attempts, the loop goes on).

Degraded mode: when the last attempt fails on a framework error (provider down, 429s past the cap, a tool's
backend down), or the daily breaker has held a job until it would go stale, the job still gets a verdict: the
rules baseline over the evidence gathered so far (or a fresh first sweep), with `stopped_by` naming why
(`degraded:<reason>`) and the Slack message saying it was produced without the model.
"""

import asyncio
import logging
import os
import re
import signal
import socket
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, replace
from typing import Any

import anyio
import httpx
from opentelemetry.trace import Span
from prometheus_client import start_http_server

from sherlog.agent.investigator import Investigator, checkpoint_results, resumable
from sherlog.baseline import diagnose
from sherlog.config import Settings
from sherlog.errors import DatabaseUnavailable, FrameworkError
from sherlog.integrations.alertmanager import Alert
from sherlog.integrations.slack import SlackClient, SlackError, format_verdict, refire_text, summary_text
from sherlog.llm.budget import DailyBudget, InvestigationBudget
from sherlog.llm.client import LLMClient
from sherlog.llm.limiter import RateLimiter
from sherlog.memory.embed import CloudflareEmbedder
from sherlog.memory.store import MemoryStore, PgMemoryStore
from sherlog.observability import (
    INVESTIGATION_DURATION,
    INVESTIGATIONS,
    QUEUE_DEPTH,
    QUEUE_OLDEST_READY_AGE,
    InstrumentedRecorder,
    configure_tracing,
    investigation_context,
    record_error,
    span,
)
from sherlog.store.budget_pg import PgDailyBudget
from sherlog.store.db import database_url, event_loop, open_pool
from sherlog.store.queue import DEFAULT_LEASE_S, Completion, Job, Queue
from sherlog.store.recorder_pg import PgRecorder, next_step
from sherlog.sweep import first_sweep
from sherlog.tools.gateway import ToolGateway, ToolResult
from sherlog.tools.kube import Kube
from sherlog.tools.recorder import Recorder, ToolCallRecord
from sherlog.tools.registry import Tool, ToolContext, build_registry
from sherlog.verdict import FindingsLedger, Verdict

log = logging.getLogger(__name__)

IDLE_S = 2.0
# Below Kubernetes' default 30 s termination grace, so a job that cannot finish is handed back (released)
# before the pod is killed mid-write.
SHUTDOWN_GRACE_S = 25.0
MAX_DB_BACKOFF_S = 30.0
STATS_INTERVAL_S = 15.0
RELEASE_TIMEOUT_S = 3.0
_TOOL_NAME = re.compile(r"[a-z][a-z0-9_]*")


@dataclass(frozen=True)
class RunContext:
    job: Job
    # Every alert coalesced into the job, oldest first.
    alerts: list[Alert]
    gateway: ToolGateway
    # Saves resumable state for the next attempt; False means the lease is gone and the run should stop.
    save_checkpoint: Callable[[dict[str, Any]], Awaitable[bool]]


@dataclass(frozen=True)
class Outcome:
    verdict: Verdict | None
    ledger: FindingsLedger
    stopped_by: str
    tool_calls: int
    provider: str | None = None
    tokens: int = 0


RunInvestigation = Callable[[RunContext], Awaitable[Outcome]]
# (job, recorder for this attempt, first step number) -> the attempt's gateway.
GatewayFactory = Callable[[Job, Recorder, int], ToolGateway]
MayStart = Callable[[], Awaitable[bool]]


async def always() -> bool:
    return True


async def baseline_investigation(ctx: RunContext) -> Outcome:
    """The first sweep and the rules baseline over the job's first alert."""
    ledger = FindingsLedger()
    with span("sweep"):
        results = await first_sweep(ctx.gateway, ctx.alerts[0])
    if not results:
        # No namespace label: nothing to sweep, so nothing for the rules to read.
        return Outcome(verdict=None, ledger=ledger, stopped_by="no_namespace", tool_calls=0)
    with span("diagnose"):
        verdict = diagnose(results, ledger)
    return Outcome(verdict=verdict, ledger=ledger, stopped_by="baseline", tool_calls=len(results))


def llm_investigation(client: LLMClient) -> RunInvestigation:
    """The investigator over the job's first alert, resuming from the job's checkpoint when an earlier attempt
    left one. A fresh investigation pins the first healthy provider; a resumed one the provider its
    checkpoint names, or none (constraint 9)."""

    async def run(ctx: RunContext) -> Outcome:
        budget = InvestigationBudget(client.settings)
        checkpoint = resumable(ctx.job.checkpoint)
        session = await client.for_investigation(
            str(ctx.job.id),
            budget=budget,
            resume_provider=None if checkpoint is None else checkpoint["provider"],
        )
        gateway = ctx.gateway
        if gateway.ctx is not None:
            # The loki tool's triage model runs on the same pinned session: one investigation, one provider.
            gateway.ctx = replace(gateway.ctx, triage_llm=session)
        investigator = Investigator(session, gateway, budget, ctx.save_checkpoint)
        result = await investigator.run(ctx.alerts[0], checkpoint=checkpoint)
        return Outcome(
            verdict=result.verdict,
            ledger=result.ledger,
            stopped_by=result.stopped_by,
            tool_calls=result.tool_calls,
            provider=result.provider,
            tokens=result.tokens,
        )

    return run


def breaker_gate(settings: Settings, budget: DailyBudget) -> MayStart:
    """May a new investigation start: is there a provider the investigator could pin, with a key when it needs
    one and neither its reasoning nor its triage model's daily breaker tripped? Mirrors the pinning order in
    `LLMClient.for_investigation`, without its network probe. When none, jobs stay ready rather than start
    and fail."""

    async def may_start() -> bool:
        for provider in settings.llm_providers:
            if provider.requires_api_key and provider.api_key() is None:
                continue
            if not await budget.tripped(provider.reasoning_model) and not await budget.tripped(
                provider.triage_model
            ):
                return True
        return False

    return may_start


class _AttemptRecorder:
    """Passes records on and keeps this attempt's, so a run cut off by the wall clock still has evidence."""

    def __init__(self, inner: Recorder) -> None:
        self.inner = inner
        self.records: list[ToolCallRecord] = []

    async def record(self, rec: ToolCallRecord) -> None:
        await self.inner.record(rec)
        self.records.append(rec)


def _as_result(rec: ToolCallRecord) -> ToolResult:
    return ToolResult(
        step=rec.step,
        tool=rec.tool,
        args=rec.args,
        data=None if rec.is_error else rec.response,
        digest="",
        is_error=rec.is_error,
        error=rec.response.get("error") if rec.is_error else None,
        truncated=rec.truncated,
        duration_ms=rec.duration_ms,
        ref=f"tool_call://{rec.tool}/{rec.step}",
    )


def _evidence(checkpoint: dict[str, Any] | None, records: Sequence[ToolCallRecord]) -> list[ToolResult]:
    """Every result gathered so far: earlier attempts' (the checkpoint) and this attempt's records."""
    earlier = checkpoint_results(checkpoint)
    steps = {r.step for r in earlier}
    later = [_as_result(r) for r in records if r.step not in steps]
    # Refused calls are recorded under whatever name was asked for, which may not form a valid evidence ref.
    return [r for r in earlier + later if _TOOL_NAME.fullmatch(r.tool)]


def _baseline_outcome(results: list[ToolResult], stopped_by: str, tool_calls: int) -> Outcome:
    ledger = FindingsLedger()
    verdict = None
    if results:
        verdict = diagnose(results, ledger).model_copy(update={"source": "baseline_fallback"})
    return Outcome(verdict=verdict, ledger=ledger, stopped_by=stopped_by, tool_calls=tool_calls)


def wall_clock_fallback(
    records: Sequence[ToolCallRecord], checkpoint: dict[str, Any] | None = None
) -> Outcome:
    """The rules baseline over whatever the cut-off run (and the attempts before it) gathered. A timeout is
    not retried: another run would most likely end the same way."""
    calls = len(checkpoint_results(checkpoint)) + len(records)
    return _baseline_outcome(_evidence(checkpoint, records), "wall_clock", calls)


def degraded_investigation(reason: str, records: Sequence[ToolCallRecord] = ()) -> RunInvestigation:
    """The rules baseline without the model, for a job the model cannot serve (`reason`): over the evidence
    earlier attempts checkpointed and `records` (the failed attempt's calls), else over a first sweep of
    its own. The sweep needs no model; a tool backend that is down fails it like any attempt."""

    async def run(ctx: RunContext) -> Outcome:
        results = _evidence(ctx.job.checkpoint, records)
        if not results:
            with span("sweep"):
                results = await first_sweep(ctx.gateway, ctx.alerts[0])
        with span("diagnose"):
            return _baseline_outcome(results, f"degraded:{reason}", len(results))

    return run


def _reason(error: Exception) -> str:
    """`LLMUnavailable` -> `llm_unavailable`: the error's class, for `degraded:<reason>`."""
    name = type(error).__name__
    return re.sub(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])", "_", name).lower()


def _completion(result: Outcome | None) -> Completion:
    if result is None:
        raise ValueError("the investigation returned no outcome")
    return Completion(
        verdict=None if result.verdict is None else result.verdict.model_dump(mode="json"),
        ledger=result.ledger.to_dict(),
        stopped_by=result.stopped_by,
        provider=result.provider,
        tokens=result.tokens,
        tool_calls=result.tool_calls,
    )


class Worker:
    def __init__(
        self,
        queue: Queue,
        run: RunInvestigation,
        make_gateway: GatewayFactory,
        *,
        recorder: Recorder,
        worker_id: str,
        slack: SlackClient | None = None,
        ui_base_url: str | None = None,
        may_start: MayStart = always,
        lease_s: int = DEFAULT_LEASE_S,
        idle_s: float = IDLE_S,
        max_wall_clock_s: float = 900,
        shutdown_grace_s: float = SHUTDOWN_GRACE_S,
        max_db_backoff_s: float = MAX_DB_BACKOFF_S,
        stats_interval_s: float = STATS_INTERVAL_S,
    ) -> None:
        self.queue = queue
        self.run = run
        self.make_gateway = make_gateway
        self.recorder = recorder
        self.worker_id = worker_id
        self.slack = slack
        self.ui_base_url = ui_base_url
        self.may_start = may_start
        self.lease_s = lease_s
        self.idle_s = idle_s
        self.max_wall_clock_s = max_wall_clock_s
        self.shutdown_grace_s = shutdown_grace_s
        self.max_db_backoff_s = max_db_backoff_s
        self.stats_interval_s = stats_interval_s
        self._stats_at = float("-inf")

    async def run_forever(self, stop: anyio.Event) -> None:
        """Work until `stop` is set. A job in flight then gets `shutdown_grace_s` to finish; past that it is
        released back to the queue. A database outage pauses the loop with a capped backoff."""
        async with anyio.create_task_group() as tg:

            async def cancel_after_grace() -> None:
                await stop.wait()
                await anyio.sleep(self.shutdown_grace_s)
                log.warning("shutdown grace elapsed; releasing the job in flight")
                tg.cancel_scope.cancel()

            tg.start_soon(cancel_after_grace)
            backoff = 1.0
            while not stop.is_set():
                try:
                    busy = await self.step()
                except DatabaseUnavailable as e:
                    log.warning("database unavailable; retrying in %.0f s: %s", backoff, e)
                    await _wait(stop, backoff)
                    backoff = min(backoff * 2, self.max_db_backoff_s)
                    continue
                backoff = 1.0
                if not busy:
                    await _wait(stop, self.idle_s)
            tg.cancel_scope.cancel()

    async def step(self) -> bool:
        """One loop iteration: refresh queue gauges, send one owed Slack message, then run one job. While the
        daily breaker says no new investigation may start, only a job that would otherwise go stale runs, on
        the rules baseline. True when anything was done."""
        await self._refresh_stats()
        notified = await self.notify_once()
        ran = await self.run_once() if await self.may_start() else await self.run_overdue_once()
        return notified or ran

    async def run_once(self) -> bool:
        """Claim one job and see it through; False when there was nothing to claim."""
        job = await self.queue.claim(self.worker_id, self.lease_s)
        if job is None:
            return False
        return await self._see_through(job, self.run)

    async def run_overdue_once(self) -> bool:
        """With the breaker tripped: give one job past its stale limit the rules baseline (`degraded:breaker`)
        instead of closing it as stale; False when there is none."""
        job = await self.queue.claim_overdue(self.worker_id, self.lease_s)
        if job is None:
            return False
        log.warning(
            "daily breaker held job %s past its stale limit; rules baseline without the model", job.id
        )
        return await self._see_through(job, degraded_investigation("breaker"), degraded=True)

    async def _see_through(self, job: Job, run: RunInvestigation, *, degraded: bool = False) -> bool:
        # A checkpoint this version cannot resume is dropped once, here, for every consumer below.
        job = replace(job, checkpoint=resumable(job.checkpoint))
        claimed_at = time.monotonic()
        attributes = {"sherlog.investigation_id": str(job.id), "sherlog.attempt": job.attempts}
        try:
            with investigation_context(str(job.id)), span("investigation", attributes, root=True) as root:
                outcome = await self._attempt(job, claimed_at, root, run, degraded=degraded)
                INVESTIGATIONS.labels(outcome=outcome).inc()
                INVESTIGATION_DURATION.observe(time.monotonic() - claimed_at)
                log.info("investigation attempt %d ended: %s", job.attempts, outcome)
        except anyio.get_cancelled_exc_class():
            # Shutdown: hand the job back now rather than make the next worker wait out the lease.
            # Shielded so the cancellation does not abort it; bounded so a hung database cannot stall exit.
            with anyio.move_on_after(RELEASE_TIMEOUT_S, shield=True):
                await self._release(job)
            raise
        if outcome in ("done", "wall_clock", "degraded"):
            await self.notify_once()
        return True

    async def _release(self, job: Job) -> None:
        try:
            released = await self.queue.release(job.id, job.lease_id)
        except DatabaseUnavailable as e:
            log.warning("could not release job %s; its lease will expire: %s", job.id, e)
            return
        log.warning("job %s %s", job.id, "released" if released else "already finished or reclaimed")

    async def _attempt(
        self, job: Job, claimed_at: float, root: Span, run: RunInvestigation, *, degraded: bool
    ) -> str:
        attempt_recorder = _AttemptRecorder(self.recorder)
        gateway = self.make_gateway(job, attempt_recorder, await next_step(self.queue.pool, str(job.id)))
        result, error, lease_lost, timed_out = await self._run_leased(job, gateway, claimed_at, run)
        if lease_lost:
            log.warning("lease lost; another worker owns the job now")
            return "lease_lost"
        if (
            isinstance(error, FrameworkError)
            and not isinstance(error, DatabaseUnavailable)
            and job.attempts >= job.max_attempts
            and not degraded
        ):
            # The last attempt: a verdict without the model beats no verdict at all.
            log.warning("last attempt failed (%s); rules baseline without the model", error)
            fallback = degraded_investigation(_reason(error), attempt_recorder.records)
            fallback_gateway = self.make_gateway(
                job, attempt_recorder, await next_step(self.queue.pool, str(job.id))
            )
            # The lease was renewed at most lease_s/3 ago.
            renewed_at = time.monotonic() - self.lease_s / 3
            result, fallback_error, lease_lost, timed_out = await self._run_leased(
                job, fallback_gateway, renewed_at, fallback
            )
            if lease_lost:
                log.warning("lease lost; another worker owns the job now")
                return "lease_lost"
            if fallback_error is None and not timed_out:
                error, degraded = None, True
            else:
                log.warning("the rules baseline failed too: %s", fallback_error or "wall clock")
        completion: Completion | None = None
        if error is None:
            try:
                if timed_out:
                    log.warning(
                        "investigation exceeded the %g s wall clock; baseline over what was gathered",
                        self.max_wall_clock_s,
                    )
                    result = wall_clock_fallback(attempt_recorder.records, job.checkpoint)
                completion = _completion(result)
            except Exception as e:
                # Same as a bug inside the run: fail this job, keep the worker.
                error = e
        if error is not None:
            record_error(root, error)
            state = await self.queue.fail(job.id, job.lease_id, f"{type(error).__name__}: {error}")
            if not isinstance(error, FrameworkError):
                # A bug in this investigation, not a reason to take the worker down with it.
                log.error("investigation failed with an unexpected error", exc_info=error)
                return "bug"
            log.warning("attempt failed (%s): %s", state or "lease lost", error)
            return "lease_lost" if state is None else ("dead" if state == "dead" else "retry")
        assert completion is not None  # noqa: S101  # set whenever there is no error
        completed = await self.queue.complete(job.id, job.lease_id, completion)
        if not completed:
            log.warning("lease lost before completion; result discarded")
            return "lease_lost"
        return "wall_clock" if timed_out else "degraded" if degraded else "done"

    async def _run_leased(
        self, job: Job, gateway: ToolGateway, claimed_at: float, run: RunInvestigation
    ) -> tuple[Outcome | None, Exception | None, bool, bool]:
        """Run the investigation while a sibling task renews the lease every lease_s/3. A lost lease cancels
        the run at once: someone else owns the job, and anything this run wrote would be stale. The wall
        clock is what is left of `max_wall_clock_s` after the time earlier attempts checkpointed."""
        result: Outcome | None = None
        error: Exception | None = None
        lease_lost = False

        async with anyio.create_task_group() as tg:

            async def keep_lease() -> None:
                nonlocal lease_lost
                deadline = claimed_at + self.lease_s
                while True:
                    await anyio.sleep(self.lease_s / 3)
                    # Taken before the call: the database counts the new lease from when it ran the UPDATE,
                    # which is no earlier than this.
                    attempted = time.monotonic()
                    if not await self._renew(job, deadline):
                        lease_lost = True
                        tg.cancel_scope.cancel()
                        return
                    deadline = attempted + self.lease_s

            async def save_checkpoint(data: dict[str, Any]) -> bool:
                return await self.queue.checkpoint(job.id, job.lease_id, data)

            tg.start_soon(keep_lease)
            spent = job.checkpoint.get("elapsed_s", 0.0) if job.checkpoint else 0.0
            with anyio.move_on_after(max(0.0, self.max_wall_clock_s - spent)) as wall_clock:
                try:
                    # Parsed here so a malformed stored alert fails this job like any other bug in it.
                    alerts = [Alert.model_validate(a) for a in job.alerts]
                    ctx = RunContext(job=job, alerts=alerts, gateway=gateway, save_checkpoint=save_checkpoint)
                    result = await run(ctx)
                except Exception as e:
                    # Returned for the caller to fail the job with; raised here, the task group would wrap it.
                    error = e
            tg.cancel_scope.cancel()
        return result, error, lease_lost, wall_clock.cancelled_caught

    async def _renew(self, job: Job, deadline: float) -> bool:
        """Extend the lease. A database blip is retried until the lease would have run out by our own clock;
        only a failed guard or that deadline counts as losing it."""
        while True:
            try:
                return await self.queue.heartbeat(job.id, job.lease_id, self.lease_s)
            except DatabaseUnavailable as e:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    log.warning("heartbeat failed until the lease ran out: %s", e)
                    return False
                log.warning("heartbeat failed; retrying: %s", e)
                await anyio.sleep(min(1.0, remaining))

    async def notify_once(self) -> bool:
        """Send one owed Slack message (verdict, failure or re-fire note); False when none is owed or Slack is
        off. A failure is recorded and retried later with backoff by a later call."""
        if self.slack is None:
            return False
        n = await self.queue.claim_notification()
        if n is None:
            return False
        with investigation_context(str(n.id)):
            try:
                if n.kind == "refire":
                    ts = await self.slack.post([], refire_text(n.refires), thread_ts=n.slack_ts)
                else:
                    ts = await self.slack.post(format_verdict(n, self.ui_base_url), summary_text(n))
            except SlackError as e:
                log.warning("could not post to Slack: %s", e)
                await self.queue.record_notification(n, ts=None, error=str(e))
                return True
            except Exception as e:
                # A row the message cannot be built from (a bug, or data that predates a format change):
                # recorded like a failed post, so it backs off and is given up on rather than failing every
                # loop iteration.
                log.error("could not build the Slack message", exc_info=e)
                await self.queue.record_notification(n, ts=None, error=f"{type(e).__name__}: {e}")
                return True
            await self.queue.record_notification(n, ts=ts, error=None)
        return True

    async def _refresh_stats(self) -> None:
        now = time.monotonic()
        if now - self._stats_at < self.stats_interval_s:
            return
        self._stats_at = now
        stats = await self.queue.stats()
        for state, count in stats.depth.items():
            QUEUE_DEPTH.labels(state=state).set(count)
        QUEUE_OLDEST_READY_AGE.set(stats.oldest_ready_age_s)


async def _wait(stop: anyio.Event, seconds: float) -> None:
    with anyio.move_on_after(seconds):
        await stop.wait()


def live_gateway_factory(
    settings: Settings,
    kube: Kube,
    memory: MemoryStore | None = None,
    tools: dict[str, Tool] | None = None,
) -> GatewayFactory:
    """Gateways over every registered tool (`tools`, else the registry) against the live cluster, one per
    attempt."""
    tools = tools if tools is not None else build_registry(settings)
    ctx = ToolContext(settings=settings, kube=kube, memory=memory)

    def make(job: Job, recorder: Recorder, start_step: int) -> ToolGateway:
        return ToolGateway(
            tools, list(tools), recorder, str(job.id), attempt=job.attempts, start_step=start_step, ctx=ctx
        )

    return make


async def serve(settings: Settings, stop: anyio.Event) -> None:
    """Run `worker_concurrency` workers against the configured database and cluster until `stop` is set."""
    pool = await open_pool(database_url(settings))
    try:
        async with httpx.AsyncClient(timeout=10) as http:
            tools = build_registry(settings)
            recorder = InstrumentedRecorder(PgRecorder(pool), known_tools=tools)
            memory = (
                PgMemoryStore(pool, CloudflareEmbedder.from_settings(settings))
                if settings.memory_enabled
                else None
            )
            make_gateway = live_gateway_factory(settings, Kube.from_environment(settings), memory, tools)
            queue = Queue(
                pool, coalesce_window_s=settings.coalesce_window_s, stale_after_s=settings.stale_after_s
            )
            slack = SlackClient.from_settings(settings, http)
            run: RunInvestigation = baseline_investigation
            may_start: MayStart = always
            if settings.llm_enabled:
                budget = PgDailyBudget(pool, settings)
                # One client per process: its limiter is the one view of the providers' per-minute quotas.
                client = LLMClient(settings, daily_budget=budget, limiter=RateLimiter(settings))
                run = llm_investigation(client)
                # The breaker gates new investigations only; a tripped day leaves jobs ready, not failed.
                may_start = breaker_gate(settings, budget)

            host = f"{socket.gethostname()}-{os.getpid()}"
            async with anyio.create_task_group() as tg:
                for i in range(settings.worker_concurrency):
                    worker = Worker(
                        queue,
                        run,
                        make_gateway,
                        recorder=recorder,
                        worker_id=f"{host}-{i}",
                        slack=slack,
                        ui_base_url=settings.ui_base_url,
                        may_start=may_start,
                        max_wall_clock_s=settings.max_wall_clock_s,
                    )
                    tg.start_soon(worker.run_forever, stop)
    finally:
        await pool.close()


def main(settings: Settings) -> None:
    """`sherlog worker`: optional tracing, metrics on `worker_metrics_host:port`; SIGTERM or SIGINT stops
    claiming. JSON logging is already set up by `sherlog.cli`."""
    configure_tracing(os.environ, "sherlog-worker")
    if settings.worker_metrics_port:
        start_http_server(settings.worker_metrics_port, addr=settings.worker_metrics_host)

    async def run() -> None:
        stop = anyio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            # signal.signal rather than loop.add_signal_handler, which Windows' selector loop lacks.
            signal.signal(sig, lambda *_: loop.call_soon_threadsafe(stop.set))
        await serve(settings, stop)

    anyio.run(run, backend_options={"loop_factory": event_loop})
