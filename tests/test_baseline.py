from typing import Any

import pytest

from sherlog.baseline import RULES, diagnose
from sherlog.tools.gateway import ToolResult
from sherlog.verdict import FindingsLedger
from sherlog.vocab import Category


def ev(reason: str, message: str = "", obj: str = "Pod/cart-5d4f7b8c9-x2kqz", **extra: Any) -> dict[str, Any]:
    return {
        "type": extra.get("type", "Warning"),
        "reason": reason,
        "object": obj,
        "message": message,
        "count": extra.get("count", 3),
        "first_seen": "2026-12-01T11:40:00+00:00",
        "last_seen": "2026-12-01T11:55:00+00:00",
    }


def events_result(events: list[dict[str, Any]], step: int = 1, workload: str | None = "cart") -> ToolResult:
    return ToolResult(
        step=step,
        tool="kube_events",
        args={"namespace": "shop", "workload": workload, "since_minutes": 60},
        data={
            "namespace": "shop",
            "workload": workload,
            "since_minutes": 60,
            "total": len(events),
            "truncated": False,
            "by_reason": {},
            "events": events,
        },
        digest="",
        is_error=False,
        error=None,
        truncated=False,
        duration_ms=0,
        ref=f"tool_call://kube_events/{step}",
    )


def error_result(step: int = 1) -> ToolResult:
    return ToolResult(
        step=step,
        tool="kube_events",
        args={"namespace": "shop", "workload": "cart", "since_minutes": 60},
        data=None,
        digest="kube_events error: forbidden",
        is_error=True,
        error="forbidden",
        truncated=False,
        duration_ms=0,
        ref=f"tool_call://kube_events/{step}",
    )


def category_of(*events: dict[str, Any]) -> Category:
    return diagnose([events_result(list(events))], FindingsLedger()).primary_category


@pytest.mark.parametrize(
    ("event", "expected"),
    [
        (ev("OOMKilling", "Memory cgroup out of memory: Killed process 4021 (cart)"), Category.MEMORY_LIMIT),
        (ev("Killing", "Container cart was OOMKilled"), Category.MEMORY_LIMIT),
        (ev("BackOff", "container exited with Exit Code 137"), Category.MEMORY_LIMIT),
        (ev("Failed", "Error: ErrImagePull"), Category.IMAGE_PULL),
        (ev("Failed", "Error: ImagePullBackOff"), Category.IMAGE_PULL),
        (ev("BackOff", 'Back-off pulling image "cart:v9"', type="Normal"), Category.IMAGE_PULL),
        (
            ev("FailedScheduling", "0/3 nodes are available: 3 Insufficient memory."),
            Category.SCHEDULING_FAILURE,
        ),
        (
            ev("Unhealthy", "Readiness probe failed: HTTP probe failed with statuscode: 503"),
            Category.READINESS_PROBE,
        ),
        (ev("Unhealthy", "Liveness probe failed: Get http://10.0.0.1:8080/healthz"), Category.LIVENESS_PROBE),
        (ev("BackOff", "Back-off restarting failed container server in pod cart"), Category.APP_CRASH),
        (ev("NodeNotReady", "Node is not ready"), Category.NODE_NOT_READY),
        (ev("Pulled", "Successfully pulled image", type="Normal"), Category.UNKNOWN),
        (ev("Failed", 'Error: secret "db" not found'), Category.UNKNOWN),
    ],
)
def test_each_rule_maps_its_event_to_a_category(event, expected):
    assert category_of(event) == expected


def test_rule_order_is_documented_first_match_wins():
    assert [rule.category for rule in RULES] == [
        Category.MEMORY_LIMIT,
        Category.IMAGE_PULL,
        Category.SCHEDULING_FAILURE,
        Category.READINESS_PROBE,
        Category.LIVENESS_PROBE,
        Category.APP_CRASH,
        Category.NODE_NOT_READY,
    ]


def test_earlier_rule_wins_whatever_the_event_order():
    # A crash loop's BackOff listed first must not hide the OOM that explains it.
    crash = ev("BackOff", "Back-off restarting failed container server in pod cart")
    oom = ev("OOMKilling", "Memory cgroup out of memory")
    assert category_of(crash, oom) == Category.MEMORY_LIMIT


def test_rule_order_holds_across_results():
    # Rules are the outer loop: an OOM in a later tool result still beats a crash loop in an earlier one.
    crash = events_result([ev("BackOff", "Back-off restarting failed container server in pod cart")], step=1)
    oom = events_result([ev("OOMKilling", "Memory cgroup out of memory")], step=2)
    ledger = FindingsLedger()
    verdict = diagnose([crash, oom], ledger)
    assert verdict.primary_category == Category.MEMORY_LIMIT
    assert ledger.get(verdict.evidence_ids[0]).evidence_ref == "tool_call://kube_events/2"


def test_confidences_are_fixed_per_rule():
    first = diagnose([events_result([ev("FailedScheduling")])], FindingsLedger())
    second = diagnose([events_result([ev("FailedScheduling", count=900)])], FindingsLedger())
    rule = next(r for r in RULES if r.category == Category.SCHEDULING_FAILURE)
    assert first.confidence == second.confidence == rule.confidence


def test_verdict_cites_a_finding_on_the_result_it_used():
    ledger = FindingsLedger()
    verdict = diagnose(
        [error_result(step=1), events_result([ev("Failed", "Error: ErrImagePull")], step=2)], ledger
    )
    assert verdict.source == "baseline"
    assert verdict.validate_against(ledger) == []
    [finding] = [ledger.get(i) for i in verdict.evidence_ids]
    assert finding.evidence_ref == "tool_call://kube_events/2"
    assert "Failed" in finding.claim
    assert "Pod/cart-5d4f7b8c9-x2kqz" in finding.claim


def test_culprit_is_the_workload_when_its_controller_appears_in_the_events():
    events = [
        ev("BackOff", "Back-off restarting failed container server in pod cart"),
        ev(
            "ScalingReplicaSet",
            "Scaled up replica set cart-5d4f7b8c9 to 1",
            obj="Deployment/cart",
            type="Normal",
        ),
    ]
    verdict = diagnose([events_result(events)], FindingsLedger())
    assert verdict.culprit == "deployment/cart"


def test_culprit_falls_back_to_the_event_object():
    verdict = diagnose([events_result([ev("FailedScheduling")])], FindingsLedger())
    assert verdict.culprit == "pod/cart-5d4f7b8c9-x2kqz"


def test_culprit_for_node_events_is_the_node():
    event = ev("NodeNotReady", "Node is not ready", obj="Node/kind-worker2")
    verdict = diagnose([events_result([event], workload=None)], FindingsLedger())
    assert verdict.culprit == "node/kind-worker2"


def test_culprit_is_dropped_when_the_object_is_not_a_valid_name():
    # Event objects are whitelisted, not validated: a name that is not a k8s name cannot be a culprit.
    verdict = diagnose([events_result([ev("FailedScheduling", obj="Pod/bad name!")])], FindingsLedger())
    assert verdict.primary_category == Category.SCHEDULING_FAILURE
    assert verdict.culprit is None


def test_no_matching_event_is_unknown_citing_the_events_examined():
    ledger = FindingsLedger()
    verdict = diagnose([events_result([ev("Pulled", type="Normal")])], ledger)
    assert verdict.primary_category == Category.UNKNOWN
    assert verdict.culprit is None
    assert ledger.get(verdict.evidence_ids[0]).evidence_ref == "tool_call://kube_events/1"


def test_only_errored_results_is_unknown_citing_the_error():
    ledger = FindingsLedger()
    verdict = diagnose([error_result()], ledger)
    assert verdict.primary_category == Category.UNKNOWN
    finding = ledger.get(verdict.evidence_ids[0])
    assert finding.evidence_ref == "tool_call://kube_events/1"
    assert "error" in finding.claim


def test_summary_is_code_built_and_carries_no_event_message():
    # Event messages are attacker-writable; the baseline's prose must not repeat them.
    message = "Error: ErrImagePull see https://evil.example/x"
    verdict = diagnose([events_result([ev("Failed", message)])], FindingsLedger())
    for text in (verdict.summary, verdict.recommendation, verdict.falsifier):
        assert "evil" not in text


def test_no_results_is_a_caller_error():
    with pytest.raises(ValueError, match="at least one tool result"):
        diagnose([], FindingsLedger())


def test_longest_valid_object_name_still_fits_the_finding_claim():
    name = ".".join(["a" * 63] * 4)[:253]
    ledger = FindingsLedger()
    verdict = diagnose([events_result([ev("FailedScheduling", obj=f"Pod/{name}", count=10**6)])], ledger)
    assert len(ledger.get(verdict.evidence_ids[0]).claim) <= 300
    assert verdict.culprit == f"pod/{name}"
