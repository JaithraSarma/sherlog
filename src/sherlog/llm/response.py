"""What one LLM call returns, shared by the live client and the cassettes that replay it."""

from typing import Literal

from pydantic import BaseModel

# Which model of the pinned provider serves a call: the reasoning model drives the investigation, the triage
# model only labels quarantined log templates.
Role = Literal["reasoning", "triage"]


class ToolCall(BaseModel):
    id: str
    name: str
    # Kept as the raw JSON string the model produced; the tool gateway validates it, so a malformed call
    # becomes an error result the model can see rather than an exception here.
    arguments: str


class LLMResponse(BaseModel):
    content: str | None
    tool_calls: list[ToolCall]
    model: str
    provider: str
    prompt_tokens: int
    completion_tokens: int
    # Of `prompt_tokens`, those the provider served from its prompt cache (Groq bills them apart).
    cached_tokens: int = 0
    # "length" means the reply hit the completion cap and is cut off; callers parsing it must not trust it.
    # "tool_use_failed" means the provider refused the model's tool call (see `error`) and nothing came back.
    finish_reason: str | None = None
    # Why the provider refused the reply, for the model to correct; redacted, whitelisted and capped.
    error: str | None = None
