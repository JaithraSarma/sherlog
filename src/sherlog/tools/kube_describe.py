"""`kube_describe`: a workload's or pod's spec and status, reduced to what diagnoses a failure.

Built field by field from the API objects, so anything not picked here never leaves the tool: annotations
(`kubectl.kubernetes.io/last-applied-configuration` embeds the whole manifest, env values included), env
values, exec probe commands and every ConfigMap or Secret value. Only the object and its pods are read.
"""

import re
from typing import TYPE_CHECKING, Any, Literal

from kubernetes.client import V1PodStatus
from pydantic import BaseModel, ConfigDict, Field

from sherlog.context.digest import digest_fields, join_capped
from sherlog.context.redact import env_names
from sherlog.context.sanitize import untrusted_field
from sherlog.errors import FrameworkError
from sherlog.k8s_names import OBJECT_NAME, TEMPLATE_HASH, Namespace, ObjectName

if TYPE_CHECKING:
    from sherlog.tools.registry import ToolContext

DESCRIPTION = (
    "Spec and status of a Deployment, StatefulSet, DaemonSet or Pod: replicas, conditions, current "
    "revision, containers (image, requests/limits, probes, env var names) and up to 10 pods, failing first, "
    "with phase, restarts, revision hash, waiting reason and last termination (reason, exit code, time). "
    "Without `kind`, the Deployment, StatefulSet or DaemonSet of that name. Annotations and env values are "
    "never returned."
)
MAX_PODS = 10
MESSAGE_MAX_CHARS = 160
_FIELD_MAX_CHARS = 64
_PHASES = frozenset({"Pending", "Running", "Succeeded", "Failed", "Unknown"})
_STATUSES = frozenset({"True", "False", "Unknown"})
# Reasons and condition types are CamelCase identifiers when the kubelet or a controller sets them.
_IDENT = re.compile(r"[A-Z][A-Za-z0-9]{0,63}")
_REVISION = re.compile(r"[0-9]{1,10}")
_LABEL_VALUE = re.compile(r"[a-z0-9](?:[-a-z0-9]*[a-z0-9])?")
IMAGE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/:@-]{0,254}")
_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_.-]{0,127}")
_RESOURCE_NAME = re.compile(r"[a-z0-9][a-z0-9./-]{0,62}")
QUANTITY = re.compile(r"[0-9]+(?:\.[0-9]+)?(?:[eE][0-9]+|[a-zA-Z]{1,2})?")
_REVISION_ANNOTATION = "deployment.kubernetes.io/revision"
_DIGEST_PODS = 6


class KubeDescribeArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    namespace: Namespace = Field(description="Namespace of the object.")
    kind: Literal["Deployment", "StatefulSet", "DaemonSet", "Pod"] | None = Field(
        default=None,
        description="Object kind; omit to find the Deployment, StatefulSet or DaemonSet by name.",
    )
    name: ObjectName = Field(description="Object name.")


def _ident(value: str | None) -> str | None:
    if not value:
        return None
    return value if _IDENT.fullmatch(value) else untrusted_field(value, _FIELD_MAX_CHARS)


def _name(value: str | None, pattern: re.Pattern[str] = OBJECT_NAME, max_len: int = 253) -> str | None:
    """`value` when it has the shape Kubernetes gives it, else None: these fields are only worth showing
    when they can be trusted as names."""
    return value if value and len(value) <= max_len and pattern.fullmatch(value) else None


def _message(value: str | None) -> str:
    return untrusted_field(value or "", MESSAGE_MAX_CHARS)


def _quantities(values: dict[str, Any] | None) -> dict[str, str]:
    return {
        key: str(value)
        for key, value in sorted((values or {}).items())
        if _RESOURCE_NAME.fullmatch(key) and QUANTITY.fullmatch(str(value))
    }


def _probe(probe: Any) -> dict[str, Any] | None:
    if probe is None:
        return None
    path, port, action = None, None, "unknown"
    if probe.http_get is not None:
        action, port = "http", probe.http_get.port
        path = untrusted_field(probe.http_get.path or "/", _FIELD_MAX_CHARS)
    elif probe.tcp_socket is not None:
        action, port = "tcp", probe.tcp_socket.port
    elif probe.grpc is not None:
        action, port = "grpc", probe.grpc.port
    elif probe._exec is not None:
        # The command line is not shown: it is where credentials end up (curl -u, mysql -p).
        action = "exec"
    return {
        "action": action,
        "path": path,
        "port": None if port is None else untrusted_field(str(port), _FIELD_MAX_CHARS),
        "initial_delay_s": probe.initial_delay_seconds,
        "period_s": probe.period_seconds,
        "timeout_s": probe.timeout_seconds,
        "failure_threshold": probe.failure_threshold,
    }


def _env_from(sources: list[Any] | None) -> list[str]:
    refs = []
    for source in sources or []:
        for kind, ref in (("configmap", source.config_map_ref), ("secret", source.secret_ref)):
            name = _name(ref.name if ref is not None else None)
            if name is not None:
                refs.append(f"{kind}/{name}")
    return refs


def _container(c: Any, init: bool) -> dict[str, Any]:
    names = env_names([e.to_dict() for e in c.env or []])
    resources = c.resources
    return {
        "name": _name(c.name, _LABEL_VALUE, 63) or untrusted_field(c.name or "", _FIELD_MAX_CHARS),
        "init": init,
        "image": _name(c.image, IMAGE, 255) or untrusted_field(c.image or "", MESSAGE_MAX_CHARS),
        "requests": _quantities(resources.requests if resources else None),
        "limits": _quantities(resources.limits if resources else None),
        "probes": {
            "liveness": _probe(c.liveness_probe),
            "readiness": _probe(c.readiness_probe),
            "startup": _probe(c.startup_probe),
        },
        # Names only, through the one helper that guarantees it.
        "env_names": [n if _ENV_NAME.fullmatch(n) else untrusted_field(n, _FIELD_MAX_CHARS) for n in names],
        "env_from": _env_from(c.env_from),
    }


def _container_state(s: Any, init: bool) -> dict[str, Any]:
    waiting = s.state.waiting if s.state else None
    last = s.last_state.terminated if s.last_state else None
    return {
        "name": _name(s.name, _LABEL_VALUE, 63) or untrusted_field(s.name or "", _FIELD_MAX_CHARS),
        "init": init,
        "ready": bool(s.ready),
        "restarts": s.restart_count or 0,
        "waiting_reason": _ident(waiting.reason) if waiting else None,
        "waiting_message": _message(waiting.message) if waiting else "",
        "last_terminated_reason": _ident(last.reason) if last else None,
        "last_exit_code": last.exit_code if last else None,
        "last_finished_at": last.finished_at.isoformat() if last and last.finished_at else None,
        "last_message": _message(last.message) if last else "",
    }


def revision_hash_of(labels: dict[str, str] | None) -> str | None:
    """The pod template hash (Deployments) or controller revision hash in `labels`, when well-formed."""
    labels = labels or {}
    template_hash = _name(labels.get("pod-template-hash"), TEMPLATE_HASH)
    return template_hash or _name(labels.get("controller-revision-hash"), _LABEL_VALUE, 63)


def _pod(p: Any) -> dict[str, Any]:
    # A pod just created can have no status yet; it is then simply not ready, with nothing to report.
    status = p.status if p.status is not None else V1PodStatus()
    states = [_container_state(s, True) for s in (status.init_container_statuses or [])] + [
        _container_state(s, False) for s in (status.container_statuses or [])
    ]
    phase = status.phase if status.phase in _PHASES else "Unknown"
    ready_condition = next((c for c in status.conditions or [] if c.type == "Ready"), None)
    if ready_condition is not None:
        ready = ready_condition.status == "True"
    else:
        # No conditions yet (not scheduled, or a minimal object): judge by the containers themselves.
        main = [s for s in states if not s["init"]]
        ready = bool(main) and all(s["ready"] for s in main) and not any(s["waiting_reason"] for s in states)
    return {
        "name": p.metadata.name,
        "phase": phase,
        "revision_hash": revision_hash_of(p.metadata.labels),
        "node": _name(p.spec.node_name if p.spec else None),
        "ready": ready,
        "restarts": sum(s["restarts"] for s in states),
        "containers": states,
    }


def _conditions(conditions: list[Any] | None) -> list[dict[str, Any]]:
    return [
        {
            "type": _ident(c.type) or "",
            "status": c.status if c.status in _STATUSES else "Unknown",
            "reason": _ident(c.reason),
            "message": _message(c.message),
        }
        for c in conditions or []
    ]


def annotation_revision(obj: Any) -> str | None:
    """A ReplicaSet's or Deployment's `deployment.kubernetes.io/revision`, when it is a number."""
    # Read in code and held to digits; the annotation itself, like every other, is never returned.
    value = (obj.metadata.annotations or {}).get(_REVISION_ANNOTATION)
    return value if value and _REVISION.fullmatch(value) else None


def _current_replicaset(replicasets: list[Any]) -> Any | None:
    numbered = [(int(r), rs) for rs in replicasets if (r := annotation_revision(rs)) is not None]
    return max(numbered, key=lambda pair: pair[0])[1] if numbered else None


def _replicas(kind: str, obj: Any) -> dict[str, int | None]:
    status = obj.status
    if status is None:
        return {"desired": obj.spec.replicas, "ready": None, "updated": None, "available": None}
    if kind == "DaemonSet":
        return {
            "desired": status.desired_number_scheduled,
            "ready": status.number_ready,
            "updated": status.updated_number_scheduled,
            "available": status.number_available,
        }
    return {
        "desired": obj.spec.replicas,
        "ready": status.ready_replicas or 0,
        "updated": status.updated_replicas or 0,
        "available": status.available_replicas or 0,
    }


def _revision(kind: str, obj: Any, replicasets: list[Any]) -> tuple[str | None, str | None]:
    """(revision number, pod template hash) of what the controller is rolling out now."""
    if kind == "Deployment":
        current = _current_replicaset(replicasets)
        if current is None:
            return None, None
        return annotation_revision(current), revision_hash_of(current.metadata.labels)
    if kind == "StatefulSet" and obj.status is not None:
        return None, _name(obj.status.update_revision, _LABEL_VALUE, 63)
    # A DaemonSet's current hash lives on a ControllerRevision, which is not worth an extra read: its pods
    # carry their own hash.
    return None, None


def _sort_key(p: dict[str, Any]) -> tuple[bool, int, str]:
    return (p["ready"], -p["restarts"], p["name"])


async def handle(args: KubeDescribeArgs, ctx: "ToolContext") -> dict[str, Any]:
    """The object named by `args` and up to 10 of its pods, not-ready and most-restarted first."""
    if ctx.kube is None:
        raise FrameworkError("kube_describe needs Kubernetes access and none is configured")
    if args.kind == "Pod":
        pod = await ctx.kube.read_pod(args.namespace, args.name)
        kind, replicas, conditions = "Pod", None, _conditions(pod.status.conditions if pod.status else None)
        revision, template_hash = None, revision_hash_of(pod.metadata.labels)
        spec, pods = pod.spec, [pod]
    else:
        kind, obj = await ctx.kube.read_workload(args.namespace, args.name, args.kind)
        replicasets, pods = await ctx.kube.owned(kind, obj, args.namespace)
        replicas = _replicas(kind, obj)
        conditions = _conditions(obj.status.conditions if obj.status else None)
        revision, template_hash = _revision(kind, obj, replicasets)
        spec = obj.spec.template.spec
    rows = sorted((_pod(p) for p in pods), key=_sort_key)
    return {
        "namespace": args.namespace,
        "kind": kind,
        "name": args.name,
        "replicas": replicas,
        "revision": revision,
        "pod_template_hash": template_hash,
        "conditions": conditions,
        # Init containers first, as they run: one that never completes blocks the rest.
        "containers": [_container(c, True) for c in spec.init_containers or []]
        + [_container(c, False) for c in spec.containers or []],
        "pods_total": len(rows),
        "truncated": len(rows) > MAX_PODS,
        "pods": rows[:MAX_PODS],
    }


def _container_line(c: dict[str, Any]) -> str:
    def pairs(values: dict[str, str]) -> str:
        return " ".join(f"{k}={v}" for k, v in values.items()) or "-"

    probes = ",".join(f"{kind}:{p['action']}" for kind, p in c["probes"].items() if p is not None) or "-"
    name = c["name"] + (" (init)" if c["init"] else "")
    return (
        f"container {name} image={c['image']} requests {pairs(c['requests'])} limits {pairs(c['limits'])} "
        f"probes={probes} env={len(c['env_names'])}"
        + (f" env_from={','.join(c['env_from'])}" if c["env_from"] else "")
    )


def _state_text(s: dict[str, Any]) -> str:
    text = s["name"] + (" (init)" if s["init"] else "")
    text += " " + digest_fields(
        waiting=s["waiting_reason"],
        last=s["last_terminated_reason"],
        exit=s["last_exit_code"],
        at=s["last_finished_at"],
    )
    if s["waiting_message"]:
        text += f' msg="{s["waiting_message"]}"'
    return text.rstrip()


def digest(data: dict[str, Any]) -> str:
    """Header with replicas and revision, conditions that are not True, containers, then the first pods."""
    head = f"kube_describe {data['kind']} {data['namespace']}/{data['name']}:"
    replicas = data["replicas"] or {}
    fields = digest_fields(**replicas, revision=data["revision"], hash=data["pod_template_hash"])
    lines = [f"{head} {fields}".rstrip()]
    lines.extend(
        f"condition {c['type']}={c['status']} {c['reason'] or ''} {c['message']}".rstrip()
        for c in data["conditions"]
        if c["status"] != "True"
    )
    lines.extend(_container_line(c) for c in data["containers"])
    lines.append(
        f"pods: {data['pods_total']}" + (f" (showing {len(data['pods'])})" if data["truncated"] else "")
    )
    for p in data["pods"][:_DIGEST_PODS]:
        fields = digest_fields(
            phase=p["phase"], ready=p["ready"], restarts=p["restarts"], rev=p["revision_hash"], node=p["node"]
        )
        states = "; ".join(_state_text(s) for s in p["containers"])
        lines.append(f"pod {p['name']} {fields} | {states}")
    return join_capped(lines)
