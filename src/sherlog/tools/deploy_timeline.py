"""`deploy_timeline`: recent changes in a namespace, ranked by how likely each caused the incident.

Sources (ADR 0007): ReplicaSet revisions for rollouts (Helm upgrades show up here too), ConfigMaps through a
metadata-only list (their data is never fetched), HPA rescales, scale changes and node events from the
event stream (which keeps about an hour), and GitHub deployments and workflow runs for the configured
repos. Secrets are never read, so a Secret change is invisible. Every change names its object as
`kind/name`, the form verdict culprits take, and every summary is code-built from validated fields or
whitelisted. `correlate.rank` does the scoring.

A source that refuses us (RBAC on the `default` namespace's node events, a GitHub rate limit) is reported
in `skipped` rather than failing the whole timeline.
"""

import re
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from sherlog.context.digest import cap_digest, digest_fields, join_capped
from sherlog.context.sanitize import untrusted_field
from sherlog.correlate import MAX_RANKED, Change, Ranked, Relation, rank
from sherlog.errors import FrameworkError, ToolError
from sherlog.integrations.github import GitHubClient
from sherlog.k8s_names import OBJECT_NAME, Namespace, ObjectName
from sherlog.tools.dependency_graph import NamespaceGraph, WorkloadNode, namespace_graph
from sherlog.tools.kube import Kube
from sherlog.tools.kube_describe import IMAGE, QUANTITY, annotation_revision, revision_hash_of
from sherlog.tools.kube_events import last_seen

if TYPE_CHECKING:
    from sherlog.tools.registry import ToolContext

DESCRIPTION = (
    "Changes in a namespace over the last `lookback_hours` (default 24): rollouts (ReplicaSet revisions, "
    "with image and resource diffs), ConfigMap edits, HPA rescales, scale changes, node events and GitHub "
    "deployments, ranked by likelihood of causing the incident: score = 0.4 proximity to `alert_start` + "
    "0.3 blast radius (same workload, direct dependency, same namespace) + 0.3 whether the failing pods run "
    "only the new revision. Top 10. Secret changes are not visible."
)
SUMMARY_MAX = 160
# A Deployment scales its ReplicaSets while it rolls out; scaling within this long of a new ReplicaSet is
# that rollout, not a scale change of its own.
ROLLOUT_SCALING = timedelta(minutes=15)
NODE_REASONS = frozenset(
    {
        "NodeNotReady",
        "Rebooted",
        "NodeHasDiskPressure",
        "NodeHasMemoryPressure",
        "NodeHasPIDPressure",
        "NodeNotSchedulable",
        "EvictionThresholdMet",
    }
)
_MANAGER = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,63}")
_NEW_SIZE = re.compile(r"New size: ([0-9]{1,6})")
_SCALED = re.compile(r"^Scaled (up|down) replica set \S+ (?:from [0-9]{1,6} )?to ([0-9]{1,6})")
_REPO_SLUG = re.compile(r"[^a-z0-9.-]+")
_DIGEST_CHANGES = 10


class DeployTimelineArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    namespace: Namespace = Field(description="Namespace to read changes from.")
    workload: ObjectName | None = Field(
        default=None,
        description="The failing Deployment, StatefulSet or DaemonSet, for blast radius and revision faults.",
    )
    lookback_hours: int = Field(default=24, ge=1, le=72, description="How far back to look for changes.")
    alert_start: AwareDatetime | None = Field(
        default=None, description="When the alert started (default now); later changes get no proximity."
    )


def _name(value: str | None) -> str | None:
    return value if value and len(value) <= 253 and OBJECT_NAME.fullmatch(value) else None


def _iso(at: datetime) -> str:
    return at.astimezone(UTC).isoformat()


class _Relations:
    """How a changed object relates to the failing workload: the blast-radius tier."""

    def __init__(self, graph: NamespaceGraph, target: WorkloadNode | None, nodes: frozenset[str]) -> None:
        self.target = target
        self.neighbours = graph.neighbours(target.resource) if target else frozenset()
        self.neighbour_configmaps = frozenset(
            cm for r in self.neighbours if r in graph.workloads for cm in graph.workloads[r].configmaps
        )
        self.nodes = nodes

    def of(self, resource: str) -> Relation:
        if self.target is None:
            return "same_namespace"
        if resource == self.target.resource:
            return "same_workload"
        return "direct" if resource in self.neighbours else "same_namespace"

    def configmap(self, name: str) -> Relation:
        # A ConfigMap the failing pods mount or read env from is an input of the workload itself.
        if self.target is not None and name in self.target.configmaps:
            return "same_workload"
        return "direct" if name in self.neighbour_configmaps else self.of(f"configmap/{name}")

    def hpa(self, name: str) -> Relation:
        # Not read: an HPA is conventionally named after the workload it scales.
        return "same_workload" if self.target is not None and name == self.target.name else "same_namespace"

    def node(self, name: str) -> Relation:
        return "direct" if name in self.nodes else "other"


def _containers(rs: Any) -> dict[str, Any]:
    spec = rs.spec.template.spec if rs.spec and rs.spec.template else None
    return {c.name: c for c in (spec.containers if spec else None) or [] if c.name}


def _image(c: Any) -> str:
    image = c.image or ""
    return image if IMAGE.fullmatch(image) else untrusted_field(image, SUMMARY_MAX)


def _limits(c: Any) -> dict[str, str]:
    resources = c.resources
    found = {}
    for kind, values in (
        ("requests", resources.requests if resources else None),
        ("limits", resources.limits if resources else None),
    ):
        for key in ("cpu", "memory"):
            value = str((values or {}).get(key, ""))
            if QUANTITY.fullmatch(value):
                found[f"{kind} {key}"] = value
    return found


def _rollout(deploy: str, revision: str, rs: Any, previous: Any | None, relation: Relation) -> Change:
    """One revision of `deploy`, diffed against the revision before it."""
    diffs = []
    image_from = image_to = None
    old = _containers(previous) if previous is not None else {}
    for name, c in sorted(_containers(rs).items()):
        before = old.get(name)
        if before is None:
            continue
        if _image(before) != _image(c):
            # The last path segment keeps the tag inside the summary cap; the full references are fields.
            diffs.append(f"image {_image(before).rsplit('/', 1)[-1]} -> {_image(c).rsplit('/', 1)[-1]}")
            if image_to is None:
                image_from, image_to = _image(before), _image(c)
        was, now = _limits(before), _limits(c)
        diffs.extend(
            f"{key} {was.get(key, '-')} -> {now.get(key, '-')}"
            for key in sorted(was.keys() | now.keys())
            if was.get(key) != now.get(key)
        )
    detail = (
        "; ".join(diffs)
        if diffs
        else ("first revision" if previous is None else "no image or resource change")
    )
    return Change(
        id=f"rollout:{rs.metadata.name}",
        kind="rollout",
        at=rs.metadata.creation_timestamp,
        resource=f"deployment/{deploy}",
        # Every part is validated (names, revision digits, quantities) or already whitelisted (odd images).
        summary=cap_digest(f"deployment/{deploy} revision {revision}: {detail}", SUMMARY_MAX),
        relation=relation,
        revision_hash=revision_hash_of(rs.metadata.labels),
        revision=revision,
        image_from=image_from,
        image_to=image_to,
    )


def _deployment_of(rs: Any) -> str | None:
    for ref in rs.metadata.owner_references or []:
        if ref.kind == "Deployment":
            return _name(ref.name)
    return None


def _rollouts(
    replicasets: list[Any], since: datetime, rel: _Relations
) -> tuple[list[Change], dict[str, list[datetime]]]:
    """Rollouts since `since`, and every ReplicaSet creation time per Deployment (to tell scale changes
    from rollouts)."""
    revisions: dict[str, list[tuple[int, Any]]] = {}
    for rs in replicasets:
        deploy, revision = _deployment_of(rs), annotation_revision(rs)
        if deploy is not None and revision is not None and rs.metadata.creation_timestamp is not None:
            revisions.setdefault(deploy, []).append((int(revision), rs))
    changes = []
    created: dict[str, list[datetime]] = {}
    for deploy, numbered in revisions.items():
        numbered.sort(key=lambda pair: pair[0])
        created[deploy] = [rs.metadata.creation_timestamp for _, rs in numbered]
        for i, (revision, rs) in enumerate(numbered):
            # A rollback re-labels an old ReplicaSet with a new revision but keeps its creation time, so it
            # is not seen here (ADR 0007).
            if rs.metadata.creation_timestamp >= since:
                previous = numbered[i - 1][1] if i > 0 else None
                changes.append(_rollout(deploy, str(revision), rs, previous, rel.of(f"deployment/{deploy}")))
    return changes, created


def _time(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        at = datetime.fromisoformat(value)
    except ValueError:
        return None
    return at if at.tzinfo is not None else None


def _configmaps(items: list[dict[str, Any]], since: datetime, rel: _Relations) -> list[Change]:
    """ConfigMaps last written since `since`: the newest of creation and every managed-fields write."""
    changes = []
    for item in items:
        metadata = item.get("metadata")
        if not isinstance(metadata, dict):
            continue
        name = _name(metadata.get("name"))
        created = _time(metadata.get("creationTimestamp"))
        if name is None or created is None:
            continue
        writes = [
            (at, entry.get("manager"))
            for entry in metadata.get("managedFields") or []
            if isinstance(entry, dict) and (at := _time(entry.get("time"))) is not None
        ]
        at, manager = max([(created, None), *writes], key=lambda w: w[0])
        if at < since:
            continue
        if at == created:
            what = "created"
        else:
            what = "modified" + (
                f" by {manager}" if isinstance(manager, str) and _MANAGER.fullmatch(manager) else ""
            )
        changes.append(
            Change(
                id=f"configmap:{name}:{int(at.timestamp())}",
                kind="configmap",
                at=at,
                resource=f"configmap/{name}",
                summary=f"configmap/{name} {what}",
                relation=rel.configmap(name),
            )
        )
    return changes


def _event_changes(
    events: list[Any], since: datetime, rel: _Relations, rs_created: dict[str, list[datetime]]
) -> list[Change]:
    """HPA rescales and scale changes from the namespace's events."""
    changes = []
    for ev in events:
        at = last_seen(ev)
        ref = ev.involved_object
        name = _name(ref.name if ref else None)
        if at is None or at < since or name is None:
            continue
        message = ev.message or ""
        if ref.kind == "HorizontalPodAutoscaler" and ev.reason == "SuccessfulRescale":
            size = _NEW_SIZE.search(message)
            changes.append(
                Change(
                    id=f"hpa:{name}:{int(at.timestamp())}",
                    kind="hpa",
                    at=at,
                    resource=f"horizontalpodautoscaler/{name}",
                    summary=f"horizontalpodautoscaler/{name} rescaled"
                    + (f" to {size.group(1)}" if size else ""),
                    relation=rel.hpa(name),
                )
            )
        elif ref.kind == "Deployment" and ev.reason == "ScalingReplicaSet":
            scaled = _SCALED.match(message)
            first = ev.first_timestamp or at
            if scaled is None or any(c <= first <= c + ROLLOUT_SCALING for c in rs_created.get(name, [])):
                continue
            changes.append(
                Change(
                    id=f"scale:{name}:{int(at.timestamp())}",
                    kind="scale",
                    at=at,
                    resource=f"deployment/{name}",
                    summary=f"deployment/{name} scaled {scaled.group(1)} to {scaled.group(2)}",
                    relation=rel.of(f"deployment/{name}"),
                )
            )
    return changes


def _node_changes(events: list[Any], since: datetime, rel: _Relations) -> list[Change]:
    changes = []
    for ev in events:
        at = last_seen(ev)
        ref = ev.involved_object
        name = _name(ref.name if ref else None)
        if at is None or at < since or name is None or ref.kind != "Node" or ev.reason not in NODE_REASONS:
            continue
        changes.append(
            Change(
                id=f"node:{name}:{ev.reason}:{int(at.timestamp())}",
                kind="node",
                at=at,
                resource=f"node/{name}",
                summary=f"node/{name} {ev.reason}",
                relation=rel.node(name),
            )
        )
    return changes


def repo_slug(repo: str) -> str | None:
    """A configured `owner/name` as the name part of a `github/<name>` resource, when it can be one."""
    slug = _REPO_SLUG.sub("-", repo.partition("/")[2].lower()).strip("-.")
    return slug if _name(slug) else None


async def _github(ctx: "ToolContext", since: datetime, rel: _Relations, skipped: list[str]) -> list[Change]:
    client = GitHubClient(ctx.settings.github_token)
    changes = []
    for repo in ctx.settings.github_repos:
        slug = repo_slug(repo)
        if slug is None:
            skipped.append(f"github {repo}: repo name cannot name a resource")
            continue
        try:
            found = await client.recent_changes(repo, since)
        except ToolError as e:
            skipped.append(str(e))
            continue
        # One repo per service is the common layout: a repo named after the workload deploys it.
        relation: Relation = (
            "same_workload" if rel.target is not None and slug == rel.target.name else "other"
        )
        changes.extend(
            Change(
                id=f"github:{repo}:{c.kind}:{c.id}",
                kind="github_deploy",
                at=c.at,
                resource=f"github/{slug}",
                summary=c.summary,
                relation=relation,
            )
            for c in found
        )
    return changes


def _failing(pod: Any) -> bool:
    status = pod.status
    if status is None or status.phase == "Succeeded":
        return False
    if status.phase in ("Failed", "Unknown"):
        return True
    ready = next((c for c in status.conditions or [] if c.type == "Ready"), None)
    return ready is None or ready.status != "True"


async def _pods(kube: Kube, namespace: str, target: WorkloadNode) -> tuple[list[str], frozenset[str]]:
    """(revision hash of each failing pod, nodes running any of the workload's pods)."""
    kind, obj = await kube.read_workload(namespace, target.name, target.kind)
    _, pods = await kube.owned(kind, obj, namespace)
    failing = [h for p in pods if _failing(p) and (h := revision_hash_of(p.metadata.labels)) is not None]
    nodes = frozenset(n for p in pods if p.spec is not None and (n := _name(p.spec.node_name)) is not None)
    return failing, nodes


def _row(r: Ranked) -> dict[str, Any]:
    c = r.change
    return {
        "id": c.id,
        "kind": c.kind,
        "at": _iso(c.at),
        "resource": c.resource,
        "summary": c.summary,
        "relation": c.relation,
        "revision": c.revision,
        "image_from": c.image_from,
        "image_to": c.image_to,
        "score": round(r.score, 3),
        "components": {k: round(v, 3) for k, v in r.components.items()},
    }


async def handle(args: DeployTimelineArgs, ctx: "ToolContext") -> dict[str, Any]:
    """Changes since `lookback_hours` ago, scored against the alert start and the failing workload."""
    if ctx.kube is None:
        raise FrameworkError("deploy_timeline needs Kubernetes access and none is configured")
    now = ctx.clock()
    since = now - timedelta(hours=args.lookback_hours)
    alert_start = min(args.alert_start, now) if args.alert_start is not None else now
    graph = await namespace_graph(ctx, args.namespace)
    target = graph.find(args.workload) if args.workload else None
    if args.workload and target is None:
        raise ToolError(
            f"no Deployment, StatefulSet or DaemonSet named {args.workload} in namespace {args.namespace}"
        )
    failing, nodes = await _pods(ctx.kube, args.namespace, target) if target else ([], frozenset())
    rel = _Relations(graph, target, nodes)

    skipped: list[str] = []
    rollouts, rs_created = _rollouts(await ctx.kube.list_replicasets(args.namespace), since, rel)
    events = await ctx.kube.list_events(args.namespace)
    if args.namespace == "default":
        node_events = events
    else:
        try:
            node_events = await ctx.kube.list_events("default")
        except ToolError as e:
            skipped.append(f"node events: {e}")
            node_events = []
    changes = [
        *rollouts,
        *_configmaps(await ctx.kube.list_configmap_metadata(args.namespace), since, rel),
        *_event_changes(events, since, rel, rs_created),
        *_node_changes(node_events, since, rel),
        *await _github(ctx, since, rel, skipped),
    ]
    ranked = rank(changes, alert_start=alert_start, failing_hashes=failing)
    return {
        "namespace": args.namespace,
        "workload": args.workload,
        "lookback_hours": args.lookback_hours,
        "alert_start": _iso(alert_start),
        "failing_pods": len(failing),
        "total": len(changes),
        "truncated": len(changes) > MAX_RANKED,
        "skipped": skipped,
        "changes": [_row(r) for r in ranked],
    }


def digest(data: dict[str, Any]) -> str:
    """Header, any skipped sources, then the ranked changes with their score components."""
    header = (
        f"deploy_timeline namespace={data['namespace']} workload={data['workload'] or '-'} "
        f"last {data['lookback_hours']}h before {data['alert_start']}: {data['total']} changes, "
        f"{data['failing_pods']} failing pods"
    )
    if data["total"] > len(data["changes"]):
        header += f" (top {len(data['changes'])})"
    lines = [header] + [f"skipped {s}" for s in data["skipped"]]
    for c in data["changes"][:_DIGEST_CHANGES]:
        parts = c["components"]
        fields = digest_fields(
            at=c["at"],
            rev=c["revision"],
            prox=parts["proximity"],
            blast=parts["blast_radius"],
            newrev=parts["new_revision"],
        )
        lines.append(f"score={c['score']:.2f} {c['kind']} {c['resource']} {fields}: {c['summary']}")
    return join_capped(lines)
