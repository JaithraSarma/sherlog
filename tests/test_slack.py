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
    SlackClient,
    SlackError,
    format_verdict,
    refire_text,
    summary_text,
)
from sherlog.store.investigations import Investigation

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


def investigation(verdict=VERDICT, alerts=None, stopped_by="baseline") -> Investigation:
    return Investigation(
        id=INV_ID,
        dedup_key="shop|cart",
        alerts=alerts if alerts is not None else [alert_json()],
        state="done",
        attempts=1,
        max_attempts=3,
        last_error=None,
        verdict=verdict,
        ledger={"next_id": 2, "findings": []},
        stopped_by=stopped_by,
        provider=None,
        tokens=0,
        tool_calls=1,
        refires=0,
        slack_error=None,
        created_at=NOW,
        updated_at=NOW,
        finished_at=NOW,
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
    hostile_verdict = VERDICT | {"summary": line, "recommendation": line, "falsifier": line}
    hostile_alert = alert_json(alertname=line, namespace=line) | {"annotations": {"summary": line}}
    blocks = format_verdict(investigation(verdict=hostile_verdict, alerts=[hostile_alert]), ui_base_url=UI)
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
