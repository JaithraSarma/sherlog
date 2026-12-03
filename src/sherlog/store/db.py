"""Postgres access: one async connection pool per process, and the plain-SQL migration runner."""

import asyncio
import selectors
import sys
from importlib.resources import files
from typing import Any

from psycopg import AsyncConnection
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from sherlog.config import Settings

Pool = AsyncConnectionPool[AsyncConnection[dict[str, Any]]]

# Any constant works; it only has to be the same for every process that runs migrations.
_MIGRATION_LOCK = 0x5E4E106


def event_loop() -> asyncio.AbstractEventLoop:
    """The event loop every entrypoint runs on. psycopg's async mode cannot use Windows' default
    ProactorEventLoop, so the Windows dev box gets a selector loop; Linux keeps asyncio's default."""
    if sys.platform == "win32":
        return asyncio.SelectorEventLoop(selectors.SelectSelector())
    return asyncio.new_event_loop()


def database_url(settings: Settings) -> str:
    """The configured DSN; a missing one is an operator error, reported by name."""
    if settings.database_url is None:
        raise ValueError("SHERLOG_DATABASE_URL (or SHERLOG_DATABASE_URL_FILE) is not set")
    return settings.database_url.get_secret_value()


async def open_pool(dsn: str, *, min_size: int = 1, max_size: int = 4, options: str | None = None) -> Pool:
    """An open pool of autocommit connections returning rows as dicts.

    `prepare_threshold=None` disables server-side prepared statements, which a transaction-mode pooler
    (Supabase's) cannot keep across the backends it multiplexes. Autocommit makes every multi-statement unit
    an explicit `conn.transaction()`, so no transaction is ever left open by accident. `options` is passed to
    the server as startup options (tests use it to set a per-test `search_path`).
    """
    kwargs: dict[str, Any] = {"prepare_threshold": None, "autocommit": True, "row_factory": dict_row}
    if options is not None:
        kwargs["options"] = options
    pool: Pool = AsyncConnectionPool(
        dsn, min_size=min_size, max_size=max_size, kwargs=kwargs, open=False, connection_class=AsyncConnection
    )
    await pool.open(wait=True, timeout=30)
    return pool


def migration_files() -> list[tuple[str, str]]:
    """(version, sql) for every bundled migration, in the order they apply."""
    directory = files("sherlog.store") / "migrations"
    found = sorted(entry.name for entry in directory.iterdir() if entry.name.endswith(".sql"))
    return [(name.removesuffix(".sql"), (directory / name).read_text(encoding="utf-8")) for name in found]


async def migrate(pool: Pool) -> list[str]:
    """Apply pending migrations in order, all in one transaction; returns the versions applied.

    An advisory lock serialises concurrent runs (two pods starting at once), and the transaction means a
    failed migration leaves the schema exactly as it was.
    """
    applied_now: list[str] = []
    async with pool.connection() as conn, conn.transaction():
        await conn.execute("SELECT pg_advisory_xact_lock(%s)", (_MIGRATION_LOCK,))
        await conn.execute(
            "CREATE TABLE IF NOT EXISTS schema_migrations ("
            " version text PRIMARY KEY, applied_at timestamptz NOT NULL DEFAULT now())"
        )
        cur = await conn.execute("SELECT version FROM schema_migrations")
        done = {row["version"] for row in await cur.fetchall()}
        for version, sql in migration_files():
            if version in done:
                continue
            await conn.execute(sql)  # type: ignore[arg-type]  # bundled file, not user input
            await conn.execute("INSERT INTO schema_migrations (version) VALUES (%s)", (version,))
            applied_now.append(version)
    return applied_now
