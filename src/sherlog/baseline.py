"""The LLM-disabled baseline: fixed rules over tool results, producing a verdict the scorer treats exactly
like the agent's. It is the bar Sherlog must beat (blueprint §15), so it stays simple and is never tuned to a
scenario.

Rules read only fields the tools compute or validate (event reason, object, message as Kubernetes wrote it),
never text a model wrote. They are tried in `RULES` order and the first rule matching any event wins, so a
crash loop's BackOff cannot hide the OOM kill or failed image pull that explains it. Each later tool extends
the rules for its own data.
"""

import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

from sherlog.tools.gateway import ToolResult
from sherlog.verdict import CULPRIT, FindingsLedger, Verdict
from sherlog.vocab import Category

Event = dict[str, Any]

_EXIT_137 = re.compile(r"exit code:? 137\b", re.IGNORECASE)
_PULL_BACKOFF = "Back-off pulling image"
_WORKLOAD_KINDS = ("Deployment", "StatefulSet", "DaemonSet")
_UNKNOWN_CONFIDENCE = 0.1
_OBSERVED_MAX = 280


def _memory(e: Event) -> bool:
    message = e["message"]
    return e["reason"] == "OOMKilling" or "OOMKilled" in message or _EXIT_137.search(message) is not None


def _image_pull(e: Event) -> bool:
    message = e["message"]
    if e["reason"] == "Failed":
        return "ErrImagePull" in message or "ImagePullBackOff" in message
    return e["reason"] == "BackOff" and message.startswith(_PULL_BACKOFF)


def _probe(kind: str) -> Callable[[Event], bool]:
    return lambda e: e["reason"] == "Unhealthy" and e["message"].startswith(f"{kind} probe failed")


@dataclass(frozen=True)
class Rule:
    category: Category
    confidence: float
    matches: Callable[[Event], bool]
    falsifier: str
    recommendation: str


RULES: tuple[Rule, ...] = (
    Rule(
        Category.MEMORY_LIMIT,
        0.8,
        _memory,
        "Wrong if the container's last termination reason is not OOMKilled.",
        "Compare the container's memory limit with its usage and the last change to its resources; raise the "
        "limit or fix the memory growth.",
    ),
    Rule(
        Category.IMAGE_PULL,
        0.85,
        _image_pull,
        "Wrong if the image reference resolves in the registry and the node can pull it.",
        "Check the image name and tag set by the latest rollout and the registry credentials the pod uses.",
    ),
    Rule(
        Category.SCHEDULING_FAILURE,
        0.8,
        lambda e: e["reason"] == "FailedScheduling",
        "Wrong if the pod has been scheduled and is still failing.",
        "Compare the pod's resource requests, node selectors and tolerations with the nodes' free capacity.",
    ),
    Rule(
        Category.READINESS_PROBE,
        0.6,
        _probe("Readiness"),
        "Wrong if the readiness probe passes when run against the container.",
        "Check the readiness probe's path, port and timeout against what the container serves at startup.",
    ),
    Rule(
        Category.LIVENESS_PROBE,
        0.6,
        _probe("Liveness"),
        "Wrong if the liveness probe passes when run against the container.",
        "Check the liveness probe's path, port, timeout and initial delay against the container's startup.",
    ),
    Rule(
        Category.APP_CRASH,
        0.5,
        lambda e: e["reason"] == "BackOff" and not e["message"].startswith(_PULL_BACKOFF),
        "Wrong if the container's exits are caused by an OOM kill, a probe or a missing dependency.",
        "Read the crashing container's previous logs and exit code, and compare with the latest rollout.",
    ),
    Rule(
        Category.NODE_NOT_READY,
        0.7,
        lambda e: e["reason"] == "NodeNotReady",
        "Wrong if the node reports Ready for the whole incident window.",
        "Check the node's conditions, kubelet health and recent node events.",
    ),
)

_UNKNOWN_FALSIFIER = "Wrong if any event in the window shows a known failure mode."
_UNKNOWN_RECOMMENDATION = (
    "No rule matched the evidence; investigate the workload's events, logs and recent changes."
)


def _events(result: ToolResult) -> list[Event]:
    if result.tool != "kube_events" or result.is_error or result.data is None:
        return []
    return list(result.data["events"])


def _culprit(event: Event, result: ToolResult, events: list[Event]) -> str | None:
    kind, _, name = event["object"].partition("/")
    if kind in ("Pod", "ReplicaSet"):
        # Blame the controller the operator acts on, when the events show which kind it is.
        workload = result.args.get("workload")
        owners = {f"{k}/{workload}" for k in _WORKLOAD_KINDS}
        owner = next((e["object"] for e in events if e["object"] in owners), None)
        if owner is not None:
            kind, _, name = owner.partition("/")
    culprit = f"{kind.lower()}/{name}"
    return culprit if re.fullmatch(CULPRIT, culprit) else None


def _unknown(results: Sequence[ToolResult], ledger: FindingsLedger) -> Verdict:
    examined = next((r for r in results if not r.is_error), results[0])
    if examined.is_error:
        claim = f"{examined.tool} returned an error; no event data to apply rules to"
    else:
        claim = f"{examined.tool}: no event matched a baseline rule"
    finding = ledger.add(claim, examined.ref)
    return Verdict(
        primary_category=Category.UNKNOWN,
        confidence=_UNKNOWN_CONFIDENCE,
        evidence_ids=[finding.id],
        falsifier=_UNKNOWN_FALSIFIER,
        culprit=None,
        summary="Rules baseline: no rule matched the evidence gathered.",
        recommendation=_UNKNOWN_RECOMMENDATION,
        source="baseline",
    )


def diagnose(results: Sequence[ToolResult], ledger: FindingsLedger) -> Verdict:
    """The first rule matching any event in `results`, as a verdict citing a finding added to `ledger`."""
    if not results:
        raise ValueError("the baseline needs at least one tool result")
    for rule in RULES:
        for result in results:
            events = _events(result)
            event = next((e for e in events if rule.matches(e)), None)
            if event is None:
                continue
            # Built from code-validated fields only: event messages are attacker-writable and never repeated.
            # Capped so the longest valid object name still fits a finding's claim.
            observed = f"{event['type']} {event['reason']} on {event['object']} x{event['count']}"[
                :_OBSERVED_MAX
            ]
            finding = ledger.add(f"kube_events: {observed}", result.ref)
            return Verdict(
                primary_category=rule.category,
                confidence=rule.confidence,
                evidence_ids=[finding.id],
                falsifier=rule.falsifier,
                culprit=_culprit(event, result, events),
                summary=f"Rules baseline: {rule.category} ({observed}).",
                recommendation=rule.recommendation,
                source="baseline",
            )
    return _unknown(results, ledger)
