"""`sherlog <api|worker|migrate|maintain|mcp>`: the one entrypoint of the image."""

import argparse
import sys
from collections.abc import Awaitable, Callable, Sequence

import anyio
from kubernetes.config import ConfigException

from sherlog import worker
from sherlog.api import app as api_app
from sherlog.config import Settings, SettingsError, load_settings
from sherlog.maintain import memory_upkeep, run_maintenance
from sherlog.memory.embed import CloudflareEmbedder
from sherlog.observability import configure_logging
from sherlog.store.db import Pool, database_url, event_loop, migrate, open_pool
from sherlog.tools import mcp_server
from sherlog.tools.kube import Kube

DbTask = Callable[[Pool, Settings], Awaitable[None]]


def _settings() -> Settings:
    return load_settings()


async def _migrate(pool: Pool, settings: Settings) -> None:
    applied = await migrate(pool)
    print(f"migrations: {', '.join(applied) if applied else 'none pending'}")


async def _maintain(pool: Pool, settings: Settings) -> None:
    # Retention first and unconditionally: it deletes personal data on schedule and is the Supabase
    # keep-alive, so nothing in the optional memory upkeep may stand in its way.
    deleted = await run_maintenance(pool, settings.retention_days)
    print(
        f"retention {settings.retention_days} days: deleted {deleted.tool_calls} tool calls, "
        f"{deleted.llm_calls} llm calls, {deleted.investigations} investigations"
    )
    if not settings.memory_enabled:
        return
    upkeep = await memory_upkeep(
        pool, lambda: CloudflareEmbedder.from_settings(settings), lambda: _kube(settings)
    )
    # "-": the step failed, or (prune) was skipped; the log says which and why.
    shown = ["-" if n is None else str(n) for n in (upkeep.forgotten, upkeep.pruned, upkeep.remembered)]
    print("incident memory: forgot {}, pruned {}, remembered {}".format(*shown))
    if upkeep.failures:
        # Retention is done; a failed Job (kube_job_status_failed) is how the upkeep failure gets noticed.
        raise SystemExit(1)


def _kube(settings: Settings) -> Kube | None:
    """The cluster, or None (logged by the prune) when no in-cluster or kubeconfig credentials exist."""
    try:
        return Kube.from_environment(settings)
    except ConfigException:
        return None


def _run_db_task(settings: Settings, task: DbTask) -> None:
    async def run() -> None:
        pool = await open_pool(database_url(settings), max_size=1)
        try:
            await task(pool, settings)
        finally:
            await pool.close()

    anyio.run(run, backend_options={"loop_factory": event_loop})


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="sherlog", description="Read-only AI SRE agent for Kubernetes.")
    commands = parser.add_subparsers(dest="command", required=True)
    api = commands.add_parser("api", help="serve the HTTP API (webhook, Slack, read API, probes, metrics)")
    # All interfaces by default: inside a container, loopback is unreachable from the Service.
    api.add_argument("--host", default="0.0.0.0")  # noqa: S104
    api.add_argument("--port", type=int, default=8080)
    commands.add_parser("worker", help="claim and run investigations from the queue")
    commands.add_parser("migrate", help="apply pending database migrations")
    commands.add_parser("maintain", help="retention, and incident memory upkeep when enabled (run daily)")
    commands.add_parser("mcp", help="serve the read-only tools over MCP on stdio")
    return parser


def main(argv: Sequence[str] | None = None) -> None:
    args = _parser().parse_args(argv)
    # Every entrypoint logs through the redacting JSON handler, from the first record on.
    configure_logging()
    try:
        settings = _settings()
    except SettingsError as e:
        # Its message names fields only; printed plainly, it tells the operator what to fix.
        print(f"sherlog: {e}", file=sys.stderr)
        raise SystemExit(2) from None
    if args.command == "api":
        api_app.main(settings, args.host, args.port)
    elif args.command == "worker":
        worker.main(settings)
    elif args.command == "migrate":
        _run_db_task(settings, _migrate)
    elif args.command == "maintain":
        _run_db_task(settings, _maintain)
    else:
        mcp_server.main(settings)
