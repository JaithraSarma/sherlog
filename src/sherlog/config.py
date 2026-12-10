"""Runtime settings, read from `SHERLOG_*` environment variables (and `.env` for local dev).

Every secret `x` also has an `x_file` setting naming a file to read it from, because in k8s
Secrets are mounted as files and env vars leak into `kubectl describe` and crash dumps.
"""

import os
from pathlib import Path
from typing import Annotated, Any, Literal, Self

from pydantic import (
    AfterValidator,
    BaseModel,
    Field,
    PrivateAttr,
    SecretStr,
    StringConstraints,
    ValidationError,
    model_validator,
)
from pydantic_settings import BaseSettings, SettingsConfigDict

SECRET_FIELDS = (
    "database_url",
    "alertmanager_token",
    "slack_signing_secret",
    "slack_bot_token",
    "user_hash_salt",
    "api_read_token",
    "github_token",
    "cf_api_token",
)


def _not_dot_segment(repo: str) -> str:
    # `.` and `..` fit the name grammar but would walk the API path.
    if repo.partition("/")[2] in (".", ".."):
        raise ValueError("a repo name cannot be . or ..")
    return repo


def read_secret_file(path: Path) -> SecretStr:
    # Strip because mounted Secrets and `echo > file` usually end in a newline.
    value = path.read_text(encoding="utf-8").strip()
    if not value:
        raise ValueError(f"secret file {path} is empty")
    return SecretStr(value)


class ProviderConfig(BaseModel):
    """One OpenAI-compatible endpoint. Model IDs live here, never in code."""

    # Becomes part of the SHERLOG_<NAME>_API_KEY env var name, so it must be settable as one.
    name: str = Field(pattern=r"^[a-z0-9_]+$")
    base_url: str
    api_key_file: Path | None = None
    reasoning_model: str
    triage_model: str
    # Data, not a branch on the provider's name: only some OpenAI-compatible endpoints accept the
    # `reasoning_effort` parameter (Groq does for gpt-oss), and others reject or ignore it.
    supports_reasoning_effort: bool = False
    # False for local endpoints (Ollama) that take no key, so a missing key there is not a reason to skip.
    requires_api_key: bool = True
    # Other names the provider may report for a model it was asked for (OpenRouter answers a `:free` request
    # as the plain model id). A reply naming anything else is another model (constraint 9).
    model_aliases: dict[str, list[str]] = {}

    def answers_as(self, requested: str, reported: str) -> bool:
        """Whether a reply reporting `reported` came from the model `requested`."""
        return reported == requested or reported in self.model_aliases.get(requested, [])

    def api_key(self) -> SecretStr | None:
        """The key from `api_key_file`, else `SHERLOG_<NAME>_API_KEY` (process env or `.env`, resolved by
        `Settings`), else None (e.g. local Ollama).

        The env var lets operators add a key without restating the whole provider JSON.
        """
        if self.api_key_file is not None:
            return read_secret_file(self.api_key_file)
        return self._env_api_key

    _env_api_key: SecretStr | None = PrivateAttr(default=None)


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
    "qwen2.5:7b": _UNTHROTTLED,
}

DEFAULT_PROVIDERS = [
    ProviderConfig(
        name="groq",
        base_url="https://api.groq.com/openai/v1",
        reasoning_model="openai/gpt-oss-120b",
        triage_model="openai/gpt-oss-20b",
        supports_reasoning_effort=True,
    ),
    ProviderConfig(
        name="openrouter",
        base_url="https://openrouter.ai/api/v1",
        reasoning_model="openai/gpt-oss-120b:free",
        triage_model="openai/gpt-oss-20b:free",
        model_aliases={
            "openai/gpt-oss-120b:free": ["openai/gpt-oss-120b"],
            "openai/gpt-oss-20b:free": ["openai/gpt-oss-20b"],
        },
    ),
    ProviderConfig(
        name="ollama",
        base_url="http://localhost:11434/v1",
        # gpt-oss:20b needs ~14 GB of RAM; a 7B model fits next to a local cluster on a 16 GB machine.
        reasoning_model="qwen2.5:7b",
        triage_model="qwen2.5:7b",
        requires_api_key=False,
    ),
]


class Settings(BaseSettings):
    # env_ignore_empty: a `.env` copied from `.env.example` has blank values that mean "use the default".
    model_config = SettingsConfigDict(
        env_prefix="SHERLOG_", env_file=".env", env_ignore_empty=True, extra="ignore"
    )

    database_url: SecretStr | None = None
    database_url_file: Path | None = None

    # False runs the worker on the rules baseline alone (no model is called); true runs the investigator.
    llm_enabled: bool = True
    # LLM: providers are tried in order at investigation start, then pinned for the whole run.
    llm_providers: list[ProviderConfig] = Field(default=DEFAULT_PROVIDERS, min_length=1)
    reasoning_effort: Literal["low", "medium", "high"] = "low"
    max_completion_tokens: int = Field(default=1200, gt=0)
    # Triage replies are a JSON list of short labels; a cap of their own keeps one from eating the TPM budget.
    triage_max_completion_tokens: int = Field(default=1000, gt=0)
    prompt_token_limit: int = Field(default=4500, gt=0)
    seed: int = 7
    # Eval runs that call a model (live or recording) sample at the temperature its maker recommends (1.0 for
    # gpt-oss), with seed + run index, so repeated runs measure the model rather than one greedy path.
    # Investigations in production stay at temperature 0.
    eval_temperature: float = Field(default=1.0, ge=0, le=2)
    # Per HTTP request to a provider; a hung provider must fail the call, not stall the investigation.
    llm_timeout_s: float = Field(default=60, gt=0)
    default_model_limits: ModelLimits = ModelLimits()
    model_limits: dict[str, ModelLimits] = {}
    # Filled from SHERLOG_<NAME>_API_KEY by `_collect_provider_api_keys`; not a setting of its own.
    provider_api_keys: dict[str, SecretStr] = Field(default={}, exclude=True)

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
    # Key for the HMAC that stands in for Slack user ids in stored feedback. Any long random string; changing
    # it only stops matching new votes to old ones.
    user_hash_salt: SecretStr | None = None
    user_hash_salt_file: Path | None = None

    ui_base_url: str | None = None
    api_read_token: SecretStr | None = None
    api_read_token_file: Path | None = None
    cors_origins: list[str] = []
    # Addresses (or CIDRs) whose X-Forwarded-For the API believes: the ingress controller's pods. Loopback
    # only by default, so without a proxy in front no client can choose the address it is rate limited as.
    forwarded_allow_ips: str = "127.0.0.1,::1"

    # Every Kubernetes API call is bounded: a hung apiserver must fail the call, not stall the investigation.
    k8s_connect_timeout_s: float = Field(default=5, gt=0)
    k8s_read_timeout_s: float = Field(default=20, gt=0)

    prometheus_url: str | None = None
    loki_url: str | None = None
    # The static Loki stream label that names a workload (Promtail's Kubernetes config sets `app`). It goes
    # into every LogQL selector, so it is held to Loki's label-name grammar.
    loki_app_label: str = Field(default="app", pattern=r"^[a-zA-Z_][a-zA-Z0-9_]*$")

    github_token: SecretStr | None = None
    github_token_file: Path | None = None
    # `owner/name`, held to GitHub's grammar because each goes into an API path.
    github_repos: list[
        Annotated[
            str,
            StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9._-]{1,100}$"),
            AfterValidator(_not_dot_segment),
        ]
    ] = []
    # File names (`deploy.yml`) of the workflows that deploy; other runs (CI, lint) are not changes.
    github_deploy_workflows: list[Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9._-]{1,100}$")]] = []

    memory_enabled: bool = False
    cf_account_id: str | None = None
    cf_api_token: SecretStr | None = None
    cf_api_token_file: Path | None = None

    coalesce_window_s: int = Field(default=600, gt=0)
    # Ready jobs older than this are closed as stale instead of investigated: by then the incident has moved
    # on and the evidence windows no longer cover its start.
    stale_after_s: int = Field(default=3600, gt=0)
    retention_days: int = Field(default=14, gt=0)
    # Keep at 1: every worker shares the same per-model TPM, so more workers only queue on the limiter.
    worker_concurrency: int = Field(default=1, ge=1)
    # The worker serves its own /metrics here (the API serves its own on its port); 0 turns it off.
    worker_metrics_port: int = Field(default=9464, ge=0, le=65535)
    # All interfaces, so Prometheus can scrape the pod; restrict with a NetworkPolicy or set 127.0.0.1.
    worker_metrics_host: str = "0.0.0.0"  # noqa: S104

    @model_validator(mode="before")
    @classmethod
    def _collect_provider_api_keys(cls, data: Any) -> Any:
        # Provider names are dynamic, so these keys cannot be declared fields. pydantic-settings passes `.env`
        # entries that match no field through to here with the prefix stripped (`groq_api_key`); process env
        # vars are not passed through, so they are read directly and, as for every other setting, win.
        if not isinstance(data, dict):
            return data
        keys = {
            name.removesuffix("_api_key"): value
            for name, value in data.items()
            if isinstance(name, str) and name.endswith("_api_key") and value
        }
        for name, value in os.environ.items():
            lowered = name.lower()
            if lowered.startswith("sherlog_") and lowered.endswith("_api_key") and value:
                keys[lowered.removeprefix("sherlog_").removesuffix("_api_key")] = value
        return {**data, "provider_api_keys": keys}

    @model_validator(mode="after")
    def _attach_provider_api_keys(self) -> Self:
        # Copies, so the module-level DEFAULT_PROVIDERS never carry one Settings' keys into another.
        self.llm_providers = [provider.model_copy() for provider in self.llm_providers]
        for provider in self.llm_providers:
            provider._env_api_key = self.provider_api_keys.get(provider.name)
        return self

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

    def completion_cap(self, role: Literal["reasoning", "triage"]) -> int:
        """`max_completion_tokens` for a call of `role`."""
        return self.max_completion_tokens if role == "reasoning" else self.triage_max_completion_tokens

    def limits_for(self, model: str) -> ModelLimits:
        if model in self.model_limits:
            return self.model_limits[model]
        return BUILTIN_MODEL_LIMITS.get(model, self.default_model_limits)


class SettingsError(ValueError):
    """The settings are invalid. The message names fields and problems only, never a value."""


def load_settings(**overrides: Any) -> Settings:
    """`Settings()` for an entrypoint. pydantic's own error message quotes the input, which for a model
    validator is the whole environment, secrets included, and an uncaught error at startup is printed raw,
    past the redacting log handler; this one names only the fields and what is wrong with them."""
    try:
        return Settings(**overrides)
    except ValidationError as e:
        problems = "; ".join(
            f"{'.'.join(str(part) for part in error['loc']) or 'settings'}: {error['msg']}"
            for error in e.errors(include_url=False, include_input=False, include_context=False)
        )
        raise SettingsError(f"invalid settings: {problems}") from None
