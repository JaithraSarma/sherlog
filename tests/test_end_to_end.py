"""The M1 walking skeleton end to end: Alertmanager webhook -> queue -> one worker iteration (tools replayed
from the oomkill-cartservice scenario's cassette) -> baseline verdict stored -> Slack message captured."""

import json
from pathlib import Path

import httpx
import pytest
import respx
from pydantic import SecretStr

from sherlog.api.app import create_app
from sherlog.config import Settings
from sherlog.integrations.slack import POST_MESSAGE_URL, SlackClient
from sherlog.observability import InstrumentedRecorder
from sherlog.store.queue import Job, Queue
from sherlog.store.recorder_pg import PgRecorder
from sherlog.tools.gateway import ToolGateway
from sherlog.tools.recorder import Cassette, Recorder
from sherlog.tools.registry import build_registry
from sherlog.worker import Worker, baseline_investigation
from sherlog_evals.runner import eval_clock
from sherlog_evals.scenario import load_scenario

pytestmark = pytest.mark.pg

SCENARIO = load_scenario(Path(__file__).parents[1] / "evals" / "scenarios" / "oomkill-cartservice.yaml")
AM_TOKEN = "am-token-0123456789abcdef"
READ_TOKEN = "read-token-0123456789abcdef"
UI = "https://sherlog.example.com"


@respx.mock
async def test_webhook_to_slack(pg_pool):
    slack_route = respx.post(POST_MESSAGE_URL).respond(json={"ok": True, "ts": "1700000000.000100"})
    settings = Settings(
        _env_file=None,
        alertmanager_token=AM_TOKEN,
        api_read_token=READ_TOKEN,
        slack_bot_token="xoxb-test",
        slack_channel="#sre-alerts",
        ui_base_url=UI,
    )
    app = create_app(settings, pool=pg_pool)
    api = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://sherlog.test")
    alert = SCENARIO.alert.model_dump(mode="json", by_alias=True)
    payload = {"version": "4", "groupKey": "g", "status": "firing", "receiver": "sherlog", "alerts": [alert]}

    async with api:
        accepted = await api.post(
            "/v1/alertmanager", json=payload, headers={"Authorization": f"Bearer {AM_TOKEN}"}
        )
        assert accepted.status_code == 202
        [queued] = accepted.json()["investigations"]

        tools = build_registry(settings)
        recorder = InstrumentedRecorder(PgRecorder(pg_pool), known_tools=tools)

        def replay(job: Job, attempt_recorder: Recorder, start_step: int) -> ToolGateway:
            now = eval_clock(SCENARIO)
            return ToolGateway(
                tools,
                list(tools),
                attempt_recorder,
                str(job.id),
                attempt=job.attempts,
                start_step=start_step,
                mode="replay",
                cassette=Cassette(SCENARIO.fixtures),
                clock=lambda: now,
            )

        async with httpx.AsyncClient() as slack_http:
            worker = Worker(
                Queue(pg_pool, coalesce_window_s=settings.coalesce_window_s),
                baseline_investigation,
                replay,
                recorder=recorder,
                worker_id="e2e",
                slack=SlackClient(SecretStr("xoxb-test"), "#sre-alerts", slack_http),
                ui_base_url=UI,
            )
            # One full loop iteration: drain the (empty) outbox, claim, investigate, complete, then post.
            assert await worker.step()

        detail = await api.get(
            f"/v1/investigations/{queued['id']}", headers={"Authorization": f"Bearer {READ_TOKEN}"}
        )

    body = detail.json()
    assert body["state"] == "done" and body["attempts"] == 1
    # kube_describe shows the container's OOMKilled last state, which the baseline's first rule reads.
    assert body["verdict"]["source"] == "baseline"
    assert body["verdict"]["primary_category"] == "memory-limit"
    assert body["verdict"]["culprit"] == "deployment/cartservice"
    assert [(s["tool"], s["step"], s["is_error"]) for s in body["tool_steps"]] == [
        ("kube_events", 1, False),
        ("kube_describe", 2, False),
        ("loki_query", 3, False),
        ("deploy_timeline", 4, False),
    ]
    assert body["tool_steps"][0]["args"] == {
        "namespace": "boutique",
        "workload": "cartservice",
        "since_minutes": 60,
    }

    assert slack_route.call_count == 1
    sent = json.loads(slack_route.calls.last.request.content)
    assert (
        sent["channel"] == "#sre-alerts" and sent["unfurl_links"] is False and sent["unfurl_media"] is False
    )
    rendered = json.dumps(sent["blocks"])
    assert "memory-limit" in rendered and f"{UI}/i/{queued['id']}" in rendered
    assert body["slack_error"] is None
