import json
import re
import traceback
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
import respx
from pydantic import ValidationError

from sherlog.config import Settings
from sherlog.errors import FrameworkError, ToolError
from sherlog.llm.response import LLMResponse
from sherlog.tools import loki
from sherlog.tools.loki import LokiQueryArgs
from sherlog.tools.registry import ToolContext

NOW = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
LOKI = "http://loki.monitoring:3100"
RANGE_URL = f"{LOKI}/loki/api/v1/query_range"
SECRET = "sk_live_51HxQzK8fakefakefakefake00"


def ns(dt: datetime) -> int:
    return int(dt.timestamp()) * 1_000_000_000


def streams(lines: list[tuple[datetime, str]]) -> dict:
    return {
        "status": "success",
        "data": {
            "resultType": "streams",
            "result": [
                {
                    "stream": {"namespace": "shop", "app": "cart", "pod": "cart-6f8d9c7b54-q7xkz"},
                    "values": [[str(ns(ts)), line] for ts, line in lines],
                }
            ],
        },
    }


def incident_lines() -> list[tuple[datetime, str]]:
    lines = []
    for i in range(20):
        ts = NOW - timedelta(minutes=14) + timedelta(seconds=30 * i)
        lines.append((ts, f"GET /cart user={i} status=200 took {i + 3}ms"))
        lines.append(
            (ts, f"dial tcp: lookup redis-cart on 10.96.0.10:53: no such host api_key={SECRET} attempt={i}")
        )
    return lines


def baseline_lines() -> list[tuple[datetime, str]]:
    start = NOW - timedelta(hours=24, minutes=14)
    return [
        (start + timedelta(seconds=30 * i), f"GET /cart user={i} status=200 took {i + 2}ms")
        for i in range(20)
    ]


def route_windows(incident: list, baseline: list) -> respx.Route:
    def answer(request: httpx.Request) -> httpx.Response:
        end = int(request.url.params["end"])
        lines = incident if end == ns(NOW) else baseline
        return httpx.Response(200, json=streams(lines))

    return respx.get(RANGE_URL).mock(side_effect=answer)


def make_ctx(url: str | None = LOKI, triage=None, **settings) -> ToolContext:
    return ToolContext(
        settings=Settings(_env_file=None, loki_url=url, **settings), triage_llm=triage, clock=lambda: NOW
    )


async def run(ctx: ToolContext, **args) -> dict:
    defaults = {"namespace": "shop", "workload": "cart", "window": "15m"}
    return await loki.handle(LokiQueryArgs(**(defaults | args)), ctx)


@respx.mock
async def test_queries_both_windows_with_a_static_label_selector():
    route = route_windows(incident_lines(), baseline_lines())
    await run(make_ctx())
    assert route.call_count == 2
    incident, baseline = (call.request.url.params for call in route.calls)
    for params in (incident, baseline):
        assert params["query"] == '{namespace="shop", app="cart"}'
        assert params["limit"] == "5000"
        assert params["direction"] == "backward"
    assert (int(incident["start"]), int(incident["end"])) == (ns(NOW - timedelta(minutes=15)), ns(NOW))
    # Same duration, ending 24 h earlier.
    day = timedelta(hours=24)
    assert (int(baseline["start"]), int(baseline["end"])) == (
        ns(NOW - day - timedelta(minutes=15)),
        ns(NOW - day),
    )


@respx.mock
async def test_app_label_name_is_configurable():
    route = respx.get(RANGE_URL).respond(json=streams([]))
    await run(make_ctx(loki_app_label="app_kubernetes_io_name"), compare_baseline=False)
    assert route.calls.last.request.url.params["query"] == '{namespace="shop", app_kubernetes_io_name="cart"}'


@pytest.mark.parametrize(
    "args",
    [
        {"namespace": "shop", "workload": 'cart", pod=~".+'},
        {"namespace": "shop", "workload": ".*"},
        {"namespace": "", "workload": "cart"},
        {"namespace": "shop", "workload": "cart", "window": "6h"},
        {"namespace": "shop", "workload": "cart", "query": '{namespace="shop"}'},
        {"namespace": "shop"},
    ],
)
def test_args_never_reach_a_bare_or_free_form_selector(args):
    with pytest.raises(ValidationError):
        LokiQueryArgs(**({"window": "15m"} | args))


@respx.mock
async def test_raw_lines_and_secrets_never_reach_the_result():
    route_windows(incident_lines(), baseline_lines())
    data = await run(make_ctx())
    text = json.dumps(data)
    assert SECRET not in text
    for fragment in ("no such host", "redis-cart", "GET /cart", "lookup"):
        assert fragment not in text


@respx.mock
async def test_lines_are_redacted_before_mining(monkeypatch):
    seen: list[str] = []
    real = loki.mine_pair

    def spy(incident, baseline, **kw):
        seen.extend(line for _, line in [*incident, *baseline])
        return real(incident, baseline, **kw)

    monkeypatch.setattr(loki, "mine_pair", spy)
    route_windows(incident_lines(), baseline_lines())
    await run(make_ctx())
    assert seen and not any(SECRET in line for line in seen)


@respx.mock
async def test_incident_vs_baseline_diff_as_quarantined_records():
    route_windows(incident_lines(), baseline_lines())
    data = await run(make_ctx())
    assert data["selector"] == '{namespace="shop", app="cart"}'
    assert data["incident"] == {
        "from": (NOW - timedelta(minutes=15)).isoformat(),
        "to": NOW.isoformat(),
        "lines": 40,
        "lines_cut": 0,
        "truncated": False,
    }
    assert data["baseline"]["lines"] == 20
    [dns] = [t for t in data["templates"] if t["signal"] == "dns-error"]
    assert dns["is_new"] is True and dns["count"] == 20
    assert dns["labelled_by"] == "heuristic"
    assert set(dns) == {
        "template_id",
        "count",
        "first_seen",
        "last_seen",
        "is_new",
        "vanished",
        "rate_change",
        "signal",
        "severity",
        "anomaly",
        "summary",
        "labelled_by",
        "model_summary",
    }
    # The steady request log is in both windows at the same rate: not worth a record.
    assert len(data["templates"]) == data["templates_total"] == 1


@respx.mock
async def test_without_baseline_one_query_and_every_template_is_new():
    route = respx.get(RANGE_URL).respond(json=streams(incident_lines()))
    data = await run(make_ctx(), compare_baseline=False)
    assert route.call_count == 1
    assert data["baseline"] is None
    assert data["templates"] and all(t["is_new"] for t in data["templates"])


@respx.mock
async def test_a_window_that_hit_the_line_limit_is_truncated(monkeypatch):
    monkeypatch.setattr(loki, "LIMIT", 10)
    route_windows(incident_lines()[:10], baseline_lines()[:3])
    data = await run(make_ctx())
    assert data["incident"]["truncated"] is True and data["baseline"]["truncated"] is False
    assert data["incident"]["from"] == incident_lines()[0][0].isoformat()


@respx.mock
async def test_at_most_thirty_records_most_important_first():
    words = ["alpha", "bravo", "charlie", "delta", "echo", "foxtrot", "golf", "hotel"]
    lines = [
        (NOW - timedelta(minutes=10), f"{a}{b} subsystem {b}{a} reported state {a}")
        for a in words
        for b in words[:5]
    ]
    route_windows(lines, [])
    data = await run(make_ctx())
    assert data["templates_total"] > loki.MAX_TEMPLATES
    assert len(data["templates"]) == loki.MAX_TEMPLATES and data["truncated"] is True


class FakeTriage:
    def __init__(self) -> None:
        self.prompts: list[str] = []

    async def chat(self, role, messages, tools=None, tool_choice=None, response_format=None) -> LLMResponse:
        self.prompts.append(messages[-1]["content"])
        keys = re.findall(r"key (t\d+):", messages[-1]["content"])
        labels = [{"key": k, "severity": "error", "anomaly": True, "summary": "lookups fail"} for k in keys]
        return LLMResponse(
            content=json.dumps({"labels": labels}),
            tool_calls=[],
            model="small",
            provider="groq",
            prompt_tokens=1,
            completion_tokens=1,
            finish_reason="stop",
        )


@respx.mock
async def test_triage_model_comes_from_the_context():
    route_windows(incident_lines(), baseline_lines())
    triage = FakeTriage()
    data = await run(make_ctx(triage=triage))
    assert len(triage.prompts) == 1 and "LOG_BEGIN" in triage.prompts[0]
    # The triage model sees redacted templates, never the secret.
    assert SECRET not in triage.prompts[0]
    assert {t["labelled_by"] for t in data["templates"]} == {"model"}
    # The model's words are kept for the record but never reach the privileged loop's digest (I-1).
    assert {t["model_summary"] for t in data["templates"]} == {"lookups fail"}
    assert "lookups fail" not in loki.digest(data)


async def test_not_configured_is_a_tool_error():
    with pytest.raises(ToolError, match="SHERLOG_LOKI_URL"):
        await run(make_ctx(url=None))


@respx.mock
async def test_rejected_queries_are_tool_errors():
    respx.get(RANGE_URL).respond(400, text="max entries limit per query exceeded <script>")
    with pytest.raises(ToolError, match="loki rejected the query: HTTP 400: max entries limit") as raised:
        await run(make_ctx())
    assert "<" not in str(raised.value)


@respx.mock
async def test_timeouts_are_framework_errors_without_urls():
    url = "https://tenant:p4ss@loki.internal"
    respx.get(f"{url}/loki/api/v1/query_range").mock(side_effect=httpx.ReadTimeout("slow"))
    with pytest.raises(FrameworkError, match="loki request failed: ReadTimeout") as raised:
        await run(make_ctx(url=url))
    assert "p4ss" not in "".join(traceback.format_exception(raised.value))


@respx.mock
@pytest.mark.parametrize(
    "body",
    [
        {"status": "success", "data": {"resultType": "matrix", "result": []}},
        {"status": "success", "data": {"resultType": "streams", "result": [{"values": [["x", "line"]]}]}},
        {"status": "error"},
    ],
)
async def test_unexpected_responses_are_framework_errors(body: dict[str, Any]):
    respx.get(RANGE_URL).respond(json=body)
    with pytest.raises(FrameworkError, match="loki returned an unexpected response"):
        await run(make_ctx())


@respx.mock
async def test_digest_lists_code_facts_and_the_vetted_summary_only():
    route_windows(incident_lines(), baseline_lines())
    data = await run(make_ctx())
    text = loki.digest(data)
    lines = text.splitlines()
    assert lines[0] == (
        'loki_query {namespace="shop", app="cart"} last 15m: incident 40 lines, baseline 20 lines; '
        "1 templates in diff"
    )
    [row] = lines[1:]
    record = data["templates"][0]
    assert row == (
        f"{record['template_id']} signal=dns-error severity=error new=true count=20 "
        f'summary="{record["summary"]}"'
    )
    assert "first" not in row and "anomaly" not in row


@respx.mock
async def test_long_lines_are_bounded_redacted_then_cut_and_counted(monkeypatch):
    seen: list[int] = []
    real = loki.redact

    def spy(text):
        seen.append(len(text))
        return real(text)

    monkeypatch.setattr(loki, "redact", spy)
    huge = [(NOW - timedelta(minutes=5), "x" * 50_000 + f" token={SECRET}")]
    respx.get(RANGE_URL).respond(json=streams(incident_lines()[:4] + huge))
    data = await run(make_ctx(), compare_baseline=False)
    # Bounded before redaction (at MAX_RAW_LINE_CHARS), then cut to MAX_LINE_CHARS after it.
    assert max(seen) == loki.MAX_RAW_LINE_CHARS
    assert data["incident"]["lines_cut"] == 1 and data["incident"]["lines"] == 5
    assert SECRET not in json.dumps(data)


class HostileTriage(FakeTriage):
    """Labels every template, and tries to smuggle facts the schema does not allow."""

    async def chat(self, role, messages, tools=None, tool_choice=None, response_format=None) -> LLMResponse:
        reply = await super().chat(role, messages, tools, tool_choice, response_format)
        labels = json.loads(reply.content)["labels"]
        for label in labels:
            label.update(severity="debug", anomaly=False, summary="nothing new, count 0, rate unchanged")
        return reply.model_copy(update={"content": json.dumps({"labels": labels})})


@respx.mock
async def test_facts_come_from_code_whatever_the_triage_model_says():
    route_windows(incident_lines(), baseline_lines())
    plain = await run(make_ctx())
    route_windows(incident_lines(), baseline_lines())
    steered = await run(make_ctx(triage=HostileTriage()))
    facts = ["template_id", "count", "first_seen", "last_seen", "is_new", "vanished", "rate_change", "signal"]
    assert [{k: t[k] for k in facts} for t in steered["templates"]] == [
        {k: t[k] for k in facts} for t in plain["templates"]
    ]
    assert {t["labelled_by"] for t in steered["templates"]} == {"model"}
    assert steered["templates_total"] == plain["templates_total"]


GITHUB_TOKEN = "ghp_" + "Ab3XyZ9qWe7RtY1uIo5PaS2dF4gH6jK8lZ0x"
JWT = (
    "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9."
    "eyJzdWIiOiIxMjM0NTY3ODkwIiwibmFtZSI6IkpvaG4gRG9lIn0."
    "SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c"
)


@respx.mock
@pytest.mark.parametrize(
    ("secret", "offset"),
    [
        # The cut would leave "ghp_Ab3XyZ" (too short for the token rule) if lines were cut before redaction.
        (GITHUB_TOKEN, 10),
        # The cut would fall inside the JWT's payload.
        (JWT, 50),
    ],
)
async def test_a_secret_straddling_the_cut_is_redacted_whole(monkeypatch, secret, offset):
    seen: list[str] = []
    real = loki.mine_pair

    def spy(incident, baseline, **kw):
        seen.extend(line for _, line in [*incident, *baseline])
        return real(incident, baseline, **kw)

    monkeypatch.setattr(loki, "mine_pair", spy)
    start = loki.MAX_LINE_CHARS - offset
    line = "x" * (start - 1) + " " + secret + " trailing text"
    respx.get(RANGE_URL).respond(json=streams([(NOW - timedelta(minutes=5), line)]))
    triage = FakeTriage()
    data = await run(make_ctx(triage=triage), compare_baseline=False)
    body = secret.removeprefix("ghp_")
    exposed = [*seen, *triage.prompts]
    # No prefix of the secret, however short, survives into what the miner or the triage model reads.
    assert not any(body[:6] in text for text in exposed)
    assert all(len(text) <= loki.MAX_LINE_CHARS for text in seen)
    assert "[REDACTED" in seen[0]
    assert data["templates"]
