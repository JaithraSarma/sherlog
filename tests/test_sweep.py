from datetime import UTC, datetime

from sherlog.config import Settings
from sherlog.integrations.alertmanager import Alert
from sherlog.sweep import first_sweep
from sherlog.tools.gateway import ToolGateway
from sherlog.tools.recorder import Cassette, MemoryRecorder
from sherlog.tools.registry import build_registry

NOW = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)


def make_gateway(entries) -> tuple[ToolGateway, MemoryRecorder]:
    tools = build_registry(Settings(_env_file=None))
    recorder = MemoryRecorder()
    gateway = ToolGateway(
        tools, list(tools), recorder, "inv", mode="replay", cassette=Cassette(entries), clock=lambda: NOW
    )
    return gateway, recorder


def alert(labels: dict[str, str]) -> Alert:
    return Alert.model_validate({"status": "firing", "labels": labels, "startsAt": "2026-12-01T11:50:00Z"})


EVENTS = {
    "namespace": "shop",
    "workload": "cart",
    "since_minutes": 60,
    "total": 0,
    "truncated": False,
    "by_reason": {},
    "events": [],
}


async def test_sweep_fetches_events_for_the_alert_workload():
    gateway, recorder = make_gateway(
        [
            {
                "tool": "kube_events",
                "args": {"namespace": "shop", "workload": "cart", "since_minutes": 60},
                "response": EVENTS,
            }
        ]
    )
    results = await first_sweep(gateway, alert({"namespace": "shop", "pod": "cart-5d4f7b8c9-x2kqz"}))
    assert [(r.tool, r.step, r.is_error) for r in results] == [("kube_events", 1, False)]
    assert recorder.records[0].args == {"namespace": "shop", "workload": "cart", "since_minutes": 60}


async def test_sweep_without_workload_looks_at_the_whole_namespace():
    gateway, recorder = make_gateway([{"tool": "kube_events", "args": "*", "response": EVENTS}])
    await first_sweep(gateway, alert({"namespace": "shop"}))
    assert recorder.records[0].args == {"namespace": "shop", "workload": None, "since_minutes": 60}


async def test_sweep_without_namespace_spends_no_tool_calls():
    gateway, recorder = make_gateway([])
    assert await first_sweep(gateway, alert({"alertname": "Watchdog"})) == []
    assert recorder.records == []
