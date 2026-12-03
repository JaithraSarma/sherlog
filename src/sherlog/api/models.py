"""Request and response bodies of the HTTP API (the Alertmanager payload model lives with its integration)."""

import uuid

from pydantic import BaseModel, ConfigDict, Field

from sherlog.store.investigations import Investigation, InvestigationSummary, ToolStep
from sherlog.store.queue import EnqueueOutcome


class EnqueuedOut(BaseModel):
    id: uuid.UUID
    outcome: EnqueueOutcome


class WebhookResponse(BaseModel):
    """One entry per firing alert, in payload order; coalesced alerts repeat their job's id."""

    investigations: list[EnqueuedOut]


class InvestigationList(BaseModel):
    investigations: list[InvestigationSummary]


class InvestigationDetail(Investigation):
    tool_steps: list[ToolStep]


class SlackUser(BaseModel):
    model_config = ConfigDict(extra="ignore")

    # Slack user ids are uppercase alphanumerics (U..., W...).
    id: str = Field(pattern=r"^[A-Z0-9]{1,32}$")


class SlackAction(BaseModel):
    model_config = ConfigDict(extra="ignore")

    action_id: str = Field(max_length=255)
    value: str = Field(default="", max_length=2000)


class SlackInteraction(BaseModel):
    """The fields of an interaction payload Sherlog reads; Slack sends many more."""

    model_config = ConfigDict(extra="ignore")

    type: str
    user: SlackUser
    actions: list[SlackAction] = []
