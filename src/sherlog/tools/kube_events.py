"""`kube_events`: recent Kubernetes events in a namespace, optionally narrowed to one workload."""

import re
from collections import Counter
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, ConfigDict, Field

from sherlog.context.digest import join_capped
from sherlog.context.sanitize import untrusted_field
from sherlog.errors import FrameworkError
from sherlog.k8s_names import OBJECT_NAME, Namespace, ObjectName

if TYPE_CHECKING:
    from sherlog.tools.registry import ToolContext

DESCRIPTION = (
    "Recent Kubernetes events (Warning first, then newest) in a namespace. With `workload`, only events "
    "about that Deployment/StatefulSet/DaemonSet, its ReplicaSets and its pods. Reasons such as OOMKilling, "
    "BackOff, FailedScheduling, Unhealthy and Failed point at the failure mode."
)
MAX_EVENTS = 50
MESSAGE_MAX_CHARS = 160
_FIELD_MAX_CHARS = 64
_EVENT_TYPES = frozenset({"Normal", "Warning"})
# Controllers set reasons as CamelCase identifiers; anyone allowed to create events can set anything else.
_REASON = re.compile(r"[A-Z][A-Za-z0-9]{0,63}")
_DIGEST_EVENTS = 10
_DIGEST_REASONS = 10


class KubeEventsArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    namespace: Namespace = Field(description="Namespace to read events from.")
    workload: ObjectName | None = Field(
        default=None, description="Deployment, StatefulSet or DaemonSet name; omit for the whole namespace."
    )
    since_minutes: int = Field(
        default=60, ge=1, le=360, description="Only events seen in the last N minutes."
    )


def last_seen(ev: Any) -> datetime | None:
    """When an event last occurred, from whichever of its time fields the emitter filled in."""
    series_last = ev.series.last_observed_time if ev.series else None
    created = ev.metadata.creation_timestamp if ev.metadata else None
    return ev.last_timestamp or series_last or ev.event_time or created


def _reason(reason: str) -> str:
    return reason if _REASON.fullmatch(reason) else untrusted_field(reason, _FIELD_MAX_CHARS)


def _object(kind: str, name: str) -> str:
    safe_name = name if OBJECT_NAME.fullmatch(name) and len(name) <= 253 else untrusted_field(name, 160)
    return f"{untrusted_field(kind, _FIELD_MAX_CHARS)}/{safe_name}"


def _row(ev: Any, last: datetime) -> dict[str, Any]:
    ref = ev.involved_object
    first = ev.first_timestamp or ev.event_time or last
    count = ev.count or (ev.series.count if ev.series else None) or 1
    return {
        # Every event field is writable by whoever may create events, so each is held to its expected shape.
        "type": ev.type if ev.type in _EVENT_TYPES else "Other",
        "reason": _reason(ev.reason or ""),
        "object": _object(ref.kind or "", ref.name or ""),
        # Event messages can carry attacker-chosen text (image names, probe output).
        "message": untrusted_field(ev.message or "", MESSAGE_MAX_CHARS),
        "count": count,
        "first_seen": first.isoformat(),
        "last_seen": last.isoformat(),
    }


async def handle(args: KubeEventsArgs, ctx: "ToolContext") -> dict[str, Any]:
    """Events matching `args`, sorted and capped at 50, with per-reason occurrence counts over all matches."""
    if ctx.kube is None:
        raise FrameworkError("kube_events needs Kubernetes access and none is configured")
    events = await ctx.kube.list_events(args.namespace)
    workload = await ctx.kube.resolve_workload(args.namespace, args.workload) if args.workload else None
    cutoff = ctx.clock() - timedelta(minutes=args.since_minutes)

    matched: list[tuple[datetime, dict[str, Any]]] = []
    for ev in events:
        last = last_seen(ev)
        if last is None or last < cutoff:
            continue
        ref = ev.involved_object
        if workload is not None and not workload.covers(ref.kind or "", ref.name or ""):
            continue
        matched.append((last, _row(ev, last)))

    # Ties broken on the row itself so the order (and every digest built from it) is deterministic.
    matched.sort(key=lambda m: (m[1]["type"] != "Warning", -m[0].timestamp(), m[1]["object"], m[1]["reason"]))
    rows = [row for _, row in matched]
    by_reason: Counter[str] = Counter()
    for row in rows:
        by_reason[row["reason"]] += row["count"]
    return {
        "namespace": args.namespace,
        "workload": args.workload,
        "since_minutes": args.since_minutes,
        "total": len(rows),
        "truncated": len(rows) > MAX_EVENTS,
        "by_reason": dict(sorted(by_reason.items())),
        "events": rows[:MAX_EVENTS],
    }


def digest(data: dict[str, Any]) -> str:
    """Header, occurrence counts by reason, then the first 10 events."""
    events = data["events"]
    occurrences = sum(data["by_reason"].values())
    header = (
        f"kube_events namespace={data['namespace']} workload={data['workload'] or '-'} "
        f"last {data['since_minutes']}m: {data['total']} events, {occurrences} occurrences"
    )
    if data["total"] > len(events):
        header += f" (showing {len(events)})"
    lines = [header]
    reasons = sorted(data["by_reason"].items(), key=lambda kv: (-kv[1], kv[0]))
    if reasons:
        shown = ", ".join(f"{reason}={count}" for reason, count in reasons[:_DIGEST_REASONS])
        more = len(reasons) - _DIGEST_REASONS
        lines.append(f"by reason: {shown}" + (f", +{more} more" if more > 0 else ""))
    lines.extend(
        f"{e['type']} {e['reason']} {e['object']} x{e['count']} last {e['last_seen']}: {e['message']}"
        for e in events[:_DIGEST_EVENTS]
    )
    return join_capped(lines)
