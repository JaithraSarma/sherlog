"""Thin, read-only helper around the official kubernetes client.

The client is synchronous, so every call runs in a worker thread to keep the event loop free.
"""

import functools
import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Self

import anyio.to_thread
import urllib3
from kubernetes import client, config
from kubernetes.client.exceptions import ApiException

from sherlog.config import Settings
from sherlog.errors import FrameworkError, ToolError
from sherlog.k8s_names import POD_SUFFIX

_ORDINAL = re.compile(r"[0-9]+")
# Workload kinds and the AppsV1Api method that reads each; tried in this order when the kind is not given.
WORKLOAD_KINDS = {
    "Deployment": "read_namespaced_deployment",
    "StatefulSet": "read_namespaced_stateful_set",
    "DaemonSet": "read_namespaced_daemon_set",
}


# Asks the API server for a list of ConfigMaps' metadata only, so their data never leaves the cluster.
PARTIAL_METADATA_LIST = "application/json;as=PartialObjectMetadataList;g=meta.k8s.io;v=v1"


@dataclass(frozen=True)
class Workload:
    """A Deployment, StatefulSet or DaemonSet and the ReplicaSets and pods it currently owns."""

    kind: str
    name: str
    replicasets: frozenset[str]
    pods: frozenset[str]

    def covers(self, kind: str, name: str) -> bool:
        """Whether an object (an event's subject) belongs to this workload."""
        if kind == self.kind:
            return name == self.name
        if kind == "ReplicaSet":
            return name in self.replicasets
        if kind != "Pod":
            return False
        if name in self.pods:
            return True
        # Pods deleted since (replaced after crashing, failed rollouts) keep their events for an hour; match
        # them by the name their controller generated.
        stem, _, suffix = name.rpartition("-")
        if self.kind == "StatefulSet":
            return stem == self.name and _ORDINAL.fullmatch(suffix) is not None
        parent_ok = stem in self.replicasets if self.kind == "Deployment" else stem == self.name
        return parent_ok and POD_SUFFIX.fullmatch(suffix) is not None


def _owned_by(obj: Any, uids: set[str]) -> bool:
    return any(ref.uid in uids for ref in obj.metadata.owner_references or [])


def _label_selector(selector: Any) -> str | None:
    # matchLabels only: matchExpressions would need their own rendering, and ownership filtering after the
    # list is what decides membership anyway, so a broader list is merely slower.
    labels = selector.match_labels or {}
    return ",".join(f"{k}={v}" for k, v in sorted(labels.items())) or None


class Kube:
    """Read-only access to one cluster through a CoreV1Api, an AppsV1Api and a NetworkingV1Api (or fakes of
    them). Secrets are never read: no method here lists or reads them."""

    def __init__(self, core: Any, apps: Any, networking: Any = None, *, timeout: tuple[float, float]) -> None:
        self._core = core
        self._apps = apps
        # Only the dependency graph reads Ingresses; fakes for other tools leave it out.
        self._networking = networking
        # (connect, read) seconds, passed as `_request_timeout` on every call.
        self.timeout = timeout

    @classmethod
    def from_environment(cls, settings: Settings, *, context: str | None = None) -> Self:
        """In-cluster service-account config when running in a pod, else the local kubeconfig. With `context`,
        exactly that kubeconfig context (tooling that must not reach whichever cluster is current)."""
        # Not `config.load_config()`: it prints to stdout, which is the MCP server's protocol channel.
        if context is not None:
            config.load_kube_config(context=context)
        else:
            try:
                config.load_incluster_config()
            except config.ConfigException:
                config.load_kube_config()
        timeout = (settings.k8s_connect_timeout_s, settings.k8s_read_timeout_s)
        return cls(client.CoreV1Api(), client.AppsV1Api(), client.NetworkingV1Api(), timeout=timeout)

    async def _call(self, fn: Callable[..., Any], *args: Any, missing_ok: bool = False, **kwargs: Any) -> Any:
        call = functools.partial(fn, *args, _request_timeout=self.timeout, **kwargs)
        try:
            # A cancelled investigation stops waiting at once; the request timeout is what bounds the thread.
            return await anyio.to_thread.run_sync(call, abandon_on_cancel=True)
        except ApiException as e:
            # Status 0 is the client's wrapping of a TLS failure, with the URL in `reason`.
            status, reason = e.status, (e.reason if e.status else "connection error")
        except (urllib3.exceptions.HTTPError, OSError) as e:
            # Timeouts, refused connections, retries exhausted. The class name says which; the message holds
            # the URL.
            status, reason = 0, type(e).__name__
        # Raised outside the except blocks, so neither __cause__ nor __context__ links the vendor exception:
        # its body, reason and URL can echo request content and cluster addresses into tracebacks and logs.
        if missing_ok and status == 404:
            return None
        if status == 403:
            # RBAC refusing a namespace is something the model can work around.
            raise ToolError(f"kubernetes API {fn.__name__} failed: 403 {reason}")
        if not status:
            raise FrameworkError(f"kubernetes API {fn.__name__} failed: {reason}")
        raise FrameworkError(f"kubernetes API {fn.__name__} failed: {status} {reason}")

    async def list_events(self, namespace: str) -> list[Any]:
        """Core v1 events in `namespace` (the API keeps about an hour of them)."""
        return (await self._call(self._core.list_namespaced_event, namespace)).items

    async def list_workloads(self, namespace: str) -> list[tuple[str, Any]]:
        """(kind, object) for every Deployment, StatefulSet and DaemonSet in `namespace`, in that order."""
        listers = (
            ("Deployment", self._apps.list_namespaced_deployment),
            ("StatefulSet", self._apps.list_namespaced_stateful_set),
            ("DaemonSet", self._apps.list_namespaced_daemon_set),
        )
        return [
            (kind, obj) for kind, lister in listers for obj in (await self._call(lister, namespace)).items
        ]

    async def list_replicasets(self, namespace: str) -> list[Any]:
        """Every ReplicaSet in `namespace`: each is one revision of its Deployment."""
        return (await self._call(self._apps.list_namespaced_replica_set, namespace)).items

    async def list_services(self, namespace: str) -> list[Any]:
        return (await self._call(self._core.list_namespaced_service, namespace)).items

    async def list_ingresses(self, namespace: str) -> list[Any]:
        if self._networking is None:
            raise FrameworkError("listing Ingresses needs the networking API and none is configured")
        return (await self._call(self._networking.list_namespaced_ingress, namespace)).items

    async def list_configmap_metadata(self, namespace: str) -> list[dict[str, Any]]:
        """ConfigMaps in `namespace` as PartialObjectMetadata dicts: names, times and managed fields, never
        their data. The raw response is parsed here because the client has no model for this list."""

        def list_namespaced_config_map(namespace: str, *, _request_timeout: Any) -> Any:
            response = self._core.list_namespaced_config_map(
                namespace,
                _preload_content=False,
                _headers={"Accept": PARTIAL_METADATA_LIST},
                _request_timeout=_request_timeout,
            )
            # Read in the worker thread: the body is unread until `.data` is touched.
            return response.data

        unexpected = FrameworkError("kubernetes API returned an unexpected ConfigMap metadata list")
        body = await self._call(list_namespaced_config_map, namespace)
        try:
            parsed = json.loads(body)
        except ValueError:
            raise unexpected from None
        # A server that ignored the Accept header sent full ConfigMaps, data included: refuse to use them.
        if not isinstance(parsed, dict) or parsed.get("kind") != "PartialObjectMetadataList":
            raise unexpected
        items = parsed.get("items")
        if not isinstance(items, list):
            raise unexpected
        return [item for item in items if isinstance(item, dict)]

    async def read_pod(self, namespace: str, name: str) -> Any:
        """Pod `name`; a missing pod is a ToolError the model can correct."""
        found = await self._call(self._core.read_namespaced_pod, name, namespace, missing_ok=True)
        if found is None:
            raise ToolError(f"no Pod named {name} in namespace {namespace}")
        return found

    async def read_workload(self, namespace: str, name: str, kind: str | None = None) -> tuple[str, Any]:
        """(kind, object) for the workload `name` of `kind`, or without `kind` the first Deployment,
        StatefulSet or DaemonSet of that name, tried in that order."""
        for candidate in [kind] if kind else list(WORKLOAD_KINDS):
            reader = getattr(self._apps, WORKLOAD_KINDS[candidate])
            obj = await self._call(reader, name, namespace, missing_ok=True)
            if obj is not None:
                return candidate, obj
        what = kind or "Deployment, StatefulSet or DaemonSet"
        raise ToolError(f"no {what} named {name} in namespace {namespace}")

    async def workload_exists(self, namespace: str, name: str) -> bool:
        """Whether a Deployment, StatefulSet or DaemonSet called `name` exists. Only a 404 means no: a refusal
        (403) or an unreachable cluster raises, so a caller deleting on False never deletes on an error."""
        for reader in WORKLOAD_KINDS.values():
            if await self._call(getattr(self._apps, reader), name, namespace, missing_ok=True) is not None:
                return True
        return False

    async def resolve_workload(self, namespace: str, name: str) -> Workload:
        """The Deployment, StatefulSet or DaemonSet called `name`, tried in that order, with what it owns."""
        kind, obj = await self.read_workload(namespace, name)
        replicasets, pods = await self.owned(kind, obj, namespace)
        return Workload(
            kind=kind,
            name=obj.metadata.name,
            replicasets=frozenset(rs.metadata.name for rs in replicasets),
            pods=frozenset(p.metadata.name for p in pods),
        )

    async def owned(self, kind: str, obj: Any, namespace: str) -> tuple[list[Any], list[Any]]:
        """(ReplicaSets, pods) the workload owns now. Only a Deployment owns ReplicaSets."""
        selector = _label_selector(obj.spec.selector)
        owner_uids = {obj.metadata.uid}
        replicasets: list[Any] = []
        if kind == "Deployment":
            listed = await self._call(
                self._apps.list_namespaced_replica_set, namespace, label_selector=selector
            )
            replicasets = [rs for rs in listed.items if _owned_by(rs, owner_uids)]
            owner_uids = {rs.metadata.uid for rs in replicasets}
        pods = await self._call(self._core.list_namespaced_pod, namespace, label_selector=selector)
        return replicasets, [p for p in pods.items if _owned_by(p, owner_uids)]
