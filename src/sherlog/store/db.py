"""Postgres access: one async connection pool per process, and the plain-SQL migration runner."""

import asyncio
import re
import selectors
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from importlib.resources import files
from typing import Any

import psycopg
from psycopg import AsyncConnection
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from sherlog.config import Settings
from sherlog.context.redact import redact
from sherlog.errors import DatabaseUnavailable

Pool = AsyncConnectionPool[AsyncConnection[dict[str, Any]]]

# Any constant works; it only has to be the same for every process that runs migrations.
_MIGRATION_LOCK = 0x5E4E106
# Postgres refuses NUL in text and `\u0000` in jsonb, and UTF-8 cannot encode a lone surrogate (JSON may
# escape one). The other C0 controls and DEL are stored fine but are never text anyone wrote on purpose.
# Tab, newline and carriage return stay.
_NOT_TEXT = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\ud800-\udfff]")


def pg_safe[T](value: T) -> T:
    """`value` with every string in it (dict keys too) stripped of what Postgres cannot store as text, then
    redacted.

    Applied at every write of free text or JSON: one attacker- or model-written NUL must not turn an alert
    or an investigation's result into a write that fails the same way on every retry. Redaction runs after
    the strip because a control character inside a credential hides it from the patterns, and stripping it
    would rebuild the credential.
    """
    return redact(_strip(value))  # type: ignore[no-any-return]


def _strip[T](value: T) -> T:
    if isinstance(value, str):
        return _NOT_TEXT.sub("", value)  # type: ignore[return-value]  # str in, str out
    if isinstance(value, dict):
        return {_strip(k): _strip(v) for k, v in value.items()}  # type: ignore[return-value]
    if isinstance(value, list | tuple):
        return type(value)(_strip(v) for v in value)  # type: ignore[return-value]
    return value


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


async def open_pool(
    dsn: str, *, min_size: int = 1, max_size: int = 4, options: str | None = None, wait: bool = True
) -> Pool:
    """An open pool of autocommit connections returning rows as dicts.

    `prepare_threshold=None` disables server-side prepared statements, which a transaction-mode pooler
    (Supabase's) cannot keep across the backends it multiplexes. Autocommit makes every multi-statement unit
    an explicit `conn.transaction()`, so no transaction is ever left open by accident. `options` is passed to
    the server as startup options (tests use it to set a per-test `search_path`). With `wait` false the pool
    opens at once and connects in the background, retrying with backoff (and again on demand), so a process
    can start while the database is down; until it connects, `connection()` raises `DatabaseUnavailable`.
    """
    kwargs: dict[str, Any] = {"prepare_threshold": None, "autocommit": True, "row_factory": dict_row}
    if options is not None:
        kwargs["options"] = options
    pool: Pool = AsyncConnectionPool(
        dsn, min_size=min_size, max_size=max_size, kwargs=kwargs, open=False, connection_class=AsyncConnection
    )
    await pool.open(wait=wait, timeout=30)
    return pool


@asynccontextmanager
async def connection(
    pool: Pool, wait_s: float | None = None
) -> AsyncIterator[AsyncConnection[dict[str, Any]]]:
    """A pooled connection. Losing the database (no connection within `wait_s`, a closed pool, a dropped
    connection mid-query) raises `DatabaseUnavailable`, which callers treat as transient; every other
    database error (constraint violations, bad SQL) propagates as it is, because retrying cannot fix it."""
    try:
        async with pool.connection(timeout=wait_s) as conn:
            yield conn
    except (psycopg.OperationalError, psycopg.InterfaceError) as e:
        raise DatabaseUnavailable(f"database unavailable: {type(e).__name__}: {redact(str(e))}") from None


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
    async with connection(pool) as conn, conn.transaction():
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
