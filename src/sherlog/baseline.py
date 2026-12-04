"""The LLM-disabled baseline: fixed rules over tool results, producing a verdict the scorer treats exactly
like the agent's. It is the bar Sherlog must beat (blueprint §15), so it stays simple and is never tuned to a
scenario.

Rules read only fields the tools compute or validate: event reason, object and message as Kubernetes wrote
them; container states from kube_describe; a log template's code-classified `signal`, `is_new`, `vanished`
and `rate_change`; metric statistics; deploy_timeline's ranked changes (kind, resource, relation, score).
Never what a model wrote: a log record's severity, anomaly flag and summary come from the triage model and
are ignored here. Rules are tried in `RULES` order and the first rule
matching anything wins, so a crash loop's BackOff cannot hide the OOM kill, missing secret or DNS failure
that explains it.

A container's last termination counts only while it is current (the container is not ready or is waiting)
or recent (finished within the sweep's hour): a pod OOM-killed days ago and healthy since is history. An
OOMKilled reason is memory; a bare exit code 137 is SIGKILL, which is memory unless the events show the
kubelet killing the container for a failed liveness probe, in which case it is the probe.

The culprit is the object a rule's own evidence points at (the described workload, the event's object, the
changed ConfigMap). When a rule has none (log rules), it is the highest-ranked change that is blameable for
the diagnosed category (`correlate.blameable`: evidence beyond timing, never rank alone), else none.
"""

import re
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sherlog.context.logmine import RATE_FACTOR, Signal
from sherlog.correlate import blameable, points_at_workload
from sherlog.tools.gateway import ToolResult
from sherlog.verdict import CULPRIT, FindingsLedger, Verdict
from sherlog.vocab import Category

Event = dict[str, Any]
Results = Sequence[ToolResult]

_EXIT_137 = re.compile(r"exit code:? 137\b", re.IGNORECASE)
_PULL_BACKOFF = "Back-off pulling image"
_WORKLOAD_KINDS = ("Deployment", "StatefulSet", "DaemonSet")
_IMAGE_WAITING = frozenset({"ImagePullBackOff", "ErrImagePull", "InvalidImageName", "ErrImageNeverPull"})
# The kubelet's own wording for a missing Secret or key (`secret "db" not found`, `couldn't find key K in
# Secret ns/name`). Case-sensitive and anchored to those forms, so an object named "app-secrets" in a
# ConfigMap message does not read as a Secret.
_SECRET_WORDING = re.compile(r'^secret "|\bin Secret |\bSecret "[^"]*" not found')
# Matches kube_events' default window: a termination older than this is not this incident's.
_RECENT = timedelta(hours=1)
_CPU_THROTTLED = 0.5
_UNKNOWN_CONFIDENCE = 0.1
_OBSERVED_MAX = 280


@dataclass(frozen=True)
class Match:
    # Built from code-validated fields only: messages are attacker-writable and never repeated.
    observed: str
    culprit: str | None


@dataclass(frozen=True)
class Context:
    results: Results
    # The investigation's time, to judge how recent a container's last termination is.
    now: datetime
    # deploy_timeline's ranked changes, best first; None when no timeline result is usable.
    changes: list[dict[str, Any]] | None = None


Matcher = Callable[[ToolResult, Context], Match | None]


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


def _on_events(pred: Callable[[Event, Context], bool]) -> Matcher:
    def match(result: ToolResult, ctx: Context) -> Match | None:
        events = _events(result)
        event = next((e for e in events if pred(e, ctx)), None)
        if event is None:
            return None
        observed = f"kube_events: {event['type']} {event['reason']} on {event['object']} x{event['count']}"
        return Match(observed, _event_culprit(event, result, events))

    return match


def _liveness_event(e: Event, _: Context | None = None) -> bool:
    message = e["message"]
    if e["reason"] == "Unhealthy":
        return message.startswith("Liveness probe failed")
    return e["reason"] == "Killing" and "failed liveness probe" in message


def _liveness_kill(results: Results) -> bool:
    """Whether the events show the kubelet killing a container for its liveness probe (which exits 137)."""
    return any(_liveness_event(e) for result in results for e in _events(result))


def _memory_event(e: Event, ctx: Context) -> bool:
    message = e["message"]
    if e["reason"] == "OOMKilling" or "OOMKilled" in message:
        return True
    return _EXIT_137.search(message) is not None and not _liveness_kill(ctx.results)


def _image_pull_event(e: Event, _: Context) -> bool:
    message = e["message"]
    if e["reason"] == "Failed":
        return "ErrImagePull" in message or "ImagePullBackOff" in message
    return e["reason"] == "BackOff" and message.startswith(_PULL_BACKOFF)


def _readiness_event(e: Event, _: Context) -> bool:
    return e["reason"] == "Unhealthy" and e["message"].startswith("Readiness probe failed")


# kube_describe

State = dict[str, Any]


def _on_containers(pred: Callable[[State, Context], str | None]) -> Matcher:
    """`pred` returns what it saw in a container state (code-built), or None."""

    def match(result: ToolResult, ctx: Context) -> Match | None:
        data = _data(result, "kube_describe")
        if data is None:
            return None
        for pod in data["pods"]:
            for state in pod["containers"]:
                seen = pred(state, ctx)
                if seen is not None:
                    observed = f"kube_describe: Pod/{pod['name']} container {state['name']} {seen}"
                    return Match(observed, _as_culprit(data["kind"], data["name"]))
        return None

    return match


def _utc(at: datetime) -> datetime:
    # Tools write aware UTC times; a naive one (a hand-written fixture, a naive clock) is taken as UTC
    # rather than failing the comparison.
    return at if at.tzinfo is not None else at.replace(tzinfo=UTC)


def _termination_is_current(s: State, now: datetime) -> bool:
    if not s["ready"] or s["waiting_reason"]:
        return True
    finished = s["last_finished_at"]
    return finished is not None and _utc(datetime.fromisoformat(finished)) >= _utc(now) - _RECENT


def _oom_killed(s: State, ctx: Context) -> str | None:
    if not _termination_is_current(s, ctx.now):
        return None
    oom = s["last_terminated_reason"] == "OOMKilled"
    if oom or (s["last_exit_code"] == 137 and not _liveness_kill(ctx.results)):
        return f"last terminated {s['last_terminated_reason'] or '-'} exit {s['last_exit_code']}"
    return None


def _config_error(secret: bool) -> Callable[[State, Context], str | None]:
    def pred(s: State, _: Context) -> str | None:
        if s["waiting_reason"] != "CreateContainerConfigError":
            return None
        # The kubelet's message names what is missing ("secret \"db\" not found", "couldn't find key X in
        # ConfigMap shop/cfg"); it is only classified here, never repeated.
        if (_SECRET_WORDING.search(s["waiting_message"]) is not None) != secret:
            return None
        return "waiting CreateContainerConfigError"

    return pred


def _image_waiting(s: State, _: Context) -> str | None:
    return f"waiting {s['waiting_reason']}" if s["waiting_reason"] in _IMAGE_WAITING else None


# loki_query

Record = dict[str, Any]


def _rising(t: Record) -> bool:
    # New, or at least RATE_FACTOR times its baseline rate; a template that vanished is not happening now.
    if t["vanished"]:
        return False
    return t["is_new"] or (t["rate_change"] is not None and t["rate_change"] >= RATE_FACTOR)


def _on_templates(pred: Callable[[Record, Context], bool]) -> Matcher:
    def match(result: ToolResult, ctx: Context) -> Match | None:
        data = _data(result, "loki_query")
        if data is None:
            return None
        record = next((t for t in data["templates"] if pred(t, ctx)), None)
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


def _signal(signal: Signal) -> Callable[[Record, Context], bool]:
    return lambda t, _: t["signal"] == signal and _rising(t)


def _nothing_points_here(ctx: Context) -> bool:
    """Whether the timeline shows no evidence against the failing workload's own configuration or build
    (`correlate.points_at_workload`). An ordinary image deploy is not such evidence. Without a timeline there
    is no evidence either way, which is not the same as none."""
    if ctx.changes is None:
        return False
    return not any(points_at_workload(c) for c in ctx.changes)


def _refused(t: Record) -> bool:
    return t["signal"] == Signal.CONN_REFUSED and t["is_new"]


def _upstream(t: Record, ctx: Context) -> bool:
    # A dependency refusing connections, with nothing pointing at this workload, points away from it.
    return _refused(t) and _nothing_points_here(ctx)


# deploy_timeline


def _timeline(results: Results) -> list[dict[str, Any]] | None:
    data = next((d for r in results if (d := _data(r, "deploy_timeline")) is not None), None)
    return list(data["changes"]) if data is not None else None


def _app_crash_event(e: Event) -> bool:
    return e["reason"] == "BackOff" and not e["message"].startswith(_PULL_BACKOFF)


def _own_config_change(c: dict[str, Any]) -> bool:
    """A rollout of the failing workload that changed where it connects (an env var addressing a Service) or
    which ConfigMaps/Secrets it reads, with evidence for a config error."""
    connects = c.get("env_addresses_changed") or c.get("refs_changed")
    return (
        c["kind"] == "rollout"
        and bool(connects)
        and c["relation"] == "same_workload"
        and blameable(c, Category.CONFIG_ERROR)
    )


def _refused_after_config_change(result: ToolResult, ctx: Context) -> Match | None:
    """New refused connections right after a rollout changed where the workload connects (an env var whose
    old or new value addressed a Service) or which config it reads: the change most likely points it at the
    wrong address (a bad REDIS_ADDR), so the dependency is not the one to look at. A routine env change
    (LOG_LEVEL) or an edited ConfigMap of unknown contents does not qualify."""
    data = _data(result, "deploy_timeline")
    if data is None:
        return None
    change = next((c for c in data["changes"] if _own_config_change(c)), None)
    refused = next(
        (
            t
            for r in ctx.results
            if (d := _data(r, "loki_query")) is not None
            for t in d["templates"]
            if _refused(t)
        ),
        None,
    )
    if change is None or refused is None:
        return None
    what = ",".join(change.get("env_addresses_changed") or change["refs_changed"])
    observed = (
        f"deploy_timeline: {change['resource']} changed {what} at {change['at']} rank={change['score']:.2f}; "
        f"loki_query template {refused['template_id']} signal=conn-refused new"
    )
    kind, _, name = change["resource"].partition("/")
    return Match(observed, _as_culprit(kind, name))


def _changed_config(result: ToolResult, ctx: Context) -> Match | None:
    """A recent change to a ConfigMap the failing workload mounts or reads, while its containers crash."""
    data = _data(result, "deploy_timeline")
    if data is None:
        return None
    change = next(
        (c for c in data["changes"] if c["kind"] == "configmap" and blameable(c, Category.CONFIG_ERROR)),
        None,
    )
    crash = next((e for r in ctx.results for e in _events(r) if _app_crash_event(e)), None)
    if change is None or crash is None:
        return None
    observed = (
        f"deploy_timeline: {change['resource']} changed at {change['at']} rank={change['score']:.2f}, "
        f"read by the workload whose {crash['object']} shows {crash['reason']}"
    )
    kind, _, name = change["resource"].partition("/")
    return Match(observed, _as_culprit(kind, name))


# prom_query


def _on_metric(template: str, pred: Callable[[dict[str, Any]], bool]) -> Matcher:
    def match(result: ToolResult, _: Context) -> Match | None:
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
        _on_events(lambda e, _: e["reason"] == "FailedScheduling"),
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
    # Before upstream: refused connections the workload's own config change explains.
    Rule(
        Category.CONFIG_ERROR,
        0.55,
        _refused_after_config_change,
        "Wrong if the workload's previous env and config references fail to connect the same way.",
        "Compare the changed env vars and config references with the dependency's real address.",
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
        _on_events(_readiness_event),
        "Wrong if the readiness probe passes when run against the container.",
        "Check the readiness probe's path, port and timeout against what the container serves at startup.",
    ),
    Rule(
        Category.LIVENESS_PROBE,
        0.6,
        _on_events(_liveness_event),
        "Wrong if the liveness probe passes when run against the container.",
        "Check the liveness probe's path, port, timeout and initial delay against the container's startup.",
    ),
    # Before the bare crash loop it explains: a config change the crashing pods read.
    Rule(
        Category.CONFIG_ERROR,
        0.6,
        _changed_config,
        "Wrong if the containers crash the same way with the ConfigMap's previous contents.",
        "Diff the ConfigMap against its previous version and roll the change back or fix it.",
    ),
    Rule(
        Category.APP_CRASH,
        0.5,
        _on_events(lambda e, _: _app_crash_event(e)),
        "Wrong if the container's exits are caused by an OOM kill, a probe or a missing dependency.",
        "Read the crashing container's previous logs and exit code, and compare with the latest rollout.",
    ),
    Rule(
        Category.NODE_NOT_READY,
        0.7,
        _on_events(lambda e, _: e["reason"] == "NodeNotReady"),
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


def _matches(ctx: Context) -> Iterator[tuple[Rule, ToolResult, Match]]:
    # Rules are the outer loop: an earlier rule wins wherever its evidence sits in `results`.
    for rule in RULES:
        for result in ctx.results:
            found = rule.matches(result, ctx)
            if found is not None:
                yield rule, result, found


def _blamed(changes: list[dict[str, Any]], category: Category) -> str | None:
    """The highest-ranked change blameable for `category`, as a culprit."""
    change = next((c for c in changes if blameable(c, category)), None)
    if change is None:
        return None
    kind, _, name = change["resource"].partition("/")
    return _as_culprit(kind, name)


def diagnose(results: Results, ledger: FindingsLedger) -> Verdict:
    """The first rule matching anything in `results`, as a verdict citing a finding added to `ledger`. The
    ledger's clock is the investigation's time, against which container terminations are judged recent."""
    if not results:
        raise ValueError("the baseline needs at least one tool result")
    changes = _timeline(results)
    first = next(_matches(Context(results, ledger.now(), changes)), None)
    if first is None:
        return _unknown(results, ledger)
    rule, result, found = first
    # The rule's own evidence names the object first; a ranked change only fills the gap, and only with
    # evidence for this category.
    culprit = found.culprit if found.culprit is not None else _blamed(changes or [], rule.category)
    # Capped so the longest valid object name still fits a finding's claim.
    observed = found.observed[:_OBSERVED_MAX]
    finding = ledger.add(observed, result.ref)
    detail = observed.partition(": ")[2]
    return Verdict(
        primary_category=rule.category,
        confidence=rule.confidence,
        evidence_ids=[finding.id],
        falsifier=rule.falsifier,
        culprit=culprit,
        summary=f"Rules baseline: {rule.category} ({detail}).",
        recommendation=rule.recommendation,
        source="baseline",
    )
