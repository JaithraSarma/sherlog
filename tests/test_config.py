import os
from pathlib import Path

import pytest
from pydantic import ValidationError

from sherlog.config import (
    BUILTIN_MODEL_LIMITS,
    DEFAULT_PROVIDERS,
    SECRET_FIELDS,
    ModelLimits,
    ProviderConfig,
    Settings,
    read_secret_file,
)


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
    assert s.loki_app_label == "app"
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
    [
        {"breaker_ratio": 0},
        {"breaker_ratio": 1.5},
        {"worker_concurrency": 0},
        {"reasoning_effort": "max"},
        # Goes into LogQL selectors: anything but a label name could change the query.
        {"loki_app_label": 'app="x",namespace'},
        {"loki_app_label": "app.kubernetes.io/name"},
    ],
)
def test_invalid_values_rejected(overrides):
    with pytest.raises(ValidationError):
        make_settings(**overrides)


BUDGET_FIELDS = [
    "max_tool_calls",
    "max_llm_calls",
    "max_tokens_per_investigation",
    "max_wall_clock_s",
    "prompt_token_limit",
    "max_completion_tokens",
    "coalesce_window_s",
    "retention_days",
]


@pytest.mark.parametrize("field", BUDGET_FIELDS)
@pytest.mark.parametrize("value", [0, -1])
def test_budget_fields_must_be_positive(field, value):
    with pytest.raises(ValidationError, match=field):
        make_settings(**{field: value})


def groq_provider(**overrides) -> ProviderConfig:
    fields = {
        "name": "groq",
        "base_url": "https://api.groq.com/openai/v1",
        "reasoning_model": "openai/gpt-oss-120b",
        "triage_model": "openai/gpt-oss-20b",
    }
    fields.update(overrides)
    return ProviderConfig(**fields)


def groq_key(settings: Settings):
    key = next(p for p in settings.llm_providers if p.name == "groq").api_key()
    return None if key is None else key.get_secret_value()


def test_provider_api_key_from_process_env(monkeypatch):
    monkeypatch.setenv("SHERLOG_GROQ_API_KEY", "gsk_from_env")
    monkeypatch.setenv("SHERLOG_OPENROUTER_API_KEY", "sk-or-from-env")
    s = make_settings()
    assert groq_key(s) == "gsk_from_env"
    assert s.llm_providers[1].api_key().get_secret_value() == "sk-or-from-env"
    assert s.llm_providers[2].api_key() is None


def test_provider_api_key_from_dotenv(tmp_path: Path):
    # An operator who fills SHERLOG_GROQ_API_KEY in .env (copied from .env.example) must get the key.
    env_file = tmp_path / ".env"
    env_file.write_text(
        "SHERLOG_GROQ_API_KEY=gsk_from_dotenv\nSHERLOG_OPENROUTER_API_KEY=\n", encoding="utf-8"
    )
    s = Settings(_env_file=env_file)
    assert groq_key(s) == "gsk_from_dotenv"
    assert s.llm_providers[1].api_key() is None


def test_process_env_key_beats_dotenv(tmp_path: Path, monkeypatch):
    env_file = tmp_path / ".env"
    env_file.write_text("SHERLOG_GROQ_API_KEY=gsk_from_dotenv\n", encoding="utf-8")
    monkeypatch.setenv("SHERLOG_GROQ_API_KEY", "gsk_from_env")
    assert groq_key(Settings(_env_file=env_file)) == "gsk_from_env"


def test_provider_api_key_file_wins_over_env_var(tmp_path: Path, monkeypatch):
    key = tmp_path / "groq"
    key.write_text("gsk_from_file\n", encoding="utf-8")
    monkeypatch.setenv("SHERLOG_GROQ_API_KEY", "gsk_from_env")
    s = make_settings(llm_providers=[groq_provider(api_key_file=key)])
    assert groq_key(s) == "gsk_from_file"


def test_provider_empty_env_var_means_no_key(monkeypatch):
    # Matches env_ignore_empty for the other settings: a blank line copied from .env.example is "unset".
    monkeypatch.setenv("SHERLOG_GROQ_API_KEY", "")
    assert groq_key(make_settings()) is None


def test_keys_do_not_leak_between_settings_instances(monkeypatch):
    monkeypatch.setenv("SHERLOG_GROQ_API_KEY", "gsk_first")
    make_settings()
    monkeypatch.delenv("SHERLOG_GROQ_API_KEY")
    assert groq_key(make_settings()) is None
    assert DEFAULT_PROVIDERS[0].api_key() is None


def test_standalone_provider_has_no_env_key(monkeypatch):
    # Only Settings resolves env/.env keys; a bare ProviderConfig is just data.
    monkeypatch.setenv("SHERLOG_GROQ_API_KEY", "gsk_from_env")
    assert groq_provider().api_key() is None


@pytest.mark.parametrize("name", ["my-provider", "Groq", "", "a b", "x.y"])
def test_provider_name_must_be_env_var_safe(name):
    with pytest.raises(ValidationError, match="name"):
        groq_provider(name=name)


def test_default_ollama_model_fits_a_16_gb_dev_box():
    ollama = make_settings().llm_providers[2]
    assert (ollama.reasoning_model, ollama.triage_model) == ("qwen2.5:7b", "qwen2.5:7b")


def test_env_example_documents_provider_keys():
    example = (Path(__file__).parent.parent / ".env.example").read_text(encoding="utf-8")
    for provider in DEFAULT_PROVIDERS:
        name = provider.name.upper()
        assert f"\nSHERLOG_{name}_API_KEY=\n" in example
        assert f"\nSHERLOG_{name}_API_KEY_FILE=\n" not in example


@pytest.mark.parametrize("model", ["openai/gpt-oss-120b", "openai/gpt-oss-20b"])
def test_groq_models_default_to_free_tier_limits(model):
    assert make_settings().limits_for(model) == ModelLimits(rpm=30, tpm=8000, tpd=200000)


@pytest.mark.parametrize("model", ["openai/gpt-oss-120b:free", "openai/gpt-oss-20b:free"])
def test_openrouter_free_models_default_to_20_rpm(model):
    assert make_settings().limits_for(model).rpm == 20


def test_ollama_model_is_effectively_unthrottled():
    limits = make_settings().limits_for("qwen2.5:7b")
    assert limits.rpm >= 1000
    assert limits.tpm >= 1_000_000


def test_every_default_provider_model_has_builtin_limits():
    for provider in DEFAULT_PROVIDERS:
        assert provider.reasoning_model in BUILTIN_MODEL_LIMITS
        assert provider.triage_model in BUILTIN_MODEL_LIMITS


def test_model_limits_override_beats_builtin():
    s = make_settings(model_limits={"qwen2.5:7b": {"rpm": 5, "tpm": 100, "tpd": 1000}})
    assert s.limits_for("qwen2.5:7b") == ModelLimits(rpm=5, tpm=100, tpd=1000)
    assert s.limits_for("openai/gpt-oss-20b:free").rpm == 20


def test_unknown_model_falls_back_to_default_limits():
    assert make_settings().limits_for("some/other-model") == ModelLimits()
