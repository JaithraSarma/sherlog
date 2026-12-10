"""`sherlog <api|worker|migrate|maintain|mcp>`: the one entrypoint of the image."""

import argparse
from collections.abc import Awaitable, Callable, Sequence

import anyio
from kubernetes.config import ConfigException

from sherlog import worker
from sherlog.api import app as api_app
from sherlog.config import Settings
from sherlog.maintain import prune_memories, run_maintenance
from sherlog.memory.embed import CloudflareEmbedder
from sherlog.memory.store import PgMemoryStore, remember_confirmed
from sherlog.observability import configure_logging
from sherlog.store.db import Pool, database_url, event_loop, migrate, open_pool
from sherlog.tools import mcp_server
from sherlog.tools.kube import Kube

DbTask = Callable[[Pool, Settings], Awaitable[None]]


def _settings() -> Settings:
    return Settings()


async def _migrate(pool: Pool, settings: Settings) -> None:
    applied = await migrate(pool)
    print(f"migrations: {', '.join(applied) if applied else 'none pending'}")


async def _maintain(pool: Pool, settings: Settings) -> None:
    # Remembered before retention runs, so a confirmed verdict's log results are still there to sign it with.
    if settings.memory_enabled:
        store = PgMemoryStore(pool, CloudflareEmbedder.from_settings(settings))
        print(f"incident memory: remembered {await remember_confirmed(pool, store)} confirmed verdicts")
        pruned = await prune_memories(pool, _kube(settings))
        print("incident memory: prune skipped" if pruned is None else f"incident memory: pruned {pruned}")
    deleted = await run_maintenance(pool, settings.retention_days)
    print(
        f"retention {settings.retention_days} days: deleted {deleted.tool_calls} tool calls, "
        f"{deleted.llm_calls} llm calls, {deleted.investigations} investigations"
    )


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
    settings = _settings()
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
