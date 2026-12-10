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


FAKE_TOKEN = "cf-token-never-printed-0123456789abcdefghij"


def test_invalid_settings_never_print_a_secret_value(monkeypatch, tmp_path, capsys):
    # Mn2: pydantic's message quoted the whole environment (secrets included) and went to stderr raw.
    secret_file = tmp_path / "cf_api_token"
    secret_file.write_text("from-file-0123456789", encoding="utf-8")
    monkeypatch.setenv("SHERLOG_CF_API_TOKEN", FAKE_TOKEN)
    monkeypatch.setenv("SHERLOG_CF_API_TOKEN_FILE", str(secret_file))
    monkeypatch.setattr(cli, "configure_logging", lambda: None)
    monkeypatch.chdir(tmp_path)
    with pytest.raises(SystemExit) as exit_info:
        cli.main(["worker"])
    assert exit_info.value.code == 2
    err = capsys.readouterr().err
    assert "set cf_api_token or cf_api_token_file, not both" in err
    assert FAKE_TOKEN[-12:] not in err and "from-file" not in err


def test_load_settings_errors_name_fields_not_values(monkeypatch, tmp_path):
    from sherlog.config import SettingsError, load_settings

    monkeypatch.chdir(tmp_path)
    with pytest.raises(SettingsError) as raised:
        load_settings(max_tool_calls=-1, alertmanager_token=FAKE_TOKEN, reasoning_effort=FAKE_TOKEN)
    message = str(raised.value)
    assert "max_tool_calls" in message and "reasoning_effort" in message
    assert FAKE_TOKEN[-12:] not in message
    assert raised.value.__cause__ is None and raised.value.__suppress_context__
