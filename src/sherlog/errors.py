class FrameworkError(Exception):
    """Infrastructure, provider or cassette failure; excluded from capability scoring."""


class ToolError(Exception):
    """Expected tool failure; the gateway turns it into an `is_error` result the model can see."""
