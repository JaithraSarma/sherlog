import os
import uuid

import pytest
from hypothesis import settings

# CI runs must be reproducible and must not depend on a local example database: derandomize fixes the
# examples, and no deadline avoids flaky timeouts on slow shared runners.
settings.register_profile("ci", derandomize=True, database=None, deadline=None)
if os.environ.get("CI"):
    settings.load_profile("ci")

PG_URL_ENV = "SHERLOG_TEST_DATABASE_URL"


def pytest_asyncio_loop_factories(config, item):
    # The loop the entrypoints use, so tests exercise psycopg on the same loop type (a selector loop on
    # Windows, where psycopg cannot run on the default proactor loop).
    from sherlog.store.db import event_loop

    return {"asyncio": event_loop}


@pytest.fixture
def pg_url() -> str:
    url = os.environ.get(PG_URL_ENV)
    if not url:
        pytest.skip(f"{PG_URL_ENV} is not set; Postgres tests need a pgvector/pgvector:pg16 database")
    return url


@pytest.fixture
async def pg_pool(pg_url):
    """A migrated pool on a schema of its own, dropped afterwards, so every test starts from empty tables."""
    from sherlog.store.db import migrate, open_pool

    schema = f"t_{uuid.uuid4().hex[:16]}"
    admin = await open_pool(pg_url, min_size=1, max_size=1)
    try:
        await admin.wait()
        async with admin.connection() as conn:
            await conn.execute(f"CREATE SCHEMA {schema}")
            # Once per database, in `public`: created from a test schema, the extension would be dropped with
            # it, and one left behind by an interrupted run would hide the `vector` type from every later one.
            await conn.execute("CREATE EXTENSION IF NOT EXISTS vector SCHEMA public")
        # `public` second, only so the `vector` type resolves; every table is created in the test's schema.
        pool = await open_pool(pg_url, min_size=1, max_size=8, options=f"-c search_path={schema},public")
        try:
            await migrate(pool)
            yield pool
        finally:
            await pool.close()
            async with admin.connection() as conn:
                await conn.execute(f"DROP SCHEMA {schema} CASCADE")
    finally:
        await admin.close()
