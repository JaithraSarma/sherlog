import pytest

from sherlog import cli
from sherlog.config import Settings


@pytest.fixture
def calls(monkeypatch):
    seen: list[tuple] = []
    monkeypatch.setattr(cli, "_settings", lambda: "SETTINGS")
    monkeypatch.setattr(cli, "configure_logging", lambda: seen.append(("logging",)))
    monkeypatch.setattr(
        cli.api_app, "main", lambda settings, host, port: seen.append(("api", settings, host, port))
    )
    monkeypatch.setattr(cli.worker, "main", lambda settings: seen.append(("worker", settings)))
    monkeypatch.setattr(cli.mcp_server, "main", lambda settings: seen.append(("mcp", settings)))
    monkeypatch.setattr(cli, "_run_db_task", lambda settings, task: seen.append((task.__name__, settings)))
    return seen


def test_api_defaults_and_overrides(calls):
    cli.main(["api"])
    cli.main(["api", "--host", "127.0.0.1", "--port", "9000"])
    assert [c for c in calls if c != ("logging",)] == [
        ("api", "SETTINGS", "0.0.0.0", 8080),  # noqa: S104
        ("api", "SETTINGS", "127.0.0.1", 9000),
    ]


@pytest.mark.parametrize(
    ("command", "expected"),
    [("worker", "worker"), ("mcp", "mcp"), ("migrate", "_migrate"), ("maintain", "_maintain")],
)
def test_each_command_dispatches(calls, command, expected):
    cli.main([command])
    # Logging is configured first, for every command (migrate, maintain and mcp included).
    assert calls == [("logging",), (expected, "SETTINGS")]


def test_a_command_is_required(capsys):
    with pytest.raises(SystemExit) as exit_info:
        cli.main([])
    assert exit_info.value.code == 2
    assert "api,worker,migrate,maintain,mcp" in capsys.readouterr().err


@pytest.mark.pg
async def test_migrate_and_maintain_tasks_print_what_they_did(pg_pool, capsys):
    # The schema is already migrated by the fixture, so migrate has nothing to apply.
    settings = Settings(_env_file=None)
    await cli._migrate(pg_pool, settings)
    await cli._maintain(pg_pool, settings)
    out = capsys.readouterr().out.splitlines()
    assert out == [
        "migrations: none pending",
        "retention 14 days: deleted 0 tool calls, 0 llm calls, 0 investigations",
    ]
