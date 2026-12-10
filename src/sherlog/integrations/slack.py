"""Slack output: the verdict (or failure) message as Block Kit, and posting with `chat.postMessage`.

Every string that came from an alert, an error or a model goes through `safe_for_slack`, so a hostile
annotation or a steered verdict cannot post links, images or mentions. Lengths are capped after escaping, so
a message stays within Slack's limits however much escaping expands it. The channel is operator config, never
chosen by a model. Posting failures are raised as `SlackError` for the caller to record; nothing retries in a
loop here (the worker's outbox retries with backoff).
"""

import uuid
from collections.abc import Sequence
from typing import Any, Protocol, Self
from urllib.parse import urlsplit

import httpx
from pydantic import SecretStr, ValidationError

from sherlog.config import Settings
from sherlog.context.sanitize import safe_for_slack, untrusted_field
from sherlog.integrations.alertmanager import Alert, workload_of

POST_MESSAGE_URL = "https://slack.com/api/chat.postMessage"
FEEDBACK_CORRECT = "verdict_correct"
FEEDBACK_WRONG = "verdict_wrong"
# Bounds the work per field before escaping; the real limits are applied after it.
_FIELD_MAX = 600
# Slack rejects section text over 3,000 characters; `text` is capped alike to keep notifications short.
SECTION_MAX = 3000
TEXT_MAX = 3000
_ERROR_MAX = 160
_ELLIPSIS = "…"


class SlackError(Exception):
    """chat.postMessage did not post (API error, HTTP error or no response). The message is safe to store."""


class MessageSubject(Protocol):
    """What a message is built from: a finished investigation (the outbox's notification row)."""

    @property
    def id(self) -> uuid.UUID: ...
    @property
    def state(self) -> str: ...
    @property
    def alerts(self) -> list[dict[str, Any]]: ...
    @property
    def verdict(self) -> dict[str, Any] | None: ...
    @property
    def stopped_by(self) -> str | None: ...
    @property
    def last_error(self) -> str | None: ...


def cap_escaped(text: str, limit: int) -> str:
    """`text` (already escaped) cut to at most `limit` characters, never inside an `&...;` entity."""
    if len(text) <= limit:
        return text
    cut = text[: limit - len(_ELLIPSIS)]
    amp = cut.rfind("&")
    if amp != -1 and ";" not in cut[amp:]:
        cut = cut[:amp]
    return cut + _ELLIPSIS


def _hosts(ui_base_url: str | None) -> set[str]:
    host = urlsplit(ui_base_url).hostname if ui_base_url else None
    return {host} if host else set()


def _safe(text: object, hosts: set[str]) -> str:
    return safe_for_slack(str(text)[:_FIELD_MAX], hosts)


def _alert_line(alerts: list[dict[str, Any]]) -> str:
    """`alertname in namespace/workload`, from the first alert, with a count of coalesced ones. Unescaped."""
    if not alerts:
        return "no alert"
    try:
        alert = Alert.model_validate(alerts[0])
    except ValidationError:
        # A dead job may have died precisely because its stored alert is unreadable; it still deserves
        # its "could not investigate" message.
        return "unreadable alert"
    name = alert.labels.get("alertname", "alert")
    where = alert.labels.get("namespace", "-")
    workload = workload_of(alert)
    line = f"{name} in {where}/{workload}" if workload else f"{name} in {where}"
    more = len(alerts) - 1
    return line + (f" (+{more} more alert{'s' if more > 1 else ''})" if more else "")


def _without_model(subject: "MessageSubject") -> str | None:
    """Why the verdict was produced without the model (`degraded:<reason>`), or None. Unescaped."""
    stopped = subject.stopped_by or ""
    return stopped.removeprefix("degraded:") if stopped.startswith("degraded:") else None


def _section(text: str) -> dict[str, Any]:
    return {"type": "section", "text": {"type": "mrkdwn", "text": cap_escaped(text, SECTION_MAX)}}


def format_verdict(subject: MessageSubject, ui_base_url: str | None) -> list[dict[str, Any]]:
    """Block Kit blocks for a finished investigation: the verdict (category, alert, culprit, recommendation,
    falsifier) and the two feedback buttons; why there is no verdict; or, for a dead job, why it could not
    be investigated. Plus a link to the UI when `ui_base_url` is set."""
    hosts = _hosts(ui_base_url)
    alert_line = _safe(_alert_line(subject.alerts), hosts)
    verdict = subject.verdict
    if subject.state == "dead":
        reason = _safe(subject.last_error or "unknown error", hosts)
        blocks = [_section(f"*Sherlog could not investigate* {alert_line}\n{reason}")]
    elif verdict is None:
        stopped = _safe(subject.stopped_by or "unknown", hosts)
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
    degraded = _without_model(subject)
    if degraded is not None and subject.state != "dead":
        blocks.append(
            _section(f"_Produced by the rules baseline without the model ({_safe(degraded, hosts)})._")
        )
    if ui_base_url:
        # Built from operator config and a UUID, so it is the one link the message may carry.
        url = f"{ui_base_url.rstrip('/')}/i/{subject.id}"
        blocks.append(_section(f"<{url}|Open in Sherlog>"))
    if verdict is not None and subject.state != "dead":
        blocks.append(
            {
                "type": "actions",
                "elements": [
                    _button("Correct", FEEDBACK_CORRECT, subject.id),
                    _button("Wrong", FEEDBACK_WRONG, subject.id),
                ],
            }
        )
    return blocks


def _button(label: str, action_id: str, investigation_id: uuid.UUID) -> dict[str, Any]:
    return {
        "type": "button",
        "text": {"type": "plain_text", "text": label},
        "action_id": action_id,
        "value": str(investigation_id),
    }


def summary_text(subject: MessageSubject) -> str:
    """The notification text shown where blocks are not (push notifications, screen readers)."""
    if subject.state == "dead":
        head = "could not investigate"
    elif subject.verdict is None:
        head = "no verdict for"
    else:
        head = f"{str(subject.verdict['primary_category'])[:_FIELD_MAX]} for"
    tail = " (without the model)" if subject.state != "dead" and _without_model(subject) is not None else ""
    text = safe_for_slack(f"Sherlog: {head} {_alert_line(subject.alerts)[:_FIELD_MAX]}{tail}", set())
    return cap_escaped(text, TEXT_MAX)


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
        try:
            body = response.json()
        except ValueError:
            raise SlackError("chat.postMessage failed: response is not JSON") from None
        if not isinstance(body, dict) or not body.get("ok"):
            error = body.get("error", "unknown") if isinstance(body, dict) else "unexpected response"
            raise SlackError(f"chat.postMessage failed: {untrusted_field(str(error), _ERROR_MAX)}")
        ts = body.get("ts")
        if not isinstance(ts, str) or not ts:
            raise SlackError("chat.postMessage failed: response has no message ts")
        return ts
