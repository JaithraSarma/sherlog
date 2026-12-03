"""Slack output: the verdict message (Block Kit) and posting it with `chat.postMessage`.

Every string that came from an alert or a model goes through `safe_for_slack`, so a hostile annotation or a
steered verdict cannot post links, images or mentions. The channel is operator config, never chosen by a
model. Posting failures are raised as `SlackError` for the caller to record; nothing retries in a loop.
"""

from collections.abc import Sequence
from typing import Any, Self
from urllib.parse import urlsplit

import httpx
from pydantic import SecretStr

from sherlog.config import Settings
from sherlog.context.sanitize import safe_for_slack, untrusted_field
from sherlog.integrations.alertmanager import Alert, workload_of
from sherlog.store.investigations import Investigation

POST_MESSAGE_URL = "https://slack.com/api/chat.postMessage"
FEEDBACK_CORRECT = "verdict_correct"
FEEDBACK_WRONG = "verdict_wrong"
# Verdict fields are capped at 500 by the schema, alert labels at whatever Alertmanager sends; Slack rejects
# sections over 3,000 characters, and escaping can triple a string.
_FIELD_MAX = 600
_ERROR_MAX = 160


class SlackError(Exception):
    """chat.postMessage did not post (API error, HTTP error or no response). The message is safe to store."""


def _hosts(ui_base_url: str | None) -> set[str]:
    host = urlsplit(ui_base_url).hostname if ui_base_url else None
    return {host} if host else set()


def _safe(text: object, hosts: set[str]) -> str:
    return safe_for_slack(str(text)[:_FIELD_MAX], hosts)


def _alert_line(investigation: Investigation) -> str:
    """`alertname in namespace/workload`, from the first alert, with a count of coalesced ones. Unescaped."""
    if not investigation.alerts:
        return "no alert"
    alert = Alert.model_validate(investigation.alerts[0])
    name = alert.labels.get("alertname", "alert")
    where = alert.labels.get("namespace", "-")
    workload = workload_of(alert)
    line = f"{name} in {where}/{workload}" if workload else f"{name} in {where}"
    more = len(investigation.alerts) - 1
    return line + (f" (+{more} more alert{'s' if more > 1 else ''})" if more else "")


def _section(text: str) -> dict[str, Any]:
    return {"type": "section", "text": {"type": "mrkdwn", "text": text}}


def format_verdict(investigation: Investigation, ui_base_url: str | None) -> list[dict[str, Any]]:
    """Block Kit blocks for a finished investigation: verdict, alert, culprit, recommendation, falsifier, a
    link to the UI when `ui_base_url` is set, and the two feedback buttons."""
    hosts = _hosts(ui_base_url)
    alert_line = _safe(_alert_line(investigation), hosts)
    verdict = investigation.verdict
    if verdict is None:
        stopped = _safe(investigation.stopped_by or "unknown", hosts)
        blocks = [_section(f"*Sherlog: no verdict* ({stopped})\n{alert_line}")]
    else:
        confidence = round(float(verdict["confidence"]) * 100)
        blocks = [
            _section(
                f"*Sherlog verdict: {_safe(verdict['primary_category'], hosts)}* (confidence {confidence}%)\n"
                f"{alert_line}"
            ),
            _section(_safe(verdict["summary"], hosts)),
        ]
        details = []
        if verdict.get("culprit"):
            details.append(f"*Likely culprit:* {_safe(verdict['culprit'], hosts)}")
        details.append(f"*Recommendation:* {_safe(verdict['recommendation'], hosts)}")
        details.append(f"*Wrong if:* {_safe(verdict['falsifier'], hosts)}")
        blocks.append(_section("\n".join(details)))
    if ui_base_url:
        # Built from operator config and a UUID, so it is the one link the message may carry.
        url = f"{ui_base_url.rstrip('/')}/i/{investigation.id}"
        blocks.append(_section(f"<{url}|Open in Sherlog>"))
    if verdict is not None:
        blocks.append(
            {
                "type": "actions",
                "elements": [
                    _button("Correct", FEEDBACK_CORRECT, investigation),
                    _button("Wrong", FEEDBACK_WRONG, investigation),
                ],
            }
        )
    return blocks


def _button(label: str, action_id: str, investigation: Investigation) -> dict[str, Any]:
    return {
        "type": "button",
        "text": {"type": "plain_text", "text": label},
        "action_id": action_id,
        "value": str(investigation.id),
    }


def summary_text(investigation: Investigation) -> str:
    """The notification text shown where blocks are not (push notifications, screen readers)."""
    verdict = investigation.verdict
    category = "no verdict" if verdict is None else verdict["primary_category"]
    return safe_for_slack(f"Sherlog: {category} for {_alert_line(investigation)}", set())


def refire_text(refires: int) -> str:
    """The thread note for an alert that fired again within the coalesce window after its verdict."""
    return f"The alert fired again after this verdict ({refires} re-fire{'s' if refires != 1 else ''})."


class SlackClient:
    """Posts to the one configured channel with the bot token."""

    def __init__(self, token: SecretStr, channel: str, http: httpx.AsyncClient) -> None:
        self._token = token
        self.channel = channel
        self._http = http

    @classmethod
    def from_settings(cls, settings: Settings, http: httpx.AsyncClient) -> Self | None:
        """A client when both the bot token and the channel are configured, else None (Slack is off)."""
        if settings.slack_bot_token is None or not settings.slack_channel:
            return None
        return cls(settings.slack_bot_token, settings.slack_channel, http)

    async def post(self, blocks: Sequence[dict[str, Any]], text: str, thread_ts: str | None = None) -> str:
        """Post a message (in `thread_ts`'s thread when given) and return its ts."""
        payload: dict[str, Any] = {
            "channel": self.channel,
            "text": text,
            # A verdict that slipped a link past the sanitiser still must not fetch or preview it.
            "unfurl_links": False,
            "unfurl_media": False,
        }
        if blocks:
            payload["blocks"] = list(blocks)
        if thread_ts is not None:
            payload["thread_ts"] = thread_ts
        headers = {"Authorization": f"Bearer {self._token.get_secret_value()}"}
        try:
            response = await self._http.post(POST_MESSAGE_URL, json=payload, headers=headers)
        except httpx.HTTPError as e:
            # The class names the failure (timeout, refused); the message can carry the request URL.
            raise SlackError(f"chat.postMessage failed: {type(e).__name__}") from None
        if response.status_code != 200:
            raise SlackError(f"chat.postMessage failed: HTTP {response.status_code}")
        body = response.json()
        if not body.get("ok"):
            error = untrusted_field(str(body.get("error", "unknown")), _ERROR_MAX)
            raise SlackError(f"chat.postMessage failed: {error}")
        return str(body["ts"])
