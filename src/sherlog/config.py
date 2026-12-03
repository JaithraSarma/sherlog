"""Runtime settings, read from `SHERLOG_*` environment variables (and `.env` for local dev).

Every secret `x` also has an `x_file` setting naming a file to read it from, because in k8s
Secrets are mounted as files and env vars leak into `kubectl describe` and crash dumps.
"""

import os
from pathlib import Path
from typing import Literal, Self

from pydantic import BaseModel, Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

SECRET_FIELDS = (
    "database_url",
    "alertmanager_token",
    "slack_signing_secret",
    "slack_bot_token",
    "api_read_token",
    "github_token",
    "cf_api_token",
)


def read_secret_file(path: Path) -> SecretStr:
    # Strip because mounted Secrets and `echo > file` usually end in a newline.
    value = path.read_text(encoding="utf-8").strip()
    if not value:
        raise ValueError(f"secret file {path} is empty")
    return SecretStr(value)


class ProviderConfig(BaseModel):
    """One OpenAI-compatible endpoint. Model IDs live here, never in code."""

    name: str
    base_url: str
    api_key_file: Path | None = None
    reasoning_model: str
    triage_model: str

    def api_key(self) -> SecretStr | None:
        """The key from `api_key_file`, else `SHERLOG_<NAME>_API_KEY`, else None (e.g. local Ollama).

        The env var fallback lets operators add a key without restating the whole provider JSON. It is read
        from the process environment, not `.env`; locally use `uv run --env-file .env ...`.
        """
        if self.api_key_file is not None:
            return read_secret_file(self.api_key_file)
        value = os.environ.get(f"SHERLOG_{self.name.upper()}_API_KEY")
        return SecretStr(value) if value else None


class ModelLimits(BaseModel):
    """Provider quotas for one model (Groq free tier quotas are per model, per org)."""

    rpm: int = Field(default=30, gt=0)
    tpm: int = Field(default=8000, gt=0)
    tpd: int = Field(default=200000, gt=0)


# No limiter should ever block a local model; these only keep the arithmetic finite.
_UNTHROTTLED = ModelLimits(rpm=100_000, tpm=100_000_000, tpd=10_000_000_000)
# OpenRouter `:free` models allow 20 RPM and 50 requests/day with no published token caps. ModelLimits has
# no daily request cap, so the 50 RPD is documented in docs/models.md and is not enforced in code.
_OPENROUTER_FREE = ModelLimits(rpm=20, tpm=_UNTHROTTLED.tpm, tpd=_UNTHROTTLED.tpd)
_GROQ_FREE = ModelLimits(rpm=30, tpm=8000, tpd=200000)

# Consulted after the operator's `model_limits` overrides and before `default_model_limits`.
BUILTIN_MODEL_LIMITS: dict[str, ModelLimits] = {
    "openai/gpt-oss-120b": _GROQ_FREE,
    "openai/gpt-oss-20b": _GROQ_FREE,
    "openai/gpt-oss-120b:free": _OPENROUTER_FREE,
    "openai/gpt-oss-20b:free": _OPENROUTER_FREE,
    "gpt-oss:20b": _UNTHROTTLED,
}

DEFAULT_PROVIDERS = [
    ProviderConfig(
        name="groq",
        base_url="https://api.groq.com/openai/v1",
        reasoning_model="openai/gpt-oss-120b",
        triage_model="openai/gpt-oss-20b",
    ),
    ProviderConfig(
        name="openrouter",
        base_url="https://openrouter.ai/api/v1",
        reasoning_model="openai/gpt-oss-120b:free",
        triage_model="openai/gpt-oss-20b:free",
    ),
    ProviderConfig(
        name="ollama",
        base_url="http://localhost:11434/v1",
        reasoning_model="gpt-oss:20b",
        triage_model="gpt-oss:20b",
    ),
]


class Settings(BaseSettings):
    # env_ignore_empty: a `.env` copied from `.env.example` has blank values that mean "use the default".
    model_config = SettingsConfigDict(
        env_prefix="SHERLOG_", env_file=".env", env_ignore_empty=True, extra="ignore"
    )

    database_url: SecretStr | None = None
    database_url_file: Path | None = None

    # LLM: providers are tried in order at investigation start, then pinned for the whole run.
    llm_providers: list[ProviderConfig] = Field(default=DEFAULT_PROVIDERS, min_length=1)
    reasoning_effort: Literal["low", "medium", "high"] = "low"
    max_completion_tokens: int = Field(default=1200, gt=0)
    prompt_token_limit: int = Field(default=4500, gt=0)
    seed: int = 7
    default_model_limits: ModelLimits = ModelLimits()
    model_limits: dict[str, ModelLimits] = {}

    # Per-investigation budgets.
    max_tool_calls: int = Field(default=15, gt=0)
    max_llm_calls: int = Field(default=12, gt=0)
    max_tokens_per_investigation: int = Field(default=25000, gt=0)
    max_wall_clock_s: int = Field(default=900, gt=0)
    # Daily breaker trips at this fraction of a model's TPD (rolling 24 h).
    breaker_ratio: float = Field(default=0.8, gt=0, le=1)

    alertmanager_token: SecretStr | None = None
    alertmanager_token_file: Path | None = None

    slack_signing_secret: SecretStr | None = None
    slack_signing_secret_file: Path | None = None
    slack_bot_token: SecretStr | None = None
    slack_bot_token_file: Path | None = None
    # Fixed by the operator; the model never chooses where messages go.
    slack_channel: str | None = None

    ui_base_url: str | None = None
    api_read_token: SecretStr | None = None
    api_read_token_file: Path | None = None
    cors_origins: list[str] = []

    prometheus_url: str | None = None
    loki_url: str | None = None

    github_token: SecretStr | None = None
    github_token_file: Path | None = None
    github_repos: list[str] = []

    memory_enabled: bool = False
    cf_account_id: str | None = None
    cf_api_token: SecretStr | None = None
    cf_api_token_file: Path | None = None

    coalesce_window_s: int = Field(default=600, gt=0)
    retention_days: int = Field(default=14, gt=0)
    # Keep at 1: every worker shares the same per-model TPM, so more workers only queue on the limiter.
    worker_concurrency: int = Field(default=1, ge=1)

    @model_validator(mode="after")
    def _load_secret_files(self) -> Self:
        for name in SECRET_FIELDS:
            path = getattr(self, f"{name}_file")
            if path is None:
                continue
            if getattr(self, name) is not None:
                raise ValueError(f"set {name} or {name}_file, not both")
            setattr(self, name, read_secret_file(path))
        return self

    def limits_for(self, model: str) -> ModelLimits:
        if model in self.model_limits:
            return self.model_limits[model]
        return BUILTIN_MODEL_LIMITS.get(model, self.default_model_limits)
