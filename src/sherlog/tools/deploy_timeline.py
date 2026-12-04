"""`deploy_timeline`: recent changes in a namespace, ranked, each marked eligible for blame or not.

Sources (ADR 0007): ReplicaSet revisions for rollouts (Helm upgrades show up here too), ConfigMaps through a
metadata-only list (their data is never fetched), HPA rescales, scale changes and node events from the
event stream (which keeps about an hour), and GitHub deployments for the configured repos. Secrets are never
read, so a Secret change is invisible. Every change names its object as `kind/name`, the form verdict
culprits take, and every summary is code-built from validated fields or whitelisted. `correlate` ranks the
changes and decides eligibility; the rank score is an ordering, not a probability.

A source that fails or refuses us (RBAC on the `default` namespace's node events, a GitHub outage or rate
limit) is reported in `skipped` rather than failing the whole timeline.
"""

import dataclasses
import re
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from sherlog.context.digest import cap_digest, digest_fields, join_capped
from sherlog.context.sanitize import untrusted_field
from sherlog.correlate import MAX_RANKED, Change, PodRevision, Ranked, Relation, eligibility, rank
from sherlog.errors import FrameworkError, ToolError
from sherlog.integrations.github import GitHubClient
from sherlog.k8s_names import OBJECT_NAME, Namespace, ObjectName
from sherlog.tools.dependency_graph import (
    NamespaceGraph,
    WorkloadNode,
    configmaps_of,
    namespace_graph,
    secrets_of,
    service_hosts,
)
from sherlog.tools.kube import Kube
from sherlog.tools.kube_describe import ENV_NAME, IMAGE, QUANTITY, annotation_revision, revision_hash_of
from sherlog.tools.kube_events import last_seen

if TYPE_CHECKING:
    from sherlog.tools.registry import ToolContext

DESCRIPTION = (
    "Recent changes in a namespace (rollouts with image/resource diffs, ConfigMap edits, HPA, scale, node "
    "and GitHub deploy events), ranked. Each says whether evidence makes it eligible for blame, and why."
)
SUMMARY_MAX = 160
# A Deployment scales its ReplicaSets while it rolls out; scaling within this long of a new ReplicaSet is
# that rollout, not a scale change of its own. Also how close a GitHub deploy must be to the rollout it
# triggered to be folded into it.
ROLLOUT_WINDOW = timedelta(minutes=15)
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
_NEW_SIZE = re.compile(r"New size: ([0-9]{1,6})")
_SCALED = re.compile(r"^Scaled (up|down) replica set \S+ (?:from [0-9]{1,6} )?to ([0-9]{1,6})")
_REPO_SLUG = re.compile(r"[^a-z0-9.-]+")
_NAME_MAX_CHARS = 64
# What `kubectl rollout restart` changes: a new template, nothing that alters what runs.
_RESTARTED_AT = "kubectl.kubernetes.io/restartedAt"
_TEMPLATE_HASH = "pod-template-hash"
_DIGEST_CHANGES = 10


class DeployTimelineArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    namespace: Namespace
    workload: ObjectName | None = Field(default=None, description="The failing workload.")
    lookback_hours: int = Field(default=24, ge=1, le=72)
    alert_start: AwareDatetime | None = Field(default=None, description="Default now.")


def _name(value: str | None) -> str | None:
    return value if value and len(value) <= 253 and OBJECT_NAME.fullmatch(value) else None


def _iso(at: datetime) -> str:
    return at.astimezone(UTC).isoformat()


_MANAGERS = frozenset(
    {
        "kubectl-edit",
        "kubectl-client-side-apply",
        "kubectl-patch",
        "kubectl-create",
        "kubectl-label",
        "kubectl-annotate",
        "kube-controller-manager",
        "helm",
    }
)


def field_manager(manager: object) -> str:
    """Who wrote a ConfigMap, reduced to a known tool: the field manager is free text any client sets."""
    if not isinstance(manager, str):
        return "other"
    if manager in _MANAGERS:
        return manager
    if manager == "kubectl":
        # kubectl's server-side apply records itself under its bare name.
        return "kubectl-apply/server-side"
    if manager.startswith("argocd"):
        return "argocd"
    if manager in ("kustomize-controller", "helm-controller") or manager.startswith("flux"):
        return "flux/kustomize-controller"
    return "other"


class _Relations:
    """How a changed object relates to the failing workload: the blast-radius tier."""

    def __init__(self, graph: NamespaceGraph, target: WorkloadNode | None, nodes: frozenset[str]) -> None:
        self.graph = graph
        self.target = target
        self.upstream = graph.neighbours(target.resource, "upstream") if target else frozenset()
        self.downstream = graph.neighbours(target.resource, "downstream") if target else frozenset()
        self.nodes = nodes

    def _side(self, resources: set[str]) -> Relation:
        # Upstream first: a cycle's other end is something the workload calls, which can explain it.
        if self.upstream & resources:
            return "upstream"
        return "downstream" if self.downstream & resources else "same_namespace"

    def of(self, resource: str) -> Relation:
        if self.target is None:
            return "same_namespace"
        if resource == self.target.resource:
            return "same_workload"
        return self._side({resource})

    def mounted_by(self, configmap: str) -> tuple[str, ...]:
        return tuple(sorted(r for r, node in self.graph.workloads.items() if configmap in node.configmaps))

    def configmap(self, readers: tuple[str, ...]) -> Relation:
        # A ConfigMap the failing pods mount or read env from is an input of the workload itself.
        if self.target is not None and self.target.resource in readers:
            return "same_workload"
        return self._side(set(readers))

    def hpa(self, name: str) -> Relation:
        # Not read: an HPA is conventionally named after the workload it scales (docs/ideas.md).
        return "same_workload" if self.target is not None and name == self.target.name else "same_namespace"

    def node(self, name: str) -> Relation:
        # The workload runs on it: something it depends on.
        return "upstream" if name in self.nodes else "other"


def _containers(rs: Any) -> dict[str, Any]:
    spec = rs.spec.template.spec if rs.spec and rs.spec.template else None
    return {c.name: c for c in (spec.containers if spec else None) or [] if c.name}


def _image(c: Any) -> str:
    image = c.image or ""
    return image if IMAGE.fullmatch(image) else untrusted_field(image, SUMMARY_MAX)


def _resources(c: Any) -> dict[str, str]:
    resources = c.resources
    found = {}
    for kind, values in (
        ("requests", resources.requests if resources else None),
        ("limits", resources.limits if resources else None),
    ):
        for key in ("cpu", "memory"):
            value = str((values or {}).get(key, ""))
            if QUANTITY.fullmatch(value):
                found[f"{kind}.{key}"] = value
    return found


def _env_name(name: str) -> str:
    return name if ENV_NAME.fullmatch(name) else untrusted_field(name, _NAME_MAX_CHARS)


def _env_changed(before: Any, after: Any, graph: NamespaceGraph) -> tuple[list[str], list[str]]:
    """(names of env vars added, removed, or given another value or source; those of them whose old or new
    value addresses one of the namespace's Services). Values are compared and matched here and dropped: only
    names leave this function."""

    def sources(c: Any) -> dict[str, Any]:
        return {
            e.name: (e.value, e.value_from.to_dict() if e.value_from is not None else None)
            for e in c.env or []
            if e.name
        }

    def addresses_a_service(source: Any) -> bool:
        value = source[0] if source is not None else None
        return isinstance(value, str) and bool(service_hosts(value, graph.namespace, graph.services))

    was, now = sources(before), sources(after)
    changed = [n for n in was.keys() | now.keys() if was.get(n) != now.get(n)]
    addressed = [n for n in changed if addresses_a_service(was.get(n)) or addresses_a_service(now.get(n))]
    return sorted(map(_env_name, changed)), sorted(map(_env_name, addressed))


def _refs(rs: Any) -> set[str]:
    return {f"configmap/{n}" for n in configmaps_of(rs)} | {f"secret/{n}" for n in secrets_of(rs)}


def _restart_only(rs: Any, previous: Any) -> bool:
    """Whether two pod templates differ only in `kubectl rollout restart`'s annotation (and the hash label
    every ReplicaSet gets). Compared in code; nothing of either template is kept."""

    def comparable(r: Any) -> dict[str, Any]:
        template = r.spec.template.to_dict() if r.spec and r.spec.template else {}
        metadata = template.get("metadata") or {}
        metadata["labels"] = {k: v for k, v in (metadata.get("labels") or {}).items() if k != _TEMPLATE_HASH}
        metadata["annotations"] = {
            k: v for k, v in (metadata.get("annotations") or {}).items() if k != _RESTARTED_AT
        }
        template["metadata"] = metadata
        return template

    return comparable(rs) == comparable(previous)


def _rollout(
    deploy: str, revision: str, rs: Any, previous: Any | None, relation: Relation, graph: NamespaceGraph
) -> Change:
    """One revision of `deploy`, diffed against the revision before it."""
    diffs = []
    image_from = image_to = None
    res_from: dict[str, dict[str, str]] = {}
    res_to: dict[str, dict[str, str]] = {}
    env_changed: set[str] = set()
    env_addressed: set[str] = set()
    # A container added or renamed between revisions has nothing to diff against (docs/ideas.md).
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
        was, now = _resources(before), _resources(c)
        changed = sorted(k for k in was.keys() | now.keys() if was.get(k) != now.get(k))
        if changed:
            res_from[name] = {k: was.get(k, "-") for k in changed}
            res_to[name] = {k: now.get(k, "-") for k in changed}
            diffs.extend(f"{k.replace('.', ' ')} {was.get(k, '-')} -> {now.get(k, '-')}" for k in changed)
        names, addressed = _env_changed(before, c, graph)
        env_changed.update(names)
        env_addressed.update(addressed)
    refs_changed = sorted(_refs(rs) ^ _refs(previous)) if previous is not None else []
    if env_changed:
        diffs.append("env changed: " + ",".join(sorted(env_changed)))
    if refs_changed:
        diffs.append("refs changed: " + ",".join(refs_changed))
    if diffs:
        detail = "; ".join(diffs)
    elif previous is None:
        detail = "first revision"
    else:
        detail = "restart only" if _restart_only(rs, previous) else "other template fields changed"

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
        resources_from=res_from or None,
        resources_to=res_to or None,
        env_changed=tuple(sorted(env_changed)),
        env_addresses_changed=tuple(sorted(env_addressed)),
        refs_changed=tuple(refs_changed),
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
                relation = rel.of(f"deployment/{deploy}")
                changes.append(_rollout(deploy, str(revision), rs, previous, relation, rel.graph))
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
    """ConfigMaps last written since `since`: the newest of creation and every managed-fields write. Only
    metadata is read; a list item's data, should a server send one, is never looked at."""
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
        what = "created" if at == created else f"modified by {field_manager(manager)}"
        readers = rel.mounted_by(name)
        changes.append(
            Change(
                id=f"configmap:{name}:{int(at.timestamp())}",
                kind="configmap",
                at=at,
                resource=f"configmap/{name}",
                summary=f"configmap/{name} {what}",
                relation=rel.configmap(readers),
                mounted_by=readers,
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
            if scaled is None or any(c <= first <= c + ROLLOUT_WINDOW for c in rs_created.get(name, [])):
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
    workflows = frozenset(ctx.settings.github_deploy_workflows)
    changes = []
    for repo in ctx.settings.github_repos:
        slug = repo_slug(repo)
        if slug is None:
            skipped.append(f"github {repo}: repo name cannot name a resource")
            continue
        try:
            found = await client.recent_changes(repo, since, deploy_workflows=workflows)
        # GitHub is a supporting source: refusing us or being down loses its deploys, not the timeline.
        except (ToolError, FrameworkError) as e:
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


def _fold_github(changes: list[Change]) -> list[Change]:
    """A GitHub deploy and the rollout it triggered are one change: keep the rollout (the cluster object
    that changed) and note the deploy on it."""
    rollouts = [c for c in changes if c.kind == "rollout"]
    folded: dict[str, Change] = {c.id: c for c in rollouts}
    kept = []
    for c in changes:
        if c.kind != "github_deploy":
            continue
        name = c.resource.partition("/")[2]
        match = next(
            (
                r
                for r in rollouts
                if r.resource == f"deployment/{name}" and abs(r.at - c.at) <= ROLLOUT_WINDOW
            ),
            None,
        )
        if match is None:
            kept.append(c)
        elif folded[match.id].github is None:
            folded[match.id] = dataclasses.replace(folded[match.id], github=c.id.removeprefix("github:"))
    return [folded.get(c.id, c) for c in changes if c.kind != "github_deploy"] + kept


def _failing(pod: Any) -> bool:
    status = pod.status
    if status is None or status.phase == "Succeeded":
        return False
    if status.phase in ("Failed", "Unknown"):
        return True
    ready = next((c for c in status.conditions or [] if c.type == "Ready"), None)
    return ready is None or ready.status != "True"


async def _pods(kube: Kube, namespace: str, target: WorkloadNode) -> tuple[list[PodRevision], frozenset[str]]:
    """(revision and health of each of the workload's pods, nodes running any of them)."""
    kind, obj = await kube.read_workload(namespace, target.name, target.kind)
    _, pods = await kube.owned(kind, obj, namespace)
    revisions = [
        PodRevision(h, _failing(p)) for p in pods if (h := revision_hash_of(p.metadata.labels)) is not None
    ]
    nodes = frozenset(n for p in pods if p.spec is not None and (n := _name(p.spec.node_name)) is not None)
    return revisions, nodes


def _row(r: Ranked, alert_start: datetime) -> dict[str, Any]:
    c = r.change
    row: dict[str, Any] = {
        "id": c.id,
        "kind": c.kind,
        "at": _iso(c.at),
        "resource": c.resource,
        "summary": c.summary,
        "relation": c.relation,
        "revision": c.revision,
        "image_from": c.image_from,
        "image_to": c.image_to,
        "resources_from": c.resources_from,
        "resources_to": c.resources_to,
        "mounted_by": list(c.mounted_by),
        "env_changed": list(c.env_changed) or None,
        "env_addresses_changed": list(c.env_addresses_changed) or None,
        "refs_changed": list(c.refs_changed) or None,
        "github": c.github,
        "after_alert_start": c.at > alert_start,
        "signature": r.signature,
        "score": round(r.score, 3),
        "components": {k: round(v, 3) for k, v in r.components.items()},
    }
    row["eligible"], row["eligibility"] = eligibility(row)
    return row


async def handle(args: DeployTimelineArgs, ctx: "ToolContext") -> dict[str, Any]:
    """Changes since `lookback_hours` ago, ranked against the alert start and the failing workload."""
    kube = ctx.kube
    if kube is None:
        raise FrameworkError("deploy_timeline needs Kubernetes access and none is configured")
    now = ctx.clock()
    since = now - timedelta(hours=args.lookback_hours)
    alert_start = min(args.alert_start, now) if args.alert_start is not None else now
    graph = await namespace_graph(ctx, kube, args.namespace)
    target = graph.find(args.workload) if args.workload else None
    if args.workload and target is None:
        raise ToolError(
            f"no Deployment, StatefulSet or DaemonSet named {args.workload} in namespace {args.namespace}"
        )
    pods, nodes = await _pods(kube, args.namespace, target) if target else ([], frozenset())
    rel = _Relations(graph, target, nodes)

    skipped: list[str] = []
    rollouts, rs_created = _rollouts(await kube.list_replicasets(args.namespace), since, rel)
    events = await kube.list_events(args.namespace)
    if args.namespace == "default":
        node_events = events
    else:
        try:
            node_events = await kube.list_events("default")
        except ToolError as e:
            skipped.append(f"node events: {e}")
            node_events = []
    changes = _fold_github(
        [
            *rollouts,
            *_configmaps(await kube.list_configmap_metadata(args.namespace), since, rel),
            *_event_changes(events, since, rel, rs_created),
            *_node_changes(node_events, since, rel),
            *await _github(ctx, since, rel, skipped),
        ]
    )
    ranked = rank(changes, alert_start=alert_start, pods=pods)
    return {
        "namespace": args.namespace,
        "workload": args.workload,
        "lookback_hours": args.lookback_hours,
        "alert_start": _iso(alert_start),
        "failing_pods": sum(p.failing for p in pods),
        "total": len(changes),
        "truncated": len(changes) > MAX_RANKED,
        "skipped": skipped,
        "changes": [_row(r, alert_start) for r in ranked],
    }


def _diff_text(c: dict[str, Any]) -> str | None:
    parts = []
    if c["image_to"] is not None:
        parts.append(f"image {c['image_from'].rsplit('/', 1)[-1]} -> {c['image_to'].rsplit('/', 1)[-1]}")
    for container, before in sorted((c["resources_from"] or {}).items()):
        after = c["resources_to"][container]
        parts.extend(f"{container} {key} {value} -> {after[key]}" for key, value in sorted(before.items()))
    if c["env_changed"]:
        parts.append("env " + ",".join(c["env_changed"]))
    if c["refs_changed"]:
        parts.append("refs " + ",".join(c["refs_changed"]))
    if c["mounted_by"]:
        parts.append("read by " + ",".join(c["mounted_by"]))
    return "; ".join(parts) or None


def digest(data: dict[str, Any]) -> str:
    """Header, any skipped sources, then each ranked change: rank score, signature, structured diff and
    whether it is eligible for blame (with the reason)."""
    header = (
        f"deploy_timeline namespace={data['namespace']} workload={data['workload'] or '-'} "
        f"last {data['lookback_hours']}h before {data['alert_start']}: {data['total']} changes, "
        f"{data['failing_pods']} failing pods; rank score orders changes and is not a probability"
    )
    if data["total"] > len(data["changes"]):
        header += f" (top {len(data['changes'])})"
    lines = [header] + [f"skipped {s}" for s in data["skipped"]]
    for c in data["changes"][:_DIGEST_CHANGES]:
        fields = digest_fields(at=c["at"], rev=c["revision"], signature=c["signature"], github=c["github"])
        eligible = f"eligible: {'yes' if c['eligible'] else 'no'} ({c['eligibility']})"
        diff = _diff_text(c)
        lines.append(
            f"rank {c['score']:.2f} {c['kind']} {c['resource']} {fields} {eligible}"
            + (f" diff: {diff}" if diff else f": {c['summary']}")
        )
    return join_capped(lines)
