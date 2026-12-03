class FrameworkError(Exception):
    """Infrastructure or provider failure, or an LLM cassette miss/drift; excluded from capability scoring.

    A tool-cassette miss is not one: it replays as an `is_error` result (data absent), counted by the
    cassette.
    """


class ToolError(Exception):
    """Expected tool failure; the gateway turns it into an `is_error` result the model can see."""
