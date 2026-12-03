"""The worker: claim a job, investigate it under a heartbeated lease, store the outcome, post it to Slack.

`run_investigation` is the seam: for now it is the first sweep plus the rules baseline; the LLM investigator
replaces it later without the loop changing. Nothing here holds a database transaction while investigating:
claim, heartbeat, checkpoint and completion are each one short statement.
"""

import asyncio
import logging
import os
import signal
import socket
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

import anyio
import httpx
from opentelemetry import context as otel_context
from prometheus_client import start_http_server

from sherlog.baseline import diagnose
from sherlog.config import Settings
from sherlog.errors import FrameworkError
from sherlog.integrations.alertmanager import Alert
from sherlog.integrations.slack import SlackClient, SlackError, format_verdict, summary_text
from sherlog.observability import (
    INVESTIGATION_DURATION,
    INVESTIGATIONS,
    InstrumentedRecorder,
    configure_logging,
    configure_tracing,
    investigation_context,
    tracer,
)
from sherlog.store.db import database_url, event_loop, open_pool
from sherlog.store.investigations import get_investigation
from sherlog.store.queue import DEFAULT_LEASE_S, Completion, Job, Queue
from sherlog.store.recorder_pg import PgRecorder
from sherlog.sweep import first_sweep
from sherlog.tools.gateway import ToolGateway
from sherlog.tools.kube import Kube
from sherlog.tools.registry import ToolContext, build_registry
from sherlog.verdict import FindingsLedger, Verdict

log = logging.getLogger(__name__)

IDLE_S = 2.0
# Below Kubernetes' default 30 s termination grace, so a job that cannot finish is abandoned (its lease then
# expires and another worker resumes it) before the pod is killed mid-write.
SHUTDOWN_GRACE_S = 25.0


@dataclass(frozen=True)
class RunContext:
    job: Job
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
GatewayFactory = Callable[[Job], ToolGateway]


async def baseline_investigation(ctx: RunContext) -> Outcome:
    """The first sweep and the rules baseline over the job's first alert."""
    alert = Alert.model_validate(ctx.job.alerts[0])
    ledger = FindingsLedger()
    with tracer.start_as_current_span("sweep"):
        results = await first_sweep(ctx.gateway, alert)
    if not results:
        # No namespace label: nothing to sweep, so nothing for the rules to read.
        return Outcome(verdict=None, ledger=ledger, stopped_by="no_namespace", tool_calls=0)
    with tracer.start_as_current_span("diagnose"):
        verdict = diagnose(results, ledger)
    return Outcome(verdict=verdict, ledger=ledger, stopped_by="baseline", tool_calls=len(results))


class Worker:
    def __init__(
        self,
        queue: Queue,
        run: RunInvestigation,
        make_gateway: GatewayFactory,
        *,
        worker_id: str,
        slack: SlackClient | None = None,
        ui_base_url: str | None = None,
        lease_s: int = DEFAULT_LEASE_S,
        idle_s: float = IDLE_S,
        max_wall_clock_s: float = 900,
        shutdown_grace_s: float = SHUTDOWN_GRACE_S,
    ) -> None:
        self.queue = queue
        self.run = run
        self.make_gateway = make_gateway
        self.worker_id = worker_id
        self.slack = slack
        self.ui_base_url = ui_base_url
        self.lease_s = lease_s
        self.idle_s = idle_s
        self.max_wall_clock_s = max_wall_clock_s
        self.shutdown_grace_s = shutdown_grace_s

    async def run_forever(self, stop: anyio.Event) -> None:
        """Claim and run jobs until `stop` is set. A job in flight then gets `shutdown_grace_s` to finish;
        past that it is abandoned with its lease left to expire."""
        async with anyio.create_task_group() as tg:

            async def abandon_after_grace() -> None:
                await stop.wait()
                await anyio.sleep(self.shutdown_grace_s)
                log.warning("shutdown grace elapsed; abandoning the job in flight to its lease")
                tg.cancel_scope.cancel()

            tg.start_soon(abandon_after_grace)
            while not stop.is_set():
                if not await self.run_once():
                    with anyio.move_on_after(self.idle_s):
                        await stop.wait()
            tg.cancel_scope.cancel()

    async def run_once(self) -> bool:
        """Claim one job and see it through; False when there was nothing to claim."""
        job = await self.queue.claim(self.worker_id, self.lease_s)
        if job is None:
            return False
        started = time.monotonic()
        attributes = {"sherlog.investigation_id": str(job.id), "sherlog.attempt": job.attempts}
        # A fresh context makes each investigation its own trace rather than a child of the worker loop.
        root = otel_context.Context()
        with (
            investigation_context(str(job.id)),
            tracer.start_as_current_span("investigation", context=root, attributes=attributes),
        ):
            outcome = await self._attempt(job)
            INVESTIGATIONS.labels(outcome=outcome).inc()
            INVESTIGATION_DURATION.observe(time.monotonic() - started)
            log.info("investigation attempt %d ended: %s", job.attempts, outcome)
        return True

    async def _attempt(self, job: Job) -> str:
        result, error, lease_lost = await self._run_leased(job)
        if lease_lost:
            log.warning("lease lost; another worker owns the job now")
            return "lease_lost"
        if error is not None:
            state = await self.queue.fail(job.id, job.lease_id, f"{type(error).__name__}: {error}")
            if not isinstance(error, FrameworkError):
                # A bug, not an infrastructure failure: recorded against the job's attempts, then raised.
                raise error
            log.warning("attempt failed (%s): %s", state or "lease lost", error)
            return "lease_lost" if state is None else ("dead" if state == "dead" else "retry")
        assert result is not None  # noqa: S101  # _run_leased returns a result, an error or a lost lease
        completed = await self.queue.complete(
            job.id,
            job.lease_id,
            Completion(
                verdict=None if result.verdict is None else result.verdict.model_dump(mode="json"),
                ledger=result.ledger.to_dict(),
                stopped_by=result.stopped_by,
                provider=result.provider,
                tokens=result.tokens,
                tool_calls=result.tool_calls,
            ),
        )
        if not completed:
            log.warning("lease lost before completion; result discarded")
            return "lease_lost"
        await self._post(job)
        return "done"

    async def _run_leased(self, job: Job) -> tuple[Outcome | None, Exception | None, bool]:
        """Run the investigation while a sibling task renews the lease every lease_s/3. A failed renewal
        cancels the run at once: someone else owns the job, and anything this run wrote would be stale."""
        result: Outcome | None = None
        error: Exception | None = None
        lease_lost = False
        gateway = self.make_gateway(job)

        async with anyio.create_task_group() as tg:

            async def keep_lease() -> None:
                nonlocal lease_lost
                while True:
                    await anyio.sleep(self.lease_s / 3)
                    if not await self.queue.heartbeat(job.id, job.lease_id, self.lease_s):
                        lease_lost = True
                        tg.cancel_scope.cancel()
                        return

            async def save_checkpoint(data: dict[str, Any]) -> bool:
                return await self.queue.checkpoint(job.id, job.lease_id, data)

            tg.start_soon(keep_lease)
            ctx = RunContext(job=job, gateway=gateway, save_checkpoint=save_checkpoint)
            with anyio.move_on_after(self.max_wall_clock_s) as wall_clock:
                try:
                    result = await self.run(ctx)
                except Exception as e:
                    # Returned for the caller to fail the job with; raised here, the task group would wrap it.
                    error = e
            if wall_clock.cancelled_caught:
                error = FrameworkError(f"investigation exceeded the {self.max_wall_clock_s:g} s wall clock")
            tg.cancel_scope.cancel()
        return result, error, lease_lost

    async def _post(self, job: Job) -> None:
        if self.slack is None:
            return
        investigation = await get_investigation(self.queue.pool, job.id)
        assert investigation is not None  # noqa: S101  # just completed under our lease; only retention deletes
        try:
            ts = await self.slack.post(
                format_verdict(investigation, self.ui_base_url), summary_text(investigation)
            )
        except SlackError as e:
            log.warning("could not post the verdict to Slack: %s", e)
            await self.queue.record_slack(job.id, ts=None, error=str(e))
            return
        await self.queue.record_slack(job.id, ts=ts, error=None)


def live_gateway_factory(settings: Settings, recorder: InstrumentedRecorder, kube: Kube) -> GatewayFactory:
    """Gateways over every registered tool against the live cluster, one per attempt."""
    tools = build_registry(settings)
    ctx = ToolContext(settings=settings, kube=kube)

    def make(job: Job) -> ToolGateway:
        return ToolGateway(tools, list(tools), recorder, str(job.id), attempt=job.attempts, ctx=ctx)

    return make


async def serve(settings: Settings, stop: anyio.Event) -> None:
    """Run `worker_concurrency` workers against the configured database and cluster until `stop` is set."""
    pool = await open_pool(database_url(settings))
    try:
        async with httpx.AsyncClient(timeout=10) as http:
            tools = build_registry(settings)
            recorder = InstrumentedRecorder(PgRecorder(pool), known_tools=tools)
            make_gateway = live_gateway_factory(settings, recorder, Kube.from_environment(settings))
            queue = Queue(pool, coalesce_window_s=settings.coalesce_window_s)
            slack = SlackClient.from_settings(settings, http)
            host = f"{socket.gethostname()}-{os.getpid()}"
            async with anyio.create_task_group() as tg:
                for i in range(settings.worker_concurrency):
                    worker = Worker(
                        queue,
                        baseline_investigation,
                        make_gateway,
                        worker_id=f"{host}-{i}",
                        slack=slack,
                        ui_base_url=settings.ui_base_url,
                        max_wall_clock_s=settings.max_wall_clock_s,
                    )
                    tg.start_soon(worker.run_forever, stop)
    finally:
        await pool.close()


def main(settings: Settings) -> None:
    """`sherlog worker`: JSON logs, optional tracing, metrics on `worker_metrics_port`; SIGTERM or SIGINT
    stops claiming."""
    configure_logging()
    configure_tracing(os.environ, "sherlog-worker")
    if settings.worker_metrics_port:
        start_http_server(settings.worker_metrics_port)

    async def run() -> None:
        stop = anyio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            # signal.signal rather than loop.add_signal_handler, which Windows' selector loop lacks.
            signal.signal(sig, lambda *_: loop.call_soon_threadsafe(stop.set))
        await serve(settings, stop)

    anyio.run(run, backend_options={"loop_factory": event_loop})
