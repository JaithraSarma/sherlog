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
