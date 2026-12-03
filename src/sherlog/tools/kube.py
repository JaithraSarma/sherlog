"""Thin, read-only helper around the official kubernetes client.

The client is synchronous, so every call runs in a worker thread to keep the event loop free.
"""

import functools
import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Annotated, Any, Self

import anyio.to_thread
import urllib3
from kubernetes import client, config
from kubernetes.client.exceptions import ApiException
from pydantic import StringConstraints

from sherlog.config import Settings
from sherlog.errors import FrameworkError, ToolError

_DNS_LABEL = r"[a-z0-9](?:[-a-z0-9]*[a-z0-9])?"
# Model-chosen names go into API paths and label selectors, so they are held to what Kubernetes itself allows.
Namespace = Annotated[str, StringConstraints(pattern=rf"^{_DNS_LABEL}$", max_length=63)]
ObjectName = Annotated[str, StringConstraints(pattern=rf"^{_DNS_LABEL}(?:\.{_DNS_LABEL})*$", max_length=253)]
OBJECT_NAME = re.compile(rf"{_DNS_LABEL}(?:\.{_DNS_LABEL})*")

# Controllers name pods from this alphabet (no vowels, no 0/1/3), which is what lets a generated suffix be
# told apart from a word in the workload name.
_SAFE = "bcdfghjklmnpqrstvwxz2456789"
POD_SUFFIX = re.compile(f"[{_SAFE}]{{5}}")
TEMPLATE_HASH = re.compile(f"[{_SAFE}]{{6,10}}")
_ORDINAL = re.compile(r"[0-9]+")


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
    """Read-only access to one cluster through a CoreV1Api and an AppsV1Api (or fakes of them)."""

    def __init__(self, core: Any, apps: Any, *, timeout: tuple[float, float]) -> None:
        self._core = core
        self._apps = apps
        # (connect, read) seconds, passed as `_request_timeout` on every call.
        self.timeout = timeout

    @classmethod
    def from_environment(cls, settings: Settings) -> Self:
        """In-cluster service-account config when running in a pod, else the local kubeconfig."""
        # Not `config.load_config()`: it prints to stdout, which is the MCP server's protocol channel.
        try:
            config.load_incluster_config()
        except config.ConfigException:
            config.load_kube_config()
        timeout = (settings.k8s_connect_timeout_s, settings.k8s_read_timeout_s)
        return cls(client.CoreV1Api(), client.AppsV1Api(), timeout=timeout)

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

    async def resolve_workload(self, namespace: str, name: str) -> Workload:
        """The Deployment, StatefulSet or DaemonSet called `name`, tried in that order, with what it owns."""
        readers = [
            ("Deployment", self._apps.read_namespaced_deployment),
            ("StatefulSet", self._apps.read_namespaced_stateful_set),
            ("DaemonSet", self._apps.read_namespaced_daemon_set),
        ]
        for kind, reader in readers:
            obj = await self._call(reader, name, namespace, missing_ok=True)
            if obj is not None:
                return await self._with_owned(kind, obj, namespace)
        raise ToolError(f"no Deployment, StatefulSet or DaemonSet named {name} in namespace {namespace}")

    async def _with_owned(self, kind: str, obj: Any, namespace: str) -> Workload:
        selector = _label_selector(obj.spec.selector)
        owner_uids = {obj.metadata.uid}
        replicasets: set[str] = set()
        if kind == "Deployment":
            listed = await self._call(
                self._apps.list_namespaced_replica_set, namespace, label_selector=selector
            )
            owned = [rs for rs in listed.items if _owned_by(rs, owner_uids)]
            replicasets = {rs.metadata.name for rs in owned}
            owner_uids = {rs.metadata.uid for rs in owned}
        pods = await self._call(self._core.list_namespaced_pod, namespace, label_selector=selector)
        return Workload(
            kind=kind,
            name=obj.metadata.name,
            replicasets=frozenset(replicasets),
            pods=frozenset(p.metadata.name for p in pods.items if _owned_by(p, owner_uids)),
        )
