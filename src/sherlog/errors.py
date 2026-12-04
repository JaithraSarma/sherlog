class FrameworkError(Exception):
    """Infrastructure or provider failure, or an LLM cassette miss/drift; excluded from capability scoring.

    A tool-cassette miss is not one: it replays as an `is_error` result (data absent), counted by the
    cassette.
    """


class DatabaseUnavailable(FrameworkError):
    """Postgres could not be reached or dropped the connection: transient, so the worker backs off and retries
    instead of crashing."""


class ToolError(Exception):
    """Expected tool failure; the gateway turns it into an `is_error` result the model can see."""


class LLMUnavailable(FrameworkError):
    """No provider could serve the call: 429s past the retry limit, timeouts, 5xx, bad credentials, or no
    healthy provider at investigation start."""


class CassetteMiss(FrameworkError):
    """A replayed run asked for an LLM turn the cassette does not hold: re-record required."""


class CassetteDrift(FrameworkError):
    """A replayed LLM turn's prompt differs from the recorded one: the prompt changed, re-record required."""


class CassetteProviderMismatch(FrameworkError):
    """A replayed LLM turn was recorded with another provider or model than the run is pinned to: results
    would mix providers (constraint 9), so re-record or pin the recorded one."""


class MixedProviderRun(FrameworkError):
    """An LLM reply came from another provider or model than the investigation is pinned to: its result would
    mix providers (constraint 9), so the run is void rather than scored."""


class PromptTooLarge(Exception):
    """An assembled prompt exceeds `prompt_token_limit`. Sherlog builds every prompt, so this is a bug in the
    caller's context budgeting, not a provider failure; it is raised before anything is sent."""


class BudgetExceeded(Exception):
    """A per-investigation limit is spent. The investigation ends with what it has; this is its own outcome
    and is scored, unlike a `FrameworkError`."""

    def __init__(self, limit: str) -> None:
        super().__init__(f"investigation budget exceeded: {limit}")
        self.limit = limit
