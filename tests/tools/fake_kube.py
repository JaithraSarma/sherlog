"""A fake of the two kubernetes client APIs that `Kube` uses, built from real client model objects."""

import json
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from kubernetes.client import (
    CoreV1Event,
    CoreV1EventSeries,
    V1DaemonSet,
    V1DaemonSetSpec,
    V1Deployment,
    V1DeploymentSpec,
    V1LabelSelector,
    V1ObjectMeta,
    V1ObjectReference,
    V1OwnerReference,
    V1Pod,
    V1PodTemplateSpec,
    V1ReplicaSet,
    V1ReplicaSetSpec,
    V1StatefulSet,
    V1StatefulSetSpec,
)
from kubernetes.client.exceptions import ApiException


@dataclass
class Items:
    items: list[Any]


def owner(kind: str, name: str) -> V1OwnerReference:
    return V1OwnerReference(api_version="apps/v1", kind=kind, name=name, uid=f"uid-{name}", controller=True)


def meta(
    name: str, owner_ref: V1OwnerReference | None = None, labels: dict[str, str] | None = None
) -> V1ObjectMeta:
    return V1ObjectMeta(
        name=name,
        namespace="shop",
        uid=f"uid-{name}",
        labels=labels,
        owner_references=[owner_ref] if owner_ref else None,
    )


def selector(app: str) -> V1LabelSelector:
    return V1LabelSelector(match_labels={"app": app})


def template(app: str) -> V1PodTemplateSpec:
    return V1PodTemplateSpec(metadata=V1ObjectMeta(labels={"app": app}))


def deployment(name: str) -> V1Deployment:
    return V1Deployment(
        metadata=V1ObjectMeta(name=name, namespace="shop", uid=f"uid-{name}"),
        spec=V1DeploymentSpec(selector=selector(name), template=template(name)),
    )


def statefulset(name: str) -> V1StatefulSet:
    return V1StatefulSet(
        metadata=V1ObjectMeta(name=name, namespace="shop", uid=f"uid-{name}"),
        spec=V1StatefulSetSpec(selector=selector(name), template=template(name), service_name=name),
    )


def daemonset(name: str) -> V1DaemonSet:
    return V1DaemonSet(
        metadata=V1ObjectMeta(name=name, namespace="shop", uid=f"uid-{name}"),
        spec=V1DaemonSetSpec(selector=selector(name), template=template(name)),
    )


def replicaset(name: str, deploy: str, app: str | None = None) -> V1ReplicaSet:
    labels = {"app": app or deploy}
    return V1ReplicaSet(
        metadata=meta(name, owner("Deployment", deploy), labels),
        spec=V1ReplicaSetSpec(selector=V1LabelSelector(match_labels=labels)),
    )


def pod(name: str, owner_kind: str, owner_name: str, app: str) -> V1Pod:
    return V1Pod(metadata=meta(name, owner(owner_kind, owner_name), {"app": app}))


def event(
    kind: str,
    name: str,
    reason: str,
    last: datetime | None,
    *,
    type_: str = "Warning",
    message: str = "",
    count: int | None = 1,
    first: datetime | None = None,
    event_time: datetime | None = None,
    series: CoreV1EventSeries | None = None,
    created: datetime | None = None,
) -> CoreV1Event:
    return CoreV1Event(
        metadata=V1ObjectMeta(name=f"{name}.{reason}", namespace="shop", creation_timestamp=created),
        involved_object=V1ObjectReference(kind=kind, name=name, namespace="shop"),
        type=type_,
        reason=reason,
        message=message,
        count=count,
        first_timestamp=first if first is not None else last,
        last_timestamp=last,
        event_time=event_time,
        series=series,
    )


PARTIAL_METADATA = "application/json;as=PartialObjectMetadataList;g=meta.k8s.io;v=v1"


@dataclass
class RawResponse:
    """What the client returns with `_preload_content=False`: the urllib3 response, body unread."""

    data: bytes


def configmap_metadata(
    name: str, *, created: str, managed: list[tuple[str, str]] = (), namespace: str = "shop"
) -> dict[str, Any]:
    """A ConfigMap as the API returns it in a PartialObjectMetadataList: metadata only, no data."""
    return {
        "kind": "PartialObjectMetadata",
        "apiVersion": "meta.k8s.io/v1",
        "metadata": {
            "name": name,
            "namespace": namespace,
            "creationTimestamp": created,
            "managedFields": [
                {"manager": manager, "operation": "Update", "time": at} for manager, at in managed
            ],
        },
    }


# Every method requires `_request_timeout`: a call without a timeout could hang an investigation forever.
@dataclass
class FakeCore:
    events: list[CoreV1Event] = field(default_factory=list)
    pods: list[V1Pod] = field(default_factory=list)
    services: list[Any] = field(default_factory=list)
    configmaps: list[dict[str, Any]] = field(default_factory=list)
    # Events of other namespaces (node events live in `default`); `events` answers for any other namespace.
    events_in: dict[str, list[CoreV1Event]] = field(default_factory=dict)
    errors_in: dict[str, Exception] = field(default_factory=dict)
    error: Exception | None = None
    selectors: list[str | None] = field(default_factory=list)
    timeouts: list[Any] = field(default_factory=list)

    def list_namespaced_event(self, namespace: str, *, _request_timeout: Any) -> Items:
        self.timeouts.append(_request_timeout)
        if self.error is not None:
            raise self.error
        if namespace in self.errors_in:
            raise self.errors_in[namespace]
        return Items(self.events_in.get(namespace, self.events))

    def list_namespaced_service(self, namespace: str, *, _request_timeout: Any) -> Items:
        self.timeouts.append(_request_timeout)
        return Items(self.services)

    def list_namespaced_config_map(
        self, namespace: str, *, _preload_content: bool, _headers: dict[str, str], _request_timeout: Any
    ) -> RawResponse:
        # Only the metadata-only form is served: a full list would carry every ConfigMap's data.
        assert _preload_content is False
        assert _headers == {"Accept": PARTIAL_METADATA}
        self.timeouts.append(_request_timeout)
        body = {"kind": "PartialObjectMetadataList", "apiVersion": "meta.k8s.io/v1", "items": self.configmaps}
        return RawResponse(json.dumps(body).encode())

    def list_namespaced_pod(
        self, namespace: str, label_selector: str | None = None, *, _request_timeout: Any
    ) -> Items:
        self.timeouts.append(_request_timeout)
        self.selectors.append(label_selector)
        return Items(self.pods)

    def read_namespaced_pod(self, name: str, namespace: str, *, _request_timeout: Any) -> V1Pod:
        self.timeouts.append(_request_timeout)
        found = next((p for p in self.pods if p.metadata.name == name), None)
        if found is None:
            raise ApiException(status=404, reason="Not Found")
        return found


@dataclass
class FakeApps:
    objects: dict[tuple[str, str], Any] = field(default_factory=dict)
    replicasets: list[V1ReplicaSet] = field(default_factory=list)
    error: Exception | None = None
    timeouts: list[Any] = field(default_factory=list)

    def _read(self, kind: str, name: str, namespace: str, timeout: Any) -> Any:
        self.timeouts.append(timeout)
        if self.error is not None:
            raise self.error
        found = self.objects.get((kind, name))
        # Like the API: an object in another namespace (or a namespace that does not exist) is a 404.
        if found is None or found.metadata.namespace != namespace:
            raise ApiException(status=404, reason="Not Found")
        return found

    def read_namespaced_deployment(self, name: str, namespace: str, *, _request_timeout: Any) -> V1Deployment:
        return self._read("Deployment", name, namespace, _request_timeout)

    def read_namespaced_stateful_set(
        self, name: str, namespace: str, *, _request_timeout: Any
    ) -> V1StatefulSet:
        return self._read("StatefulSet", name, namespace, _request_timeout)

    def read_namespaced_daemon_set(self, name: str, namespace: str, *, _request_timeout: Any) -> V1DaemonSet:
        return self._read("DaemonSet", name, namespace, _request_timeout)

    def list_namespaced_replica_set(
        self, namespace: str, label_selector: str | None = None, *, _request_timeout: Any
    ) -> Items:
        self.timeouts.append(_request_timeout)
        return Items(self.replicasets)

    def _list(self, kind: str, timeout: Any) -> Items:
        self.timeouts.append(timeout)
        return Items([obj for (k, _), obj in sorted(self.objects.items()) if k == kind])

    def list_namespaced_deployment(self, namespace: str, *, _request_timeout: Any) -> Items:
        return self._list("Deployment", _request_timeout)

    def list_namespaced_stateful_set(self, namespace: str, *, _request_timeout: Any) -> Items:
        return self._list("StatefulSet", _request_timeout)

    def list_namespaced_daemon_set(self, namespace: str, *, _request_timeout: Any) -> Items:
        return self._list("DaemonSet", _request_timeout)


@dataclass
class FakeNetworking:
    ingresses: list[Any] = field(default_factory=list)
    timeouts: list[Any] = field(default_factory=list)

    def list_namespaced_ingress(self, namespace: str, *, _request_timeout: Any) -> Items:
        self.timeouts.append(_request_timeout)
        return Items(self.ingresses)
