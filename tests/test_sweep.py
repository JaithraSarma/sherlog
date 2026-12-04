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


DESCRIBE = {
    "namespace": "shop",
    "kind": "Deployment",
    "name": "cart",
    "replicas": {"desired": 1, "ready": 1, "updated": 1, "available": 1},
    "revision": "2",
    "pod_template_hash": "5d4f7b8c9",
    "conditions": [],
    "containers": [],
    "pods_total": 0,
    "truncated": False,
    "pods": [],
}
WINDOW = {
    "from": "2026-12-01T11:45:00+00:00",
    "to": "2026-12-01T12:00:00+00:00",
    "lines": 0,
    "lines_cut": 0,
    "truncated": False,
}
LOGS = {
    "namespace": "shop",
    "workload": "cart",
    "window": "15m",
    "selector": '{namespace="shop", app="cart"}',
    "incident": WINDOW,
    "baseline": WINDOW,
    "templates_total": 0,
    "truncated": False,
    "templates": [],
}


TIMELINE = {
    "namespace": "shop",
    "workload": "cart",
    "lookback_hours": 24,
    "alert_start": "2026-12-01T11:50:00+00:00",
    "failing_pods": 0,
    "total": 0,
    "truncated": False,
    "skipped": [],
    "changes": [],
}


async def test_sweep_fetches_events_status_logs_and_changes_for_the_alert_workload():
    gateway, recorder = make_gateway(
        [
            {
                "tool": "kube_events",
                "args": {"namespace": "shop", "workload": "cart", "since_minutes": 60},
                "response": EVENTS,
            },
            {
                "tool": "kube_describe",
                "args": {"namespace": "shop", "kind": None, "name": "cart"},
                "response": DESCRIBE,
            },
            {
                "tool": "loki_query",
                "args": {"namespace": "shop", "workload": "cart", "window": "15m", "compare_baseline": True},
                "response": LOGS,
            },
            {
                "tool": "deploy_timeline",
                "args": {
                    "namespace": "shop",
                    "workload": "cart",
                    "lookback_hours": 24,
                    "alert_start": "2026-12-01T11:50:00Z",
                },
                "response": TIMELINE,
            },
        ]
    )
    results = await first_sweep(gateway, alert({"namespace": "shop", "pod": "cart-5d4f7b8c9-x2kqz"}))
    assert [(r.tool, r.step, r.is_error) for r in results] == [
        ("kube_events", 1, False),
        ("kube_describe", 2, False),
        ("loki_query", 3, False),
        ("deploy_timeline", 4, False),
    ]
    assert recorder.records[0].args == {"namespace": "shop", "workload": "cart", "since_minutes": 60}


async def test_a_failing_sweep_call_does_not_stop_the_others():
    # A cassette miss stands in for any tool error: the remaining calls still run and are returned.
    gateway, _ = make_gateway([{"tool": "loki_query", "args": "*", "response": LOGS}])
    results = await first_sweep(gateway, alert({"namespace": "shop", "pod": "cart-5d4f7b8c9-x2kqz"}))
    assert [(r.tool, r.is_error) for r in results] == [
        ("kube_events", True),
        ("kube_describe", True),
        ("loki_query", False),
        ("deploy_timeline", True),
    ]


async def test_sweep_without_workload_looks_at_the_whole_namespace_events_and_changes():
    # No workload means no describe target, and logs are never read with a bare namespace selector.
    gateway, recorder = make_gateway(
        [
            {"tool": "kube_events", "args": "*", "response": EVENTS},
            {"tool": "deploy_timeline", "args": "*", "response": TIMELINE},
        ]
    )
    results = await first_sweep(gateway, alert({"namespace": "shop"}))
    assert [r.tool for r in results] == ["kube_events", "deploy_timeline"]
    assert recorder.records[0].args == {"namespace": "shop", "workload": None, "since_minutes": 60}
    assert recorder.records[1].args == {
        "namespace": "shop",
        "workload": None,
        "lookback_hours": 24,
        "alert_start": "2026-12-01T11:50:00Z",
    }


async def test_a_naive_alert_start_is_taken_as_utc():
    gateway, recorder = make_gateway([{"tool": "kube_events", "args": "*", "response": EVENTS}])
    naive = Alert.model_validate(
        {"status": "firing", "labels": {"namespace": "shop"}, "startsAt": "2026-12-01T11:50:00"}
    )
    await first_sweep(gateway, naive)
    assert recorder.records[1].args["alert_start"] == "2026-12-01T11:50:00Z"


async def test_sweep_without_namespace_spends_no_tool_calls():
    gateway, recorder = make_gateway([])
    assert await first_sweep(gateway, alert({"alertname": "Watchdog"})) == []
    assert recorder.records == []
