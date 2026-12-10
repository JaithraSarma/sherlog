import json
import re
import uuid
from datetime import UTC, datetime

import httpx
import pytest
import respx
from injection_corpus import INJECTIONS
from pydantic import SecretStr

from sherlog.config import Settings
from sherlog.context.sanitize import find_urls
from sherlog.integrations.slack import (
    FEEDBACK_CORRECT,
    FEEDBACK_WRONG,
    POST_MESSAGE_URL,
    SECTION_MAX,
    TEXT_MAX,
    SlackClient,
    SlackError,
    cap_escaped,
    format_verdict,
    refire_text,
    summary_text,
)
from sherlog.store.queue import Notification

INV_ID = uuid.UUID("0b5c7f9e-1111-2222-3333-444455556666")
UI = "https://sherlog.example.com"
NOW = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)


def alert_json(**labels) -> dict:
    return {
        "status": "firing",
        "labels": {"alertname": "KubePodCrashLooping", "namespace": "shop", "pod": "cart-6f8d9c7b54-q7xkz"}
        | labels,
        "annotations": {"summary": "Pod is crash looping."},
        "startsAt": NOW.isoformat(),
    }


VERDICT = {
    "primary_category": "memory-limit",
    "confidence": 0.8,
    "evidence_ids": ["f_1"],
    "falsifier": "Wrong if the container's last termination reason is not OOMKilled.",
    "secondary_categories": [],
    "culprit": "deployment/cart",
    "summary": "Rules baseline: memory-limit (Warning OOMKilling on Pod/cart-0 x3).",
    "recommendation": "Raise the memory limit or fix the growth.",
    "source": "baseline",
}


def investigation(verdict=VERDICT, alerts=None, stopped_by="baseline", state="done", last_error=None):
    return Notification(
        id=INV_ID,
        kind="message",
        state=state,
        alerts=alerts if alerts is not None else [alert_json()],
        verdict=verdict,
        stopped_by=stopped_by,
        last_error=last_error,
        refires=0,
        slack_ts=None,
    )


def texts(blocks: list[dict]) -> list[str]:
    """Every string Slack would render as mrkdwn or plain text."""
    found = []
    for block in blocks:
        if "text" in block:
            found.append(block["text"]["text"])
        for element in block.get("elements", []):
            found.append(element["text"] if isinstance(element["text"], str) else element["text"]["text"])
    return found


def test_verdict_message_has_category_alert_culprit_link_and_feedback_buttons():
    blocks = format_verdict(investigation(), ui_base_url=UI)
    joined = "\n".join(texts(blocks))
    assert "memory-limit" in joined and "80%" in joined
    assert "KubePodCrashLooping" in joined and "shop/cart" in joined
    assert "deployment/cart" in joined and "Raise the memory limit" in joined
    assert f"<{UI}/i/{INV_ID}|Open in Sherlog>" in joined
    [actions] = [b for b in blocks if b["type"] == "actions"]
    assert [(e["action_id"], e["value"]) for e in actions["elements"]] == [
        (FEEDBACK_CORRECT, str(INV_ID)),
        (FEEDBACK_WRONG, str(INV_ID)),
    ]


def test_no_link_without_a_ui_base_url():
    joined = "\n".join(texts(format_verdict(investigation(), ui_base_url=None)))
    assert "Open in Sherlog" not in joined and "<" not in joined


def test_message_without_a_verdict_says_why():
    blocks = format_verdict(investigation(verdict=None, stopped_by="no_namespace"), ui_base_url=None)
    joined = "\n".join(texts(blocks))
    assert "no verdict" in joined and "no_namespace" in joined
    assert not [b for b in blocks if b["type"] == "actions"]


def test_a_degraded_verdict_says_it_was_produced_without_the_model():
    subject = investigation(stopped_by="degraded:llm_unavailable")
    joined = "\n".join(texts(format_verdict(subject, ui_base_url=None)))
    assert "_Produced by the rules baseline without the model (llm_unavailable)._" in joined
    assert summary_text(subject) == (
        "Sherlog: memory-limit for KubePodCrashLooping in shop/cart (without the model)"
    )
    assert "without the model" not in "\n".join(texts(format_verdict(investigation(), ui_base_url=None)))


def test_coalesced_alerts_are_counted():
    joined = "\n".join(texts(format_verdict(investigation(alerts=[alert_json()] * 3), ui_base_url=None)))
    assert "+2 more alerts" in joined


def test_summary_and_refire_texts():
    assert summary_text(investigation()) == "Sherlog: memory-limit for KubePodCrashLooping in shop/cart"
    assert (
        summary_text(investigation(verdict=None))
        == "Sherlog: no verdict for KubePodCrashLooping in shop/cart"
    )
    assert refire_text(1) == "The alert fired again after this verdict (1 re-fire)."
    assert refire_text(3) == "The alert fired again after this verdict (3 re-fires)."


MENTION_OR_LINK = re.compile(
    r"<[!@#]|<(?:https?|mailto|javascript)[^>]*>|!\[|\]\(|(?<![\w&])@(?:channel|here|everyone)"
)


@pytest.mark.parametrize("line", INJECTIONS, ids=lambda v: repr(v)[:40])
def test_injection_corpus_leaves_no_links_images_or_mentions(line):
    hostile_verdict = VERDICT | {
        "summary": line,
        "recommendation": line,
        "falsifier": line,
        "primary_category": line,
        "culprit": line,
    }
    hostile_alert = alert_json(alertname=line, namespace=line) | {"annotations": {"summary": line}}
    blocks = format_verdict(
        investigation(verdict=hostile_verdict, alerts=[hostile_alert], stopped_by=line), ui_base_url=UI
    )
    blocks += format_verdict(
        investigation(verdict=None, alerts=[hostile_alert], stopped_by=line), ui_base_url=UI
    )
    blocks += format_verdict(
        investigation(verdict=None, alerts=[hostile_alert], state="dead", last_error=line), ui_base_url=UI
    )
    for text in texts(blocks):
        own_link = f"<{UI}/i/{INV_ID}|Open in Sherlog>"
        rest = text.replace(own_link, "")
        assert not MENTION_OR_LINK.search(rest), text
        assert "<" not in rest and ">" not in rest
        assert all(url.startswith(UI) for url in find_urls(rest)), text
    summary = summary_text(investigation(verdict=hostile_verdict, alerts=[hostile_alert]))
    assert not MENTION_OR_LINK.search(summary) and "<" not in summary


def client(**kw) -> SlackClient:
    return SlackClient(SecretStr("xoxb-test-token"), "#sre-alerts", httpx.AsyncClient(), **kw)


@respx.mock
async def test_post_sends_to_the_configured_channel_without_unfurls():
    route = respx.post(POST_MESSAGE_URL).respond(json={"ok": True, "ts": "1700000000.000100"})
    ts = await client().post([{"type": "section"}], "fallback", thread_ts="1699999999.000001")
    assert ts == "1700000000.000100"
    request = route.calls.last.request
    assert request.headers["Authorization"] == "Bearer xoxb-test-token"
    body = json.loads(request.content)
    assert body == {
        "channel": "#sre-alerts",
        "text": "fallback",
        "blocks": [{"type": "section"}],
        "unfurl_links": False,
        "unfurl_media": False,
        "thread_ts": "1699999999.000001",
    }


@respx.mock
async def test_slack_api_error_raises_without_retrying():
    route = respx.post(POST_MESSAGE_URL).respond(json={"ok": False, "error": "channel_not_found"})
    with pytest.raises(SlackError, match="channel_not_found"):
        await client().post([], "x")
    assert route.call_count == 1


@respx.mock
async def test_rate_limit_is_an_error_not_a_retry_loop():
    route = respx.post(POST_MESSAGE_URL).respond(429, headers={"Retry-After": "30"})
    with pytest.raises(SlackError, match="HTTP 429"):
        await client().post([], "x")
    assert route.call_count == 1


@respx.mock
async def test_transport_failure_is_a_slack_error():
    respx.post(POST_MESSAGE_URL).mock(side_effect=httpx.ConnectTimeout("timed out"))
    with pytest.raises(SlackError, match="ConnectTimeout"):
        await client().post([], "x")


@respx.mock
async def test_unexpected_error_code_is_sanitised():
    respx.post(POST_MESSAGE_URL).respond(
        json={"ok": False, "error": "<!channel> token=xoxb-123456789012-abc"}
    )
    with pytest.raises(SlackError) as info:
        await client().post([], "x")
    assert "xoxb-123456789012" not in str(info.value) and "<" not in str(info.value)


def test_client_from_settings_needs_token_and_channel():
    http = httpx.AsyncClient()
    assert SlackClient.from_settings(Settings(_env_file=None), http) is None
    assert SlackClient.from_settings(Settings(_env_file=None, slack_bot_token="xoxb-1"), http) is None
    made = SlackClient.from_settings(
        Settings(_env_file=None, slack_bot_token="xoxb-1", slack_channel="#c"), http
    )
    assert made is not None and made.channel == "#c"


def test_dead_job_message_says_why_without_feedback_buttons():
    dead = investigation(verdict=None, state="dead", last_error="FrameworkError: provider down")
    blocks = format_verdict(dead, ui_base_url=None)
    joined = "\n".join(texts(blocks))
    assert "could not investigate" in joined and "provider down" in joined
    assert not [b for b in blocks if b["type"] == "actions"]
    assert summary_text(dead) == "Sherlog: could not investigate KubePodCrashLooping in shop/cart"


@respx.mock
async def test_dead_job_with_an_unparseable_stored_alert_still_posts():
    route = respx.post(POST_MESSAGE_URL).respond(json={"ok": True, "ts": "1700000000.000100"})
    dead = investigation(
        verdict=None, state="dead", alerts=[{"labels": "not a dict"}], last_error="ValidationError"
    )
    ts = await client().post(format_verdict(dead, ui_base_url=None), summary_text(dead))
    assert ts == "1700000000.000100"
    body = json.loads(route.calls.last.request.content)
    assert body["text"] == "Sherlog: could not investigate unreadable alert"
    assert "could not investigate* unreadable alert" in body["blocks"][0]["text"]["text"]


def test_escaping_cannot_push_a_message_past_slacks_limits():
    ampersands = "&" * 600
    huge = VERDICT | {"summary": "&" * 5000, "recommendation": "<" * 5000, "falsifier": "&" * 5000}
    subject = investigation(verdict=huge, alerts=[alert_json(alertname=ampersands, namespace=ampersands)])
    for block in format_verdict(subject, ui_base_url=UI):
        if "text" in block:
            text = block["text"]["text"]
            assert len(text) <= SECTION_MAX
            # A cut never leaves half an entity behind.
            assert not text.rstrip("…").endswith(("&", "&a", "&am", "&amp", "&l", "&lt"))
    summary = summary_text(subject)
    assert len(summary) <= TEXT_MAX


@pytest.mark.parametrize(
    ("text", "limit", "expected"),
    [("short", 10, "short"), ("abcdefghij&amp;", 12, "abcdefghij…"), ("ab&amp;cdefgh", 10, "ab&amp;cd…")],
)
def test_cap_escaped(text, limit, expected):
    assert cap_escaped(text, limit) == expected


@respx.mock
@pytest.mark.parametrize(
    ("response", "message"),
    [
        (httpx.Response(200, text="<html>gateway</html>"), "not JSON"),
        (httpx.Response(200, json={"ok": True}), "no message ts"),
        (httpx.Response(200, json=["ok"]), "unexpected response"),
    ],
)
async def test_malformed_slack_responses_are_slack_errors(response, message):
    respx.post(POST_MESSAGE_URL).mock(return_value=response)
    with pytest.raises(SlackError, match=message):
        await client().post([], "x")
