import os
from pathlib import Path

import pytest
from pydantic import ValidationError

from sherlog.config import SECRET_FIELDS, ModelLimits, Settings, read_secret_file


def make_settings(**kwargs) -> Settings:
    # Never let a developer's local .env leak into tests.
    return Settings(_env_file=None, **kwargs)


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for name in list(os.environ):
        if name.upper().startswith("SHERLOG_"):
            monkeypatch.delenv(name)


def test_defaults():
    s = make_settings()
    assert [p.name for p in s.llm_providers] == ["groq", "openrouter", "ollama"]
    assert s.llm_providers[0].base_url == "https://api.groq.com/openai/v1"
    assert s.llm_providers[2].base_url == "http://localhost:11434/v1"
    assert s.reasoning_effort == "low"
    assert s.max_completion_tokens == 1200
    assert s.prompt_token_limit == 4500
    assert s.seed == 7
    assert (s.max_tool_calls, s.max_llm_calls) == (15, 12)
    assert s.max_tokens_per_investigation == 25000
    assert s.max_wall_clock_s == 900
    assert s.breaker_ratio == 0.8
    assert s.cors_origins == []
    assert s.github_repos == []
    assert s.memory_enabled is False
    assert s.coalesce_window_s == 600
    assert s.retention_days == 14
    assert s.worker_concurrency == 1
    assert s.database_url is None


def test_env_example_copied_verbatim_yields_defaults():
    example = Path(__file__).parent.parent / ".env.example"
    assert Settings(_env_file=example) == make_settings()


def test_every_secret_has_a_file_twin():
    for name in SECRET_FIELDS:
        assert name in Settings.model_fields
        assert f"{name}_file" in Settings.model_fields


def test_secret_read_from_file_named_in_env(tmp_path: Path, monkeypatch):
    secret = tmp_path / "token"
    secret.write_text("s3cret\n", encoding="utf-8")
    monkeypatch.setenv("SHERLOG_GITHUB_TOKEN_FILE", str(secret))

    # Mounted k8s Secrets and `echo > file` both leave a trailing newline that must not reach headers.
    assert make_settings().github_token.get_secret_value() == "s3cret"


@pytest.mark.parametrize("name", sorted(SECRET_FIELDS))
def test_each_secret_loads_from_file(tmp_path: Path, name):
    secret = tmp_path / name
    secret.write_text("value", encoding="utf-8")
    s = make_settings(**{f"{name}_file": secret})
    assert getattr(s, name).get_secret_value() == "value"


def test_secret_from_plain_env_for_local_dev(monkeypatch):
    monkeypatch.setenv("SHERLOG_DATABASE_URL", "postgresql://localhost/sherlog")
    assert make_settings().database_url.get_secret_value() == "postgresql://localhost/sherlog"


def test_secret_value_and_file_together_is_rejected(tmp_path: Path):
    secret = tmp_path / "token"
    secret.write_text("a", encoding="utf-8")
    with pytest.raises(ValidationError, match="slack_bot_token"):
        make_settings(slack_bot_token="b", slack_bot_token_file=secret)


def test_missing_secret_file_fails_loudly(tmp_path: Path):
    with pytest.raises(FileNotFoundError):
        make_settings(api_read_token_file=tmp_path / "absent")


def test_empty_secret_file_is_rejected(tmp_path: Path):
    secret = tmp_path / "token"
    secret.write_text("\n", encoding="utf-8")
    with pytest.raises(ValueError, match="empty"):
        read_secret_file(secret)


def test_secrets_do_not_leak_in_repr():
    assert "hunter2" not in repr(make_settings(alertmanager_token="hunter2"))


def test_providers_from_env_json(monkeypatch):
    monkeypatch.setenv(
        "SHERLOG_LLM_PROVIDERS",
        '[{"name": "ollama", "base_url": "http://ollama:11434/v1", '
        '"reasoning_model": "qwen2.5:7b", "triage_model": "qwen2.5:7b"}]',
    )
    s = make_settings()
    assert len(s.llm_providers) == 1
    assert s.llm_providers[0].api_key_file is None
    assert s.llm_providers[0].reasoning_model == "qwen2.5:7b"


def test_provider_api_key_read_from_file(tmp_path: Path):
    key = tmp_path / "groq"
    key.write_text("gsk_test\n", encoding="utf-8")
    s = make_settings(
        llm_providers=[
            {
                "name": "groq",
                "base_url": "https://api.groq.com/openai/v1",
                "api_key_file": key,
                "reasoning_model": "openai/gpt-oss-120b",
                "triage_model": "openai/gpt-oss-20b",
            }
        ]
    )
    assert s.llm_providers[0].api_key().get_secret_value() == "gsk_test"


def test_provider_without_key_file_has_no_key():
    assert make_settings().llm_providers[2].api_key() is None


def test_empty_provider_chain_is_rejected():
    with pytest.raises(ValidationError):
        make_settings(llm_providers=[])


def test_model_limits_default_and_override():
    s = make_settings(model_limits={"openai/gpt-oss-20b": {"rpm": 60, "tpm": 16000, "tpd": 500000}})
    assert s.limits_for("openai/gpt-oss-120b") == ModelLimits(rpm=30, tpm=8000, tpd=200000)
    assert s.limits_for("openai/gpt-oss-20b") == ModelLimits(rpm=60, tpm=16000, tpd=500000)


def test_list_settings_from_env(monkeypatch):
    monkeypatch.setenv("SHERLOG_CORS_ORIGINS", '["http://localhost:3000"]')
    monkeypatch.setenv("SHERLOG_GITHUB_REPOS", '["acme/shop"]')
    s = make_settings()
    assert s.cors_origins == ["http://localhost:3000"]
    assert s.github_repos == ["acme/shop"]


@pytest.mark.parametrize(
    "overrides",
    [{"breaker_ratio": 0}, {"breaker_ratio": 1.5}, {"worker_concurrency": 0}, {"reasoning_effort": "max"}],
)
def test_invalid_values_rejected(overrides):
    with pytest.raises(ValidationError):
        make_settings(**overrides)
