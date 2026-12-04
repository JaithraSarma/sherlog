"""`dependency_graph`: what a workload depends on and what depends on it, within its namespace.

Edges come from Service selectors matched against pod template labels, Ingress backends, the workload's
ownerReferences, and env vars whose values name a Service (`redis-cart:6379`, `redis-cart.shop.svc:6379`,
`http://cart/api`). Env values are read here, in code, only to match them against the namespace's Service
names: a value is never returned, stored or logged, and only names that came from the API leave the tool.
The namespace graph is cached for 60 s on the tool context, since `deploy_timeline` builds the same one.
"""

import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel, ConfigDict

from sherlog.context.digest import join_capped
from sherlog.errors import FrameworkError, ToolError
from sherlog.k8s_names import OBJECT_NAME, Namespace, ObjectName
from sherlog.tools.kube import Kube

if TYPE_CHECKING:
    from sherlog.tools.registry import ToolContext

DESCRIPTION = (
    "A workload's direct upstream and downstream dependencies in its namespace, from env vars, Service "
    "selectors, Ingresses and owners."
)
GRAPH_TTL = timedelta(seconds=60)
_KIND = re.compile(r"[A-Z][A-Za-z0-9]{0,63}")
_LABEL = r"[a-z0-9](?:[-a-z0-9]*[a-z0-9])?"
# `<svc>[.<ns>[.svc...]]:<port>`, not preceded by anything that would make it part of a longer name.
_HOST_PORT = re.compile(rf"(?<![\w.@-])({_LABEL}(?:\.{_LABEL})*):[0-9]{{1,5}}\b")
# The host of a URL, after any userinfo (which is skipped, never captured).
_URL_HOST = re.compile(rf"\b[a-z][a-z0-9+.-]*://(?:[^@/\s]*@)?({_LABEL}(?:\.{_LABEL})*)")
_WORKLOAD_ORDER = ("Deployment", "StatefulSet", "DaemonSet")


class DependencyGraphArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    namespace: Namespace
    workload: ObjectName


@dataclass(frozen=True)
class WorkloadNode:
    kind: str
    name: str
    pod_labels: frozenset[tuple[str, str]]
    # ConfigMaps the pod template mounts or reads env from.
    configmaps: frozenset[str]

    @property
    def resource(self) -> str:
        return f"{self.kind.lower()}/{self.name}"


@dataclass(frozen=True)
class NamespaceGraph:
    namespace: str
    workloads: dict[str, WorkloadNode]
    # (dependent, dependency, via): the dependent calls, or is controlled by, the dependency.
    edges: frozenset[tuple[str, str, str]]
    # Service names in the namespace, for matching addresses in env values.
    services: frozenset[str] = frozenset()

    def find(self, name: str) -> WorkloadNode | None:
        """The Deployment, StatefulSet or DaemonSet called `name`, tried in that order."""
        for kind in _WORKLOAD_ORDER:
            node = self.workloads.get(f"{kind.lower()}/{name}")
            if node is not None:
                return node
        return None

    def upstream(self, resource: str) -> list[dict[str, str]]:
        return sorted(({"resource": d, "via": v} for s, d, v in self.edges if s == resource), key=_order)

    def downstream(self, resource: str) -> list[dict[str, str]]:
        return sorted(({"resource": s, "via": v} for s, d, v in self.edges if d == resource), key=_order)

    def neighbours(self, resource: str, direction: Literal["upstream", "downstream"]) -> frozenset[str]:
        """Everything one edge away from `resource`: what it calls or is controlled by (upstream), or what
        calls or routes to it (downstream)."""
        if direction == "upstream":
            return frozenset(d for s, d, _ in self.edges if s == resource)
        return frozenset(s for s, d, _ in self.edges if d == resource)


def _order(edge: dict[str, str]) -> tuple[str, str]:
    return edge["resource"], edge["via"]


def _name(value: str | None) -> str | None:
    return value if value and len(value) <= 253 and OBJECT_NAME.fullmatch(value) else None


def secrets_of(obj: Any) -> frozenset[str]:
    """Secret names a workload's pod template references (volumes, projected volumes, envFrom, env
    `secretKeyRef`). Names only, from the template: no Secret is read."""
    spec = obj.spec.template.spec
    if spec is None:
        return frozenset()
    names: set[str | None] = set()
    for volume in spec.volumes or []:
        if volume.secret is not None:
            names.add(volume.secret.secret_name)
        if volume.projected is not None:
            names.update(s.secret.name for s in volume.projected.sources or [] if s.secret is not None)
    for c in (spec.init_containers or []) + (spec.containers or []):
        names.update(s.secret_ref.name for s in c.env_from or [] if s.secret_ref is not None)
        for e in c.env or []:
            ref = e.value_from.secret_key_ref if e.value_from is not None else None
            if ref is not None:
                names.add(ref.name)
    return frozenset(n for n in map(_name, names) if n is not None)


def configmaps_of(obj: Any) -> frozenset[str]:
    """ConfigMaps a workload's pod template references: volumes (plain and projected), envFrom and env
    `configMapKeyRef`."""
    spec = obj.spec.template.spec
    if spec is None:
        return frozenset()
    names: set[str | None] = set()
    for volume in spec.volumes or []:
        if volume.config_map is not None:
            names.add(volume.config_map.name)
        if volume.projected is not None:
            names.update(
                s.config_map.name for s in volume.projected.sources or [] if s.config_map is not None
            )
    for c in (spec.init_containers or []) + (spec.containers or []):
        names.update(s.config_map_ref.name for s in c.env_from or [] if s.config_map_ref is not None)
        for e in c.env or []:
            ref = e.value_from.config_map_key_ref if e.value_from is not None else None
            if ref is not None:
                names.add(ref.name)
    return frozenset(n for n in map(_name, names) if n is not None)


def service_hosts(value: str, namespace: str, services: frozenset[str]) -> set[str]:
    """Service names in `namespace` that `value` addresses. Only names from `services` come out, so nothing
    of the value itself can."""
    found = set()
    text = value.lower()
    for host in [m.group(1) for m in _HOST_PORT.finditer(text)] + [
        m.group(1) for m in _URL_HOST.finditer(text)
    ]:
        first, *rest = host.split(".")
        # `svc`, `svc.<ns>` or `svc.<ns>.svc[.<domain>]`; another namespace's Service is not this graph's.
        if rest and (rest[0] != namespace or (len(rest) > 1 and rest[1] != "svc")):
            continue
        if first in services:
            found.add(first)
    return found


def _env_values(obj: Any) -> list[str]:
    spec = obj.spec.template.spec
    if spec is None:
        return []
    containers = (spec.init_containers or []) + (spec.containers or [])
    return [e.value for c in containers for e in c.env or [] if isinstance(e.value, str)]


def _owners(obj: Any) -> list[str]:
    owners = []
    for ref in obj.metadata.owner_references or []:
        name = _name(ref.name)
        if ref.kind and _KIND.fullmatch(ref.kind) and name is not None:
            owners.append(f"{ref.kind.lower()}/{name}")
    return owners


def _ingress_backends(ing: Any) -> set[str]:
    spec = ing.spec
    if spec is None:
        return set()
    backends = [spec.default_backend] + [
        path.backend for rule in spec.rules or [] if rule.http is not None for path in rule.http.paths or []
    ]
    return {b.service.name for b in backends if b is not None and b.service is not None}


async def _build(kube: Kube, namespace: str) -> NamespaceGraph:
    nodes: dict[str, WorkloadNode] = {}
    objects: dict[str, Any] = {}
    for kind, obj in await kube.list_workloads(namespace):
        name = _name(obj.metadata.name)
        if name is None:
            continue
        labels = (obj.spec.template.metadata.labels if obj.spec.template.metadata else None) or {}
        node = WorkloadNode(kind, name, frozenset(labels.items()), configmaps_of(obj))
        nodes[node.resource] = node
        objects[node.resource] = obj

    selects: dict[str, set[str]] = {}
    for svc in await kube.list_services(namespace):
        name = _name(svc.metadata.name)
        selector = (svc.spec.selector if svc.spec else None) or {}
        if name is None:
            continue
        # A selector-less Service has hand-managed endpoints: it selects no workload here.
        selects[name] = {r for r, n in nodes.items() if selector and set(selector.items()) <= n.pod_labels}

    edges: set[tuple[str, str, str]] = set()
    for svc, targets in selects.items():
        edges.update((f"service/{svc}", target, "selector") for target in targets)
    services = frozenset(selects)
    for resource, obj in objects.items():
        edges.update((resource, owner, "owner") for owner in _owners(obj))
        for value in _env_values(obj):
            for svc in service_hosts(value, namespace, services):
                edges.add((resource, f"service/{svc}", "env"))
                edges.update((resource, t, "env") for t in selects[svc] if t != resource)
    for ing in await kube.list_ingresses(namespace):
        name = _name(ing.metadata.name)
        if name is None:
            continue
        for svc in _ingress_backends(ing) & services:
            edges.add((f"ingress/{name}", f"service/{svc}", "ingress"))
            edges.update((f"ingress/{name}", t, "ingress") for t in selects[svc])
    return NamespaceGraph(namespace, nodes, frozenset(edges), services)


async def namespace_graph(ctx: "ToolContext", kube: Kube, namespace: str) -> NamespaceGraph:
    """The dependency graph of `namespace` read through `kube` (the context's, already checked), rebuilt at
    most once a minute per tool context."""
    now: datetime = ctx.clock()
    cached = ctx.graph_cache.get(namespace)
    if cached is not None and now < cached[0]:
        return cached[1]
    graph = await _build(kube, namespace)
    ctx.graph_cache[namespace] = (now + GRAPH_TTL, graph)
    return graph


async def handle(args: DependencyGraphArgs, ctx: "ToolContext") -> dict[str, Any]:
    """The workload's direct upstream and downstream edges, sorted by resource."""
    if ctx.kube is None:
        raise FrameworkError("dependency_graph needs Kubernetes access and none is configured")
    graph = await namespace_graph(ctx, ctx.kube, args.namespace)
    node = graph.find(args.workload)
    if node is None:
        raise ToolError(
            f"no Deployment, StatefulSet or DaemonSet named {args.workload} in namespace {args.namespace}"
        )
    return {
        "namespace": args.namespace,
        "workload": args.workload,
        "kind": node.kind,
        "upstream": graph.upstream(node.resource),
        "downstream": graph.downstream(node.resource),
    }


def digest(data: dict[str, Any]) -> str:
    """Header with counts, then one line per direction."""

    def edges(items: list[dict[str, str]]) -> str:
        return ", ".join(f"{e['resource']} ({e['via']})" for e in items) or "-"

    return join_capped(
        [
            f"dependency_graph {data['kind']} {data['namespace']}/{data['workload']}: "
            f"{len(data['upstream'])} upstream, {len(data['downstream'])} downstream",
            f"upstream: {edges(data['upstream'])}",
            f"downstream: {edges(data['downstream'])}",
        ]
    )
