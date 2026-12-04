"""The LLM-disabled baseline: fixed rules over tool results, producing a verdict the scorer treats exactly
like the agent's. It is the bar Sherlog must beat (blueprint §15), so it stays simple and is never tuned to a
scenario.

Rules read only fields the tools compute or validate: event reason, object and message as Kubernetes wrote
them; container states from kube_describe; a log template's code-classified `signal`, `is_new`, `vanished`
and `rate_change`; metric statistics. Never what a model wrote: a log record's severity, anomaly flag and
summary come from the triage model and are ignored here. Rules are tried in `RULES` order and the first rule
matching anything wins, so a crash loop's BackOff cannot hide the OOM kill, missing secret or DNS failure
that explains it.
"""

import re
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from typing import Any

from sherlog.context.logmine import RATE_FACTOR, Signal
from sherlog.tools.gateway import ToolResult
from sherlog.verdict import CULPRIT, FindingsLedger, Verdict
from sherlog.vocab import Category

Event = dict[str, Any]
Results = Sequence[ToolResult]

_EXIT_137 = re.compile(r"exit code:? 137\b", re.IGNORECASE)
_PULL_BACKOFF = "Back-off pulling image"
_WORKLOAD_KINDS = ("Deployment", "StatefulSet", "DaemonSet")
_IMAGE_WAITING = frozenset({"ImagePullBackOff", "ErrImagePull", "InvalidImageName", "ErrImageNeverPull"})
_SECRET_WORDING = re.compile(r"(?i)\bsecrets?\b")
_CPU_THROTTLED = 0.5
_UNKNOWN_CONFIDENCE = 0.1
_OBSERVED_MAX = 280


@dataclass(frozen=True)
class Match:
    # Built from code-validated fields only: messages are attacker-writable and never repeated.
    observed: str
    culprit: str | None


Matcher = Callable[[ToolResult, Results], Match | None]


def _data(result: ToolResult, tool: str) -> dict[str, Any] | None:
    if result.tool != tool or result.is_error or result.data is None:
        return None
    return result.data


def _as_culprit(kind: str, name: str) -> str | None:
    culprit = f"{kind.lower()}/{name}"
    return culprit if re.fullmatch(CULPRIT, culprit) else None


# kube_events


def _events(result: ToolResult) -> list[Event]:
    data = _data(result, "kube_events")
    return list(data["events"]) if data is not None else []


def _event_culprit(event: Event, result: ToolResult, events: list[Event]) -> str | None:
    kind, _, name = event["object"].partition("/")
    if kind in ("Pod", "ReplicaSet"):
        # Blame the controller the operator acts on, when the events show which kind it is.
        workload = result.args.get("workload")
        owners = {f"{k}/{workload}" for k in _WORKLOAD_KINDS}
        owner = next((e["object"] for e in events if e["object"] in owners), None)
        if owner is not None:
            kind, _, name = owner.partition("/")
    return _as_culprit(kind, name)


def _on_events(pred: Callable[[Event], bool]) -> Matcher:
    def match(result: ToolResult, _: Results) -> Match | None:
        events = _events(result)
        event = next((e for e in events if pred(e)), None)
        if event is None:
            return None
        observed = f"kube_events: {event['type']} {event['reason']} on {event['object']} x{event['count']}"
        return Match(observed, _event_culprit(event, result, events))

    return match


def _memory_event(e: Event) -> bool:
    message = e["message"]
    return e["reason"] == "OOMKilling" or "OOMKilled" in message or _EXIT_137.search(message) is not None


def _image_pull_event(e: Event) -> bool:
    message = e["message"]
    if e["reason"] == "Failed":
        return "ErrImagePull" in message or "ImagePullBackOff" in message
    return e["reason"] == "BackOff" and message.startswith(_PULL_BACKOFF)


def _probe_event(kind: str) -> Callable[[Event], bool]:
    return lambda e: e["reason"] == "Unhealthy" and e["message"].startswith(f"{kind} probe failed")


# kube_describe

State = dict[str, Any]


def _on_containers(pred: Callable[[State], str | None]) -> Matcher:
    """`pred` returns what it saw in a container state (code-built), or None."""

    def match(result: ToolResult, _: Results) -> Match | None:
        data = _data(result, "kube_describe")
        if data is None:
            return None
        for pod in data["pods"]:
            for state in pod["containers"]:
                seen = pred(state)
                if seen is not None:
                    observed = f"kube_describe: Pod/{pod['name']} container {state['name']} {seen}"
                    return Match(observed, _as_culprit(data["kind"], data["name"]))
        return None

    return match


def _oom_killed(s: State) -> str | None:
    if s["last_terminated_reason"] == "OOMKilled" or s["last_exit_code"] == 137:
        return f"last terminated {s['last_terminated_reason'] or '-'} exit {s['last_exit_code']}"
    return None


def _config_error(secret: bool) -> Callable[[State], str | None]:
    def pred(s: State) -> str | None:
        if s["waiting_reason"] != "CreateContainerConfigError":
            return None
        # The kubelet's message names what is missing ("secret \"db\" not found", "couldn't find key X in
        # ConfigMap shop/cfg"); it is only classified here, never repeated.
        if (_SECRET_WORDING.search(s["waiting_message"]) is not None) != secret:
            return None
        return "waiting CreateContainerConfigError"

    return pred


def _image_waiting(s: State) -> str | None:
    return f"waiting {s['waiting_reason']}" if s["waiting_reason"] in _IMAGE_WAITING else None


def _workload_changing(results: Results) -> bool:
    """Whether a described workload is mid-rollout or runs pods of more than one revision: the only
    evidence of a change to it the baseline has until a change-history tool exists."""
    for result in results:
        data = _data(result, "kube_describe")
        if data is None:
            continue
        replicas = data["replicas"] or {}
        if replicas.get("updated") is not None and replicas.get("updated") != replicas.get("desired"):
            return True
        if len({p["revision_hash"] for p in data["pods"]}) > 1:
            return True
    return False


# loki_query

Record = dict[str, Any]


def _rising(t: Record) -> bool:
    # New, or at least RATE_FACTOR times its baseline rate; a template that vanished is not happening now.
    if t["vanished"]:
        return False
    return t["is_new"] or (t["rate_change"] is not None and t["rate_change"] >= RATE_FACTOR)


def _on_templates(pred: Callable[[Record, Results], bool]) -> Matcher:
    def match(result: ToolResult, results: Results) -> Match | None:
        data = _data(result, "loki_query")
        if data is None:
            return None
        record = next((t for t in data["templates"] if pred(t, results)), None)
        if record is None:
            return None
        change = "new" if record["is_new"] else f"rate x{record['rate_change']:.1f}"
        observed = (
            f"loki_query: template {record['template_id']} signal={record['signal']} {change} "
            f"count={record['count']}"
        )
        # Logs say what failed, not which object to change.
        return Match(observed, None)

    return match


def _signal(signal: Signal) -> Callable[[Record, Results], bool]:
    return lambda t, _: t["signal"] == signal and _rising(t)


def _upstream(t: Record, results: Results) -> bool:
    # A dependency refusing connections with no change to this workload points away from it.
    return t["signal"] == Signal.CONN_REFUSED and t["is_new"] and not _workload_changing(results)


# prom_query


def _on_metric(template: str, pred: Callable[[dict[str, Any]], bool]) -> Matcher:
    def match(result: ToolResult, _: Results) -> Match | None:
        data = _data(result, "prom_query")
        if data is None or data["template"] != template or data["no_data"]:
            return None
        series = next((s for s in data["series"] if pred(s)), None)
        if series is None:
            return None
        labels = " ".join(f"{k}={v}" for k, v in series["labels"].items()) or "all"
        observed = f"prom_query: {template} {labels} mean={series['mean']:.2f} max={series['max']:.2f}"
        return Match(observed, _as_culprit(data["workload_kind"], data["workload"]))

    return match


@dataclass(frozen=True)
class Rule:
    category: Category
    confidence: float
    matches: Matcher
    falsifier: str
    recommendation: str


_MEMORY_FALSIFIER = "Wrong if the container's last termination reason is not OOMKilled."
_MEMORY_ADVICE = (
    "Compare the container's memory limit with its usage and the last change to its resources; raise the "
    "limit or fix the memory growth."
)
_IMAGE_FALSIFIER = "Wrong if the image reference resolves in the registry and the node can pull it."
_IMAGE_ADVICE = (
    "Check the image name and tag set by the latest rollout and the registry credentials the pod uses."
)

RULES: tuple[Rule, ...] = (
    # A container's own termination record is the direct evidence; node OOM events can be another process's.
    Rule(Category.MEMORY_LIMIT, 0.85, _on_containers(_oom_killed), _MEMORY_FALSIFIER, _MEMORY_ADVICE),
    Rule(Category.MEMORY_LIMIT, 0.8, _on_events(_memory_event), _MEMORY_FALSIFIER, _MEMORY_ADVICE),
    Rule(
        Category.MISSING_SECRET,
        0.8,
        _on_containers(_config_error(secret=True)),
        "Wrong if the Secret and every key the pod references exist in the namespace.",
        "Check which Secret or key the pod spec references and whether it exists in the namespace.",
    ),
    Rule(
        Category.CONFIG_ERROR,
        0.75,
        _on_containers(_config_error(secret=False)),
        "Wrong if every ConfigMap and key the pod references exists in the namespace.",
        "Check which ConfigMap or key the pod spec references, and the latest change to either.",
    ),
    # Events first: the Failed event carries the registry's answer (not found, unauthorised).
    Rule(Category.IMAGE_PULL, 0.85, _on_events(_image_pull_event), _IMAGE_FALSIFIER, _IMAGE_ADVICE),
    Rule(Category.IMAGE_PULL, 0.8, _on_containers(_image_waiting), _IMAGE_FALSIFIER, _IMAGE_ADVICE),
    Rule(
        Category.SCHEDULING_FAILURE,
        0.8,
        _on_events(lambda e: e["reason"] == "FailedScheduling"),
        "Wrong if the pod has been scheduled and is still failing.",
        "Compare the pod's resource requests, node selectors and tolerations with the nodes' free capacity.",
    ),
    Rule(
        Category.CPU_THROTTLING,
        0.6,
        _on_metric("cpu_throttling_ratio", lambda s: s["mean"] > _CPU_THROTTLED),
        "Wrong if the container is throttled in under half of its CFS periods.",
        "Compare the container's CPU limit with its usage; raise or remove the limit, or reduce the load.",
    ),
    Rule(
        Category.DNS_FAILURE,
        0.6,
        _on_templates(_signal(Signal.DNS_ERROR)),
        "Wrong if the names the workload resolves resolve from its pods.",
        "Check CoreDNS health and the Service names the workload looks up.",
    ),
    Rule(
        Category.CONNECTION_POOL_EXHAUSTION,
        0.6,
        _on_templates(_signal(Signal.POOL_EXHAUSTED)),
        "Wrong if the connection pool has free connections during the incident.",
        "Compare the pool size with concurrent demand and look for connections held open or leaked.",
    ),
    Rule(
        Category.TLS_CERTIFICATE,
        0.6,
        _on_templates(_signal(Signal.TLS_ERROR)),
        "Wrong if the certificates on both ends of the failing connections are valid and trusted.",
        "Check expiry and trust chain of the certificates on the failing connections.",
    ),
    Rule(
        Category.EXTERNAL_RATE_LIMIT,
        0.55,
        _on_templates(_signal(Signal.RATE_LIMITED)),
        "Wrong if the rate-limited calls are not the ones failing.",
        "Find which external API is limiting the workload and compare its quota with the call rate.",
    ),
    Rule(
        Category.UPSTREAM_DEPENDENCY,
        0.5,
        _on_templates(_upstream),
        "Wrong if the dependency the workload connects to is up and accepting connections.",
        "Find the dependency refusing connections and check its pods, Service endpoints and recent changes.",
    ),
    Rule(
        Category.READINESS_PROBE,
        0.6,
        _on_events(_probe_event("Readiness")),
        "Wrong if the readiness probe passes when run against the container.",
        "Check the readiness probe's path, port and timeout against what the container serves at startup.",
    ),
    Rule(
        Category.LIVENESS_PROBE,
        0.6,
        _on_events(_probe_event("Liveness")),
        "Wrong if the liveness probe passes when run against the container.",
        "Check the liveness probe's path, port, timeout and initial delay against the container's startup.",
    ),
    Rule(
        Category.APP_CRASH,
        0.5,
        _on_events(lambda e: e["reason"] == "BackOff" and not e["message"].startswith(_PULL_BACKOFF)),
        "Wrong if the container's exits are caused by an OOM kill, a probe or a missing dependency.",
        "Read the crashing container's previous logs and exit code, and compare with the latest rollout.",
    ),
    Rule(
        Category.NODE_NOT_READY,
        0.7,
        _on_events(lambda e: e["reason"] == "NodeNotReady"),
        "Wrong if the node reports Ready for the whole incident window.",
        "Check the node's conditions, kubelet health and recent node events.",
    ),
)

_UNKNOWN_FALSIFIER = "Wrong if any tool result in the window shows a known failure mode."
_UNKNOWN_RECOMMENDATION = (
    "No rule matched the evidence; investigate the workload's events, logs and recent changes."
)


def _unknown(results: Results, ledger: FindingsLedger) -> Verdict:
    examined = next((r for r in results if not r.is_error), results[0])
    if examined.is_error:
        claim = f"{examined.tool} returned an error; no data to apply rules to"
    else:
        claim = f"{examined.tool}: no baseline rule matched its data"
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


def _matches(results: Results) -> Iterator[tuple[Rule, ToolResult, Match]]:
    # Rules are the outer loop: an earlier rule wins wherever its evidence sits in `results`.
    for rule in RULES:
        for result in results:
            found = rule.matches(result, results)
            if found is not None:
                yield rule, result, found


def diagnose(results: Results, ledger: FindingsLedger) -> Verdict:
    """The first rule matching anything in `results`, as a verdict citing a finding added to `ledger`."""
    if not results:
        raise ValueError("the baseline needs at least one tool result")
    first = next(_matches(results), None)
    if first is None:
        return _unknown(results, ledger)
    rule, result, found = first
    # Capped so the longest valid object name still fits a finding's claim.
    observed = found.observed[:_OBSERVED_MAX]
    finding = ledger.add(observed, result.ref)
    detail = observed.partition(": ")[2]
    return Verdict(
        primary_category=rule.category,
        confidence=rule.confidence,
        evidence_ids=[finding.id],
        falsifier=rule.falsifier,
        culprit=found.culprit,
        summary=f"Rules baseline: {rule.category} ({detail}).",
        recommendation=rule.recommendation,
        source="baseline",
    )
